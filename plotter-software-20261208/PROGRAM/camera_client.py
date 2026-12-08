"""Bounded MJPEG and telemetry clients. No dependency on the motion controller."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
import io
from ipaddress import ip_address
import json
from pathlib import Path
import queue
import threading
import time
from urllib.parse import urlsplit, urlunsplit, urlencode
from urllib.request import Request, urlopen
from urllib.request import build_opener, ProxyHandler

# Camera endpoints are local devices, independently of the PC's web proxy.
urlopen = build_opener(ProxyHandler({})).open

import cv2
import numpy as np
from PIL import Image

MAX_FRAME_BYTES = 8_000_000
MAX_PIXELS = 20_000_000
VIDEO_HD, VIDEO_FHD = 13, 16  # framesize_t in the XIAO ESP32 camera build.


def endpoint(url, path=None):
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("Введите HTTP-адрес камеры без пароля и фрагмента, например http://192.168.1.50:81/stream.")
    try:
        parts.port
    except ValueError as exc:
        raise ValueError("Некорректный порт камеры.") from exc
    return urlunsplit((parts.scheme, parts.netloc, path if path is not None else parts.path or "/stream",
                       "" if path is not None else parts.query, ""))


def image_size(raw):
    if not raw or len(raw) > MAX_FRAME_BYTES:
        raise ValueError("Кадр пустой или больше 8 МБ.")
    try:
        with Image.open(io.BytesIO(raw)) as header:
            if header.width * header.height > MAX_PIXELS or min(header.size) < 16:
                raise ValueError("Некорректные размеры кадра или более 20 Мп.")
            return header.size
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Камера прислала не изображение.") from exc


def decode_image(raw):
    image_size(raw)
    result = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if result is None:
        raise ValueError("Не удалось декодировать кадр.")
    return result


def read_image(path):
    from pathlib import Path
    with Path(path).open("rb") as source:
        return decode_image(source.read(MAX_FRAME_BYTES + 1))


def xiao_endpoints(host):
    """Keep the XIAO address independent of the MKS connection."""
    parts = urlsplit("http://" + host.strip())
    if (not parts.hostname or parts.netloc != host.strip() or parts.port is not None or
            parts.username or parts.password or any(ch.isspace() for ch in host)):
        raise ValueError("Введите имя камеры или её IP без порта и пути.")
    address = parts.netloc
    return f"http://{address}:81/stream", f"http://{address}/capture", f"ws://{address}:82/"


def camera_status(url):
    parts = urlsplit(endpoint(url, "/status"))
    connection_type = HTTPSConnection if parts.scheme == "https" else HTTPConnection
    connection = connection_type(parts.hostname, parts.port, timeout=2)
    try:
        connection.connect()
        address = connection.sock.getpeername()[0]
        connection.request("GET", parts.path)
        with connection.getresponse() as response:
            if response.status != 200:
                raise OSError(f"XIAO вернула HTTP {response.status}.")
            raw = response.read(8193)
    finally:
        connection.close()
    if len(raw) > 8192:
        raise ValueError("Слишком большой ответ камеры.")
    data = json.loads(raw)
    if (not isinstance(data, dict) or data.get("type") != "camera_status" or
            data.get("sensor") != "OV5640" or data.get("api_version") not in (2, 3) or
            data.get("camera_ready") is not True):
        raise ValueError("XIAO не подтвердила готовность OV5640.")
    return {**data, "address": address if ip_address(address).version == 4 else None}


def saved_xiao_address(path):
    """Keep the original discovery name and the last working local IP."""
    host, address = "plotter-camera.local", None
    if path:
        try:
            saved = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            xiao_endpoints(saved["host"])
            host = saved["host"]
            if saved.get("address"):
                peer = ip_address(saved["address"])
                if peer.version == 4 and (peer.is_private or peer.is_link_local):
                    address = str(peer)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return host, address


def discover_xiao(host, address=None):
    """Try the last live IP before hostname discovery and native USB."""
    xiao_endpoints(host)  # Reject malformed input before opening ports.
    # A working network camera must never be interrupted by opening its USB
    # port merely to rediscover the IP. USB video can own that port too.
    candidates = list(dict.fromkeys(name for name in (address, host, "plotter-camera.local") if name))
    failures = []
    for name in candidates:
        try:
            status = camera_status(xiao_endpoints(name)[1])
            return status.get("address") or name, status
        except (OSError, ValueError) as exc:
            failures.append(str(exc))
    candidates = []
    try:
        import serial
        from serial.tools import list_ports
        for info in list_ports.comports():
            if (info.vid, info.pid) != (0x303a, 0x1001):
                continue
            try:
                with serial.Serial(info.device, 115200, timeout=.15, write_timeout=.3) as port:
                    port.write(b"PLOTTER_CAMERA?\n")
                    until = time.monotonic() + 1.2
                    while time.monotonic() < until:
                        reply = port.readline(160).decode("ascii", "replace").split()
                        if (len(reply) == 4 and reply[0] == "PLOTTER_CAMERA" and
                                reply[1] in ("2", "3") and reply[2] == "ready"):
                            if reply[3] != "0.0.0.0":
                                xiao_endpoints(reply[3])
                                candidates.insert(0, reply[3])
                            break
            except (OSError, ValueError):
                continue
    except ImportError:
        pass
    for name in dict.fromkeys(candidates):
        try:
            status = camera_status(xiao_endpoints(name)[1])
            return status.get("address") or name, status
        except (OSError, ValueError) as exc:
            failures.append(str(exc))
    raise OSError("Камера недоступна. Подключите XIAO и ПК к сети S24 Ultra. " + failures[-1])


class JpegParser:
    """JPEG boundary parser for sensor MJPEG (no embedded thumbnail segments)."""
    def __init__(self):
        self.buffer = bytearray()
        self.started_at = None

    def feed(self, chunk):
        return [raw for raw, _ in self.feed_timed(chunk, time.monotonic())]

    def feed_timed(self, chunk, received_at):
        self.buffer.extend(chunk)
        frames = []
        while True:
            start = self.buffer.find(b"\xff\xd8")
            if start < 0:
                self.buffer = self.buffer[-1:]
                break
            if start:
                del self.buffer[:start]
            if self.started_at is None:
                self.started_at = received_at
            end = self.buffer.find(b"\xff\xd9", 2)
            if end < 0:
                if len(self.buffer) > MAX_FRAME_BYTES:
                    self.buffer.clear()
                    raise ValueError("Слишком большой или повреждённый MJPEG-кадр.")
                break
            if end + 2 > MAX_FRAME_BYTES:
                raise ValueError("Слишком большой MJPEG-кадр.")
            frames.append((bytes(self.buffer[:end + 2]), self.started_at))
            del self.buffer[:end + 2]
            self.started_at = None
        return frames


@dataclass(frozen=True)
class Frame:
    image: object
    sequence: int
    received_at: float
    source: str


@dataclass(frozen=True)
class VideoFrame:
    raw: bytes
    sequence: int
    started_at: float
    resolution: tuple
    received_at: float = 0.
    source: str = ""


class CameraClient:
    def __init__(self):
        self.events = queue.Queue(maxsize=32)
        self.cancelled = threading.Event()
        self.preview_enabled = threading.Event()
        self.preview_enabled.set()
        self.preview_idle = threading.Event()
        self.preview_idle.set()
        self.lock = threading.Lock()
        self.latest = None
        self.decoded = None
        self.arrivals = deque(maxlen=150)
        self.telemetry = None
        self.connection_state = "Отключено"
        self.sequence = 0
        self.video_buffer = None
        self.response = None
        self.socket = None
        self.threads = []

    def emit(self, kind, data):
        if self.cancelled.is_set():
            return
        try:
            self.events.put_nowait((kind, data))
        except queue.Full:
            try:
                self.events.get_nowait()
            except queue.Empty:
                pass
            try:
                self.events.put_nowait((kind, data))
            except queue.Full:
                pass

    def publish(self, raw, source, started_at=None):
        received_at = time.monotonic()
        resolution = image_size(raw)
        with self.lock:
            if self.cancelled.is_set():
                return
            self.sequence += 1
            frame = VideoFrame(raw, self.sequence, received_at if started_at is None else started_at,
                               resolution, received_at, source)
            self.latest = frame
            self.arrivals.append(received_at)
            if self.video_buffer is not None:
                self.video_buffer.append(frame)
            first = self.connection_state != "Подключено"
            self.connection_state = "Подключено"
        if first:
            self.emit("state", "Видеопоток подключён.")

    @contextmanager
    def record_video(self):
        """Give the scan worker a short JPEG history from the existing preview socket."""
        with self.lock:
            if self.video_buffer is not None:
                raise ValueError("Видеопоток уже используется для сканирования.")
            self.video_buffer = deque(maxlen=24)
        try:
            yield
        finally:
            with self.lock:
                self.video_buffer = None

    def video_frames(self, after_sequence=0):
        with self.lock:
            return tuple(frame for frame in self.video_buffer or () if frame.sequence > after_sequence)

    def get_frame(self, max_age=2.0, *, after_sequence=None):
        with self.lock:
            frame = self.latest
            if frame is None or self.connection_state != "Подключено" or time.monotonic() - frame.received_at > max_age:
                raise ValueError("Свежего кадра нет. Проверьте камеру и Wi-Fi.")
            if frame.sequence == after_sequence:
                return None
            decoded = self.decoded if self.decoded and self.decoded.sequence == frame.sequence else None
        # Only the frame the UI asks to display is decoded. The stream reader
        # can receive new JPEGs while Tk or OpenCV is occupied.
        if decoded is None:
            decoded = Frame(decode_image(frame.raw), frame.sequence, frame.received_at, frame.source)
            with self.lock:
                if self.latest is frame:
                    self.decoded = decoded
        return Frame(decoded.image.copy(), decoded.sequence, decoded.received_at, decoded.source)

    def stream_metrics(self):
        now = time.monotonic()
        with self.lock:
            frame = self.latest
            arrivals = [sample for sample in self.arrivals if now - sample <= 5.]
        if frame is None or len(arrivals) < 2 or now <= arrivals[0]:
            return None
        gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
        return frame.resolution, (len(arrivals) - 1) / (now - arrivals[0]), max(now - arrivals[-1], *gaps)

    def start(self, stream_url, telemetry_url=""):
        if self.threads or self.cancelled.is_set():
            raise ValueError("Создайте новое подключение после отключения.")
        stream_url = endpoint(stream_url)
        if telemetry_url:
            telemetry_url = telemetry_url.strip()
            parts = urlsplit(telemetry_url)
            if parts.scheme not in ("ws", "wss") or not parts.hostname or parts.username or parts.password or parts.fragment:
                raise ValueError("Некорректный WebSocket-адрес телеметрии.")
            try:
                parts.port
            except ValueError as exc:
                raise ValueError("Некорректный порт телеметрии.") from exc
        target = threading.Thread(target=self.stream_loop, args=(stream_url,), daemon=True)
        self.threads.append(target)
        target.start()
        if telemetry_url:
            target = threading.Thread(target=self.telemetry_loop, args=(telemetry_url,), daemon=True)
            self.threads.append(target)
            target.start()

    def stream_loop(self, url):
        backoff = 1
        while not self.cancelled.is_set():
            if not self.preview_enabled.wait(.2):
                continue
            with self.lock:
                if self.cancelled.is_set() or not self.preview_enabled.is_set():
                    continue
                self.preview_idle.clear()
            try:
                with self.lock:
                    if self.cancelled.is_set():
                        break
                    self.connection_state = "Подключение"
                self.emit("state", "Подключение к камере…")
                with urlopen(Request(url, headers={"Accept": "multipart/x-mixed-replace"}), timeout=4) as response:
                    with self.lock:
                        if self.cancelled.is_set() or not self.preview_enabled.is_set():
                            continue
                        self.response = response
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "multipart" not in content_type and "jpeg" not in content_type:
                        raise ValueError("Адрес не отдаёт MJPEG. Проверьте порт и путь /stream.")
                    parser = JpegParser()
                    last_frame = time.monotonic()
                    while not self.cancelled.is_set() and self.preview_enabled.is_set():
                        chunk = response.read1(32768)
                        if not self.preview_enabled.is_set():
                            break
                        if not chunk:
                            raise ConnectionError("Видеопоток закрыт камерой.")
                        for raw, started_at in parser.feed_timed(chunk, time.monotonic()):
                            self.publish(raw, url, started_at)
                            last_frame = time.monotonic()
                            backoff = 1
                        if time.monotonic() - last_frame > 4:
                            raise TimeoutError("Камера не передаёт кадры.")
            except Exception as exc:
                with self.lock:
                    if self.cancelled.is_set() or not self.preview_enabled.is_set():
                        continue
                    self.connection_state = "Нет связи"
                self.emit("state", f"Нет связи: {exc}. Повтор через {backoff} с.")
                if self.cancelled.wait(backoff):
                    break
                backoff = min(8, backoff * 2)
            finally:
                with self.lock:
                    self.response = None
                    self.preview_idle.set()

    def pause_preview(self):
        with self.lock:
            self.preview_enabled.clear()

    def resume_preview(self):
        self.preview_enabled.set()

    def wait_preview_idle(self):
        if not self.preview_idle.wait(3):
            raise TimeoutError("Камера ещё закрывает видеопоток. Повторите скан.")

    def telemetry_loop(self, url):
        import websocket
        backoff = 1
        while not self.cancelled.is_set():
            connection = websocket.WebSocket()
            connection.settimeout(2)
            try:
                connection.connect(url, http_no_proxy=["*"])
                with self.lock:
                    if self.cancelled.is_set():
                        break
                    self.socket = connection
                backoff = 1
                while not self.cancelled.is_set():
                    try:
                        raw = connection.recv()
                    except websocket.WebSocketTimeoutException:
                        continue
                    if not raw or len(raw) > 8192:
                        raise ValueError("Некорректный пакет телеметрии.")
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("Телеметрия должна быть JSON-объектом.")
                    with self.lock:
                        if self.cancelled.is_set():
                            break
                        self.telemetry = (time.monotonic(), data)
                    self.emit("telemetry", data)
            except Exception as exc:
                self.emit("telemetry_error", "Телеметрия: " + str(exc))
            finally:
                connection.shutdown()
                with self.lock:
                    self.socket = None
                    self.telemetry = None
            if self.cancelled.wait(backoff):
                break
            backoff = min(8, backoff * 2)

    def close(self):
        self.cancelled.set()
        self.preview_enabled.set()
        with self.lock:
            self.latest = None
            self.decoded = None
            self.arrivals.clear()
            self.telemetry = None
            self.connection_state = "Отключено"
            response, socket = self.response, self.socket
        # Socket shutdown is kept away from Tk; reads have finite timeouts.
        def release():
            if socket is not None:
                socket.shutdown()
            if response is not None:
                try:
                    response.close()
                except OSError:
                    pass
        threading.Thread(target=release, daemon=True).start()


def capture_bytes(url, *, timeout=12):
    deadline = time.monotonic() + timeout * 1.5
    request = Request(endpoint(url), headers={"Cache-Control": "no-cache"})
    with urlopen(request, timeout=timeout) as response:
        # read1 returns available data instead of waiting to fill an 8-MB buffer.
        # A slow trickle must not restart an unbounded whole-response wait.
        raw = bytearray()
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("Камера не завершила снимок вовремя.")
            chunk = response.read1(min(65536, MAX_FRAME_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw) > MAX_FRAME_BYTES:
                raise ValueError("Снимок больше 8 МБ.")
        if response.headers.get("X-Camera-API") == "2" and "scan=1" in urlsplit(url).query.split("&"):
            try:
                with Image.open(io.BytesIO(raw)) as header:
                    if header.format != "JPEG" or header.size != (2592, 1944):
                        raise ValueError("XIAO не выдала снимок OV5640 2592×1944. Повторите съёмку.")
            except OSError as exc:
                raise ValueError("XIAO прислала неполный JPEG.") from exc
        if response.headers.get("X-Camera-API") == "3":
            try:
                dimensions = (int(response.headers["X-Image-Width"]), int(response.headers["X-Image-Height"]))
                with Image.open(io.BytesIO(raw)) as header:
                    if header.format != "JPEG" or header.size != dimensions:
                        raise ValueError("Размер JPEG не совпал с ответом камеры.")
                if "scan=1" in urlsplit(url).query.split("&"):
                    if dimensions not in ((2560, 1920), (2592, 1944)):
                        raise ValueError("Камера вернула неверное разрешение сканирования.")
                    if response.headers.get("X-Focus-Status") != "16":
                        raise ValueError("Камера не подтвердила фокусировку снимка.")
            except (OSError, KeyError, TypeError) as exc:
                raise ValueError("XIAO прислала неполный снимок или его описание.") from exc
    return bytes(raw)


def capture(url):
    return decode_image(capture_bytes(url))


def camera_control(url, **settings):
    allowed = {"framesize", "quality", "brightness", "contrast", "saturation", "awb", "awb_gain",
               "aec", "aec2", "agc", "hmirror", "vflip", "focus", "autofocus"}
    for name, value in settings.items():
        if name not in allowed or type(value) is not int:
            raise ValueError("Неизвестная настройка камеры.")
        control_url = endpoint(url, "/control") + "?" + urlencode({"var": name, "val": value})
        with urlopen(control_url, timeout=8) as response:
            response.read(8192)


def set_xiao_view(url):
    """The plotter's mounted OV5640 needs horizontal correction only."""
    camera_control(url, hmirror=1)
