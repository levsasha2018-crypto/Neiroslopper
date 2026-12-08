"""XIAO microSD scan archive, clock synchronization and retriable download."""
from bisect import bisect_right
from dataclasses import dataclass, field
from http.client import HTTPException
import json
import math
from pathlib import Path
import re
import secrets
from struct import Struct
import time
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request
from zlib import crc32

import numpy as np

from camera_client import MAX_FRAME_BYTES, VideoFrame, endpoint, image_size, urlopen
from camera_video_scan import VideoLine
from camera_vision import PlanarCalibration, StoredTile
from editor_project import atomic_json
from geometry import MAX_SCAN_TILES, Sheet


MAGIC = b"JDSCAN1\n"
FRAME_HEADER = Struct("<QIII")
FRAME_RANGE = Struct("<II")
MAX_ARCHIVE_BYTES = 1024 ** 3
MAX_INDEX_BYTES = 2 * 1024 ** 2
FRAME_BATCH = 32
TRANSFER_PORT = 83


def archive_frames(path):
    with Path(path).open("rb") as source:
        if source.read(len(MAGIC)) != MAGIC:
            raise ValueError("У записи XIAO неверный заголовок.")
        previous, expected = 0, 1
        while True:
            header = source.read(FRAME_HEADER.size)
            if len(header) != FRAME_HEADER.size:
                raise ValueError("Запись на microSD не завершена.")
            capture_us, sequence, size, checksum = FRAME_HEADER.unpack(header)
            if capture_us <= previous or sequence != expected or size > MAX_FRAME_BYTES:
                raise ValueError("В записи XIAO нарушен порядок кадров.")
            if size == 0:
                if checksum or source.read(1):
                    raise ValueError("Повреждён конец записи на microSD.")
                return
            data = source.read(size)
            if len(data) != size or crc32(data) != checksum:
                raise ValueError(f"Кадр {sequence} не прошёл проверку целостности.")
            previous, expected = capture_us, expected + 1
            yield capture_us / 1e6, sequence, data


@dataclass(frozen=True)
class IndexedFrame:
    capture_us: int
    sequence: int
    size: int
    checksum: int
    offset: int

    def header(self, sequence):
        return FRAME_HEADER.pack(self.capture_us, sequence, self.size, self.checksum)


def archive_index(raw, archive_size):
    headers = memoryview(raw)[len(MAGIC):]
    if not raw.startswith(MAGIC) or not headers or len(headers) % FRAME_HEADER.size:
        raise ValueError("Камера прислала неполный индекс кадров.")
    frames, previous, offset = [], 0, len(MAGIC)
    for capture_us, sequence, size, checksum in FRAME_HEADER.iter_unpack(headers):
        offset += FRAME_HEADER.size
        if capture_us <= previous or sequence != len(frames) + 1 or size > MAX_FRAME_BYTES:
            break
        if size == 0:
            if not checksum and offset == archive_size and len(headers) == sequence * FRAME_HEADER.size:
                return frames, capture_us
            break
        frames.append(IndexedFrame(capture_us, sequence, size, checksum, offset))
        previous, offset = capture_us, offset + size
    raise ValueError("Индекс кадров не соответствует записи на microSD.")


@dataclass
class CardLine:
    targets: tuple
    span: float
    start: float
    samples: list = field(default_factory=list)
    end: float = 0.

    def observe(self, sample, client):
        self.samples.append(sample)


