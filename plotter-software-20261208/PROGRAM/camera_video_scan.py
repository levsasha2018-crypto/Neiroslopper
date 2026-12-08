"""Measure video cadence and bind MJPEG frames to measured carriage positions."""
from bisect import bisect_left
from dataclasses import replace
import math
from statistics import median, quantiles
import time
from urllib.error import HTTPError

import cv2
import numpy as np

from camera_client import VIDEO_FHD, VIDEO_HD, camera_control, camera_status, decode_image, set_xiao_view
from camera_vision import StoredTile, scan_footprint, scan_lines


SCAN_RESOLUTIONS = {"HD · 1280×720": (VIDEO_HD, (1280, 720)),
                    "Full HD · 1920×1080": (VIDEO_FHD, (1920, 1080))}


def stream_rate(frames):
    intervals = [b.started_at - a.started_at for a, b in zip(frames, frames[1:])]
    if len(intervals) < 3 or sum(intervals) <= 0:
        raise ValueError("Для скана нет устойчивого видеопотока. Проверьте подключение камеры.")
    # Include the observed slow gaps. Frames delivered in bursts cannot justify a higher feed.
    typical = max(median(intervals), quantiles(intervals, n=5, method="inclusive")[-1])
    return min(len(intervals) / sum(intervals), 1 / max(.001, typical))


def _features(image, detector, size):
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
    mask = cv2.erode(cv2.inRange(gray, 18, 245), np.ones((5, 5), np.uint8))
    return detector.detectAndCompute(gray, mask)


def _feature_shift(base, moved, expected):
    base_points, descriptors = base
    moved_points, moved_descriptors = moved
    if descriptors is None or moved_descriptors is None or len(moved_descriptors) < 2:
        return None
    matcher = cv2.BFMatcher()
    pairs = matcher.knnMatch(descriptors, moved_descriptors, k=2)
    matches = [best for best, second in pairs if best.distance < .72 * second.distance]
    if len(matches) < 8:
        return None
    points = np.float64([base_points[match.queryIdx].pt for match in matches])
    shifts = points - np.float64([moved_points[match.trainIdx].pt for match in matches])
    norms = np.linalg.norm(shifts, axis=1)
    length = np.linalg.norm(expected)
    plausible = (norms >= length * .35) & (norms <= length * 2.2)
    shifts, points = shifts[plausible], points[plausible]
    if len(shifts) < 8:
        return None
    threshold = max(2.5, .045 * length)
    # A lamp reflection tends to stay fixed in the picture as the carriage moves.
    # Fit the nonzero translation supported by spatially separated paper details.
    neighbors = np.linalg.norm(shifts[:, None] - shifts[None, :], axis=2) <= threshold
    group = neighbors[np.argmax(neighbors.sum(axis=1))]
    if group.sum() < max(8, len(shifts) * .5) or np.any(np.ptp(points[group], axis=0) < 18):
        return None
    return np.median(shifts[group], axis=0)


def refine_video_calibration(calibration, frames, positions):
    """Use two known XY translations to estimate pixels/mm near the center of the bed."""
    w, h = calibration.resolution
    size = tuple(max(16, round(side * min(1., 850 / max(w, h)))) for side in (w, h))
    scale = np.float64(size) / (w, h)
    detector = cv2.SIFT_create(nfeatures=900, contrastThreshold=.018)
    features = [_features(decode_image(frame.raw), detector, size) for frame in frames]
    nominal = np.asarray(calibration.pixel_to_local)[:2, :2]
    translation = (np.asarray(positions[1:]) - positions[0]).T
    shifts = []
    for moved, movement in zip(features[1:], translation.T):
        shift = _feature_shift(features[0], moved, np.linalg.solve(nominal, movement) * scale)
        if shift is None:
            return calibration
        shifts.append(shift / scale)
    pixels = np.asarray(shifts).T
    if np.linalg.cond(pixels) > 4:
        return calibration
    matrix = translation @ np.linalg.inv(pixels)
    # Matching may detect a remaining mirror. Canonical XY still follows the board axes.
    factors = np.linalg.svd(matrix @ np.linalg.inv(nominal), compute_uv=False)
    if min(factors) < .55 or max(factors) > 1.8:
        return calibration
    center = (np.asarray(calibration.resolution) - 1) / 2
    reference = calibration.local_points([center])[0]
    transform = np.eye(3)
    transform[:2, :2] = matrix
    transform[:2, 2] = reference - matrix @ center
    return replace(calibration, pixel_to_local=transform)


