"""Follow the visible edge of a sheet with short, verified camera moves."""
from dataclasses import dataclass, replace
import math

import cv2
import numpy as np

from camera_client import capture_bytes, decode_image
from camera_vision import ordered_quad, scan_footprint
from geometry import Sheet


@dataclass(frozen=True)
class Edge:
    point: np.ndarray
    inward: np.ndarray
    score: float
    ends: tuple | None = None
    wide: bool = True

    @property
    def tangent(self):
        return np.array([self.inward[1], -self.inward[0]])

class BorderNotFound(ValueError):
    pass


class InitialEdgeLost(BorderNotFound):
    pass


def visible_edges(image, calibration, position):
    image = calibration.undistort(image)
    height, width = image.shape[:2]
    factor = min(1., 640 / max(width, height))
    gray = cv2.cvtColor(cv2.resize(image, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA),
                        cv2.COLOR_BGR2GRAY)
    # Broad paper survives this opening. Narrow light strips reflected by
    # the bed and thin marks inside the sheet do not.
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT,
                                       (max(3, round(gray.shape[1] * .24) | 1),
                                        max(3, round(gray.shape[0] * .025) | 1)))
    closed = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    smoothed = cv2.GaussianBlur(cv2.morphologyEx(closed, cv2.MORPH_OPEN, kernel), (5, 5), 0)
    lines = cv2.HoughLinesP(cv2.Canny(smoothed, 15, 44), 1, np.pi / 180, 25,
                           minLineLength=max(24, round(min(gray.shape) * .14)), maxLineGap=24)
    if lines is None:
        return []
    h, w = gray.shape
    pixel_scale = np.array([(width - 1) / (w - 1), (height - 1) / (h - 1)])
    result = []
    for ax, ay, bx, by in lines.reshape(-1, 4):
        start, end = np.array([ax, ay]), np.array([bx, by])
        direction = end - start
        length = np.linalg.norm(direction)
        normal = np.array([-direction[1], direction[0]]) / length
        probes = start + np.linspace(.15, .85, 11)[:, None] * direction
        measurements, agreement, light = [], [], []
        for distance in (max(3., min(w, h) * .018), max(6., min(w, h) * .052),
                         max(10., min(w, h) * .107), max(15., min(w, h) * .16)):
            pair = np.rint(np.stack((probes + distance * normal, probes - distance * normal))).astype(int)
            keep = ((pair >= 0) & (pair < [w, h])).all(axis=(0, 2))
            if keep.sum() < 5:
                continue
            sample = smoothed[pair[:, keep, 1], pair[:, keep, 0]].astype(float)
            differences = sample[0] - sample[1]
            median = np.median(differences)
            measurements.append(median)
            light.append(float(np.median(sample[0 if median > 0 else 1])))
            agreement.append(np.mean(differences * np.sign(median) > 5))
        if (len(measurements) < 3 or min(abs(v) for v in measurements) < 10
                or abs(measurements[-1]) < 20 or min(measurements) * max(measurements) < 0
                or np.mean(agreement) < .68):
            continue
        middle = (start + end) / 2
        points = calibration.local_points(np.array([start, end, middle + normal * np.sign(measurements[0])])
                                          * pixel_scale) + position
        tangent = points[1] - points[0]
        tangent /= np.linalg.norm(tangent)
        inward = np.array([-tangent[1], tangent[0]])
        if inward @ (points[2] - points[0]) < 0:
            inward = -inward
        metric_per_pixel = max(.001, np.linalg.norm(points[2] - (points[0] + points[1]) / 2))
        deep = np.rint(probes + 16. / metric_per_pixel * normal * np.sign(measurements[0])).astype(int)
        valid = ((deep >= 0) & (deep < [w, h])).all(axis=1)
        wide = (valid.sum() >= 5 and
                np.median(smoothed[deep[valid, 1], deep[valid, 0]]) >= light[-1] - max(23., abs(measurements[-1]) * .38))
        strength = min(60., float(np.median(np.abs(measurements)))) * np.mean(agreement)
        edge = Edge((points[0] + points[1]) / 2, inward, length * strength, tuple(points[:2]), wide)
        result.append(edge)
    def broad_interior(edge):
        along = sorted(float(point @ edge.tangent) for point in edge.ends)
        for other in result:
            if other.inward @ edge.inward >= -.96:
                continue
            width = (other.point - edge.point) @ edge.inward
            if not .6 < width < 15:
                continue
            opposite = sorted(float(point @ edge.tangent) for point in other.ends)
            if min(along[1], opposite[1]) - max(along[0], opposite[0]) > 4:
                return False
        return True

    return sorted(filter(broad_interior, result), key=lambda edge: (edge.wide, edge.score), reverse=True)