def cruise_fit(samples):
    """Estimate steady speed when enough independent MKS reports agree."""
    if len(samples) < 12:
        return None
    origin = np.asarray(samples[0][1], dtype=float)
    displacement = np.asarray(samples[-1][1]) - origin
    length = float(np.linalg.norm(displacement))
    if length < 20:
        return None
    direction = displacement / length
    positions = (np.asarray([point for _, point in samples]) - origin) @ direction
    clock = samples[0][0]
    times = np.asarray([stamp - clock for stamp, _ in samples])
    moving = (positions >= length * .09) & (positions <= length * .91)
    if moving.sum() < 10:
        return None
    t, y = times[moving], positions[moving]
    slope = (y[-1] - y[0]) / (t[-1] - t[0])
    offset = np.median(y - t * slope)
    for _ in range(3):
        residual = y - (t * slope + offset)
        typical = float(np.median(np.abs(residual)))
        inliers = np.abs(residual) <= max(.5, 3 * typical)
        if inliers.sum() < 10 or np.ptp(y[inliers]) < length * .45:
            return None
        slope, offset = np.polyfit(t[inliers], y[inliers], 1)
    if slope <= 0 or np.mean(np.abs(y - (t * slope + offset)) <= 1.5) < .8:
        return None
    return origin, direction, length, clock, slope, offset


def position_on_line(stamp, before, after, cruise):
    t0, p0 = before
    t1, p1 = after
    if cruise is not None and 0 < t1 - t0 <= 1.:
        origin, direction, length, clock, slope, offset = cruise
        along = (stamp - clock) * slope + offset
        bounds = (np.asarray([p0, p1]) - origin) @ direction
        # A stable straight pass also removes small jumps caused by irregular
        # arrival of otherwise valid position reports. Keep the end ramps measured.
        if max(8., bounds[0] - 1.) <= along <= min(length - 8., bounds[1] + 1.):
            return tuple(origin + direction * along)
    if 0 < t1 - t0 <= .45:
        fraction = (stamp - t0) / (t1 - t0)
        return tuple(a + (b - a) * fraction for a, b in zip(p0, p1))
    return None


def card_tiles(path, lines, resolution, beginning, ending=None):
    """Use capture times, never the download times, to locate the JPEG frames."""
    located, missed = locate_frames(archive_frames(path), lines, resolution, beginning, ending)
    return [(StoredTile(frame.raw, resolution), position) for frame, position in located], missed


def locate_frames(frames, lines, resolution, beginning, ending=None):
    """Choose seam-overlapping frames using either a JPEG archive or its index."""
    host0, device0, error0 = beginning
    scale = 1.
    if ending is not None:
        host1, device1, error1 = ending
        elapsed = device1 - device0
        drift = host1 - host0 - elapsed
        # A network round trip bounds the uncertainty of each clock sample.
        # Don't stretch a whole scan to fit latency or a discontinuous sync.
        if elapsed > 5 and error0 + error1 < abs(drift) <= elapsed * .001:
            scale += drift / elapsed

    frames = iter(frames)
    pending = next(frames, None)
    tiles, missed = [], 0
    for line in lines:
        samples = line.samples
        sample_times = [item[0] for item in samples]
        still = len(samples) == 1 and len(line.targets) == 1
        cruise = cruise_fit(samples)
        first = last = picker = None
        while pending is not None:
            device, sequence, data = pending
            stamp = host0 + (device - device0) * scale
            if stamp >= line.end:
                break
            pending = next(frames, None)
            if stamp < line.start or (data is not None and image_size(data) != resolution):
                continue
            frame = VideoFrame(data or b"", sequence, stamp, resolution)
            if still:
                if first is None or abs(stamp - sample_times[0]) < abs(first.started_at - sample_times[0]):
                    first = frame
                continue
            if stamp <= sample_times[0]:
                first = frame
            elif stamp >= sample_times[-1]:
                last = frame
            elif first is not None:
                if picker is None:
                    picker = VideoLine(line.targets, first, line.span, samples[0][1])
                index = bisect_right(sample_times, stamp)
                position = position_on_line(stamp, samples[index - 1], samples[index], cruise)
                if position is not None:
                    picker.select(frame, position)
        if still and first is not None:
            tiles.append((first, samples[0][1]))
            continue
        if first is None or (last is None and len(line.targets) > 1):
            missed += 1
            continue
        if picker is None:
            picker = VideoLine(line.targets, first, line.span, samples[0][1])
        located = picker.finish(last or first, samples[-1][1], allow_gaps=True)
        if any(math.dist(a[1], b[1]) > line.span * .9 for a, b in zip(located, located[1:])):
            missed += 1
        tiles.extend(located)
    # Check EOF and the end marker even when the last line finishes before the recorder does.
    for _ in frames:
        pass
    if not tiles:
        raise ValueError("В записи отсутствуют кадры с подтверждёнными координатами линий.")
    return tiles, missed


