"""Explicit Uno/GRBL 1.1 or DLC32/FluidNC transport; one command-owning worker.

STOP is serialized against writes, resets the controller and invalidates calibration.
Only the verified MKS two-switch profile can run the built-in XY home cycle.
"""
import math
import queue
import re
import threading
import time
from collections import deque
from geometry import MAX_SCAN_TILES, Axes, Sheet, route, travel_scan_area, validate_paths
from pen_lift import PenLiftSettings, PEN_MARKER, COOLDOWN_MS, batches, firmware_profile
from serial_trace import SerialTrace, TransportError
from machine_profiles import (UNO, DLC32, profile_id, settings_ready, fluidnc_identity,
                              fluidnc_configuration, fluidnc_pen_profile, pen_matches)

# 100% speed in the UI is this machine profile. GRBL remains the final
# per-axis limiter; the UI no longer has an unrelated 600 mm/min ceiling.
MACHINE_MAX_FEED = 3000.0
MACHINE_ACCELERATION = 150.0
MAX_JOG_DISTANCE = 100.0
# Leave room in the 128-byte receive buffer used by legacy GRBL. FluidNC
# accepts the same short ASCII lines over its USB and TCP channels.
STREAM_RX_BYTES = 120
ALARM_REASONS = {
    1: "Сработал аппаратный предел хода.",
    2: "Команда вышла за программный предел хода.",
    3: "Движение прервано сбросом контроллера. Проверьте журнал связи MKS.",
    6: "Парковка прервана сбросом.",
    7: "Парковка прервана защитным входом.",
    8: "Концевик не освободился после отхода.",
    9: "При поиске не найден концевик. Проверьте провод, направление и ход.",
    11: "При включении был активен один из входов.",
    12: "Одновременно сработали несовместимые входы концевиков.",
    14: "Сначала выполните базирование по двум концевикам.",
    16: "Сбросился расширитель выходов MKS.",
}


def axis_feed_limit(settings, delta=None):
    rates = float(settings.get(110, 0)), float(settings.get(111, 0))
    if not all(math.isfinite(rate) and rate > 0 for rate in rates):
        return 0.
    if delta is None or not any(delta):
        return min(rates)
    length = math.hypot(*delta)
    return min(rate * length / abs(component) for rate, component in zip(rates, delta) if component)


def dgus_marker(lines):
    markers = []
    for line in lines:
        if line.startswith('[MSG:[JD-DGUS:') and line.endswith(']]'):
            line = line[5:-1]
        if line.startswith('[JD-DGUS:'):
            markers.append(line)
    return markers[0] if len(markers) == 1 else ''


def board_runtime_info(lines):
    """Optional new-firmware diagnostics; never used to authorize motion."""
    marker = dgus_marker(lines)
    if not marker:
        return {}
    result = {}
    for token, key, maximum in (("UPTIME_MS", "firmware_uptime_ms", 0xFFFFFFFF),
                                ("RESET_REASON", "firmware_reset_reason", 255)):
        values = re.findall(r"(?:^|,)" + token + r"=(\d+)(?=,|\])", marker)
        if len(values) != 1 or int(values[0]) > maximum:
            return {}
        result[key] = int(values[0])
    return result
# A powered lift cannot remain on for a whole long transfer: the independent
# firmware guard is still the final cutoff. This is the rest-to-rest motion
# budget, in addition to at most 0.5 s of lift settling and USB/status margin.
POWERED_TRAVEL_SECONDS = .55
POWERED_HOST_ON_LIMIT = 1.65
REQUIRED = {
    10: 0, 13: 0, 20: 0, 21: 0, 22: 0,
    110: MACHINE_MAX_FEED, 111: MACHINE_MAX_FEED,
    120: MACHINE_ACCELERATION, 121: MACHINE_ACCELERATION,
}


class Cancelled(Exception):
    pass