class VideoLine:
    """Select nearby frames along a line using bracketed telemetry samples."""

    def __init__(self, targets, first, span, position=None):
        self.targets = [math.dist(targets[0], point) for point in targets]
        self.origin = np.asarray(targets[0])
        self.length = self.targets[-1]
        self.direction = ((np.asarray(targets[-1]) - self.origin) / self.length
                          if self.length else np.zeros(2))
        self.span = span
        self.first = (first, tuple(targets[0] if position is None else position))
        self.samples = [(0., self.first)] + [None] * (len(targets) - 1)
        self.previous = None
        self.sequence = first.sequence
        self.raw = first.raw

    def observe(self, sample, client):
        previous, self.previous = self.previous, sample
        if previous is None:
            return
        start, first = previous
        end, last = sample
        for frame in client.video_frames(self.sequence):
            if frame.started_at > end:
                break
            self.sequence = frame.sequence
            if (frame.started_at < start or end - start > .45 or end <= start or
                    frame.resolution != self.first[0].resolution or frame.raw == self.raw):
                continue
            self.raw = frame.raw
            fraction = (frame.started_at - start) / (end - start)
            position = tuple(a + (b - a) * fraction for a, b in zip(first, last))
            self.select(frame, position)

    def select(self, frame, position):
        along = float((position - self.origin) @ self.direction)
        index = bisect_left(self.targets, along, 1, len(self.targets) - 1)
        for candidate in (index - 1, index):
            if 0 < candidate < len(self.targets) - 1:
                error = abs(self.targets[candidate] - along)
                best = self.samples[candidate]
                if best is None or error < best[0]:
                    self.samples[candidate] = (error, (frame, position))

    def finish(self, last, position, *, allow_gaps=False):
        if len(self.targets) == 1:
            return [self.first]
        self.samples[-1] = (0., (last, position))
        frames = {entry[1][0].sequence: entry[1] for entry in self.samples if entry is not None}
        result = sorted(frames.values(), key=lambda item: (item[1] - self.origin) @ self.direction)
        if not allow_gaps and any(math.dist(a[1], b[1]) > self.span * .90 for a, b in zip(result, result[1:])):
            raise ValueError("Пропуск в видеопроходе. Камера присылала кадры слишком редко.")
        return result