class CardScan:
    def __init__(self, photo_url, stream_url, root, *, scan_id=None):
        self.photo_url, self.stream_url = photo_url, stream_url
        self.id = scan_id or secrets.token_hex(4)
        self.directory = Path(root) / f"scan-{self.id}"
        self.beginning = self.ending = None
        self.lines = []
        self.requested = False
        self.area = None
        self.calibration = None

    def request(self, route, *, post=False, timeout=3):
        url = endpoint(self.photo_url, "/scan/" + route) + "?" + urlencode({"id": self.id})
        with urlopen(Request(url, data=b"" if post else None), timeout=timeout) as response:
            raw = response.read(4097)
        if len(raw) > 4096:
            raise ValueError("Слишком большой ответ о записи microSD.")
        state = json.loads(raw)
        if (not isinstance(state, dict) or state.get("id") != self.id or
                type(state.get("clock_us")) is not int or state["clock_us"] <= 0):
            raise ValueError("Камера вернула неверное состояние записи microSD.")
        if state.get("state") == "error":
            detail = state.get("error")
            if detail in ("No writable microSD", "SD write failed"):
                raise ValueError("XIAO не смогла записать файл. Проверьте microSD и свободное место.")
            raise ValueError("Ошибка записи XIAO на microSD. " + str(detail or ""))
        return state

    def sync(self, cancelled=None):
        measurements = []
        for _ in range(5):
            if cancelled is not None and cancelled.is_set():
                raise ValueError("Скан остановлен.")
            start = time.monotonic()
            try:
                state = self.request("state", timeout=1.2)
            except OSError:
                continue
            end = time.monotonic()
            measurements.append(((start + end) / 2, state["clock_us"] / 1e6, (end - start) / 2))
        if not measurements:
            raise ValueError("Не удалось сверить часы камеры и ПК.")
        return min(measurements, key=lambda row: row[2])

    def start(self, cancelled):
        self.beginning = self.sync(cancelled)
        self.requested = True  # A lost response can arrive after the card has begun recording.
        try:
            state = self.request("start", post=True)
        except OSError:
            state = self.request("state")
        if state.get("state") != "recording":
            raise ValueError("Камера не запустила запись microSD. Слот может быть занят.")
        until = time.monotonic() + 8
        while time.monotonic() < until and not cancelled.wait(.16):
            state = self.request("state", timeout=1.4)
            count, elapsed = state.get("frames"), state.get("elapsed_ms")
            if state.get("state") == "recording" and type(count) is int and type(elapsed) is int and count >= 5 and elapsed > 0:
                return min(30., (count - 1) * 1000 / elapsed)
        raise ValueError("XIAO не подтвердила запись кадров на microSD.")

    def finish_recording(self):
        """Try to close the file; a repeat for the same ID is safe after a lost reply."""
        until = time.monotonic() + 28
        while time.monotonic() < until:
            try:
                state = self.request("stop", post=True, timeout=2)
                if state.get("state") == "ready":
                    return state
                if state.get("state") == "missing":
                    raise ValueError("На microSD нет завершённой записи этого проезда.")
            except OSError:
                pass
            time.sleep(.35)
        raise OSError("XIAO не подтвердила окончание записи. Данные проезда сохранены на ПК.")

    def save_route(self, area, calibration):
        self.area, self.calibration = tuple(area), calibration
        self.directory.mkdir(parents=True, exist_ok=True)
        calibration.save(self.directory / "calibration.camera.json")
        atomic_json(self.directory / "route.json", {
            "format": "plotter-sd-scan-1", "id": self.id, "area_mm": self.area,
            "scan_start": self.beginning, "scan_end": self.ending,
            "lines": [{"targets": line.targets, "span": line.span, "start": line.start,
                       "samples": line.samples, "end": line.end} for line in self.lines],
        })

    @classmethod
    def open_route(cls, path, photo_url, stream_url):
        path = Path(path)
        if path.stat().st_size > 4_000_000:
            raise ValueError("Файл координат microSD слишком большой.")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        try:
            scan_id = data["id"]
            if (data["format"] != "plotter-sd-scan-1" or not re.fullmatch(r"[0-9a-f]{8}", scan_id)
                    or path.parent.name != f"scan-{scan_id}"):
                raise ValueError("Некорректный файл координат microSD.")
            area = tuple(data["area_mm"])
            sheet = Sheet(*area)
            beginning, ending = data["scan_start"], data["scan_end"]
            for sync in (beginning,) if ending is None else (beginning, ending):
                if len(sync) != 3 or not all(type(v) in (int, float) and math.isfinite(v) for v in sync):
                    raise ValueError("Неверные отметки времени камеры.")
            lines = [CardLine(**line) for line in data["lines"]]
            if not 1 <= sum(len(line.targets) for line in lines) <= MAX_SCAN_TILES:
                raise ValueError("Неверное количество кадров видеопрохода.")
            for line in lines:
                if (not line.targets or not line.samples or not 1 <= line.span <= 3000 or
                        not all(sheet.contains(point) for point in line.targets)):
                    raise ValueError("Неверный маршрут видеопрохода microSD.")
                if (not math.isfinite(line.start) or not math.isfinite(line.end) or
                        not all(line.start <= stamp <= line.end and len(point) == 2 and
                                all(-.02 <= value <= side + .02 for value, side in zip(point, area))
                                for stamp, point in line.samples) or
                        any(a[0] >= b[0] for a, b in zip(line.samples, line.samples[1:]))):
                    raise ValueError("Неверные отметки движения MKS.")
        except (KeyError, TypeError) as exc:
            raise ValueError("Некорректный файл координат microSD.") from exc
        result = cls(photo_url, stream_url, path.parent.parent, scan_id=scan_id)
        result.area, result.lines = area, lines
        result.calibration = PlanarCalibration.load(path.parent / "calibration.camera.json")
        result.beginning, result.ending = beginning, ending
        return result

    def download(self, size, *, base=None):
        if type(size) is not int or not len(MAGIC) < size <= MAX_ARCHIVE_BYTES:
            raise ValueError("Камера сообщила неверный размер файла microSD.")
        completed = self.directory / "frames.jds"
        partial = completed.with_suffix(".part")
        if completed.exists() and completed.stat().st_size == size:
            return completed
        parts = urlsplit(endpoint(base or self.stream_url, "/scan/file"))
        consecutive_failures = 0
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            offset = partial.stat().st_size if partial.exists() else 0
            if offset == size:
                partial.replace(completed)
                return completed
            if offset > size:
                raise ValueError("Локальная часть записи больше оригинала на microSD.")
            url = urlunsplit(parts._replace(query=urlencode({"id": self.id, "offset": offset})))
            try:
                with urlopen(url, timeout=5) as response, partial.open("ab") as target:
                    if (response.headers.get("X-Scan-Length") != str(size) or
                            response.headers.get("X-Scan-Offset") != str(offset)):
                        raise ValueError("Камера вернула неверную позицию докачки.")
                    remaining = size - offset
                    while remaining and time.monotonic() < deadline:
                        chunk = response.read1(min(65536, remaining))
                        if not chunk:
                            raise ConnectionError("Загрузка скана прервалась.")
                        target.write(chunk)
                        remaining -= len(chunk)
            except (OSError, HTTPException):
                if partial.exists() and partial.stat().st_size > offset:
                    consecutive_failures = 0
                consecutive_failures += 1
                if consecutive_failures >= 7:
                    break
                time.sleep(min(2, .4 * consecutive_failures))
        raise OSError("Загрузка microSD прервалась. Частичный файл сохранён для докачки.")

    def download_selected(self, base, size):
        query = "?" + urlencode({"id": self.id})
        with urlopen(endpoint(base, "/scan/index") + query, timeout=12) as response:
            raw = response.read(MAX_INDEX_BYTES + 1)
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError("Индекс записи microSD слишком большой.")
        index, end_us = archive_index(raw, size)
        resolution = self.calibration.resolution
        rows = ((frame.capture_us / 1e6, frame.sequence, None) for frame in index)
        located, _ = locate_frames(rows, self.lines, resolution, self.beginning, self.ending)
        frames = [index[sequence - 1] for sequence in sorted({frame.sequence for frame, _ in located})]

        completed = self.directory / "frames-selected.jds"
        partial = completed.with_suffix(".part")
        url = endpoint(base, "/scan/frames") + query
        with partial.open("r+b" if partial.exists() else "w+b") as target:
            count = 0
            if target.read(len(MAGIC)) != MAGIC:
                target.seek(0)
                target.write(MAGIC)
            else:
                for frame in frames:
                    start = target.tell()
                    header = target.read(FRAME_HEADER.size)
                    data = target.read(frame.size) if header == frame.header(count + 1) else b""
                    if len(data) != frame.size or crc32(data) != frame.checksum:
                        target.seek(start)
                        break
                    count += 1
            target.truncate()

            failures = 0
            while count < len(frames):
                batch = frames[count:count + FRAME_BATCH]
                offsets = b"".join(FRAME_RANGE.pack(frame.offset, frame.size) for frame in batch)
                previous = count
                try:
                    with urlopen(Request(url, data=offsets, headers={"Content-Type": "application/octet-stream"}),
                                 timeout=8) as response:
                        if response.headers.get("X-Selected-Length") != str(sum(frame.size for frame in batch)):
                            raise ValueError("Камера вернула неверный размер выбранных кадров.")
                        for frame in batch:
                            data = response.read(frame.size)
                            if len(data) != frame.size:
                                raise ConnectionError("Загрузка кадров прервалась.")
                            if crc32(data) != frame.checksum or image_size(data) != resolution:
                                raise ValueError(f"Кадр {frame.sequence} с microSD повреждён или сменил разрешение.")
                            target.write(frame.header(count + 1))
                            target.write(data)
                            count += 1
                except (OSError, HTTPException) as exc:
                    failures = 1 if count > previous else failures + 1
                    if failures >= 4:
                        raise OSError("Загрузка кадров прервалась. Полученные кадры сохранены для докачки.") from exc
                    time.sleep(.25 * failures)
                else:
                    failures = 0
            target.write(FRAME_HEADER.pack(end_us, count + 1, 0, 0))
        partial.replace(completed)
        return completed

    def collect(self):
        path = self.directory / "frames.jds"
        selected = self.directory / "frames-selected.jds"
        if not path.exists() and selected.exists():
            path = selected
        if not path.exists():
            state = self.finish_recording()
            if self.ending is None:
                try:
                    self.ending = self.sync()
                except ValueError:
                    # The first synchronization remains usable if the link failed at the end.
                    pass
            self.save_route(self.area, self.calibration)
            size = state.get("bytes")
            if type(size) is not int or not len(MAGIC) < size <= MAX_ARCHIVE_BYTES:
                raise ValueError("Камера сообщила неверный размер файла microSD.")
            base = None
            if state.get("transfer_port") == TRANSFER_PORT:
                parts = urlsplit(self.photo_url)
                host = parts.hostname
                if ":" in host:
                    host = f"[{host}]"
                base = urlunsplit((parts.scheme, f"{host}:{TRANSFER_PORT}", "", "", ""))
            path = (self.download_selected(base, size) if base and state.get("index_ready") is True else
                    self.download(size, base=base))
        return card_tiles(path, self.lines, self.calibration.resolution, self.beginning, self.ending)