class GrblSession:
    def __init__(self, wire, cancelled, callback, machine_profile=UNO):
        self.wire = wire
        self.cancelled = cancelled
        self.callback = callback
        self.machine_profile = profile_id(machine_profile)
        self.work_offset = None
        self.network_interlock = None
        self.native_panel = False
        self.panel_assistant = False
        self.panel_job_controls = False
        self.home_initial_pulloff = False
        self.pen_idle_up = False
        self.native_owned = False
        self.write_lock = threading.Lock()
        self.reset_sent = False
        self.buffer = b""
        self.state = "Unknown"
        self.position = None
        self.machine_position = None
        self.settings = {}
        self.trusted = False
        self.last_status = 0.0
        self.status_sample_time = None
        self.status_number = 0
        self.active_pins = None  # Fresh Pn state; None is not evidence of released limits.
        self.pen_firmware = None
        self.pen_down = False
        self.power_raises = False
        self.coil_on = False
        self.coil_on_at = None
        self.pen_off_at = None
        self.last_command = None
        self.powered_travel_notice = False
        self.trace = SerialTrace({"type": type(wire).__name__,
                                  "port": getattr(wire, "port", None),
                                  "baudrate": getattr(wire, "baudrate", None),
                                  "thread": threading.current_thread().name})
        self.deferred_lines = deque()
        self.status_requested_at = None

    def _wire_call(self, phase, method, *args):
        try:
            return method(*args)
        except Exception as exc:
            path = self.trace.failure(phase, self.last_command, exc)
            raise TransportError(phase, self.last_command, exc, path) from exc

    def _available(self):
        return self._wire_call("проверка входного USB-буфера", lambda: self.wire.in_waiting)

    def _write_bytes(self, data):
        self.trace.record("TX", data)
        count = self._wire_call("запись USB", self.wire.write, data)
        if count != len(data):
            exc = OSError(f"Неполная запись: {count!r} из {len(data)} байт; команда не повторялась")
            path = self.trace.failure("неполная запись USB", self.last_command, exc)
            raise TransportError("неполная запись USB", self.last_command, exc, path)

    def write(self, data):
        with self.write_lock:
            if self.cancelled.is_set():
                raise Cancelled()
            self._write_bytes(data)

    def abort(self):
        with self.write_lock:
            self.cancelled.set()
            self._send_reset()
            # Sending reset is not confirmation that the device received it.
            self.coil_on = None
            self.coil_on_at = None
            self.pen_down = None
            self.callback("pen", "unknown")

    def _send_reset(self):
        # The caller holds write_lock. Retry only if the write itself failed.
        if self.trusted and not self.reset_sent:
            try:
                self._write_bytes(b"\x18")
                self.reset_sent = True
            except Exception:
                pass

    def close(self):
        with self.write_lock:
            if not self.native_panel or self.native_owned:
                self._send_reset()
            self.coil_on = None
            self.coil_on_at = None
            self.pen_down = None
            self.callback("pen", "unknown")
            self._wire_call("закрытие USB", self.wire.close)

    def read_line(self):
        if self.cancelled.is_set():
            raise Cancelled()
        if self.deferred_lines:
            return self.deferred_lines.popleft()
        return self._read_wire_line()

    def _read_wire_line(self):
        if self.cancelled.is_set():
            raise Cancelled()
        if b"\n" not in self.buffer:
            data = self._wire_call("чтение USB", self.wire.read, max(1, self._available()))
            if data:
                self.trace.record("RX", data)
            self.buffer += data
        if len(self.buffer) > 20000:
            raise RuntimeError("Некорректный ответ контроллера.")
        if b"\n" not in self.buffer:
            return None
        raw, self.buffer = self.buffer.split(b"\n", 1)
        # Leading indentation is semantic in FluidNC $Config/Dump YAML.
        # Preserve it; only CR/trailing whitespace is transport decoration.
        line = raw.decode("ascii", errors="replace").rstrip()
        if line.startswith("<") and line.endswith(">"):
            parts = line[1:-1].split("|")
            self.state = parts[0]
            self.position = None
            # FluidNC always reports Pn when any input is active; it omits
            # the field only when all inputs are released (not a mask bit).
            self.active_pins = ""
            machine_position = None
            for part in parts[1:]:
                if part.startswith("Pn:"):
                    pins = part[3:]
                    if not re.fullmatch(r"[A-Za-z]*", pins):
                        raise RuntimeError("Некорректное состояние входов Pn контроллера.")
                    self.active_pins += pins
                if part.startswith(("WPos:", "MPos:", "WCO:")):
                    values = part.split(":", 1)[1].split(",")
                    point = float(values[0]), float(values[1])
                    if not all(math.isfinite(v) for v in point):
                        raise RuntimeError("Некорректная позиция контроллера.")
                    if part.startswith("WPos:"):
                        self.position = point
                    elif part.startswith("MPos:"):
                        machine_position = point
                    else:
                        self.work_offset = point
            if self.position is None and machine_position is not None and self.work_offset is not None:
                self.position = tuple(a - b for a, b in zip(machine_position, self.work_offset))
            if machine_position is None and self.position is not None and self.work_offset is not None:
                machine_position = tuple(a + b for a, b in zip(self.position, self.work_offset))
            self.machine_position = machine_position
            self.last_status = time.monotonic()
            self.status_number += 1
            self.status_requested_at = None
            self.callback("position", (self.state, self.position))
        elif line.startswith("[MSG:PEN_GUARD:"):
            raise RuntimeError("Сработало ограничение включения соленоида. Реле выключено прошивкой; "
                               "движение прервано. Проверьте нагрев, механику и USB; задайте оба угла заново.")
        elif line.startswith("ALARM:"):
            code = re.match(r"ALARM:(\d+)", line)
            reason = ALARM_REASONS.get(int(code[1]), "") if code else ""
            raise RuntimeError(f"{line}. {reason} После устранения причины задайте оба угла заново.")
        elif line.startswith("error:"):
            context = f" после команды {self.last_command!r}" if self.last_command else ""
            raise RuntimeError(f"GRBL: {line}{context}. Проверьте механику и настройки; ноль сброшен.")
        elif line.startswith("Grbl") and self.trusted:
            raise RuntimeError("MKS сбросила движение (FluidNC прислала стартовое сообщение). Нужно заново выставить оба угла."
                               if self.native_panel else
                               "Контроллер перезапустился. Нужно заново выставить обе точки.")
        return line

    def _query_status(self):
        now = time.monotonic()
        if self.status_requested_at is None or now - self.status_requested_at >= .45:
            self.write(b"?")
            self.status_requested_at = now

    def _drain_status_backlog(self, deadline):
        """Resolve older queries, preserving every non-status response/ACK."""
        while True:
            if self.cancelled.is_set():
                raise Cancelled()
            buffered = b"\n" in self.buffer or self._available() > 0
            if not buffered and self.status_requested_at is None:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError("Не получен предыдущий ответ о положении. Проверьте USB.")
            line = self._read_wire_line()
            if line is not None and not line.startswith("<"):
                self.deferred_lines.append(line)
            if not buffered and self.status_requested_at is not None:
                # Only retransmit the read-only status query. A dropped reply
                # must not make us replay any queued movement or pen command.
                self._query_status()

    def command(self, command, timeout=8):
        if re.search(r"\$J=|^\$(?:H|X)|(?:^|\s)(?:M3|M4|M7|M8|G0?[0-3])(?=\s|[XYZ]|$)", command, re.I):
            self.check_network_interlock()
        self.last_command = command
        self.write((command + "\n").encode("ascii"))
        deadline = time.monotonic() + timeout
        next_query = time.monotonic() + 0.25
        query_started = None
        responses = []
        progress_position = self.position
        while time.monotonic() < deadline:
            line = self.read_line()
            if line == "ok":
                return responses
            if line and not line.startswith("<"):
                responses.append(line)
            now = time.monotonic()
            if line and line.startswith("<") and self.state.startswith("Hold"):
                self.check_network_interlock()
                deadline = now + timeout
            if (line and line.startswith("<") and self.state in ("Run", "Jog")
                    and self.position is not None and self.position != progress_position):
                # An ACK may wait behind a long preceding planner block. A
                # moving controller is not an unresponsive one. A frozen Run
                # report does not renew this deadline, so failures still stop.
                if progress_position is not None:
                    deadline = max(deadline, now + timeout)
                progress_position = self.position
            if now >= next_query:
                self._query_status()
                if query_started is None:
                    query_started = now
                next_query = now + 0.25
            if query_started is not None and now - max(query_started, self.last_status) > 3:
                raise TimeoutError("Контроллер перестал отвечать. Снимите питание моторов, если движение продолжается.")
        raise TimeoutError(f"Нет подтверждения команды {command!r}. Позиция больше не считается достоверной.")

    def stream_moves(self, commands, on_ack=None, timeout=15):
        """Queue only linear moves and account for each ACK before a pen change."""
        commands = iter(commands)
        next_move = next(commands, None)
        pending = deque()
        queued_bytes = 0
        deadline = time.monotonic() + timeout
        next_query = time.monotonic() + .25
        progress_position = self.position
        while next_move is not None or pending:
            self.check_network_interlock()
            while next_move is not None and not self.state.startswith("Hold"):
                command, length = next_move
                payload = (command + "\n").encode("ascii")
                if len(payload) > STREAM_RX_BYTES:
                    raise RuntimeError("Слишком длинная команда траектории.")
                if queued_bytes + len(payload) > STREAM_RX_BYTES:
                    break
                if not pending:
                    deadline = time.monotonic() + timeout
                    self.last_command = command
                self.write(payload)
                pending.append((command, len(payload), length))
                queued_bytes += len(payload)
                next_move = next(commands, None)
            line = self.read_line()
            now = time.monotonic()
            if line and line.startswith("<") and self.state.startswith("Hold"):
                deadline = now + timeout
            if line == "ok":
                _, size, length = pending.popleft()
                queued_bytes -= size
                if pending:
                    self.last_command = pending[0][0]
                deadline = now + timeout
                if on_ack is not None:
                    on_ack(length)
            elif (line and line.startswith("<") and self.state == "Run" and
                  self.position is not None and self.position != progress_position):
                progress_position = self.position
                deadline = now + timeout
            if now >= deadline:
                raise TimeoutError(f"Нет подтверждения участка {self.last_command!r}. Рисование остановлено.")
            if now >= next_query:
                self._query_status()
                next_query = now + .25

    def status(self):
        self.status_sample_time = None
        self._drain_status_backlog(time.monotonic() + 3)
        deadline = time.monotonic() + 3
        number = self.status_number
        sent = time.monotonic()
        self._query_status()
        while time.monotonic() < deadline:
            line = self._read_wire_line()
            if line is not None and not line.startswith("<"):
                self.deferred_lines.append(line)
            if self.status_number > number:
                if sent is not None:
                    self.status_sample_time = (sent + self.last_status) / 2
                return self.state, self.position
            if self.status_requested_at is not None and time.monotonic() - self.status_requested_at >= .45:
                # A response to an indistinguishable retransmission cannot be
                # assigned an exact sample time for video registration.
                sent = None
                self._query_status()
        raise TimeoutError("Нет ответа о положении. Проверьте связь с MKS и питание.")

    def initialize(self, *, expected_board=False):
        info = self.command("$I")
        if self.machine_profile == DLC32:
            if not fluidnc_identity(info):
                raise RuntimeError("Выбран MKS DLC32 / FluidNC, но плата не подтвердила FluidNC. Проверьте профиль и COM-порт.")
            if expected_board:
                from board_discovery import board_address
                board_address(info, peer=self.wire.peer_address)
            runtime = board_runtime_info(info)
            if runtime:
                self.callback("board_runtime", runtime)
            # A valid FluidNC banner alone cannot prove the relay polarity,
            # dual-X wiring or axis setup. Read the actual controller YAML.
            self.refresh_settings()
            panel = dgus_marker(info)
            self.native_panel = self.settings.get("_board_revision") == "2.2" and panel.startswith("[JD-DGUS:2,")
            self.panel_assistant = self.native_panel and ",UI=1," in panel
            self.panel_job_controls = self.native_panel and ",JOBCTL=1," in panel
            self.home_initial_pulloff = self.native_panel and ",HOME_PULLOFF=1," in panel
            self.pen_idle_up = self.native_panel and ",PEN_IDLE_UP=1," in panel
            if self.settings.get("_endstop_home") and not (self.native_panel and ",HOME=1," in panel):
                raise ValueError("Для профиля двух концевиков нужна версия MKS с подъёмом пера при базировании.")
            self.callback("native_panel", self.native_panel)
            self.pen_firmware = fluidnc_pen_profile(self.settings)
            self.callback("pen_firmware", self.pen_firmware)
            self.status()
            self.trusted = True
            return
        if not any(line.startswith("[VER:1.1") for line in info):
            raise RuntimeError("Нужна прошивка GRBL 1.1 на Arduino Uno; контроллер не подтверждён.")
        self.trusted = True
        markers = [re.fullmatch(PEN_MARKER, line) for line in info]
        markers = [m for m in markers if m]
        if len(markers) > 1:
            raise RuntimeError("Неоднозначный профиль реле в прошивке.")
        if markers:
            m = markers[0]
            self.pen_firmware = {"active_low": m[1] == "LOW", "on_ticks": int(m[2]),
                                 "off_ticks": int(m[3]),"tick_ms_nominal":int(m[4])}
        self.callback("pen_firmware", self.pen_firmware)
        self.refresh_settings()
        startup = self.command("$N")
        if any(re.match(r"\$N[01]=.+", line) for line in startup):
            raise RuntimeError("В GRBL записаны стартовые команды $N. Сначала проверьте и удалите их отдельно: приложение их не меняет.")
        self.status()

    def check_pen(self, profile, *, require_confirmed=True):
        profile.validate(require_ready=require_confirmed)
        self.power_raises = profile.power_raises
        if not profile.enabled:
            return
        if profile.active_low is None:
            raise ValueError("Сначала определите уровень включения реле: HIGH или LOW.")
        if self.pen_firmware is None:
            raise ValueError("Нужна новая GRBL-прошивка с управлением ручкой A3. Тестовая прошивка и старая GRBL не подходят.")
        if not pen_matches(self.pen_firmware, profile, self.machine_profile):
            raise ValueError("Профиль реле не совпадает с прошивкой. Движение запрещено; проверьте полярность и сборку GRBL.")

    def set_pen(self, down, profile, *, calibration=False):
        self.check_pen(profile, require_confirmed=not calibration)
        if not profile.enabled:
            raise ValueError("Автоматический подъём ручки отключён.")
        coil_on = profile.coil_for(down)
        if coil_on:
            if (not profile.continuous and not self.coil_on and self.pen_off_at is not None
                    and not isinstance(self.wire, SimWire)):
                remaining = COOLDOWN_MS / 1000 - (time.monotonic() - self.pen_off_at)
                if remaining > 0:
                    self.callback("pen", "cooling")
                    self.command(f"G4 P{remaining:.3f}")
            # Unknown until ack; any failure must reset. Logical DOWN is not
            # equivalent to relay ON when electricity raises this mechanism.
            if not self.coil_on:
                self.coil_on_at = time.monotonic()
            self.coil_on = True
            self.command("M8")
        else:
            was_on = self.coil_on
            self.command("M9")
            if was_on or self.pen_off_at is None:
                self.pen_off_at = time.monotonic()
            self.coil_on = False
            self.coil_on_at = None
        self.pen_down = down
        delay = profile.down_ms if down else profile.up_ms
        self.command(f"G4 P{delay / 1000:.3f}")
        self.callback("pen", "down" if down else "up")

    def refresh_settings(self):
        responses = self.command("$$")
        self.settings = {}
        for line in responses:
            match = re.fullmatch(r"\$(\d+)=([-+\d.]+)", line)
            if match:
                self.settings[int(match[1])] = float(match[2])
        if self.machine_profile == DLC32:
            # FluidNC's TCP log queue can acknowledge a truncated multi-line
            # dump. HTTP returns the same runtime configuration as one body.
            # Pin the request to this TCP socket's numeric peer; resolving
            # the original hostname again could select another controller.
            if str(getattr(self.wire, "port", "")).lower().startswith("tcp:"):
                config_lines = self._network_config_dump()
            else:
                config_lines = self.command("$Config/Dump", timeout=12)
            self.settings = fluidnc_configuration(config_lines, self.settings)
        self.callback("settings", self.settings.copy())

    def _network_config_dump(self, filename=None):
        """Read YAML from the already connected motion peer."""
        import ipaddress
        import urllib.request
        from urllib.parse import urlencode
        from network_transport import _lan_address

        if self.cancelled.is_set():
            raise Cancelled()
        try:
            peer = str(ipaddress.ip_address(self.wire.peer_address))
        except (AttributeError, ValueError, TypeError) as exc:
            raise ValueError("Не подтверждён IP-адрес подключённой MKS; конфигурация не прочитана.") from exc
        if not _lan_address(peer):
            raise ValueError("IP-адрес подключённой MKS должен быть локальным.")
        host = "[" + peer + "]" if ":" in peer else peer

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                raise OSError("MKS перенаправила запрос конфигурации на другой адрес.")

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        if filename is None:
            path = "/command?" + urlencode({"plain": "$Config/Dump"})
        elif re.fullmatch(r"jd-motion-[ab]\.yaml", filename):
            path = "/" + filename
        else:
            raise ValueError("Unexpected MKS configuration filename")
        request = urllib.request.Request("http://" + host + path, method="GET")
        with opener.open(request, timeout=12) as response:
            if response.status != 200:
                raise OSError("MKS не вернула конфигурацию: HTTP " + str(response.status))
            data = response.read(120001)
        if self.cancelled.is_set():
            raise Cancelled()
        if len(data) > 120000:
            raise ValueError("Слишком большая конфигурация MKS по HTTP.")
        lines = data.decode("utf-8").splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        # FluidNC plain HTTP mode suppresses the console's trailing "ok".
        # HTTP framing completes the body; the same strict YAML validator
        # below still rejects missing units, wrong pins and other bad fields.
        if lines and lines[-1].strip() == "ok":
            lines.pop()
        if not lines:
            raise ValueError("MKS вернула пустую конфигурацию по HTTP.")
        return lines

    def ready(self):
        self.check_network_interlock()
        if not settings_ready(self.settings, self.machine_profile):
            raise ValueError("Сначала проверьте конфигурацию выбранной платы.")
        state, position = self.status()
        if self.settings.get("_endstop_inputs") or self.settings.get("_endstop_home"):
            self.check_released_limits()
        if state != "Idle" or position is None:
            raise ValueError(f"Контроллер не готов: {state}. Для движения нужен Idle и координаты WPos.")
        if self.settings.get("_endstop_home"):
            if not self.within_travel(self.machine_position):
                raise ValueError("MKS не подтвердила положение внутри измеренного хода.")
        return position

    def check_released_limits(self):
        if self.active_pins != "":
            raise ValueError("Активен вход " + (self.active_pins or "с неизвестным состоянием") +
                             ". Освободите концевики и проверьте цепи COM–NC.")

    def at_park(self):
        return (self.machine_position is not None and math.hypot(*self.machine_position) <= .02 and
                self.active_pins == "" and self.state == "Idle" and bool(self.settings.get("_endstop_home")))

    def within_travel(self, point):
        bounds = self.settings["_endstop_home"]["bounds"]
        return point is not None and all(lo - .015 <= v <= hi + .015 for v, (lo, hi) in zip(point, bounds))

    def home(self):
        profile = self.settings.get("_endstop_home")
        if not profile or self.machine_profile != DLC32 or not self.native_owned:
            raise ValueError("Для парковки нужны профиль двух концевиков и связь с MKS по Wi-Fi.")
        self.check_network_interlock()
        state, _ = self.status()
        if state not in ("Idle", "Alarm"):
            raise ValueError(f"Для парковки остановите станок. Сейчас {state}.")
        if not self.home_initial_pulloff or self.active_pins is None or any(pin not in "XY" for pin in self.active_pins):
            self.check_released_limits()
        self.command("$H", timeout=profile["timeout"])
        self.status()
        if self.machine_position is None:
            self.refresh_g54_offset()
            self.status()
        self.check_network_interlock()
        if not self.at_park():
            raise RuntimeError("MKS не подтвердила машинный ноль и отход от обоих концевиков.")
        self.coil_on = False
        self.coil_on_at = None
        self.pen_off_at = time.monotonic()
        self.pen_down = True
        self.callback("pen", "down")

    def check_network_interlock(self):
        if self.machine_profile == DLC32 and str(getattr(self.wire, "port", "")).lower().startswith("tcp:"):
            if not callable(self.network_interlock) or not self.network_interlock():
                raise RuntimeError("Сетевой контроль MKS не подтверждён. Подключите DGUS-мост той же платы (порт 8888). "
                                   "Движение не продолжается автоматически.")

    def refresh_g54_offset(self):
        """After G54/G92.1/G49 and G10, do not reuse an earlier WCO report.

        FluidNC may use MPos status and emit WCO only periodically. The zero
        operation has explicitly cleared G92/TLO, so its G54 XY offset is the
        complete work offset. No machine movement or configuration write.
        """
        if self.machine_profile != DLC32:
            return
        self._drain_status_backlog(time.monotonic() + 3)
        offsets = []
        for line in self.command("$#"):
            match = re.fullmatch(r"\[G54:([^\]]+)\]", line)
            if match:
                values = match[1].split(",")
                point = float(values[0]), float(values[1])
                if not all(math.isfinite(v) for v in point):
                    raise ValueError("FluidNC вернул некорректное смещение G54.")
                offsets.append(point)
        if len(offsets) != 1:
            self.work_offset = None
            raise ValueError("FluidNC не подтвердил смещение G54 после установки нуля.")
        self.work_offset = offsets[0]

    def set_idle_hold(self, enabled):
        if self.machine_profile == DLC32:
            raise ValueError("Для FluidNC удержание задаётся stepping/idle_ms в config.yaml; пульт не переписывает конфигурацию платы.")
        state, _ = self.status()
        if state not in ("Idle", "Alarm"):
            raise ValueError("Сменить удержание можно только после остановки.")
        value = 255 if enabled else 25
        if self.settings.get(1) != value:
            self.command(f"$1={value}")
            self.refresh_settings()
        if self.settings.get(1) != value:
            raise RuntimeError("Контроллер не подтвердил настройку удержания.")

    def configure(self, hold=True):
        state, _ = self.status()
        if state not in ("Idle", "Alarm"):
            raise ValueError("Настройка доступна только в Idle или Alarm.")
        if self.machine_profile == DLC32:
            self.refresh_settings()
            state, point = self.status()
            if state != "Idle" or point is None:
                raise ValueError("Конфигурация прочитана, но для работы нужны Idle и рабочие координаты; автоматической разблокировки нет.")
            self.callback("log", "Конфигурация FluidNC проверена. Настройки платы не изменялись.")
            return
        self.callback("log", "Исходные настройки: " + " ".join(f"${k}={v:g}" for k, v in sorted(self.settings.items())))
        for key, value in REQUIRED.items():
            self.command(f"${key}={value}")
        self.set_idle_hold(hold)
        if state == "Alarm":
            self.command("$X")
        self.refresh_settings()
        self.ready()

    def set_motion_limits(self, rate, acceleration, *, persist=False):
        if self.machine_profile != DLC32:
            raise ValueError("Эта настройка доступна для MKS с FluidNC.")
        values = ((rate, 250000), (acceleration, 100000))
        if any(type(value) not in (int, float) or not math.isfinite(value) or
               not .001 <= value <= maximum for value, maximum in values):
            raise ValueError("Укажите положительные пределы подачи и ускорения MKS.")
        self.ready()
        pulse_limit = self.settings.get("_xy_pulse_feed_max")
        if pulse_limit is not None and rate > pulse_limit:
            raise ValueError(f"При текущих шагах/мм MKS может выдать до {pulse_limit:g} мм/мин по частоте STEP.")
        parking = self.settings.get("_endstop_home")
        if parking and rate < parking["seek"]:
            raise ValueError(f"Предел осей ниже скорости поиска концевиков {parking['seek']:g} мм/мин. "
                             "Подачу рисунка можно уменьшить ползунком.")
        changes = (
            (110, "x/max_rate_mm_per_min", rate),
            (111, "y/max_rate_mm_per_min", rate),
            (120, "x/acceleration_mm_per_sec2", acceleration),
            (121, "y/acceleration_mm_per_sec2", acceleration),
        )
        for key, setting, value in changes:
            if not math.isclose(self.settings[key], value, abs_tol=.0005):
                self.check_network_interlock()
                self.command(f"$/axes/{setting}={value:.3f}")
        self.refresh_settings()
        if any(not math.isclose(self.settings[key], value, abs_tol=.0005) for key, _, value in changes):
            raise RuntimeError("MKS не подтвердила новые пределы. Проверьте настройки после переподключения.")
        if persist:
            self.save_motion_config()
        scope = "сохранено на MKS" if persist else "до перезапуска MKS"
        self.callback("log", f"Скорость {scope}. X/Y: {rate:g} мм/мин, ускорение: {acceleration:g} мм/с².")

    def config_filename(self):
        prefix = "$Config/Filename="
        names = [line[len(prefix):] for line in self.command("$Config/Filename")
                 if line.startswith(prefix)]
        if len(names) != 1 or not names[0]:
            raise ValueError("MKS не сообщила имя текущей конфигурации.")
        return names[0]

    def save_motion_config(self):
        import yaml

        def read_config(filename=None):
            if str(getattr(self.wire, "port", "")).lower().startswith("tcp:"):
                return self._network_config_dump(filename)
            command = "$Config/Dump" if filename is None else "$LocalFS/Show=" + filename
            return self.command(command, timeout=12)

        self.check_network_interlock()
        previous = self.config_filename()
        # Write and read back an inactive slot before switching the startup
        # file. The old configuration survives a short write or link failure.
        first, second = "jd-motion-a.yaml", "jd-motion-b.yaml"
        target = second if previous.casefold().rsplit("/", 1)[-1] == first else first
        runtime = read_config()
        fluidnc_configuration(runtime)
        self.check_network_interlock()
        self.command("$Config/Dump=" + target, timeout=12)
        saved = read_config(target)
        fluidnc_configuration(saved)
        if yaml.safe_load("\n".join(saved)) != yaml.safe_load("\n".join(runtime)):
            raise ValueError("Файл MKS не совпал с настройками в памяти. Загрузочный профиль не переключён.")
        self.check_network_interlock()
        self.command("$Config/Filename=" + target)
        if self.config_filename() != target:
            raise RuntimeError("MKS не подтвердила новый загрузочный профиль.")
        self.callback("log", f"Загрузочный профиль MKS: {target}. Предыдущий файл: {previous}.")

    def unlock_alarm(self):
        """Explicit MKS-only recovery; never moves, powers the relay, or homes.

        The caller separately confirms that the physical cause was removed.
        Reading a fresh status is essential: a cached clear limit is not proof
        that the NC switches are currently closed.
        """
        if self.machine_profile != DLC32:
            raise ValueError("Отдельное снятие аварии предусмотрено только для MKS DLC32.")
        if self.settings.get("_endstop_home"):
            raise ValueError("С этим профилем после аварии выполните «К концевикам».")
        self.check_network_interlock()
        if not settings_ready(self.settings, DLC32):
            raise ValueError("Сначала подключитесь и проверьте конфигурацию MKS.")
        state, _ = self.status()
        if self.active_pins is None or self.active_pins:
            pins = self.active_pins or "неизвестно"
            raise ValueError("Снятие аварии запрещено: активны входы Pn=" + pins +
                             ". Сначала физически освободите концевики и устраните причину.")
        if state == "Idle":
            self.callback("log", "MKS уже в Idle; команда $X не отправлялась. Углы нужно задать заново.")
            return
        if state != "Alarm":
            raise ValueError(f"Снять аварию можно только в Alarm, получено {state}; движения не выполнялись.")
        # Recheck the ownership immediately before the state-changing command.
        self.check_network_interlock()
        self.command("$X")
        state, _ = self.status()
        if state != "Idle" or self.active_pins is None or self.active_pins:
            raise RuntimeError("MKS не подтвердила Idle с освобождёнными входами после $X; продолжение запрещено.")
        self.callback("log", "Авария MKS снята явной командой. Движений не было; задайте оба угла листа заново.")

    def synchronize(self, timeout):
        # GRBL 'ok' on a move means queued, NOT completed. Dwell drains planner.
        self.command("G4 P0", timeout=timeout)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state, position = self.status()
            if state == "Idle" and position is not None:
                return position
            # A status requested during the dwell may arrive just after its ack.
            if state.startswith("Hold"):
                self.check_network_interlock()
                deadline = time.monotonic() + 3
            elif state != "Run":
                raise RuntimeError(f"Движение не завершено: {state}.")
            if self.cancelled.wait(0.1):
                raise Cancelled()
        raise TimeoutError("Не получено подтверждение Idle после движения.")

    def wait_jog(self, timeout=30):
        # Normal G-code is forbidden while Jog is active: do not send G4 here.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state, position = self.status()
            if state == "Idle" and position is not None:
                return position
            if state != "Jog":
                raise RuntimeError(f"Ручное движение прервано: {state}.")
            if self.cancelled.wait(0.1):
                raise Cancelled()
        raise TimeoutError("Ручное движение не завершилось вовремя.")


