"""MKS parking under the same controller lease as PC/DWIN drawings."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "PROGRAM"))
sys.path.insert(0, str(ROOT / "firmware"))
from controller import Cancelled, Controller, GrblSession, SimWire
from geometry import Axes
from machine_profiles import DLC32, fluidnc_configuration, fluidnc_pen_profile, settings_ready
from pen_lift import PenLiftSettings
from prepare_endstop_profile import build_profile

SOURCE = (ROOT / "firmware/jd_v22_dwin9600.yaml").read_text(encoding="utf-8")


def prepared():
    return build_profile(SOURCE, directions={"X": "negative", "Y": "negative"},
                         travels={"X": 370., "Y": 330.})


class EndstopWire(SimWire):
    peer_address = "192.0.2.2"

    def __init__(self):
        super().__init__(power_raises=True, continuous=True)
        self.origin = (20., 25.)
        self.position = (20., 10.)  # WPos
        self.pins = ""
        self.alarm = False
        self.fail_home = False

    def write(self, data):
        if data.startswith(b"G53 G1 "):
            _, _, x, y, feed = data.decode("ascii").split()
            super().write(f"G1 X{float(x[1:]) - self.origin[0]} Y{float(y[1:]) - self.origin[1]} {feed}\n".encode("ascii"))
            self.history[-1] = data
            return len(data)
        if data not in (b"?", b"$#\n", b"$H\n"):
            return super().write(data)
        self.finish()
        self.history.append(data)
        if data == b"?":
            state = "Alarm" if self.alarm else self.motion_state if self.pending else "Idle"
            x, y = (a + b for a, b in zip(self.position, self.origin))
            pins = f"|Pn:{self.pins}" if self.pins else ""
            self.respond(f"<{state}|MPos:{x:.3f},{y:.3f},0|WCO:20,25,0{pins}>")
        elif data == b"$#\n":
            self.respond("[G54:20,25,0]")
            self.respond("ok")
        elif self.fail_home:
            self.respond("ALARM:9")
        else:
            if self.pending is not None or self.coil_on or self.pins:
                raise AssertionError("home must start with the planner drained and no active input")
            self.alarm = False
            self.position = (-self.origin[0], -self.origin[1])
            self.respond("ok")
        return len(data)


class ParkingTests(unittest.TestCase):
    def setUp(self):
        self.controller = Controller(start_worker=False)
        self.wire = EndstopWire()
        self.pen = PenLiftSettings(True, True, True, 50, 50, True, True)
        self.axes = Axes()
        self.panel = Mock(peer_address=self.wire.peer_address)
        self.board = Mock(boot_id=10, generation=2, request_id=5, request_key=13,
                          confirmed=True, pc_owned=True, has_zero=True, has_sheet=True,
                          width_mm=100, height_mm=90, axes=self.axes, origin_mm=self.wire.origin)
        self.panel.snapshot.return_value = self.board
        with patch("controller.SerialTrace", return_value=Mock()):
            self.session = GrblSession(self.wire, self.controller.cancelled, self.controller.emit, DLC32)
        self.controller.session = self.session
        self.controller.connected = True
        self.controller.machine_profile = DLC32
        self.session.settings = fluidnc_configuration(prepared().splitlines())
        self.session.pen_firmware = fluidnc_pen_profile(self.session.settings)
        self.session.native_panel = True
        self.session.trusted = True
        self.args = dict(panel_client=self.panel, axes=self.axes, pen=self.pen.as_dict(),
                         panel_context=(10, 2), feed=120., paths=[[(5., 5.), (8., 7.)]])

    def test_profile_requires_both_nc_inputs_and_keeps_motion_calibration(self):
        text = prepared()
        self.assertIn("after_homing:\n", text)
        self.assertNotIn(": null", text)
        self.assertTrue(settings_ready(self.session.settings, DLC32))
        original = fluidnc_configuration(SOURCE.splitlines())
        for key in (100, 101, 110, 111, 120, 121):
            self.assertEqual(self.session.settings[key], original[key])
        dump = yaml.safe_load(text)
        dump["axes"]["Y"]["motor0"]["limit_neg_pin"] = "NO_PIN"
        with self.assertRaisesRegex(ValueError, "NC-концевика"):
            fluidnc_configuration(yaml.safe_dump(dump).splitlines())
        self.assertTrue(settings_ready(fluidnc_configuration(text.replace(":high", "").splitlines()), DLC32))

    def test_profile_uses_fast_joint_seek_and_slow_backoff(self):
        base = yaml.safe_load(SOURCE)
        for axis in ("X", "Y"):
            base["axes"][axis]["max_rate_mm_per_min"] = 3500.
        profile = build_profile(yaml.safe_dump(base), directions={"X": "negative", "Y": "positive"},
                                travels={"X": 355., "Y": 300.})
        config = yaml.safe_load(profile)
        for axis in ("X", "Y"):
            homing = config["axes"][axis]["homing"]
            self.assertEqual(homing["cycle"], 1)
            self.assertEqual(homing["seek_mm_per_min"], 1800.)
            self.assertEqual(homing["feed_mm_per_min"], 75.)
            self.assertEqual(config["axes"][axis]["motor0"]["pulloff_mm"], 2.)
        self.assertEqual(fluidnc_configuration(profile.splitlines())["_endstop_home"]["seek"], 1800.)

    def test_draw_requested_on_dwin_parks_before_release_and_can_draw_again(self):
        self.controller.execute_job("draw", dict(self.args, panel_request=(10, 2, 5, 13)))
        self.assertTrue(self.session.at_park())
        self.assertEqual(self.session.work_offset, self.wire.origin)
        self.assertEqual(self.wire.history.count(b"$H\n"), 1)
        self.panel.respond.assert_called_once_with(5, 0)
        self.panel.release.assert_called_once()
        self.controller.execute_job("draw", self.args)
        self.assertEqual(self.wire.history.count(b"$H\n"), 2)

    def test_manual_home_from_startup_alarm_checks_inputs_first(self):
        self.board.has_zero = self.board.has_sheet = False
        self.wire.alarm = True
        self.wire.pins = "Y"
        with self.assertRaisesRegex(ValueError, "COM–NC"):
            self.controller.execute_job("home", self.args)
        self.assertNotIn(b"$H\n", self.wire.history)
        self.assertFalse(self.wire.coil_on)
        self.wire.pins = ""
        self.controller.execute_job("home", self.args)
        self.assertTrue(self.session.at_park())

    def test_limit_stop_profile_reports_and_blocks_even_without_homing(self):
        self.session.settings = fluidnc_configuration(build_profile(SOURCE).splitlines())
        self.assertTrue(settings_ready(self.session.settings, DLC32))
        self.assertNotIn("_endstop_home", self.session.settings)
        self.wire.pins = "Y"
        self.controller.execute_job("limits", self.args)
        with self.assertRaisesRegex(ValueError, "Активен вход Y"):
            self.controller.execute_job("scan", dict(self.args, points=[(5., 5.)], capture=Mock()))
        self.assertFalse(self.wire.ink_moves)

    def test_stop_or_failed_stroke_does_not_send_home(self):
        for failure in (Cancelled(), RuntimeError("перезапуск")):
            with self.subTest(failure=failure), patch.object(self.controller, "draw_with_lift", side_effect=failure):
                self.controller.cancelled.clear()
                with self.assertRaises(type(failure)):
                    self.controller.execute_job("draw", self.args)
        self.assertNotIn(b"$H\n", self.wire.history)

    def test_failed_home_preserves_drawing_result_and_does_not_retry(self):
        self.wire.fail_home = True
        with self.assertRaisesRegex(RuntimeError, r"Рисунок готов.*ALARM:9"):
            self.controller.execute_job("draw", self.args)
        self.assertEqual(self.wire.history.count(b"$H\n"), 1)
        self.assertTrue(self.controller.cancelled.is_set())
        self.panel.respond.assert_not_called()

    def test_scanner_from_park_uses_raised_pen_and_releases_the_lease(self):
        self.wire.position = tuple(-value for value in self.wire.origin)
        captured = []
        self.controller.execute_job("scan", dict(self.args, points=[(5., 5.), (8., 7.)],
                                                capture=lambda *args: captured.append(args)))
        self.assertEqual(captured, [(0, (5., 5.)), (1, (8., 7.))])
        self.assertTrue(all(not down for _, down in self.wire.ink_moves))
        self.assertFalse(self.wire.coil_on)
        self.panel.release.assert_called_once()
        self.assertNotIn(b"$H\n", self.wire.history)

    def test_workspace_scan_without_sheet_uses_machine_coordinates(self):
        axes = Axes(right_sign=-1, down_sign=-1)
        self.board.axes = axes
        self.board.has_zero = self.board.has_sheet = False
        captured = []
        self.controller.execute_job("scan", dict(self.args, axes=axes, machine_area=True,
                                                points=[(30., 10.)], capture=lambda *args: captured.append(args)))
        self.assertEqual(captured, [(0, (30., 10.))])
        self.assertIn(b"G53 G1 X340.000 Y320.000 F120.0\n", self.wire.history)
        self.assertTrue(all(not down for _, down in self.wire.ink_moves))
        self.assertFalse(self.wire.coil_on)

    def test_camera_disconnect_releases_lease_without_extra_movement(self):
        with self.assertRaisesRegex(ValueError, "камера выключилась"):
            self.controller.execute_job("scan", dict(self.args, points=[(5., 5.), (8., 7.)],
                capture=Mock(side_effect=OSError("камера выключилась"))))
        self.assertEqual(len(self.wire.ink_moves), 1)
        self.assertFalse(self.wire.coil_on)
        self.panel.release.assert_called_once()
        self.assertNotIn(b"$H\n", self.wire.history)


if __name__ == "__main__":
    unittest.main()