class BorderWalk:
    card = None

    def __init__(self, client, url, calibration, feed_limit, *, previous=None):
        self.client, self.url, self.calibration = client, url, calibration
        self.feed_limit = feed_limit
        self.previous = previous
        self.status = "Ищу край листа…"
        self.corners = None
        self.offset, self.half = scan_footprint(calibration)
        self.step = min(22., float(min(self.half)))
        w, h = calibration.resolution
        scale = min(1., 640 / max(w, h))
        resolution = (round(w * scale), round(h * scale))
        resize = np.diag(((resolution[0] - 1) / (w - 1), (resolution[1] - 1) / (h - 1), 1.))
        lens = resize @ calibration.camera_matrix if calibration.camera_matrix is not None else None
        self.preview = replace(calibration, resolution=resolution, camera_matrix=lens,
                               pixel_to_local=calibration.pixel_to_local @ np.linalg.inv(resize))
    def photo(self, position):
        image = decode_image(capture_bytes(self.url, timeout=3))
        height, width = image.shape[:2]
        w, h = self.calibration.resolution
        if (width, height) != (w, h):
            if not math.isclose(width / height, w / h, rel_tol=.01):
                raise ValueError("Формат кадра изменился. Выберите разрешение используемой калибровки.")
            image = cv2.resize(image, (w, h), interpolation=cv2.INTER_AREA)
        return self.observe(image, position)

    def observe(self, image, position):
        image = cv2.resize(image, self.preview.resolution, interpolation=cv2.INTER_AREA)
        return visible_edges(image, self.preview, position)

    @staticmethod
    def project(point, edge):
        return point - edge.inward * ((point - edge.point) @ edge.inward)

    def step_along(self, edge):
        return min(40., float(np.min(self.half / np.maximum(.01, np.abs(edge.tangent)))) * 1.45)

    def recheck_corners(self, area, current, visit):
        if self.previous is None:
            return current, None
        quad = ordered_quad(self.previous)
        directions = np.roll(quad, -1, axis=0) - quad
        directions /= np.linalg.norm(directions, axis=1)[:, None]
        normals = np.column_stack((-directions[:, 1], directions[:, 0]))
        index = min(range(4), key=lambda i: math.dist(quad[i] - self.offset, current))
        validated = quad.copy()
        frame = None
        self.status = "Перепроверяю четыре угла прошлого скана…"
        for i in ((index + shift) % 4 for shift in range(4)):
            expected = normals[[i - 1, i]]
            target = np.clip(quad[i] + 4 * expected.sum(axis=0) - self.offset, 0, area)
            current, frame = tuple(target), visit(tuple(target))
            edges = [self.same_side(frame, Edge(quad[i], normal, 0.), quad[i]) for normal in expected]
            if any(edge is None for edge in edges):
                return current, frame
            lines = np.stack([edge.inward for edge in edges])
            if abs(np.linalg.det(lines)) < .80:
                return current, frame
            point = np.linalg.solve(lines, [edge.inward @ edge.point for edge in edges])
            if math.dist(point, quad[i]) > 5:
                return current, frame
            validated[i] = point
        self.corners = ordered_quad(validated)
        return current, frame

    def same_side(self, samples, edge, expected):
        distance = min(5., self.step * .36)
        return min((sample for sample in samples
                    if sample.inward @ edge.inward > .956 and
                    abs((sample.point - edge.point) @ edge.inward) <= distance),
                   key=lambda sample: (abs((expected - sample.point) @ sample.inward), -sample.score),
                   default=None)

    def initial_edges(self, area, position, visit, first):
        # A local cross plus a short approach from outside the paper.
        directions = ((0, 1), (0, -1), (1, 0), (-1, 0))
        probes = [np.clip(position + scale * self.half * direction, 0, area)
                  for scale in (1.65, 3.2, 4.9) for direction in directions]
        center = np.clip(area / 2 - self.offset, 0, area)
        probes.extend(position + t * (center - position) for t in (.23, .42, .65))
        checked = {tuple(position)}
        offered = []
        for pose in (position, *probes):
            if pose is not position:
                if tuple(pose) in checked:
                    continue
                checked.add(tuple(pose))
            samples = first if pose is position else visit(tuple(pose))
            for edge in samples[:3]:
                if any(self.same_side((edge,), prior, edge.point) is not None for prior in offered):
                    continue
                anchor = self.project(pose + self.offset, edge)
                aim = anchor + .60 * self.step * edge.tangent - self.offset
                offset = min(self.half) * .50 * edge.inward
                for target in (aim + offset, aim - offset):
                    target = np.clip(target, 0, area)
                    if math.dist(pose, target) < self.step / 3:
                        continue
                    latest = visit(tuple(target))
                    same = self.same_side(latest, edge, anchor)
                    if same is not None:
                        confirmed = self.project(target + self.offset, same)
                        if same.wide and (confirmed - anchor) @ edge.tangent >= .33 * self.step:
                            step = self.step_along(same)
                            forward = np.clip(confirmed + step * same.tangent - self.offset, 0, area)
                            room = (forward + self.offset - confirmed) @ same.tangent
                            if room < .55 * step and not any(self.next_corner(latest, same, confirmed, None)):
                                continue
                            offered.append(same)
                            yield same, confirmed
                            break
                if len(offered) >= 3:
                    return

    def next_corner(self, samples, edge, anchor, previous_corner):
        step = self.step_along(edge)
        for other in samples:
            if other.tangent @ edge.inward < .92:
                continue
            normals = np.stack((edge.inward, other.inward))
            corner = np.linalg.solve(normals, (edge.inward @ edge.point, other.inward @ other.point))
            ahead = (corner - anchor) @ edge.tangent
            if not -.65 * step <= ahead <= 1.9 * step:
                continue
            if previous_corner is not None and math.dist(corner, previous_corner) < max(10., .7 * self.step):
                continue
            if other.ends is not None:
                start, end = sorted(float((p - corner) @ other.tangent) for p in other.ends)
                if start > self.step or end < 2 or start < -max(6., end):
                    continue
            yield other, corner

    def trace(self, area, current, visit, first):
        Sheet(*area)
        area = np.asarray(area)
        if self.step < 3:
            raise BorderNotFound("Поле камеры слишком узкое для обхода края.")
        if self.previous is not None:
            current, first = self.recheck_corners(area, current, visit)
            if self.corners is not None:
                return
            self.status = "Лист сместился. Ищу край заново…"
        for initial, anchor in self.initial_edges(area, np.asarray(current, dtype=float), visit, first):
            try:
                self.follow(area, initial, anchor, visit)
                return
            except InitialEdgeLost:
                self.status = "Уточняю первый край листа…"
        raise BorderNotFound("Край не подтверждён рядом с кареткой. Подведите её к краю листа и повторите.")

    def follow(self, area, initial, anchor, visit):
        edge = initial
        corners = []
        lateral = min(self.half) * .53
        for _ in range(math.ceil(2 * sum(area) / (.5 * self.step)) + 16):
            self.status = f"Обхожу по часовой стрелке · углов найдено {len(corners)} из 4"
            fallback = None
            checked = set()
            turned = False
            step = self.step_along(edge)
            for advance, side in ((1., .30), (.55, .60), (.9, -.75), (1.55, .30)):
                aim = anchor + step * advance * edge.tangent
                target = tuple(np.clip(aim + lateral * side * edge.inward - self.offset, 0, area))
                if target in checked:
                    continue
                checked.add(target)
                if advance != 1.:
                    self.status = f"Восстанавливаю край · углов найдено {len(corners)} из 4"
                samples = visit(target)
                for other, corner in self.next_corner(samples, edge, anchor, corners[-1] if corners else None):
                    if len(corners) == 3 and (other.inward @ initial.inward < .94 or
                                             abs((corner - initial.point) @ initial.inward) > 6):
                        continue
                    confirm = np.clip(corner + .70 * self.step_along(other) * other.tangent +
                                      .25 * lateral * other.inward - self.offset, 0, area)
                    if math.dist(confirm, target) <= 1.:
                        continue
                    following = self.same_side(visit(tuple(confirm)), other, corner)
                    if following is None:
                        continue
                    corners.append(corner)
                    edge = following
                    anchor = self.project(confirm + self.offset, edge)
                    turned = True
                    break
                if turned:
                    break
                same = self.same_side(samples, edge, aim)
                if same is not None:
                    progress = (np.asarray(target) + self.offset - anchor) @ edge.tangent
                    if progress >= .40 * step:
                        # Keep a rolling estimate so a short tilted glare line cannot steer the walk.
                        normal = .30 * same.inward + .70 * edge.inward
                        normal /= np.linalg.norm(normal)
                        new_anchor = self.project(np.asarray(target) + self.offset, same)
                        new_anchor -= normal * (.33 * ((new_anchor - edge.point) @ normal))
                        fallback = Edge(new_anchor, normal, same.score)
                        break
            if len(corners) == 4:
                try:
                    quad = ordered_quad(corners)
                except ValueError as exc:
                    raise BorderNotFound("Из найденных краёв не получился замкнутый лист.") from exc
                sides = np.linalg.norm(np.roll(quad, -1, axis=0) - quad, axis=1)
                if np.any(np.abs(sides[:2] - sides[2:]) > np.maximum(5., .14 * sides[:2])):
                    raise BorderNotFound("Найденные края не сходятся в прямоугольный лист.")
                self.corners = quad
                return
            if turned:
                continue
            if fallback is None:
                failure = BorderNotFound if corners else InitialEdgeLost
                raise failure(f"Край не восстановлен после поиска вокруг последней точки. Углов найдено {len(corners)} из 4.")
            edge, anchor = fallback, fallback.point
        raise BorderNotFound("Край листа не замкнулся в пределах рабочего хода.")