class SimWire:
    """Serial-level simulator; it never opens a device or touches USB."""
    def __init__(self, power_raises=False, continuous=False):
        self.rx = bytearray()
        self.pending = None
        self.until = 0
        self.position = (0.0, 0.0)
        self.settings = {**REQUIRED, 1: 255, 100: 40, 101: 40}
        self.closed = False
        self.history = []
        self.motion_state = "Run"
        self.power_raises = power_raises
        self.continuous = continuous
        self.coil_on = False
        self.pen_down = power_raises
        self.ink_moves = []

    def respond(self, line):
        self.rx.extend((line + "\r\n").encode("ascii"))

    @property
    def in_waiting(self):
        return len(self.rx)

    def finish(self):
        if self.pending is not None and time.monotonic() >= self.until:
            self.position, self.pending = self.pending, None

    def write(self, data):
        if self.closed:
            raise OSError("Simulator closed")
        self.history.append(data)
        self.finish()
        if data == b"\x18":
            self.coil_on = False
            self.pen_down = self.power_raises
            self.pending = None
            self.rx.clear()
            self.respond("Grbl 1.1h ['$' for help]")
            return len(data)
        if data == b"?":
            state = self.motion_state if self.pending else "Idle"
            self.respond(f"<{state}|WPos:{self.position[0]:.3f},{self.position[1]:.3f},0|FS:0,0>")
            return len(data)
        command = data.decode("ascii").strip()
        if self.pending and self.motion_state == "Jog" and not command.startswith("$J="):
            self.respond("error:9")
            return len(data)
        if command == "$I":
            self.respond("[VER:1.1h.SIMULATOR:]")
            on_ticks, off_ticks = (0, 0) if self.continuous else (60, 61)
            self.respond(f"[PEN:A3,ACTIVE=HIGH,ON_TICKS={on_ticks},OFF_TICKS={off_ticks},TICK_MS_NOMINAL=32]")
        elif command == "$$":
            for key, value in self.settings.items():
                self.respond(f"${key}={value}")
        elif command == "$N":
            self.respond("$N0=")
            self.respond("$N1=")
        elif re.fullmatch(r"\$\d+=.+", command):
            key, value = command[1:].split("=")
            self.settings[int(key)] = float(value)
        elif command.startswith("G10"):
            self.position = (0.0, 0.0)
        elif command.startswith(("$J=", "G1 ")):
            self.ink_moves.append((command, self.pen_down))
            self.motion_state = "Jog" if command.startswith("$J=") else "Run"
            self.position = self.pending or self.position
            numbers = dict((k, float(v)) for k, v in re.findall(r"([XYF])([-+\d.]+)", command))
            point = numbers.get("X", 0), numbers.get("Y", 0)
            if command.startswith("$J="):
                point = self.position[0] + point[0], self.position[1] + point[1]
            self.pending = point
            self.until = time.monotonic() + 0.03
        elif command in ("M8", "M9"):
            if self.pending:
                self.position, self.pending = self.pending, None
            self.coil_on = command == "M8"
            self.pen_down = self.coil_on != self.power_raises
        elif command.startswith("G4 P"):
            # Delayed ack allows exercising completion logic.
            if self.pending:
                self.position, self.pending = self.pending, None
        self.respond("ok")
        return len(data)

    def read(self, size):
        if not self.rx:
            time.sleep(0.01)
        result = bytes(self.rx[:size])
        del self.rx[:size]
        return result

    def close(self):
        self.closed = True