class VideoScan:
    def __init__(self, client, url, calibration, overlap, emit, *, card_root=None, mode=None,
                 feed_limit=None, stationary=False, boundary=None):
        self.client, self.url = client, url
        self.calibration, self.overlap = calibration, overlap
        self.emit = emit
        self.status = "Измеряю частоту видеопотока…"
        self.focus_note = ""
        self.saved_frames = 0
        self.card = None
        self.card_root = card_root
        self.mode = mode
        self.feed_limit = feed_limit
        self.stationary = stationary
        self.boundary = boundary
        self.region = None

    def use_boundary(self, area):
        quad = np.asarray(self.boundary.corners)
        # Include background on all sides for final corner detection. Keep
        # the same workspace coordinates for the timestamps and the mosaic.
        margin = 12.
        low = np.maximum(0., quad.min(axis=0) - margin)
        high = np.minimum(area, quad.max(axis=0) + margin)
        self.region = tuple(map(float, (*low, *high)))

    def check_camera(self):
        status = camera_status(self.url)
        if status.get("audio_recording") is True and status.get("audio_sd_api") == 1:
            raise ValueError("Завершите запись звука на камере перед сканом.")
        if status["api_version"] == 3:
            set_xiao_view(self.url)
        return status

    def prepare_resolution(self, status, cancelled):
        if self.mode is None:
            return
        setting, resolution = self.mode
        if status.get("preview_framesize") != setting:
            self.status = f"Переключаю скан на {resolution[0]}×{resolution[1]}…"
            camera_control(self.url, framesize=setting)
        fresh_after = time.monotonic()
        while time.monotonic() - fresh_after < 5 and not cancelled.wait(.04):
            recent = self.client.video_frames()
            if recent and recent[-1].started_at >= fresh_after and recent[-1].resolution == resolution:
                break
        else:
            raise ValueError(f"Камера не выдала кадр {resolution[0]}×{resolution[1]}.")
        old = self.calibration
        if old.resolution != resolution:
            scale = [(a - 1) / (b - 1) for a, b in zip(old.resolution, resolution)]
            # Recheck the field of view with the usual X/Y probes at the new size.
            self.calibration = replace(old, resolution=resolution,
                                       pixel_to_local=old.pixel_to_local @ np.diag([*scale, 1.]),
                                       camera_matrix=None, distortion=None, approximate=True)

    def focus(self, status):
        if status.get("autofocus_ready") is not True:
            return
        if status.get("focus_continuous") is False and status.get("focus_status") == 0x10:
            return
        # Older XIAO firmware can return HTTP 400 after it has already switched
        # to single-shot focus, if the sensor never reports the focused flag.
        self.status = "Фиксирую фокус на один проход…"
        try:
            camera_control(self.url, autofocus=0)
        except HTTPError as exc:
            if exc.code != 400:
                raise
            exc.close()
            current = camera_status(self.url)
            if current.get("focus_continuous") is not False:
                raise ValueError("Камера продолжает непрерывную фокусировку. Сфокусируйте её на листе и повторите скан.") from exc
            if current.get("focus_status") != 0x10:
                self.focus_note = "Текущий фокус, резкость не подтверждена"

    def stable_frame(self, cancelled, *, settle=.25):
        fresh_after = time.monotonic() + settle
        while time.monotonic() < fresh_after + 4 and not cancelled.wait(.03):
            frames = self.client.video_frames()
            if frames and frames[-1].started_at >= fresh_after:
                frame = frames[-1]
                if frame.resolution != self.calibration.resolution:
                    raise ValueError("Разрешение камеры изменилось. Перезапустите скан с его калибровкой.")
                return frame
        raise ValueError("Камера перестала передавать свежие кадры.")

    def rate(self):
        recent = self.client.video_frames()
        return stream_rate([frame for frame in recent if frame.resolution == self.calibration.resolution and
                            frame.started_at >= time.monotonic() - 5])

    def wait_for_rate(self, cancelled):
        until = time.monotonic() + 6
        while not cancelled.wait(.08) and time.monotonic() < until:
            try:
                return self.rate()
            except ValueError:
                continue
        raise ValueError("Камера не набрала частоту видеопотока для сканирования.")

    def probe_positions(self, area):
        if not self.calibration.approximate or min(area) < 20:
            return ()
        offset, _ = scan_footprint(self.calibration)
        center = np.mean(self.boundary.corners, axis=0) if self.region else np.asarray(area) / 2
        x, y = (float(np.clip(v, 0, side - 8)) for v, side in zip(center - offset, area))
        return (x, y), (x + 8, y), (x, y + 8)

    def plan(self, area, start):
        return scan_lines(area, self.calibration, self.overlap, start=start, region=self.region)

    def speed_for(self, targets, requested, *, fps=None):
        if fps is None:
            fps = self.rate()
        _, half = scan_footprint(self.calibration)
        axis = int(abs(targets[-1][1] - targets[0][1]) > abs(targets[-1][0] - targets[0][0]))
        span = float(2 * half[axis])
        # Planning samples have overlap already. Keep several video frames between them.
        step = min(5., span * (1 - self.overlap) / 5)
        limit = requested if self.feed_limit is None else min(requested, self.feed_limit)
        return min(limit, 60 * fps * step), fps, span

    def keep(self, frames):
        for frame, position in frames:
            self.emit(self.saved_frames, StoredTile(frame.raw, frame.resolution), position)
            self.saved_frames += 1
