"""Exercise the XIAO image contract and paper placement without motor power."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from zlib import crc32

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent / "PROGRAM"))
from camera_client import CameraClient, JpegParser, VideoFrame, capture, xiao_endpoints
from camera_sd_scan import (CardLine, CardScan, FRAME_HEADER, FRAME_RANGE, MAGIC, archive_frames,
                            card_tiles, cruise_fit, position_on_line)
from camera_ui import CameraWindow
from camera_video_scan import VideoLine, VideoScan, refine_video_calibration, stream_rate
from camera_vision import PlanarCalibration, StoredTile, assemble_mosaic, center_sketch, detect_paper, measured_field_calibration
from geometry import Sheet


class XiaoScanIntegration(unittest.TestCase):
    def test_snapshot_protocol(self):
        class Camera(BaseHTTPRequestHandler):
            def do_GET(self):
                size = (2592, 1944) if self.path == "/capture?scan=1" else (1280, 720)
                raw = cv2.imencode(".jpg", np.zeros((size[1], size[0], 3), np.uint8))[1].tobytes()
                self.send_response(200)
                self.send_header("X-Camera-API", "2")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Camera) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                self.assertEqual(capture(base + "/capture?scan=1").shape, (1944, 2592, 3))
                with self.assertRaisesRegex(ValueError, "2592"):
                    capture(base + "/bad?scan=1")
            finally:
                server.shutdown()
                thread.join()

    def test_xiao_address_is_separate_from_controller(self):
        self.assertEqual(xiao_endpoints("plotter-camera.local"),
                         ("http://plotter-camera.local:81/stream",
                          "http://plotter-camera.local/capture", "ws://plotter-camera.local:82/"))
        for invalid in ("host/path", "host:23", "host?x", "user@host", "host #x"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                xiao_endpoints(invalid)

    def test_detect_rotate_and_center_preserving_scale(self):
        picture = np.zeros((390, 430, 3), np.uint8)
        cv2.fillConvexPoly(picture, cv2.boxPoints(((210, 185), (240, 280), 11)).astype(np.int32),
                           (236, 236, 236))
        paper = detect_paper(picture) / 2
        sketch = [[(0, 0), (40, 0), (40, 20), (0, 20), (0, 0)]]
        result = np.array(center_sketch(sketch, Sheet(220, 200), paper)[0])
        np.testing.assert_allclose(result[:4].mean(axis=0), (105, 92.5), atol=1)
        self.assertAlmostEqual(np.linalg.norm(result[1] - result[0]), 40)
        self.assertGreater(result[1, 1] - result[0, 1], 5)
        with self.assertRaises(ValueError):
            center_sketch(sketch, Sheet(220, 200), paper + (200, 0))

    def test_only_current_georeferenced_image_can_place_sketch(self):
        context = {"revision": "current"}
        window = Mock(busy=False, incomplete_mosaic=False, image_position=None, image_revision="old",
                      get_context=lambda: context)
        CameraWindow.center_on_paper(window)
        window.place_sketch.assert_not_called()
        window.image_position = (0, 0)
        window.image_revision = "current"
        window.image = np.zeros((100, 100, 3), np.uint8)
        window.document_calibration = PlanarCalibration((100, 100), np.eye(3), (99, 99))
        window.corners = [(10, 10), (80, 10), (80, 90), (10, 90)]
        CameraWindow.center_on_paper(window)
        window.place_sketch.assert_called_once_with("current", [[10., 10.], [80., 10.], [80., 90.], [10., 90.]])

    def test_disk_backed_mosaic_and_missing_coverage(self):
        pixels = np.full((64, 64, 3), 210, np.uint8)
        raw = cv2.imencode(".jpg", pixels)[1].tobytes()
        frame = StoredTile(raw, (64, 64))
        self.addCleanup(frame._folder.cleanup)
        calibration = PlanarCalibration((64, 64), np.eye(3), (63, 63))
        first, coverage = assemble_mosaic([(frame, (0, 0))], calibration, (120, 62), dpi=50)
        self.assertLess(coverage, .6)
        self.assertTrue(np.all(first[20, -1] == (220, 0, 220)))
        joined, coverage = assemble_mosaic([(frame, (0, 0)), (frame, (58, 0))],
                                            calibration, (120, 62), dpi=50)
        self.assertEqual(coverage, 1.)
        self.assertTrue(np.all(joined == 210))
        fitted, _ = assemble_mosaic([(frame, (0, 0)), (frame, (58, 0))], calibration, (120, 62),
                                    dpi=300, max_size=(120, 55))
        self.assertEqual(fitted.shape[:2], (55, 106))

    def test_jpeg_timing_preserves_the_start_of_a_fragmented_frame(self):
        parser = JpegParser()
        self.assertEqual(parser.feed_timed(b"--plotter-frame\r\n\xff\xd8partial", 1.), [])
        self.assertEqual(parser.feed_timed(b"\xff\xd9", 1.4), [(b"\xff\xd8partial\xff\xd9", 1.)])

    def test_video_reception_does_not_decode_frames_until_display(self):
        client = CameraClient()
        raw = cv2.imencode(".jpg", np.full((28, 36, 3), 127, np.uint8))[1].tobytes()
        with patch("camera_client.cv2.imdecode", wraps=cv2.imdecode) as decode, client.record_video():
            client.publish(raw, "camera", 1.)
            client.publish(raw, "camera", 1.1)
            self.assertEqual([frame.resolution for frame in client.video_frames()], [(36, 28), (36, 28)])
            decode.assert_not_called()
            self.assertEqual(client.get_frame().sequence, 2)
            self.assertIsNone(client.get_frame(after_sequence=2))
            self.assertEqual(client.get_frame().image.shape, (28, 36, 3))
            decode.assert_called_once()

    def test_telemetry_reconnection_closes_every_socket(self):
        client = CameraClient()
        first, second = Mock(), Mock()
        first.recv.side_effect = OSError("link interrupted")
        def finish():
            client.cancelled.set()
            return '{"rssi_dbm":-74}'
        second.recv.side_effect = finish
        with patch("websocket.WebSocket", side_effect=[first, second]), \
                patch.object(client.cancelled, "wait", return_value=False):
            client.telemetry_loop("ws://camera:82/")
        first.connect.assert_called_once()
        second.connect.assert_called_once()
        first.shutdown.assert_called_once()
        second.shutdown.assert_called_once()
        self.assertIsNone(client.socket)

    def test_video_uses_existing_fixed_focus(self):
        job = VideoScan(Mock(), "http://camera/capture", None, .25, Mock())
        with patch("camera_video_scan.camera_control") as control:
            job.focus({"autofocus_ready": True, "focus_continuous": False, "focus_status": 0x10})
        control.assert_not_called()
        self.assertEqual(job.focus_note, "")

    def test_focus_http_400_checks_camera_mode_before_scanning(self):
        job = VideoScan(Mock(), "http://camera/capture", None, .25, Mock())
        initial = {"autofocus_ready": True, "focus_continuous": True}
        for continuous in (False, True):
            error = HTTPError(job.url, 400, "Bad Request", {}, BytesIO(b"Unknown/unsupported camera setting"))
            with self.subTest(continuous=continuous), \
                    patch("camera_video_scan.camera_control", side_effect=error) as control, \
                    patch("camera_video_scan.camera_status", return_value={"focus_continuous": continuous, "focus_status": 0}):
                if continuous:
                    with self.assertRaisesRegex(ValueError, "продолжает непрерывную"):
                        job.focus(initial)
                else:
                    job.focus(initial)
                    self.assertIn("резкость не подтверждена", job.focus_note)
                control.assert_called_once_with(job.url, autofocus=0)

    def test_video_uses_measured_positions_through_acceleration(self):
        def frame(seq, timestamp):
            return VideoFrame(bytes((seq,)), seq, timestamp, (64, 64))

        frames = [frame(seq, timestamp) for seq, timestamp in enumerate((.3, .51, .65, .92), 2)]
        client = Mock(video_frames=lambda after: [item for item in frames if item.sequence > after])
        line = VideoLine(((60., 4.), (40., 4.), (20., 4.), (0., 4.)), frame(1, 0), 30.)
        for sample in ((0., (60., 4.)), (.2, (55., 4.)), (.4, (45., 4.)),
                       (.6, (30., 4.)), (.8, (9., 4.)), (1., (0., 4.))):
            line.observe(sample, client)
        placed = line.finish(frame(8, 1.2), (0., 4.))
        self.assertEqual([item.sequence for item, _ in placed], [1, 3, 4, 8])
        np.testing.assert_allclose([position for _, position in placed],
                                   [(60, 4), (36.75, 4), (24.75, 4), (0, 4)])
        with self.assertRaisesRegex(ValueError, "Пропуск"):
            VideoLine(((0., 0.), (20., 0.), (50., 0.)), frame(1, 0), 30.).finish(frame(8, 2), (50., 0.))
        self.assertLess(stream_rate(frames), 7.)

    def test_video_scale_fits_both_axes_and_detects_a_mirror(self):
        rng = np.random.default_rng(42)
        image = np.full((300, 540, 3), 202, np.uint8)
        for x, y, radius in rng.integers((10, 10, 3), (530, 290, 11), size=(80, 3)):
            cv2.circle(image, (int(x), int(y)), int(radius), (46, 46, 46), -1)
        base = measured_field_calibration(image, (63., 34.), (3., 4.))
        frames = []
        for seq, (dx, dy) in enumerate(((0, 0), (62, 0), (0, -72))):
            moved = cv2.warpAffine(image, np.float32([[1, 0, dx], [0, 1, dy]]), (540, 300),
                                    borderValue=(202, 202, 202))
            raw = cv2.imencode(".jpg", moved)[1].tobytes()
            frames.append(VideoFrame(raw, seq, seq, base.resolution))
        refined = refine_video_calibration(base, frames, [(100, 100), (108, 100), (100, 108)])
        np.testing.assert_allclose(refined.pixel_to_local[:2, :2], [[-8 / 62, 0], [0, 8 / 72]], atol=.003)
        np.testing.assert_allclose(refined.local_points([[(540 - 1) / 2, (300 - 1) / 2]]), [[3, 4]], atol=.001)

    def test_microSD_places_jpegs_by_camera_clock_and_checks_crc(self):
        raw = cv2.imencode(".jpg", np.full((32, 40, 3), 130, np.uint8))[1].tobytes()
        data = bytearray(MAGIC)
        for index, timestamp in enumerate((50.1, 50.3, 50.55, 50.95), 1):
            data.extend(FRAME_HEADER.pack(round(timestamp * 1e6), index, len(raw), crc32(raw)))
            data.extend(raw)
        data.extend(FRAME_HEADER.pack(51_200_000, 5, 0, 0))
        line = CardLine(((0., 4.), (20., 4.), (40., 4.)), 30., 100.,
                        [(100.2, (0., 4.)), (100.4, (6., 4.)), (100.6, (24., 4.)),
                         (100.8, (40., 4.))], 101.)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "frames.jds"
            path.write_bytes(data)
            tiles, missed = card_tiles(path, [line], (40, 32), (100., 50., .01))
            self.assertEqual(missed, 0)
            np.testing.assert_allclose([position for _, position in tiles], [(0., 4.), (19.5, 4.), (40., 4.)])
            for tile, _ in tiles:
                tile._folder.cleanup()
            data[len(MAGIC) + FRAME_HEADER.size + 10] ^= 0x10
            path.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "целостности"):
                list(archive_frames(path))

    def test_microSD_recovers_position_during_a_delayed_status_report(self):
        samples = [(100. + i / 10, (4., 3. * i)) for i in range(90) if i not in range(23, 29)]
        model = cruise_fit(samples)
        bracket = samples[22], samples[23]
        self.assertIsNone(position_on_line(102.55, *bracket, None))
        np.testing.assert_allclose(position_on_line(102.55, *bracket, model), (4., 76.5))

    def test_microSD_fetches_only_selected_jpegs_and_resumes_after_a_break(self):
        index, archive = bytearray(MAGIC), bytearray(MAGIC)
        offsets = []
        for sequence, stamp in enumerate((50.1, 50.3, 50.55, 50.95), 1):
            image = cv2.imencode(".jpg", np.full((32, 40, 3), sequence * 30, np.uint8))[1].tobytes()
            header = FRAME_HEADER.pack(round(stamp * 1e6), sequence, len(image), crc32(image))
            offsets.append(len(archive) + len(header))
            archive.extend(header + image)
            index.extend(header)
        end = FRAME_HEADER.pack(51_200_000, 5, 0, 0)
        archive.extend(end)
        index.extend(end)
        requests = []

        class ArchiveServer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(index)

            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                ranges = list(FRAME_RANGE.iter_unpack(body))
                requests.append([start for start, _ in ranges])
                data = b"".join(archive[start:start + size] for start, size in ranges)
                self.send_response(200)
                self.send_header('X-Selected-Length', str(len(data)))
                self.end_headers()
                first_size = ranges[0][1]
                self.wfile.write(data[:first_size + 7] if len(requests) == 1 else data)

            def log_message(self, *args):
                pass

        line = CardLine(((0., 4.), (20., 4.), (40., 4.)), 30., 100.,
                        [(100.2, (0., 4.)), (100.4, (6., 4.)), (100.6, (24., 4.)), (100.8, (40., 4.))], 101.)
        with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), ArchiveServer) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = f'http://127.0.0.1:{server.server_port}'
                card = CardScan(url + '/capture', url + '/stream', folder, scan_id='0123abcd')
                card.directory.mkdir()
                card.lines, card.beginning = [line], (100., 50., .01)
                card.calibration = SimpleNamespace(resolution=(40, 32))
                selected = card.download_selected(url, len(archive))
                self.assertEqual(requests, [[offsets[0], offsets[2], offsets[3]], offsets[2:]])
                source = card.directory / 'frames.jds'
                source.write_bytes(archive)
                original_frames = list(archive_frames(source))
                selected_frames = list(archive_frames(selected))
                self.assertEqual([frame[2] for frame in selected_frames], [original_frames[i][2] for i in (0, 2, 3)])
                tiles, missed = card_tiles(selected, [line], (40, 32), card.beginning)
                self.assertEqual(missed, 0)
                np.testing.assert_allclose([position for _, position in tiles], [(0., 4.), (19.5, 4.), (40., 4.)])
                for tile, _ in tiles:
                    tile._folder.cleanup()
            finally:
                server.shutdown()
                worker.join()

    def test_selected_scan_speed_is_independent_of_jog_speed_and_capped_by_mks(self):
        from app import App

        app = SimpleNamespace(settings={110: 3000, 111: 2100}, get_feed=Mock(return_value=700), submit=Mock())
        for requested, expected in ((1800, 1800), (2400, 2100)):
            video = SimpleNamespace(feed_limit=requested)
            App.start_camera_video_scan(app, video, machine_area=True)
            app.submit.assert_called_with('scan', video=video, machine_area=True, feed=expected)
        app.get_feed.assert_not_called()

    def test_microSD_download_resumes_after_partial_response(self):
        data = b"sample camera file for transfer test"
        offsets = []

        class ArchiveServer(BaseHTTPRequestHandler):
            def do_GET(self):
                offset = int(parse_qs(urlsplit(self.path).query)["offset"][0])
                offsets.append(offset)
                self.send_response(200)
                self.send_header("X-Scan-Length", str(len(data)))
                self.send_header("X-Scan-Offset", str(offset))
                self.end_headers()
                self.wfile.write(data[offset:] if offset else data[:7])

            def log_message(self, *args):
                pass

        with TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), ArchiveServer) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                card = CardScan(base + "/capture", base + "/stream", folder, scan_id="0123abcd")
                card.directory.mkdir()
                self.assertEqual(card.download(len(data)).read_bytes(), data)
                self.assertEqual(offsets, [0, 7])
            finally:
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    unittest.main()