class Controller:
    def __init__(self, start_worker=True, network_interlock=None):
        self.events = queue.Queue()
        self.jobs = queue.Queue()
        self.drawing = False
        self.draw_feed_override = None
        self.lock = threading.Lock()
        self.cancelled = threading.Event()
        self.busy = False
        self.closed = False
        self.session = None
        self.connected = False
        self.zero = False
        self.sheet = None
        self.axes = None
        self.pen = PenLiftSettings()
        self.pen_settings = self.pen  # The physical profile never inherits DEMO confirmation.
        self.simulation = False
        self.machine_profile = UNO
        self.network_interlock = network_interlock
        self.camera_motion_ok = None
        self.camera_motion_error = ""
        self.camera_moved = False
        self.worker = threading.Thread(target=self.run, daemon=True)
        if start_worker:
            self.worker.start()

    def emit(self, name, value):
        self.events.put((name, value))

    def error_detail(self, exc):
        """Capture diagnostics before abort/disconnect destroys session context."""
        path = getattr(exc, "trace_path", None)
        if path is None and self.session is not None and not isinstance(exc, Cancelled):
            try:
                path = self.session.trace.failure("операция контроллера", self.session.last_command, exc)
            except Exception:
                pass
        if path:
            return {"message": str(exc), "diagnostic_log": str(path)}
        return str(exc)

    def submit(self, action, **params):
        with self.lock:
            if self.busy or self.closed:
                return False
            if action == "connect":
                self.cancelled.clear()
            self.busy = True
            self.drawing = action == "draw"
            self.draw_feed_override = None
            if action in ("scan", "camera_offset"):
                self.camera_motion_ok = False
                self.camera_motion_error = ""
                self.camera_moved = False
        self.jobs.put((action, params))
        return True

    def change_drawing_feed(self, rate):
        with self.lock:
            if not self.drawing or self.cancelled.is_set() or self.session is None:
                return False
            max_feed = min(self.session.settings.get(110, 0), self.session.settings.get(111, 0))
            if not math.isfinite(rate) or not 0 < rate <= max_feed:
                return False
            self.draw_feed_override = rate
            return True

    def stop(self):
        # Mark first, so no later ordinary write can overtake the reset.
        self.cancelled.set()
        session = self.session
        if session is not None:
            session.abort()

    def shutdown(self):
        """Stop accepting work and let the owning worker close its session."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if not self.session or not self.session.native_panel or self.session.native_owned:
                self.stop()
            else:
                self.cancelled.set()
        if self.worker.is_alive():
            self.jobs.put((None, {}))
        else:
            self.disconnect()

    def disconnect(self, *, notify=True):
        if self.session:
            try:
                self.session.close()
            except Exception:
                pass
        self.session = None
        self.connected = self.zero = False
        self.simulation = False
        self.pen = self.pen_settings
        self.sheet = self.axes = None
        if notify:
            self.emit("disconnected", None)

    def run(self):
        while True:
            try:
                action, params = self.jobs.get(timeout=0.25)
            except queue.Empty:
                if self.session:
                    try:
                        if self.cancelled.is_set():
                            raise Cancelled()
                        state, _ = self.session.status()
                        if (not self.session.native_panel and
                                (state not in ("Idle", "Alarm") or (self.zero and state == "Alarm"))):
                            raise RuntimeError(f"Неожиданное состояние {state}; калибровка сброшена.")
                    except Exception as exc:
                        detail = self.error_detail(exc)
                        idle_native = self.session and self.session.native_panel and not self.session.native_owned
                        if self.session and (not self.session.native_panel or self.session.native_owned):
                            self.session.abort()
                        self.disconnect()
                        if not isinstance(exc, Cancelled):
                            self.emit("link_wait" if idle_native else "error", detail)
                continue
            if self.closed or action is None:
                self.disconnect()
                with self.lock:
                    self.busy = False
                return
            succeeded = False
            try:
                self.execute_job(action, params)
                succeeded = True
                if action in ("scan", "camera_offset"):
                    self.camera_motion_ok = True
            except Exception as exc:
                if action in ("scan", "camera_offset") and not isinstance(exc, Cancelled):
                    self.camera_motion_error = str(exc)
                if action == "connect" and params.get("expected_board"):
                    if self.session:
                        self.session.trusted = False
                    self.disconnect(notify=False)
                    if not isinstance(exc, Cancelled):
                        self.emit("link_wait", str(exc))
                elif isinstance(exc, ValueError):
                    detail = self.error_detail(exc)
                    if self.session and self.session.coil_on is not False and not self.pen_kept_up():
                        self.session.abort()
                        self.disconnect()
                    self.emit("camera_error" if action in ("scan", "camera_offset") else "error", detail)
                else:
                    detail = self.error_detail(exc)
                    if self.session and (not self.session.native_panel or self.session.native_owned):
                        self.session.abort()
                    self.disconnect()
                    if not isinstance(exc, Cancelled):
                        self.emit("camera_error" if action == "camera_offset" else "error", detail)
            finally:
                with self.lock:
                    self.busy = False
                    self.drawing = False
                    self.draw_feed_override = None
                self.emit("done", action)
                if params.get('_assistant_ticket') is not None:
                    self.emit('assistant_done', (params['_assistant_ticket'], succeeded))

    def execute_job(self, action, params):
        """Lease a native board only for the duration of a PC operation."""
        session = self.session
        if not session or not session.native_panel or action in ("connect", "disconnect", "configure", "limits"):
            return self.execute(action, params)
        if action in ("zero", "corner", "clear", "hold"):
            raise ValueError("На этой прошивке углы и положение листа хранит MKS.")
        panel = params.get("panel_client")
        peer = getattr(session.wire, "peer_address", None)
        if not peer or panel is None or panel.peer_address != peer:
            raise ValueError("Подключите канал задач и журнала той же MKS.")
        job_controls = (getattr(session, "panel_job_controls", False) and action == "draw" and
                        params.get("pen", {}).get("continuous", False))
        if not (panel.claim(drawing=True) if job_controls else panel.claim()):
            raise ValueError("MKS занята или связь потеряна. Повторите действие после остановки.")
        session.native_owned = True
        request = params.get("panel_request")
        verified_request = False
        try:
            board = panel.snapshot()
            if (self.cancelled.is_set() or not board or not board.pc_owned or
                    not board.confirmed or not panel.lease_ready()):
                raise ValueError("MKS не подтвердила управление.")
            if request is not None and request != (board.boot_id, board.generation,
                                                    board.request_id, board.request_key):
                raise ValueError("Запрос на экране или положение листа уже изменились.")
            if request is not None and {12: "startpoint", 13: "draw", 16: "camera_offset",
                                        17: "scan", 33: "frame"}.get(board.request_key) != action:
                raise ValueError("Запрос DWIN не соответствует выбранному действию.")
            expected = params.get("panel_context")
            if expected is not None and expected != (board.boot_id, board.generation):
                raise ValueError("Границы листа изменились. Проверьте эскиз и повторите действие.")
            if params["axes"] != board.axes:
                raise ValueError("Направления осей изменились. Повторите действие.")
            verified_request = request is not None
            self.zero = board.has_zero
            self.sheet = Sheet(board.width_mm, board.height_mm) if board.has_sheet else None
            self.axes = board.axes if self.zero else None
            if self.zero:
                session.refresh_g54_offset()
                if math.dist(session.work_offset, board.origin_mm) > .003:
                    raise ValueError("Ноль MKS изменился. Задайте оба угла заново.")
            self.execute(action, params)
            if request is not None:
                panel.respond(request[2], 0)
        except ValueError:
            if (action in ("scan", "camera_offset") and self.camera_moved and self.pen_kept_up()
                    and session.state == "Idle" and not self.cancelled.is_set()):
                self.finish_camera_motion(park=True)
            elif session.coil_on is not False and not (self.pen_kept_up() and session.state == "Idle"):
                session.abort()
            if verified_request and not self.cancelled.is_set():
                panel.respond(request[2], 7)
            raise
        except Exception:
            session.abort()
            raise
        finally:
            if not self.cancelled.is_set():
                if not panel.release():
                    session.abort()
                    detail = getattr(panel, 'error', '')
                    raise RuntimeError("Не подтверждено завершение управления с ПК. Отправлен СТОП."
                                       + (" Канал DWIN: " + detail if isinstance(detail, str) and detail else ""))
                session.native_owned = False

    def execute(self, action, params):
        if self.closed:
            raise Cancelled()
        if action == "disconnect":
            self.disconnect()
            return
        profile = self.pen_settings if action in ("configure","hold","clear","unlock","limits","motion_limits") else PenLiftSettings.from_value(params.get("pen", self.pen_settings))
        if action == "connect":
            self.disconnect(notify=self.session is not None or not params.get("expected_board"))
            if self.cancelled.is_set():
                raise Cancelled()
            port = params["port"]
            self.simulation = port == "DEMO"
            selected = profile_id(params.get("machine_profile", UNO))
            # DEMO uses the long-standing serial simulator, never a fake
            # identity/configuration pretending to validate a physical DLC32.
            self.machine_profile = UNO if self.simulation else selected
            self.pen_settings = profile
            self.pen = profile.for_demo() if self.simulation else profile
            if port == "DEMO":
                wire = SimWire(power_raises=self.pen.power_raises, continuous=self.pen.continuous)
            elif port.lower().startswith("tcp:"):
                if self.machine_profile != DLC32:
                    raise ValueError("Сетевое подключение поддерживается только профилем MKS DLC32 / FluidNC.")
                from network_transport import TcpWire
                wire = TcpWire(port, timeout=.05, write_timeout=.5)
            else:
                import serial
                wire = serial.Serial(port, 115200, timeout=0.05, write_timeout=0.5)
            self.session = GrblSession(wire, self.cancelled, self.emit, self.machine_profile)
            self.session.network_interlock = self.network_interlock
            if port != "DEMO" and not port.lower().startswith("tcp:"):
                if self.cancelled.wait(2.5):
                    raise Cancelled()
                wire.reset_input_buffer()
            if params.get("expected_board"):
                self.session.initialize(expected_board=True)
            else:
                self.session.initialize()
            self.session.power_raises = self.pen.power_raises
            self.session.pen_down = self.pen.power_raises
            if self.machine_profile == UNO:
                self.session.set_idle_hold(params.get("hold", True))
            self.connected = True
            self.emit("connected", port)
            return
        if not self.connected or not self.session:
            raise ValueError("Сначала подключитесь к контроллеру или DEMO.")
        s = self.session
        self.pen_settings = profile
        self.pen = profile.for_demo() if self.simulation else profile
        if isinstance(s.wire, SimWire):
            # The DEMO mechanism must follow profile edits, not retain the
            # connection-time default and mislabel all ink/travel movements.
            s.wire.power_raises = self.pen.power_raises
            # Firmware identity remains the connection-time report. Silently
            # rewriting it hid mismatches in both DEMO and regression tests.
            s.wire.pen_down = not self.pen.enabled or s.wire.coil_on != self.pen.power_raises
        if action == "unlock":
            if self.machine_profile != DLC32 or self.simulation:
                raise ValueError("Снятие аварии доступно только для подключённой MKS DLC32.")
            if params.get("confirmed") is not True:
                raise ValueError("Подтвердите физическое устранение причины аварии перед снятием блокировки.")
            self.zero = False
            self.sheet = self.axes = None
            self.emit("calibration", (False, None))
            s.unlock_alarm()
            return
        if action == "limits":
            if not (s.settings.get("_endstop_inputs") or s.settings.get("_endstop_home")):
                self.emit("limits", "В конфигурации MKS входы X− и Y− выключены. Нужен профиль концевиков.")
                return
            state, _ = s.status()
            pins = s.active_pins.upper()
            x = "активен" if "X" in pins else "свободен"
            y = "активен" if "Y" in pins else "свободен"
            self.emit("limits", f"X каретки {x}, Y портала {y}. MKS: {state}.")
            return
        parking = s.settings.get("_endstop_home")
        if action == "home" or (parking and action in ("draw", "startpoint", "frame", "scan", "camera_offset")):
            s.check_pen(self.pen)
            if not parking or not (self.pen.enabled and self.pen.power_raises and self.pen.continuous):
                raise ValueError("Для движения в профиле концевиков нужен подтверждённый непрерывный подъём пера питанием.")
        if action == "home":
            if s.coil_on and not self.pen_kept_up():
                s.ready()
                s.set_pen(True, self.pen)
                s.synchronize(10)
            self.emit("log", "Базирование X и Y. Перо поднимает MKS.")
            s.home()
            self.emit("finished", "home")
            return
        if action == "motion_limits":
            s.set_motion_limits(params["rate"], params["acceleration"], persist=params.get("persist", False))
            return
        if action == "configure":
            self.zero = False
            self.sheet = None
            self.emit("calibration", (False, None))
            s.configure(params.get("hold", True))
            if self.machine_profile == UNO:
                self.emit("log", "Режим без концевиков настроен. Шаги/мм не изменены; профиль подачи и ускорения применён.")
            return
        if action == "hold":
            s.set_idle_hold(params["hold"])
            self.zero = False
            self.sheet = self.axes = None
            self.emit("calibration", (False, None))
            self.emit("log", "Удержание " + ("включено" if params["hold"] else "отключено")
                      + ". Режим применяется при следующем движении. Задайте оба угла заново.")
            return
        if action == "clear":
            self.zero = False
            self.sheet = self.axes = None
            self.emit("calibration", (False, None))
            return
        if action in ("draw", "startpoint", "frame"):
            if not self.zero or not self.sheet:
                raise ValueError("Сначала сохраните оба угла листа.")
            validate_paths(params.get("paths"), self.sheet)
        machine_area = action in ("scan", "camera_offset") and params.get("machine_area", False)
        camera_job = params.get("camera_job") if action == "camera_offset" else None
        if camera_job is not None:
            self.camera_call(camera_job.preflight)
        if machine_area:
            if not parking or not s.native_owned:
                raise ValueError("Для скана полного хода нужна привязка MKS к обоим концевикам.")
            if camera_job is not None:
                state, _ = s.status()
                if state == "Alarm":
                    s.home()
            # Use explicit machine coordinates for the route. Refresh WCO so
            # reports in WPos can still be checked in the same machine frame.
            s.refresh_g54_offset()
        position = s.ready()
        s.check_pen(self.pen, require_confirmed=action not in ("pen_up","pen_pulse"))
        if action in ("pen_up_hold", "pen_down_hold"):
            if not self.pen.enabled:
                raise ValueError("Включите проверенный режим соленоида.")
            down = action == "pen_down_hold"
            if down and self.pen_kept_up() and not s.at_park():
                raise ValueError("Для опускания пера в сервисном режиме сначала нажмите «Домой».")
            if (not down or self.pen.coil_for(down)) and not self.pen.continuous:
                raise ValueError("Постоянное управление ручкой требует проверенного непрерывного профиля.")
            # Deliberate manual state, no axis moves and no test pulse. The
            # existing matching-profile check remains authoritative; normal
            # jog/draw paths still set the required pen state themselves.
            s.set_pen(down, self.pen)
            self.emit("log", "Ручка: команда " + ("опускания." if down else "подъёма до следующей команды.") +
                      " Положение датчиком не измеряется.")
            return
        if action in ("pen_up", "pen_pulse"):
            if not self.pen.enabled:
                raise ValueError("Включите проверенный режим соленоида.")
            if self.pen_kept_up() and not s.at_park():
                raise ValueError("Проверка пера выполняется в точке «Домой».")
            if self.pen.power_raises:
                try:
                    # No axis moves and no unbounded powered-UP idle state.
                    # A test always finishes OFF/DOWN for this mechanism.
                    s.set_pen(True, self.pen, calibration=True)
                    s.set_pen(False, self.pen, calibration=True)
                    if action == "pen_pulse":
                        s.command("G4 P0.250")
                    s.set_pen(True, self.pen, calibration=True)
                except Exception:
                    s.abort()
                    raise
            elif action == "pen_up":
                s.set_pen(False, self.pen, calibration=True)
            else:
                try:
                    s.set_pen(False, self.pen, calibration=True)
                    s.set_pen(True, self.pen, calibration=True)
                    s.command("G4 P0.250")
                    s.set_pen(False, self.pen, calibration=True)
                except Exception:
                    s.abort()
                    raise
            self.emit("finished", action)
            return
        axes = params["axes"]
        if self.zero and axes != self.axes:
            raise ValueError("Направления осей изменились. Сначала сбросьте обе точки.")
        if action == "zero":
            s.command("G21 G90 G94 G54 G92.1 G49")
            s.command("G10 L20 P1 X0 Y0")
            s.refresh_g54_offset()
            s.status()
            self.zero, self.sheet, self.axes = True, None, axes
            self.emit("calibration", (True, None))
            return
        if action == "corner":
            if not self.zero:
                raise ValueError("Сначала сохраните верхний левый угол.")
            self.sheet = Sheet(*axes.paper(position))
            self.emit("calibration", (True, self.sheet))
            return
        feed = float(params.get("feed", MACHINE_MAX_FEED / 2))
        travel_feed = float(params.get("travel_feed", feed))
        max_feed = axis_feed_limit(s.settings)
        if action == "jog":
            delta = params["delta"]
            distance = math.hypot(*delta)
            if not all(math.isfinite(v) for v in delta) or not 0.01 <= distance <= MAX_JOG_DISTANCE + 0.001:
                raise ValueError(f"Ход за нажатие должен быть от 0,01 до {MAX_JOG_DISTANCE:g} мм.")
            dx, dy = axes.machine(delta)
            if not math.isfinite(feed) or not 0 < feed <= axis_feed_limit(s.settings, (dx, dy)) + .001:
                raise ValueError("Скорость перемещения выше предела в выбранном направлении.")
            target = axes.paper((position[0] + dx, position[1] + dy))
            if parking:
                machine_target = s.machine_position[0] + dx, s.machine_position[1] + dy
                if not s.within_travel(machine_target):
                    raise ValueError("Этот шаг выходит за измеренный ход. Уменьшите шаг или смените направление.")
                if not self.pen.enabled or not self.pen.power_raises or not self.pen.continuous:
                    raise ValueError("Для перемещения в режиме концевиков подтвердите профиль подъёма пера.")
            elif self.sheet and not self.sheet.contains(target):
                raise ValueError("Этот шаг выходит за границы заданного листа.")
            if self.pen.enabled and self.pen.power_raises:
                self.powered_travel(axes.paper(position), target, axes, feed, jog=True)
                return
            if self.pen.enabled:
                s.set_pen(False, self.pen)
            s.command(f"$J=G91 G21 X{dx:.3f} Y{dy:.3f} F{feed:.1f}")
            s.wait_jog(timeout=max(30, distance / feed * 120 + 15))
            return
        if max_feed <= 0 or any(not math.isfinite(rate) or not 0 < rate <= max_feed + .001
                                for rate in (feed, travel_feed)):
            raise ValueError("Некорректная скорость: она должна быть положительной и не выше максимума GRBL.")
        if action == "camera_offset":
            origin, area = travel_scan_area(axes, parking["bounds"]) if machine_area else ((0., 0.), self.sheet)
            self.calibrate_camera_offset(params, axes, s.machine_position if machine_area else position, feed,
                                         area=area, origin=origin, machine_area=machine_area)
            if camera_job is not None and not camera_job.confirmed:
                raise ValueError(camera_job.error or "Камера не подтвердила метку пера.")
            self.emit("finished",action)
            return
        if action == "scan":
            if machine_area:
                origin, area = travel_scan_area(axes, parking["bounds"])
            elif self.zero and self.sheet:
                origin, area = (0., 0.), self.sheet
            else:
                raise ValueError("Для сканирования сначала задайте проверенную область двумя углами.")
            current = tuple(a - b for a, b in zip(axes.paper(s.machine_position if machine_area else position), origin))
            if not parking and not area.contains(current):
                raise ValueError("Текущее положение вне области. Повторите ручную установку углов.")
            video = params.get("video")
            if video is not None:
                self.scan_video(video, axes, current, area, origin, feed, machine_area)
                self.finish_camera_motion(park=True)
                self.emit("finished", action)
                return
            points, take_photo = params.get("points"), params.get("capture")
            if not isinstance(points, (list, tuple)) or not 1 <= len(points) <= MAX_SCAN_TILES or not callable(take_photo):
                raise ValueError("Некорректный план сканирования.")
            # Check the ENTIRE route before the first move, not point by point after starting.
            for point in points:
                if not isinstance(point, (tuple, list)) or len(point) != 2 or any(type(v) not in (int, float) for v in point) or not area.contains(point):
                    raise ValueError("План сканирования выходит за проверенную область.")
            preflight = params.get("preflight")
            if preflight is not None:
                if not callable(preflight):
                    raise ValueError("Некорректная проверка камеры.")
                self.camera_call(preflight)
            if self.pen.enabled and not self.pen.power_raises:
                s.set_pen(False, self.pen)
            elif self.pen.enabled and self.pen.power_raises and self.pen.continuous:
                s.set_pen(False, self.pen)
            s.command("G21 G90 G94 G54 G92.1 G49" if machine_area else "G21 G90 G94 G54")
            for index, point in enumerate(points):
                distance = math.dist(current, point)
                self.camera_moved = self.camera_moved or distance > .001
                timeout = max(15, distance / feed * 120 + 15)
                if self.pen.enabled and self.pen.power_raises and not self.pen.continuous:
                    actual = self.powered_travel(current, point, axes, feed)
                elif machine_area:
                    x, y = axes.machine(tuple(a + b for a, b in zip(point, origin)))
                    s.command(f"G53 G1 X{x:.3f} Y{y:.3f} F{feed:.1f}", timeout=timeout)
                    s.synchronize(timeout)
                    if not s.within_travel(s.machine_position):
                        raise RuntimeError("MKS не подтвердила положение камеры в пределах рабочего хода.")
                    actual = tuple(a - b for a, b in zip(axes.paper(s.machine_position), origin))
                else:
                    x, y = axes.machine(point)
                    s.command(f"G1 X{x:.3f} Y{y:.3f} F{feed:.1f}", timeout=timeout)
                    actual = axes.paper(s.synchronize(timeout))
                if math.dist(actual, point) > .02:
                    raise RuntimeError("Контроллер не подтвердил точку сканирования.")
                if self.cancelled.wait(.3):
                    raise Cancelled()
                # The callback has a bounded camera timeout and never sends serial commands.
                self.camera_call(take_photo, index, tuple(actual))
                self.check_camera_pose(axes, tuple(a + b for a, b in zip(actual, origin)), machine_area=machine_area)
                self.emit("progress", (index + 1, len(points)))
                current = point
            self.finish_camera_motion(park=True)
            self.emit("finished", action)
            return
        if action == "frame":
            if not self.pen.enabled or not self.pen.continuous:
                raise ValueError("Для проверки рамки нужен проверенный автоматический подъём пера.")
            current = axes.paper(position)
            if not self.sheet.contains(current) and not parking:
                raise ValueError("Подведите перо внутрь размеченного листа.")
            points = [point for path in params["paths"] for point in path]
            left, right = min(x for x, _ in points), max(x for x, _ in points)
            top, bottom = min(y for _, y in points), max(y for _, y in points)
            corners = ((left, top), (right, top), (right, bottom), (left, bottom), (left, top))
            s.command("G21 G90 G94 G54")
            s.set_pen(False, self.pen)
            for point in corners:
                if math.dist(current, point) > .0005:
                    x, y = axes.machine(point)
                    timeout = max(15, math.dist(current, point) / feed * 120 + 15)
                    s.command(f"G1 X{x:.3f} Y{y:.3f} F{feed:.3f}", timeout=timeout)
                    current = axes.paper(s.synchronize(timeout))
                    if math.dist(current, point) > .02:
                        raise RuntimeError("MKS не подтвердила угол рамки.")
            if self.pen.power_raises and not self.pen_kept_up():
                s.set_pen(True, self.pen)
            self.emit("finished", action)
            return
        if action in ("draw", "startpoint"):
            paths = params["paths"]
            current = axes.paper(position)
            if not self.sheet.contains(current) and not parking:
                raise ValueError("Текущее положение вне листа. Повторите установку двух углов.")
            if action == "startpoint":
                paths = [[paths[0][0]]]
            directional = self.machine_profile == DLC32 and params.get("axis_speed") is True

            def for_move(rate, start, end):
                if not directional:
                    return rate
                dx, dy = axes.machine((end[0] - start[0], end[1] - start[1]))
                return rate * axis_feed_limit(s.settings, (dx, dy)) / max_feed

            if self.pen.enabled:
                self.draw_with_lift(paths, current, axes, feed, action, travel_feed, for_move)
                self.finish_drawing(action)
                return
            moves = list(route(paths, current))
            distance = sum(math.dist(a, b) for a, b, _ in moves)
            timeout = max(15, distance / feed * 120 + 15)
            s.command("G21 G90 G94 G54")
            drawn = 0.0

            def report(length):
                nonlocal drawn
                drawn += length
                self.emit("progress", (drawn, distance))

            commands = self.stroke_commands(current, (point for _, point, _ in moves), axes, feed,
                                            for_move, live=action == "draw")
            s.stream_moves(commands, report)
            actual = axes.paper(s.synchronize(timeout))
            if moves and math.dist(actual, moves[-1][1]) > .02:
                raise RuntimeError("Контроллер не подтвердил конечную точку; задайте оба угла заново.")
            self.finish_drawing(action)
            return
        raise ValueError("Неизвестная операция.")

    def finish_drawing(self, action):
        if action == "draw" and self.session.settings.get("_endstop_home"):
            self.emit("log", "Рисунок готов. Возврат к концевикам X и Y.")
            try:
                self.session.synchronize(15)
                self.session.home()
            except Cancelled:
                self.emit("log", "Рисунок готов. Парковка остановлена.")
                raise
            except Exception as exc:
                raise RuntimeError(f"Рисунок готов. Парковка не завершена. {exc}") from exc
            self.emit("finished", "draw_parked")
        else:
            self.emit("finished", action)

    def scan_video(self, video, axes, current, area, origin, feed, machine_area):
        from camera_sd_scan import CardLine, CardScan
        from camera_video_scan import VideoLine, refine_video_calibration

        session = self.session
        if self.pen.enabled and self.pen.power_raises and not self.pen.continuous:
            raise ValueError("Для непрерывного видеосканирования снимите перо и выключите его привод в настройках "
                             "или используйте проверенный профиль непрерывного подъёма.")

        def move(target, rate, sampler=None):
            nonlocal current
            if not area.contains(target):
                raise ValueError("Линия видеоскана выходит за проверенную область.")
            distance = math.dist(current, target)
            started = time.monotonic()
            if sampler is not None:
                sampler.observe((started, current), video.client)
            if distance <= .001:
                return current
            self.camera_moved = True
            x, y = axes.machine(tuple(a + b for a, b in zip(target, origin)))
            timeout = max(15, distance / rate * 120 + 15)
            prefix = "G53 " if machine_area else ""
            session.command(f"{prefix}G1 X{x:.3f} Y{y:.3f} F{rate:.2f}", timeout=timeout)
            while time.monotonic() - started < timeout:
                session.check_network_interlock()
                query = time.monotonic()
                state, actual = session.status()
                if machine_area:
                    actual = session.machine_position
                    if not session.within_travel(actual):
                        raise RuntimeError("Во время видеоскана MKS сообщила положение вне рабочего хода.")
                if state not in ("Idle", "Run") or actual is None:
                    raise RuntimeError(f"Видеопроход прерван контроллером: {state}.")
                if session.settings.get("_endstop_home") and session.active_pins != "":
                    raise RuntimeError("Во время видеопрохода сработал концевик.")
                current = tuple(a - b for a, b in zip(axes.paper(actual), origin))
                if sampler is not None:
                    sampled = getattr(session, "status_sample_time", query)
                    if sampled is not None:
                        sampler.observe((sampled, current), video.client)
                if state == "Idle" and math.dist(current, target) <= .02:
                    return current
                if self.cancelled.wait(max(0., .08 - (time.monotonic() - query))):
                    raise Cancelled()
            raise TimeoutError("MKS не подтвердила конец линии видеоскана.")

        def stationary_frame(fps):
            frame = self.camera_call(video.stable_frame, self.cancelled,
                                     settle=min(.8, max(.18, 1.5 / fps)))
            self.check_camera_pose(axes, tuple(a + b for a, b in zip(current, origin)), machine_area=machine_area)
            return frame

        from camera_border import BorderWalk
        boundary = video if isinstance(video, BorderWalk) else getattr(video, "boundary", None)
        if boundary is not None:
            if video.client is not None:
                video.client.pause_preview()
            try:
                if video.client is not None:
                    self.camera_call(video.client.wait_preview_idle)
                first = self.camera_call(boundary.photo, current)
                if self.pen.enabled:
                    session.set_pen(False, self.pen)
                session.command("G21 G90 G94 G54 G92.1 G49" if machine_area else "G21 G90 G94 G54")

                def visit(target):
                    video.status = boundary.status
                    actual = move(target, min(boundary.feed_limit, axis_feed_limit(session.settings)))
                    if self.cancelled.wait(.10):
                        raise Cancelled()
                    sample = self.camera_call(boundary.photo, actual)
                    self.check_camera_pose(axes, tuple(a + b for a, b in zip(actual, origin)), machine_area=machine_area)
                    return sample

                boundary.trace((area.width, area.height), current, visit, first)
            finally:
                if video.client is not None:
                    video.client.resume_preview()
            if boundary is video:
                return
            video.use_boundary((area.width, area.height))
            video.status = "Углы найдены. Сканирую только лист…"

        with video.client.record_video():
            camera = self.camera_call(video.check_camera)
            stationary = getattr(video, "stationary", False)
            sd_ready = (camera.get("scan_sd_api") == 1 and camera.get("scan_sd_ready") is True
                        and video.card_root)
            if stationary and not sd_ready:
                raise ValueError("Для съёмки с остановками нужна доступная microSD в XIAO.")
            self.camera_call(video.prepare_resolution, camera, self.cancelled)
            fps = 4. if stationary else self.camera_call(video.wait_for_rate, self.cancelled)
            if self.pen.enabled:
                session.set_pen(False, self.pen)
            session.command("G21 G90 G94 G54 G92.1 G49" if machine_area else "G21 G90 G94 G54")
            dimensions = (area.width, area.height)
            probes = video.probe_positions(dimensions)
            if probes:
                move(probes[0], feed)
            self.camera_call(video.focus, camera)
            if probes:
                video.status = "Уточняю масштаб кадра по смещениям X и Y…"
                frames, positions = [], []
                for point in probes:
                    positions.append(move(point, feed))
                    frames.append(stationary_frame(fps))
                video.calibration = self.camera_call(refine_video_calibration, video.calibration, frames, positions)

            lines = self.camera_call(video.plan, dimensions, current)
            if not all(area.contains(point) for line in lines for point in line):
                self.finish_camera_motion()
                raise ValueError("Маршрут видеоскана вне рабочей зоны.")
            if sd_ready:
                self.camera_call(video.stable_frame, self.cancelled, settle=.05)
                source = self.camera_call(video.client.get_frame).source
                card = CardScan(video.url, source, video.card_root)
                video.card = card
                video.client.pause_preview()
                try:
                    video.status = "Готовлю запись на microSD…"
                    self.camera_call(video.client.wait_preview_idle)
                    fps = self.camera_call(card.start, self.cancelled)
                    if stationary:
                        from camera_vision import scan_footprint

                        _, half = scan_footprint(video.calibration)
                        targets = [point for line in lines for point in line]
                        guard = max(.13, 2 * card.beginning[2] + .05)
                        window = max(.38, min(2., 2 / fps))
                        for index, target in enumerate(targets, 1):
                            video.status = f"Съёмка на microSD · точка {index}/{len(targets)}"
                            actual = move(target, feed)
                            if self.cancelled.wait(.30 + guard):
                                raise Cancelled()
                            start = time.monotonic()
                            if self.cancelled.wait(window):
                                raise Cancelled()
                            end = time.monotonic()
                            self.check_camera_pose(axes, tuple(a + b for a, b in zip(actual, origin)),
                                                   machine_area=machine_area)
                            card.lines.append(CardLine((target,), float(2 * min(half)), start,
                                                       [((start + end) / 2, actual)], end))
                            if self.cancelled.wait(guard):
                                raise Cancelled()
                            self.emit("progress", (index, len(targets)))
                    else:
                        settle = min(1.2, max(.25, 2 / fps + card.beginning[2]))
                        clock_feed = 120 / max(.001, card.beginning[2])
                        for index, line in enumerate(lines, 1):
                            rate, _, span = video.speed_for(line, min(feed, clock_feed), fps=fps * .85)
                            video.status = f"Запись на microSD · линия {index}/{len(lines)} · {fps:.1f} кадр/с · {rate / 60:.1f} мм/с"
                            if video.focus_note:
                                video.status += f" · {video.focus_note}"
                            move(line[0], feed)
                            track = CardLine(line, span, time.monotonic())
                            if self.cancelled.wait(settle):
                                raise Cancelled()
                            move(line[-1], rate, track)
                            if self.cancelled.wait(settle):
                                raise Cancelled()
                            track.end = time.monotonic()
                            card.lines.append(track)
                            self.emit("progress", (index, len(lines)))
                    self.camera_call(card.save_route, dimensions, video.calibration)
                except Exception:
                    video.client.resume_preview()
                    if card.lines:
                        try:
                            card.save_route(dimensions, video.calibration)
                        except OSError:
                            pass
                    raise
                finally:
                    if card.requested:
                        try:
                            card.request("stop", post=True, timeout=1.4)
                        except (OSError, ValueError):
                            pass  # Download can repeat the stop request for this same record.
                return
            for index, line in enumerate(lines, 1):
                for attempt in range(2):
                    # Measure every line: the camera and motor links share Wi-Fi.
                    self.camera_call(video.wait_for_rate, self.cancelled)
                    rate, fps, span = self.camera_call(video.speed_for, line, feed / (2 ** attempt))
                    verb = "Переснимаю" if attempt else "Снимаю"
                    video.status = f"{verb} линию {index}/{len(lines)} · {fps:.1f} кадр/с · {rate / 60:.1f} мм/с"
                    if video.focus_note:
                        video.status += f" · {video.focus_note}"
                    move(line[0], feed)
                    first = stationary_frame(fps)
                    sampler = VideoLine(line, first, span, current)
                    if len(line) > 1:
                        move(line[-1], rate, sampler)
                        last = stationary_frame(fps)
                    else:
                        last = first
                    try:
                        captured = sampler.finish(last, current)
                    except ValueError:
                        if attempt == 0:
                            continue
                        self.finish_camera_motion()
                        raise
                    self.camera_call(video.keep, captured)
                    break
                self.emit("progress", (index, len(lines)))

    def pen_kept_up(self):
        return (bool(getattr(self.session, "pen_idle_up", False))
                and self.pen.enabled and self.pen.power_raises and self.pen.continuous)

    def finish_camera_motion(self, *, park=False):
        session = self.session
        if self.pen_kept_up():
            if park:
                self.emit("log", "Возвращаю каретку к концевикам X и Y с поднятым пером.")
                session.synchronize(15)
                session.home()
                self.camera_moved = False
        elif self.pen.enabled and self.pen.power_raises and session.coil_on:
            session.ready()
            session.set_pen(True, self.pen)
            session.synchronize(10)

    def camera_call(self, callback, *args, **kwargs):
        try:
            result = callback(*args, **kwargs)
        except (OSError, ValueError) as exc:
            if self.cancelled.is_set():
                raise Cancelled() from exc
            self.finish_camera_motion()
            raise ValueError(f"Камера прервала операцию. {exc}") from exc
        if self.cancelled.is_set():
            raise Cancelled()
        return result

    def check_camera_pose(self, axes, position, *, machine_area=False):
        session = self.session
        session.check_network_interlock()
        state, actual = session.status()
        if machine_area:
            actual = session.machine_position
        if state != "Idle" or actual is None or math.dist(axes.paper(actual), position) > .02:
            raise RuntimeError("Положение изменилось во время снимка. Повторите привязку камеры.")
        if session.settings.get("_endstop_home"):
            session.check_released_limits()

    def calibrate_camera_offset(self,params,axes,position,feed, *, area=None, origin=(0., 0.), machine_area=False):
        s=self.session
        if not machine_area and (not self.zero or self.sheet is None):
            raise ValueError('Сначала задайте проверенную область двумя углами.')
        area = area or self.sheet
        if not self.pen.enabled or not self.pen.continuous:
            raise ValueError('Для точки калибровки нужен настроенный автоматический подъём пера.')
        job = params.get('camera_job')
        points,mark=(job.positions if job is not None else params.get('points')),params.get('mark_position')
        capture,finish,preflight=params.get('capture'),params.get('finish'),params.get('preflight')
        cleanup=params.get('cleanup')
        if (not isinstance(points,(list,tuple)) or not 2<=len(points)<=9 or
                not all(callable(item) for item in (capture,finish,preflight,cleanup))):
            raise ValueError('Некорректный сценарий калибровки точки.')
        def valid(point):
            return (isinstance(point,(tuple,list)) and len(point)==2 and
                    all(type(v) in (int,float) and math.isfinite(v) for v in point) and area.contains(point))
        if not valid(mark) or not all(valid(point) for point in points):
            raise ValueError('Точка или маршрут камеры выходят за рабочую область.')
        stamp=[(mark[0]+.15*math.cos(i*math.tau/12),mark[1]+.15*math.sin(i*math.tau/12)) for i in range(13)]
        if not all(valid(point) for point in stamp):
            raise ValueError('Точка слишком близко к краю рабочей области.')
        def local(point):
            return tuple(a - b for a, b in zip(axes.paper(point), origin))

        def world(point):
            return tuple(a + b for a, b in zip(point, origin))

        current=local(position)
        if not area.contains(current) and not s.settings.get("_endstop_home"):
            raise ValueError('Каретка вне рабочей области.')
        prefix = "G53 " if machine_area else ""
        def move(point):
            nonlocal current
            if self.cancelled.is_set():raise Cancelled()
            self.camera_moved = True
            timeout=max(15,math.dist(current,point)/feed*120+15)
            x,y=axes.machine(world(point))
            s.command(f'{prefix}G1 X{x:.3f} Y{y:.3f} F{feed:.1f}',timeout=timeout)
            reported = s.synchronize(timeout)
            current=local(s.machine_position if machine_area else reported)
            if math.dist(current,point)>.02:raise RuntimeError('MKS не подтвердила позицию для калибровки камеры.')
            if self.cancelled.wait(.3):raise Cancelled()
            return tuple(current)
        try:
            if job is None:
                self.camera_call(preflight)
            s.set_pen(False,self.pen)
            s.command('G21 G90 G94 G54 G92.1 G49' if machine_area else 'G21 G90 G94 G54')
            total=2*len(points)+1
            for index,point in enumerate(points):
                actual=move(point)
                self.camera_call(capture,'before',index,actual)
                self.check_camera_pose(axes, world(actual), machine_area=machine_area)
                self.emit('progress',(index+1,total))
            move(mark)
            s.set_pen(True,self.pen)
            # A 0.3-mm mark remains visible even with a ballpoint that needs
            # slight movement. Its geometric centre is the recorded pen pose.
            for point in stamp:
                x,y=axes.machine(world(point))
                s.command(f'{prefix}G1 X{x:.3f} Y{y:.3f} F{min(300.,feed):.1f}')
            s.synchronize(15)
            s.set_pen(False,self.pen)
            self.emit('progress',(len(points)+1,total))
            current=stamp[-1]
            for index,point in enumerate(points):
                actual=move(point)
                self.camera_call(capture,'after',index,actual)
                self.check_camera_pose(axes, world(actual), machine_area=machine_area)
                self.emit('progress',(len(points)+2+index,total))
            if self.cancelled.is_set():raise Cancelled()
            target=self.camera_call(finish)
            if target is not None:
                if not valid(target):raise ValueError('Вычисленное положение камеры выходит за область.')
                actual=move(target)
                self.camera_call(capture,'verify',0,actual)
                self.check_camera_pose(axes, world(actual), machine_area=machine_area)
            self.finish_camera_motion(park=True)
        finally:
            cleanup()

    def powered_travel(self, current, target, axes, feed, *, jog=False):
        """Lift throughout one transfer in the explicitly continuous profile.

        Legacy guarded profiles retain their bounded rest-to-rest transfers.
        The guarded legacy mode still uses short, bounded lift cycles.
        """
        s = self.session
        distance = math.dist(current, target)
        if distance <= .0005:
            if not self.pen_kept_up():
                s.set_pen(True, self.pen)
            return tuple(current)
        if self.pen.continuous:
            timeout = max(30, distance / feed * 120 + 15)
            try:
                s.set_pen(False, self.pen)
                if not s.coil_on or s.pen_down:
                    raise RuntimeError("Подъём ручки не подтверждён; движение отменено.")
                x, y = axes.machine(target)
                if jog:
                    cx, cy = axes.machine(current)
                    command = f"$J=G91 G21 X{x-cx:.3f} Y{y-cy:.3f} F{feed:.1f}"
                else:
                    command = f"G1 X{x:.3f} Y{y:.3f} F{feed:.1f}"
                # Exactly one planner movement, including 50/100 mm jogs.
                # No intermediate relay cycles or cooling pauses.
                s.command(command, timeout=timeout)
                actual = s.wait_jog(timeout=timeout) if jog else s.synchronize(timeout)
                actual = axes.paper(actual)
                if math.dist(actual, target) > .02:
                    raise RuntimeError("Контроллер не подтвердил точку поднятого перехода; задайте оба угла заново.")
                if not self.pen_kept_up():
                    s.set_pen(True, self.pen)
                return tuple(actual)
            except Exception:
                s.abort()
                raise
        acceleration = min(float(s.settings.get(120, 0)), float(s.settings.get(121, 0)))
        velocity = feed / 60
        if not math.isfinite(acceleration) or acceleration <= 0:
            raise ValueError("Для поднятых переходов нужно подтверждённое ускорение обеих осей GRBL.")
        duration = POWERED_TRAVEL_SECONDS
        # Symmetric triangular/trapezoidal rest-to-rest profile. Minimum axis
        # acceleration is conservative for any XY direction; reserve 4 microns
        # for the two rounded coordinates (GRBL commands use 0.001 mm).
        if duration <= 2 * velocity / acceleration:
            maximum_distance = acceleration * duration * duration / 4
        else:
            maximum_distance = velocity * (duration - velocity / acceleration)
        maximum_distance -= .004
        if maximum_distance < .005:
            raise ValueError("Скорость слишком мала для коротких поднятых переходов с этим соленоидом; увеличьте скорость.")
        count = max(1, math.ceil(distance / maximum_distance))
        if count > 1 and not s.powered_travel_notice:
            self.emit("log", "Длинные переходы разделены остановками для охлаждения соленоида. "
                      "При остановках питание выключается и ручка касается бумаги: возможны точки. "
                      "Во время самого перехода ручка поднята.")
            s.powered_travel_notice = True
        start = tuple(current)
        try:
            for index in range(1, count + 1):
                endpoint = tuple(target) if index == count else tuple(
                    start[axis] + (target[axis] - start[axis]) * index / count for axis in (0, 1))
                s.set_pen(False, self.pen)
                # Do not start a move if host delays already consumed the ON
                # budget. Reset also stops motors; never continue pen-down.
                if (s.coil_on_at is None or not s.coil_on or s.pen_down or
                        time.monotonic() - s.coil_on_at + duration > POWERED_HOST_ON_LIMIT):
                    raise TimeoutError("Подъём задержался: переход отменён до движения. Проверьте USB и соленоид.")
                x, y = axes.machine(endpoint)
                if jog:
                    cx, cy = axes.machine(current)
                    command = f"$J=G91 G21 X{x-cx:.3f} Y{y-cy:.3f} F{feed:.1f}"
                else:
                    command = f"G1 X{x:.3f} Y{y:.3f} F{feed:.1f}"
                s.command(command, timeout=8)
                actual = s.wait_jog(timeout=8) if jog else s.synchronize(8)
                # Confirm full stop before OFF: relay-off synchronization can
                # otherwise lower the nib while an axis planner is still busy.
                s.set_pen(True, self.pen)
                actual = axes.paper(actual)
                if math.dist(actual, endpoint) > .02:
                    raise RuntimeError("Контроллер не подтвердил точку поднятого перехода; задайте оба угла заново.")
                current = tuple(actual)
            return tuple(current)
        except Exception:
            s.abort()
            raise

    def stroke_commands(self, start, points, axes, feed, for_move, *, live=False):
        previous_feed = None
        for point in points:
            length = math.dist(start, point)
            if length <= .0005:
                continue
            x, y = axes.machine(point)
            requested = self.draw_feed_override if live else None
            current_feed = round(for_move(feed if requested is None else requested, start, point), 3)
            speed = f" F{current_feed:.3f}" if current_feed != previous_feed else ""
            yield f"G1 X{x:.3f} Y{y:.3f}{speed}", length
            previous_feed = current_feed
            start = point

    def draw_power_raises(self, paths, current, axes, feed, action, travel_feed, for_move):
        """Unpowered strokes, raised transfers; OFF after each full stop."""
        s = self.session
        keep_up = self.pen_kept_up()
        total = sum(math.dist(a, b) for path in paths for a, b in zip(path, path[1:]))
        drawn = 0.

        def report(length):
            nonlocal drawn
            drawn += length
            self.emit("progress", (drawn, total))

        try:
            s.command("G21 G90 G94 G54")
            for path in paths:
                if math.dist(current, path[0]) > .0005:
                    rate = for_move(travel_feed, current, path[0])
                    current = self.powered_travel(current, path[0], axes, rate)
                if action == "startpoint" and keep_up:
                    s.set_pen(False, self.pen)
                    break
                if s.pen_down is not True or s.coil_on is not False:
                    s.set_pen(True, self.pen)
                if action == "startpoint":
                    break
                before = drawn
                s.stream_moves(self.stroke_commands(current, path[1:], axes, feed, for_move, live=self.pen.continuous), report)
                span = drawn - before
                if span:
                    actual = axes.paper(s.synchronize(max(15, span / feed * 120 + 15)))
                    if math.dist(actual, path[-1]) > .02:
                        raise RuntimeError("Контроллер не подтвердил конец штриха; задайте оба угла заново.")
                    current = tuple(actual)
                if keep_up:
                    s.set_pen(False, self.pen)
        except Exception:
            s.abort()
            raise

    def draw_with_lift(self, paths, current, axes, feed, action, travel_feed, for_move):
        if self.pen.power_raises:
            return self.draw_power_raises(paths, current, axes, feed, action, travel_feed, for_move)
        s = self.session
        total = sum(math.dist(a,b) for path in paths for a,b in zip(path,path[1:]))
        drawn = 0.
        def move(point):
            nonlocal current
            distance = math.dist(current, point)
            x,y = axes.machine(point)
            rate = for_move(travel_feed, current, point)
            timeout = max(15, distance / rate * 120 + 15)
            s.command(f"G1 X{x:.3f} Y{y:.3f} F{rate:.3f}", timeout=timeout)
            current = point
            return timeout
        try:
            s.set_pen(False, self.pen)
            s.command("G21 G90 G94 G54")
            for path in paths:
                if math.dist(current,path[0]) > .0005:
                    timeout = move(path[0])
                    s.synchronize(timeout)  # Still UP at the start of the stroke.
                if action == "startpoint":
                    break
                if not any(math.dist(a, b) > 1e-9 for a, b in zip(path, path[1:])):
                    # A singleton or repeated point is a dot: preserve it with
                    # one settled contact, using the same cooldown and guard.
                    s.set_pen(True, self.pen)
                    s.set_pen(False, self.pen)
                    continue
                stroke_batches = [path[1:]] if self.pen.continuous else batches(path,feed)
                for batch in stroke_batches:
                    s.set_pen(True,self.pen)
                    span = 0.

                    def report(length):
                        nonlocal span
                        span += length

                    s.stream_moves(self.stroke_commands(current, batch, axes, feed, for_move, live=self.pen.continuous), report)
                    current = batch[-1]
                    actual = axes.paper(s.synchronize(max(15, span / feed * 120 + 15)))
                    if math.dist(actual, current) > .02:
                        raise RuntimeError("Контроллер не подтвердил конец штриха; задайте оба угла заново.")
                    s.set_pen(False,self.pen)
                    drawn += span
                    self.emit("progress", (drawn,total))
            s.set_pen(False,self.pen)
            s.synchronize(15)
        except Exception:
            s.abort() # Do not leave coil energized after a transport/geometry error.
            raise
