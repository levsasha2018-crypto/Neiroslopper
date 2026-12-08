"""Deterministic paper detection, planar calibration, faithful scan processing.

No generated text, inferred hidden corners, motion commands or neural restoration.
"""
from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
from PIL import Image

from editor_project import atomic_json
from geometry import MAX_SCAN_TILES

MAX_SCAN_PIXELS = 15_000_000


def checked_image(image):
    if not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or image.shape[2] != 3:
        raise ValueError("Нужно цветное изображение uint8 BGR.")
    if min(image.shape[:2]) < 16 or image.shape[0] * image.shape[1] > 20_000_000:
        raise ValueError("Некорректные размеры изображения.")
    return image


def ordered_quad(points):
    points = np.asarray(points, dtype=np.float32)
    if points.shape != (4, 2) or not np.isfinite(points).all():
        raise ValueError("Нужны четыре конечные точки.")
    hull = cv2.convexHull(points).reshape(-1, 2)
    if len(hull) != 4 or abs(cv2.contourArea(hull)) < 16:
        raise ValueError("Углы должны образовывать выпуклый четырёхугольник.")
    center = points.mean(axis=0)
    indices = np.argsort(np.arctan2(points[:, 1] - center[1], points[:, 0] - center[0]))
    points = points[indices]
    return np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)


def covered_quad(corners, coverage, *, margin=0):
    """True only when the entire document (and requested border) was photographed."""
    if coverage is None:
        return True
    if not isinstance(coverage, np.ndarray) or coverage.ndim != 2 or coverage.dtype != np.bool_:
        raise ValueError("Некорректная маска покрытия скана.")
    mask = np.zeros(coverage.shape, np.uint8)
    quad = ordered_quad(corners)
    h, w = coverage.shape
    if (quad[:, 0].min() < margin or quad[:, 1].min() < margin or
            quad[:, 0].max() >= w - margin or quad[:, 1].max() >= h - margin):
        return False
    cv2.fillConvexPoly(mask, np.int32(np.rint(quad)), 255)
    if margin:
        mask = cv2.dilate(mask, np.ones((2 * margin + 1, 2 * margin + 1), np.uint8))
    return not np.any((mask > 0) & ~coverage)


def detect_paper(image, coverage=None):
    image = checked_image(image)
    if coverage is not None and (not isinstance(coverage,np.ndarray) or coverage.shape!=image.shape[:2]):
        raise ValueError("Покрытие должно соответствовать размеру изображения.")
    h, w = image.shape[:2]
    scale = min(1.0, 1200 / max(h, w))
    small = cv2.resize(image, None, fx=scale, fy=scale) if scale < 1 else image
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    _, light = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # Low-contrast paper on a light table has an edge below a fixed 120 threshold.
    # The photometric boundary check below rejects low-threshold noise and ink.
    edges = cv2.Canny(gray, 10, 30)
    kernel = np.ones((5, 5), np.uint8)
    candidates = []
    sh, sw = gray.shape
    min_fraction = .02 if coverage is not None else .12
    band = max(3, round(min(sh, sw) * .012))
    for mask in (cv2.morphologyEx(light, cv2.MORPH_CLOSE, kernel), cv2.dilate(edges, kernel)):
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            area = abs(cv2.contourArea(contour))
            if not min_fraction * sh * sw <= area <= .97 * sh * sw:
                continue
            poly = cv2.approxPolyDP(contour, .02 * cv2.arcLength(contour, True), True)
            if len(poly) != 4 or not cv2.isContourConvex(poly):
                continue
            try:
                quad = ordered_quad(poly.reshape(4, 2))
            except ValueError:
                continue
            if (quad[:, 0].min() < 2 or quad[:, 1].min() < 2 or
                    quad[:, 0].max() > sw - 3 or quad[:, 1].max() > sh - 3):
                continue  # A clipped sheet must not become an invented rectangle.
            # A black printed frame inside a cropped page is also a complete
            # quadrilateral. Check the actual boundary: paper must be lighter
            # just inside than just outside, not merely rectangular.
            inside=np.zeros_like(gray)
            cv2.fillConvexPoly(inside,np.int32(quad),255)
            border_kernel=np.ones((2*band+1,2*band+1),np.uint8)
            # Skip the immediate edge: a black outline must not count as the
            # background. Compare bands on BOTH sides beyond its stroke width.
            eroded=cv2.erode(inside,border_kernel)
            far_kernel=np.ones((4*band+1,4*band+1),np.uint8)
            inner=(eroded>0)&(cv2.erode(inside,far_kernel)==0)
            middle=cv2.dilate(inside,np.ones((8*band+1,8*band+1),np.uint8))
            outer=(middle>0)&(cv2.dilate(inside,far_kernel)==0)
            distant=(cv2.dilate(inside,np.ones((12*band+1,12*band+1),np.uint8))>0)&(middle==0)
            # Ink returns to paper brightness beyond its stroke; a table edge
            # should retain contrast at both distances. Otherwise ask for corners.
            if (not inner.any() or not outer.any() or not distant.any() or
                    float(np.median(gray[inner]))-max(float(np.median(gray[outer])),float(np.median(gray[distant])))<6):
                continue
            # All background samples must be real photographed pixels too:
            # missing magenta margins must not make an ink frame look like paper.
            if not covered_quad(quad / scale, coverage, margin=max(1,round(6*band/scale))):
                continue
            candidates.append((area, quad / scale))
    if not candidates:
        raise ValueError("Все четыре края не найдены. Нужен контрастный фон и целый лист в кадре/мозаике. "
                         "Можно отметить четыре угла вручную.")
    candidates.sort(key=lambda item:item[0],reverse=True)
    area, best=candidates[0]
    for other_area, other in candidates[1:]:
        if other_area < area*.65:
            break
        intersection,_=cv2.intersectConvexConvex(best.astype(np.float32),other.astype(np.float32))
        union=abs(cv2.contourArea(best))+abs(cv2.contourArea(other))-intersection
        if union and intersection/union < .8:
            raise ValueError("В кадре несколько похожих листов. Отметьте четыре угла нужного вручную.")
    return best


def transform_points(points, matrix):
    points = np.asarray(points, np.float32)
    return cv2.perspectiveTransform(points.reshape(-1, 1, 2), np.asarray(matrix, np.float64)).reshape(-1, 2)


@dataclass(frozen=True)
class PlanarCalibration:
    resolution: tuple
    pixel_to_local: object
    reference_mm: tuple
    camera_matrix: object = None
    distortion: object = None
    approximate: bool = False

    def check(self, image):
        checked_image(image)
        if (image.shape[1], image.shape[0]) != self.resolution:
            raise ValueError("Разрешение изменилось. Нужна отдельная калибровка этого разрешения; масштаб автоматически не угадывается.")

    def undistort(self, image):
        self.check(image)
        if self.camera_matrix is None:
            return image.copy()
        return cv2.undistort(image, self.camera_matrix, self.distortion)

    def local_points(self, points):
        return transform_points(points, self.pixel_to_local)

    def world_points(self, points, pen_position):
        if len(pen_position) != 2 or not all(math.isfinite(v) for v in pen_position):
            raise ValueError("Нет достоверной позиции каретки.")
        return self.local_points(points) + np.asarray(pen_position, np.float32)

    def save(self, path):
        atomic_json(path, {"format": "plotter-camera-calibration", "version": 1,
            "resolution": list(self.resolution), "pixel_to_local": np.asarray(self.pixel_to_local).tolist(),
            "reference_mm": list(self.reference_mm),
            "camera_matrix": self.camera_matrix.tolist() if self.camera_matrix is not None else None,
            "distortion": self.distortion.tolist() if self.distortion is not None else None,
            **({"approximate": True} if self.approximate else {})})

    @classmethod
    def load(cls, path):
        path = Path(path)
        if path.stat().st_size > 20_000:
            raise ValueError("Слишком большой файл калибровки.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or
                set(data) - {"approximate"} != {"format", "version", "resolution", "pixel_to_local", "reference_mm", "camera_matrix", "distortion"}
                or type(data.get("approximate", False)) is not bool):
            raise ValueError("Некорректная калибровка.")
        if data["format"] != "plotter-camera-calibration" or data["version"] != 1:
            raise ValueError("Неподдерживаемая калибровка.")
        resolution, matrix = tuple(data["resolution"]), np.asarray(data["pixel_to_local"], np.float64)
        reference = tuple(data["reference_mm"])
        if (len(resolution) != 2 or any(type(v) is not int or not 16 <= v <= 10000 for v in resolution)
                or resolution[0] * resolution[1] > 20_000_000 or matrix.shape != (3, 3)
                or not np.isfinite(matrix).all() or abs(np.linalg.det(matrix)) < 1e-12
                or len(reference) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) or not 1 <= v <= 3000 for v in reference)):
            raise ValueError("Некорректные размеры или матрица калибровки.")
        camera = distortion = None
        if data["camera_matrix"] is not None or data["distortion"] is not None:
            camera = np.asarray(data["camera_matrix"], np.float64)
            distortion = np.asarray(data["distortion"], np.float64)
            if camera.shape != (3, 3) or distortion.size not in (4, 5, 8, 12, 14) or not np.isfinite(camera).all() or not np.isfinite(distortion).all():
                raise ValueError("Некорректная калибровка объектива.")
        return cls(resolution, matrix, reference, camera, distortion, data.get("approximate", False))


def measured_field_calibration(image, field_mm, center_from_pen):
    """Approximate scan map for a square-on view with right/down image axes."""
    h, w = checked_image(image).shape[:2]
    width, height = field_mm
    offset_x, offset_y = center_from_pen
    return PlanarCalibration((w, h),
        np.array([[width / (w - 1), 0, offset_x - width / 2],
                  [0, height / (h - 1), offset_y - height / 2], [0, 0, 1]]),
        field_mm, approximate=True)


def calibrate_plane(image, corners, reference_mm, center_from_pen=(0, 0), lens=None, *, preserve_order=False):
    """Reference edges must be parallel to machine right/down, not merely a random sheet."""
    checked_image(image)
    width, height = reference_mm
    if not all(math.isfinite(v) and 1 <= v <= 3000 for v in (width, height)) or not all(math.isfinite(v) and abs(v) <= 3000 for v in center_from_pen):
        raise ValueError("Некорректные размеры эталона или его смещение относительно пера.")
    quad = ordered_quad(corners)
    if preserve_order:
        quad=np.asarray(corners,np.float32)
        if not cv2.isContourConvex(quad):
            raise ValueError("Отмечайте углы эталона последовательно по периметру, без пересечения сторон.")
    if (quad[:, 0].min() < 0 or quad[:, 1].min() < 0 or
            quad[:, 0].max() >= image.shape[1] or quad[:, 1].max() >= image.shape[0]):
        raise ValueError("Углы эталона выходят за изображение.")
    cx, cy = center_from_pen
    target = np.float32([[cx - width / 2, cy - height / 2], [cx + width / 2, cy - height / 2],
                         [cx + width / 2, cy + height / 2], [cx - width / 2, cy + height / 2]])
    matrix = cv2.getPerspectiveTransform(quad, target)
    image_corners=np.float64([[0,0,1],[image.shape[1]-1,0,1],
                              [image.shape[1]-1,image.shape[0]-1,1],[0,image.shape[0]-1,1]])
    denominators=image_corners@matrix[2]
    if (not np.isfinite(matrix).all() or abs(np.linalg.det(matrix))<1e-12 or
            np.any(abs(denominators)<1e-6) or np.min(denominators)*np.max(denominators)<=0):
        raise ValueError("Недостоверная перспектива эталона. Проверьте порядок и положение четырёх углов.")
    camera, distortion = lens if lens is not None else (None, None)
    return PlanarCalibration((image.shape[1], image.shape[0]), matrix, tuple(reference_mm), camera, distortion)


def calibrate_lens(images, pattern=(9, 6), square_mm=10):
    if len(images) < 8 or not 3 <= pattern[0] <= 20 or not 3 <= pattern[1] <= 20 or not 1 <= square_mm <= 100:
        raise ValueError("Нужно минимум 8 снимков шахматной доски; pattern — число внутренних углов.")
    objects, detected, size = [], [], None
    template = np.zeros((pattern[0] * pattern[1], 3), np.float32)
    template[:, :2] = np.mgrid[0:pattern[0], 0:pattern[1]].T.reshape(-1, 2) * square_mm
    for image in images:
        checked_image(image)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        current = (gray.shape[1], gray.shape[0])
        if size is not None and current != size:
            raise ValueError("Снимки калибровки должны иметь одно разрешение.")
        size = current
        found, corners = cv2.findChessboardCornersSB(gray, pattern)
        if found:
            objects.append(template)
            detected.append(corners)
    if len(detected) < 8:
        raise ValueError("Шахматная доска найдена менее чем на 8 снимках.")
    error, camera, distortion, _, _ = cv2.calibrateCamera(objects, detected, size, None, None)
    if not math.isfinite(error) or error > 2:
        raise ValueError(f"Большая ошибка калибровки: {error:.2f} пикселя. Сделайте более резкие снимки.")
    return camera, distortion, error, len(detected), size


def paper_metrics(corners, calibration, pen_position=(0, 0)):
    world = calibration.world_points(ordered_quad(corners), pen_position)
    width = (np.linalg.norm(world[1] - world[0]) + np.linalg.norm(world[2] - world[3])) / 2
    height = (np.linalg.norm(world[3] - world[0]) + np.linalg.norm(world[2] - world[1])) / 2
    angle = math.degrees(math.atan2(world[1, 1] - world[0, 1], world[1, 0] - world[0, 0]))
    return {"width_mm": float(width), "height_mm": float(height), "rotation_deg": angle,
            "corners_mm": world.tolist(), "note": "Программные координаты, не измерение энкодером; ноль станка не изменён."}


def calibration_residual(calibration, corners, pen_position, reference_center, reference_mm):
    """Measure a stationary reference again AFTER moving the camera."""
    ordered_quad(corners)  # Validate, but retain the user's machine-axis labels.
    if not cv2.isContourConvex(np.asarray(corners,np.float32)):
        raise ValueError("Отмечайте углы эталона по периметру.")
    center=np.asarray(reference_center,np.float64)
    dims=np.asarray(reference_mm,np.float64)
    if center.shape!=(2,) or dims.shape!=(2,) or not np.isfinite(center).all() or not np.isfinite(dims).all() or np.any(dims<=0):
        raise ValueError("Некорректный эталон проверки.")
    expected=center+np.array([[-.5,-.5],[.5,-.5],[.5,.5],[-.5,.5]])*dims
    actual=calibration.world_points(corners,pen_position)
    errors=np.linalg.norm(actual-expected,axis=1)
    return {"max_error_mm":float(errors.max()),"rms_error_mm":float(np.sqrt(np.mean(errors**2))),
            "corners_mm":actual.tolist()}


def center_sketch(paths, sheet, corners_mm, margin=3):
    """Place the sketch on the detected paper in the existing motion coordinates."""
    from geometry import validate_paths

    validate_paths(paths, sheet)
    paper = ordered_quad(corners_mm).astype(float)
    if not all(sheet.contains(point) for point in paper):
        raise ValueError("Лист выходит за проверенную область. Задайте в пульте область с запасом вокруг листа.")
    tl, tr, br, bl = paper
    horizontal = ((tr - tl) + (br - bl)) / 2
    width = np.linalg.norm(horizontal)
    if width < 1:
        raise ValueError("Не удалось определить направление листа.")
    direction = horizontal / width
    down = np.array([-direction[1], direction[0]])
    height = float(((bl - tl) + (br - tr)) @ down / 2)
    center = paper.mean(axis=0)
    rectangle = np.array([center + x * width / 2 * direction + y * height / 2 * down
                          for x, y in ((-1,-1), (1,-1), (1,1), (-1,1))])
    if np.max(np.linalg.norm(rectangle - paper, axis=1)) > max(1., min(width, height) * .015):
        raise ValueError("Углы не образуют прямоугольный лист в координатах пульта. Проверьте калибровку и рамку.")
    available_x, available_y = width - 2 * margin, height - 2 * margin
    if min(available_x, available_y) <= 0:
        raise ValueError("Лист слишком мал для выбранного поля.")
    pts = [p for path in paths for p in path]
    left, top = np.min(pts, axis=0)
    right, bottom = np.max(pts, axis=0)
    dx, dy = right - left, bottom - top
    scale = min(1., available_x / dx if dx else 1., available_y / dy if dy else 1.)
    origin_x, origin_y = (left + right) / 2, (top + bottom) / 2
    result = [[tuple(map(float, center + scale * ((x - origin_x) * direction + (y - origin_y) * down)))
               for x, y in path] for path in paths]
    validate_paths(result, sheet)
    outline = paper.astype(np.float32)
    if any(cv2.pointPolygonTest(outline, point, True) < margin * .5
           for path in result for point in path):
        raise ValueError("Рисунок подошёл слишком близко к измеренному краю листа. Проверьте углы.")
    return result


class StoredTile:
    """An original encoded frame, decoded only while it is being processed."""

    def __init__(self, raw, resolution):
        self._folder = TemporaryDirectory(prefix="plotter-camera-")
        self.path = Path(self._folder.name) / "frame.jpg"
        self.path.write_bytes(raw)
        self.pixels = resolution[0] * resolution[1]


def tile_image(tile):
    if isinstance(tile, (Path, StoredTile)):
        from camera_client import read_image
        return read_image(tile.path if isinstance(tile, StoredTile) else tile)
    return tile


def tile_pixels(tile, resolution):
    if isinstance(tile, StoredTile):
        return tile.pixels
    if isinstance(tile, Path):
        return resolution[0] * resolution[1]
    return tile.shape[0] * tile.shape[1]


def rectify_document(image, corners, dimensions_mm=None, dpi=300, *, max_size=None):
    checked_image(image)
    quad = ordered_quad(corners)
    if quad[:, 0].min() < 0 or quad[:, 1].min() < 0 or quad[:, 0].max() >= image.shape[1] or quad[:, 1].max() >= image.shape[0]:
        raise ValueError("Углы выходят за изображение.")
    if dimensions_mm is None:
        width = round(max(np.linalg.norm(quad[1] - quad[0]), np.linalg.norm(quad[2] - quad[3])))
        height = round(max(np.linalg.norm(quad[3] - quad[0]), np.linalg.norm(quad[2] - quad[1])))
    else:
        if not 50 <= dpi <= 600 or not all(math.isfinite(v) and 1 <= v <= 3000 for v in dimensions_mm):
            raise ValueError("Некорректный размер скана или DPI.")
        width, height = [round(v / 25.4 * dpi) for v in dimensions_mm]
    if max_size is not None:
        limit = max_size if width >= height else max_size[::-1]
        scale = min(1., limit[0] / max(1, width), limit[1] / max(1, height))
        width, height = round(width * scale), round(height * scale)
    if min(width, height) < 16 or width * height > MAX_SCAN_PIXELS:
        raise ValueError("Скан слишком мал или больше 15 Мп. Уменьшите DPI.")
    target = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
    return cv2.warpPerspective(image, cv2.getPerspectiveTransform(quad, target), (width, height))


def clean_document(image, mode="color", strength=.7, white_reference=None):
    image = checked_image(image)
    if mode not in {"original", "color", "gray", "bw"} or not math.isfinite(strength) or not 0 <= strength <= 1:
        raise ValueError("Неизвестный режим очистки или сила вне 0–1.")
    if mode == "original":
        return image.copy()
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
    luminance = lab[:, :, 0].astype(np.float32)
    if white_reference is not None:
        checked_image(white_reference)
        if white_reference.shape != image.shape:
            raise ValueError("Белый эталон должен иметь тот же размер и геометрию.")
        background = cv2.cvtColor(white_reference, cv2.COLOR_BGR2LAB)[:, :, 0].astype(np.float32)
    else:
        # Estimate illumination on a reduced image, preserving fine foreground strokes.
        scale = min(1., 800 / max(image.shape[:2]))
        small = cv2.resize(luminance, None, fx=scale, fy=scale)
        kernel_size = max(9, int(min(small.shape) / 12) | 1)
        background = cv2.morphologyEx(small, cv2.MORPH_CLOSE, np.ones((kernel_size, kernel_size), np.uint8))
        background = cv2.GaussianBlur(background, (0, 0), kernel_size / 3)
        background = cv2.resize(background, (image.shape[1], image.shape[0]))
    normalized = np.clip(luminance * 245 / np.maximum(background, 24), 0, 255)
    corrected = np.uint8(np.clip(luminance * (1 - strength) + normalized * strength, 0, 255))
    if mode == "color":
        lab[:, :, 0] = corrected
        return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
    if mode == "bw":
        corrected = cv2.adaptiveThreshold(corrected, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 35, 12)
    return cv2.cvtColor(corrected, cv2.COLOR_GRAY2BGR)


def frame_quality(image):
    gray = cv2.cvtColor(checked_image(image), cv2.COLOR_BGR2GRAY)
    return {"sharpness": float(cv2.Laplacian(gray, cv2.CV_64F).var()),
            "highlight_fraction": float(np.mean(gray >= 252)),
            "dark_fraction": float(np.mean(gray <= 5))}


def save_scan(path, image, original, dimensions_mm=None, dpi=300):
    """Explicit export, always keeps the uncleaned scan alongside the result."""
    image, original = checked_image(image), checked_image(original)
    path = Path(path)
    if path.suffix.lower() not in {".png", ".pdf"}:
        raise ValueError("Выберите PNG или PDF.")
    if not math.isfinite(dpi) or not 50 <= dpi <= 600:
        raise ValueError("DPI должен быть от 50 до 600.")
    if dimensions_mm is None and path.suffix.lower() == ".pdf":
        raise ValueError("Для PDF задайте физический размер листа. Он не угадывается по пикселям.")
    if dimensions_mm is not None and not all(math.isfinite(v) and 1 <= v <= 3000 for v in dimensions_mm):
        raise ValueError("Некорректный физический размер листа.")
    raw_path = path.with_name(path.stem + ".original.png")
    info_path = path.with_name(path.stem + ".scan.json")
    if path.resolve() == raw_path.resolve() or path.resolve() == info_path.resolve():
        raise ValueError("Имена выходных файлов совпадают.")
    original_pil = Image.fromarray(cv2.cvtColor(original, cv2.COLOR_BGR2RGB))
    result_pil = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    # The UI checks ALL destinations before calling this function.
    original_pil.save(raw_path, format="PNG")
    if dimensions_mm is None:
        if path.suffix.lower() == ".pdf":
            raise ValueError("Для PDF задайте физический размер листа. Он не угадывается по пикселям.")
        result_pil.save(path, format="PNG")
    else:
        width, height = dimensions_mm
        if not all(math.isfinite(v) and 1 <= v <= 3000 for v in (width, height)):
            raise ValueError("Некорректный физический размер листа.")
        if path.suffix.lower() == ".pdf":
            # Independent x/y resolutions preserve the requested page size exactly.
            result_pil.save(path, format="PDF", dpi=(image.shape[1] / width * 25.4, image.shape[0] / height * 25.4))
        else:
            result_pil.save(path, format="PNG", dpi=(image.shape[1] / width * 25.4, image.shape[0] / height * 25.4))
    atomic_json(info_path, {"format": "plotter-scan", "version": 1, "pixels": [image.shape[1], image.shape[0]],
        "dimensions_mm": list(dimensions_mm) if dimensions_mm else None, "requested_dpi": dpi,
        "original": raw_path.name, "note": "Очистка не восстанавливает скрытые детали; оригинал сохранён."})
    return raw_path, info_path


def scan_footprint(calibration):
    """An axis-aligned rectangle contained in the calibrated camera footprint."""
    w, h = calibration.resolution
    polygon = calibration.local_points([[1, 1], [w - 2, 1], [w - 2, h - 2], [1, h - 2]])
    if (not np.isfinite(polygon).all() or not cv2.isContourConvex(polygon) or
            abs(cv2.contourArea(polygon)) < .01):
        raise ValueError("Калибровка даёт некорректное поле камеры.")
    center = polygon.mean(axis=0)
    half = (polygon.max(axis=0) - polygon.min(axis=0)) / 2
    for _ in range(30):
        rect = np.float32([center + [-half[0], -half[1]], center + [half[0], -half[1]],
                           center + [half[0], half[1]], center + [-half[0], half[1]]])
        if all(cv2.pointPolygonTest(polygon, tuple(map(float, p)), False) >= 0 for p in rect):
            break
        half *= .9
    else:
        raise ValueError("Не удалось определить полезное поле камеры.")
    half *= .98  # Reserve a border for lens and blending uncertainty.
    return center, half


def scan_bounds(area_mm, calibration):
    if len(area_mm)!=2 or not all(math.isfinite(v) and 1 <= v <= 3000 for v in area_mm):
        raise ValueError("Некорректная область сканирования.")
    center,half=scan_footprint(calibration)
    low=np.maximum(0,center-half)
    high=np.minimum(area_mm,np.asarray(area_mm)+center+half)
    if np.any(high-low<1):
        raise ValueError("Камера не видит рабочую область. Проверьте смещение и калибровку.")
    return tuple(map(float,(*low,*high)))


def fit_scan_dpi(area_mm, requested):
    """Fit the mosaic memory budget before motion, with the resulting DPI visible."""
    if (len(area_mm)!=2 or not all(math.isfinite(v) and 1<=v<=3000 for v in area_mm) or
            not math.isfinite(requested) or not 50<=requested<=600):
        raise ValueError("Некорректная область или DPI сканирования.")
    minimum=max(50,math.ceil(16*25.4/min(area_mm)))
    maximum=min(600,math.floor(25.4*math.sqrt(MAX_SCAN_PIXELS/(area_mm[0]*area_mm[1]))))
    if maximum<minimum:
        raise ValueError("Область слишком большая для сборки в памяти. Уменьшите область пульта.")
    dpi=max(minimum,min(requested,maximum))
    while math.prod(round(v/25.4*dpi) for v in area_mm)>MAX_SCAN_PIXELS:
        dpi-=1
    return dpi


def scan_lines(area_mm, calibration, overlap=.25, *, start=None, region=None):
    if not math.isfinite(overlap) or not .1 <= overlap <= .5:
        raise ValueError("Перекрытие должно быть от 10 до 50%.")
    left,top,right,bottom=scan_bounds(area_mm,calibration)
    if region is not None:
        x1, y1, x2, y2 = region
        left, top, right, bottom = max(left, x1), max(top, y1), min(right, x2), min(bottom, y2)
        if right - left < 1 or bottom - top < 1:
            raise ValueError("Лист вне поля камеры в пределах рабочего хода.")
    center,half=scan_footprint(calibration)
    def centers(extent, radius):
        if radius * 2 >= extent:
            return [extent / 2]
        count = int(math.ceil((extent - radius * 2) / (radius * 2 * (1 - overlap)))) + 1
        if count > MAX_SCAN_TILES:
            raise ValueError("Слишком много кадров. Проверьте калибровку и область.")
        return np.linspace(radius, extent - radius, count).tolist()
    xs = list(dict.fromkeys(float(np.clip(x + left - center[0], 0, area_mm[0]))
                           for x in centers(right - left, half[0])))
    ys = list(dict.fromkeys(float(np.clip(y + top - center[1], 0, area_mm[1]))
                           for y in centers(bottom - top, half[1])))
    if len(xs) * len(ys) > MAX_SCAN_TILES:
        raise ValueError(f"Слишком много кадров. Максимум за проход — {MAX_SCAN_TILES}.")
    def sweep(fast, slow, columns):
        return [tuple((b, a) if columns else (a, b)
                      for a in (fast if index % 2 == 0 else reversed(fast)))
                for index, b in enumerate(slow)]

    def distance(lines):
        entry = math.dist(start, lines[0][0]) if start is not None else 0
        return (entry + sum(math.dist(line[0], line[-1]) for line in lines) +
                sum(math.dist(a[-1], b[0]) for a, b in zip(lines, lines[1:])))

    routes = (sweep(xs, ys, False), sweep(xs[::-1], ys, False),
              sweep(ys, xs, True), sweep(ys[::-1], xs, True))
    return min((order for route in routes for order in
                (route, [line[::-1] for line in reversed(route)])), key=distance)


def scan_plan(area_mm, calibration, overlap=.25, *, start=None):
    return [point for line in scan_lines(area_mm, calibration, overlap, start=start) for point in line]


def _field_terms(points, center, half):
    x, y = ((np.asarray(points) - center) / half).T
    return np.column_stack((x, y, x*x, x*y, y*y, x*x*x, x*x*y, x*y*y, y*y*y))


def _overlap_matches(tiles, calibration, positions, span, paper, for_field):
    w, h = calibration.resolution
    ratio = min(1., 720 / max(w, h))
    size = (max(16, round(w * ratio)), max(16, round(h * ratio)))
    pixel_scale = np.array([w, h]) / size
    detector = cv2.SIFT_create(nfeatures=1300 if for_field else 1200, contrastThreshold=.015)
    kernel = np.ones((5, 5), np.uint8)
    if paper is not None:
        paper = ordered_quad(paper)
        edges = np.roll(paper, -1, axis=0) - paper
        inward = np.column_stack((-edges[:, 1], edges[:, 0])) / np.linalg.norm(edges, axis=1)[:, None]
        boundary = (paper * inward).sum(axis=1) + 1.
    features = []
    for (tile, _), position in zip(tiles, positions):
        gray = cv2.cvtColor(calibration.undistort(tile_image(tile)), cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
        mask = cv2.erode(cv2.inRange(gray, 30, 248), kernel)
        keys, descriptions = detector.detectAndCompute(gray, mask)
        local = calibration.local_points(np.asarray([key.pt for key in keys]) * pixel_scale) if keys else None
        inside = ((local + position) @ inward.T > boundary).all(axis=1) if keys and paper is not None else None
        features.append((local, descriptions, inside))

    matcher = cv2.BFMatcher()
    ratio_limit, minimum, cluster_minimum = (.70, 7, 6) if for_field else (.72, 5, 5)
    for i, (left, first, inside) in enumerate(features):
        if first is None:
            continue
        for j in range(i + 1, len(tiles)):
            right, second, _ = features[j]
            predicted = positions[j] - positions[i]
            if second is None or len(second) < 2 or np.any(np.abs(predicted) > span * .88):
                continue
            matches = [best for best, next_best in matcher.knnMatch(first, second, k=2)
                       if best.distance < ratio_limit * next_best.distance]
            if len(matches) < minimum:
                continue
            a = np.asarray([left[match.queryIdx] for match in matches])
            b = np.asarray([right[match.trainIdx] for match in matches])
            error = a - b - predicted
            plausible = np.linalg.norm(error, axis=1) < 5.
            if inside is not None:
                plausible &= inside[[match.queryIdx for match in matches]]
            a, b, error = a[plausible], b[plausible], error[plausible]
            if len(error) < minimum:
                continue
            neighbors = np.linalg.norm(error[:, None] - error[None, :], axis=2) < .7
            group = neighbors[neighbors.sum(axis=1).argmax()]
            if group.sum() < max(cluster_minimum, len(error) * .51):
                continue
            if not for_field and min(np.ptp(a[group], axis=0)) < 1.6:
                continue
            # Retain the nearby spread for lens fitting, where a constant shift
            # is insufficient, while discarding matches to repeated letters.
            near = np.linalg.norm(error - np.median(error[group], axis=0), axis=1) < 1.9
            yield i, j, a[near], b[near], group.sum() / 5.


def _translation_adjustment(matches, positions, *, stationary=False):
    matrix = np.eye(len(positions)) * .2
    rhs = np.zeros_like(positions)
    for i, j, a, b, support in matches:
        if min(np.ptp(a, axis=0)) < 1.6:
            continue
        weight = min(9., support)
        shift = np.median(a - b, axis=0) - (positions[j] - positions[i])
        matrix[i, i] += weight
        matrix[j, j] += weight
        matrix[i, j] -= weight
        matrix[j, i] -= weight
        rhs[i] -= shift * weight
        rhs[j] += shift * weight
    adjustment = np.linalg.solve(matrix, rhs)
    # The transverse coordinate stays nearly constant on a straight pass.
    if not stationary:
        bands = np.rint(positions * 10).astype(int)
        axis = min(range(2), key=lambda index: np.unique(bands[:, index]).size)
        for band in np.unique(bands[:, axis]):
            group = (bands[:, axis] == band) & (np.diag(matrix) > .21)
            along = positions[group, 1 - axis]
            if len(along) >= 4 and np.ptp(along) >= 15:
                slope, offset = np.polyfit(along, adjustment[group, axis], 1)
                adjustment[group, axis] = .25 * adjustment[group, axis] + .75 * (slope * along + offset)
    adjustment *= np.minimum(1., 3.5 / np.maximum(.001, np.linalg.norm(adjustment, axis=1)))[:, None]
    return adjustment


def _fit_overlap_offsets(field, first, second, target, weights, count):
    """Solve the shared field and frame offsets from the same robust residuals."""
    terms = field.shape[1]
    prior = np.r_[np.full(terms, 20.), np.full(count, 1.5)]
    weight = weights
    for _ in range(5):
        normal = np.diag(prior)
        weighted_field = field * weight[:, None]
        normal[:terms, :terms] += field.T @ weighted_field
        pair_matrix = normal[terms:, terms:]
        np.add.at(pair_matrix, (first, first), weight)
        np.add.at(pair_matrix, (second, second), weight)
        np.add.at(pair_matrix, (first, second), -weight)
        np.add.at(pair_matrix, (second, first), -weight)
        coupling = normal[terms:, :terms]
        np.add.at(coupling, first, weighted_field)
        np.add.at(coupling, second, -weighted_field)
        normal[:terms, terms:] = coupling.T

        weighted_target = target * weight[:, None]
        rhs = np.zeros((terms + count, 2))
        rhs[:terms] = field.T @ weighted_target
        np.add.at(rhs[terms:], first, weighted_target)
        np.add.at(rhs[terms:], second, -weighted_target)
        solution = np.linalg.solve(normal, rhs)
        coefficients, offsets = solution[:terms], solution[terms:]
        residual = field @ coefficients + offsets[first] - offsets[second] - target
        weight = weights * np.minimum(1., .17 / np.maximum(.001, np.linalg.norm(residual, axis=1)))
    return coefficients, offsets


def _shared_field_fit(matches, positions, center, half):
    """Fit one smooth camera transform and check it on separate frame pairs."""
    if len(matches) < 24:
        return None
    n = len(positions)
    if len({index for row in matches for index in row[:2]}) < max(8, n // 2):
        return None
    count = sum(min(128, len(row[2])) for row in matches)
    design = np.empty((count, 9))
    target = np.empty((count, 2))
    first = np.empty(count, dtype=int)
    second = np.empty(count, dtype=int)
    weights = np.empty(count)
    held_out = np.zeros(count, dtype=bool)
    start = 0
    for k, (i, j, a, b, _) in enumerate(matches):
        if len(a) > 128:
            subset = np.linspace(0, len(a) - 1, 128, dtype=int)
            a, b = a[subset], b[subset]
        rows = slice(start, start + len(a))
        design[rows] = _field_terms(a, center, half) - _field_terms(b, center, half)
        first[rows], second[rows] = i, j
        weights[rows] = min(1., 20 / len(a))
        target[rows] = positions[j] - positions[i] - (a - b)
        held_out[rows] = k % 7 == 0
        start += len(a)

    train = ~held_out
    train_samples = (first[train], second[train], target[train], weights[train], n)
    _, rigid = _fit_overlap_offsets(design[train, :0], *train_samples)
    shared, offsets = _fit_overlap_offsets(design[train], *train_samples)
    i, j = first[held_out], second[held_out]
    before = np.linalg.norm(rigid[i] - rigid[j] - target[held_out], axis=1)
    after = np.linalg.norm(design[held_out] @ shared + offsets[i] - offsets[j] - target[held_out], axis=1)
    if np.median(after) > .90 * np.median(before) or np.quantile(after, .85) > .95 * np.quantile(before, .85):
        return None
    coefficients, offsets = _fit_overlap_offsets(design, first, second, target, weights, n)
    if np.max(np.linalg.norm(offsets, axis=1)) > 5.:
        return None
    grid = np.stack(np.meshgrid(*[np.linspace(-1., 1., 11)] * 2), axis=-1).reshape(-1, 2) * half + center
    displacement = _field_terms(grid, center, half) @ coefficients
    if np.max(np.linalg.norm(displacement, axis=1)) > min(4., min(half) * .24):
        return None
    field = (grid + displacement).reshape(11, 11, 2)
    jac_x, jac_y = np.diff(field, axis=1)[:-1], np.diff(field, axis=0)[:, :-1]
    unit = (.2 * half).prod()
    area = jac_x[..., 0] * jac_y[..., 1] - jac_x[..., 1] * jac_y[..., 0]
    if (area < .65 * unit).any() or (area > 1.4 * unit).any():
        return None
    return coefficients, offsets


def _field_remap(calibration, coefficients, center, half):
    w, h = calibration.resolution
    inverse = np.linalg.inv(calibration.pixel_to_local)
    x, y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    pixels = np.column_stack((x.ravel(), y.ravel()))
    target = calibration.local_points(pixels)
    corrected = target.copy()
    # Invert the small smooth displacement in local coordinates.
    for _ in range(5):
        corrected = target - _field_terms(corrected, center, half) @ coefficients
    source = transform_points(corrected, inverse).reshape(h, w, 2).astype(np.float32)
    valid = ((source[..., 0] >= 0) & (source[..., 0] <= w - 1) &
             (source[..., 1] >= 0) & (source[..., 1] <= h - 1))
    return cv2.convertMaps(source, None, cv2.CV_16SC2), valid


def _level_camera_plane(tiles, calibration, paper):
    """Estimate a common affine correction from independently seen paper edges."""
    from camera_border import visible_edges

    center, half = scan_footprint(calibration)
    segments = np.roll(paper, -1, axis=0) - paper
    lengths = np.linalg.norm(segments, axis=1)
    tangent = segments / lengths[:, None]
    normals = np.column_stack((-tangent[:, 1], tangent[:, 0]))
    rows, errors, checks, sides = [], [], [], []
    stride = max(1, len(tiles) // 65)
    for frame_index in range(0, len(tiles), stride):
        tile, position = tiles[frame_index]
        delta = np.asarray(position) + center - paper
        nearby = [side for side in range(4)
                  if abs(delta[side] @ normals[side]) < half @ abs(normals[side]) + 3
                  and -half.max() <= delta[side] @ tangent[side] <= lengths[side] + half.max()]
        if not nearby:
            continue
        candidates = visible_edges(tile_image(tile), calibration, position)
        for side in nearby:
            normal = normals[side]
            edge = min((item for item in candidates if item.inward @ normal > .96 and
                        abs((item.point - paper[side]) @ normal) <= 5),
                       key=lambda item: abs((item.point - paper[side]) @ normal),
                       default=None)
            if edge is None:
                continue
            for point in (edge.ends[0], edge.point, edge.ends[1]):
                local = point - position - center
                row = np.zeros(8)
                row[:4] = np.outer(normal, local).ravel()
                row[4 + side] = 1.
                rows.append(row)
                errors.append(float((point - paper[side]) @ normal))
                checks.append(frame_index // stride % 5 == 0)
                sides.append(side)
    if len(rows) < 48 or len(set(sides)) < 3 or sum(checks) < 12:
        return calibration
    design, error, held_out, side = map(np.asarray, (rows, errors, checks, sides))
    train = ~held_out
    baseline = np.array([np.median(error[train & (side == k)]) if np.any(train & (side == k)) else 0.
                         for k in range(4)])
    a, b = design[train], error[train]
    weights = np.ones(len(a))
    reg = np.diag((24., 24., 24., 24., .01, .01, .01, .01))
    for _ in range(4):
        coefficients = np.linalg.solve(a.T @ (a * weights[:, None]) + reg, -(a.T @ (weights * b)))
        weights = np.minimum(1., .48 / np.maximum(.001, np.abs(a @ coefficients + b)))
    distortion = coefficients[:4].reshape(2, 2)
    before = np.abs(error[held_out] - baseline[side[held_out]])
    after = np.abs(design[held_out] @ coefficients + error[held_out])
    if (np.linalg.norm(distortion, ord=2) > .09 or
            np.quantile(after, .75) > .86 * np.quantile(before, .75)):
        return calibration
    transform = np.eye(3)
    transform[:2, :2] += distortion
    transform[:2, 2] = -(distortion @ center)
    return replace(calibration, pixel_to_local=transform @ calibration.pixel_to_local)


def _camera_perspective(matches, center, half):
    """Fit camera tilt from how displacement varies across each overlapping pair."""
    pairs = [(a - center, b - center) for _, _, a, b, _ in matches if len(a) >= 7]
    if len(pairs) < 6:
        return None

    def fit(groups):
        samples, residuals = [], []
        for a, b in groups:
            field = a[:, :, None] * a[:, None, :] - b[:, :, None] * b[:, None, :]
            error = b - a
            # Subtract the pair's translation. The remaining variation across
            # the field is observable even if the reported pose is slightly off.
            samples.append((field - np.median(field, axis=0)).reshape(-1, 2))
            residuals.append((error - np.median(error, axis=0)).ravel())
        matrix, target = np.concatenate(samples), np.concatenate(residuals)
        if np.linalg.cond(matrix) > 30:
            return None
        weights = np.ones_like(target)
        for _ in range(5):
            estimate = np.linalg.lstsq(matrix * weights[:, None], target * weights, rcond=None)[0]
            weights = np.sqrt(np.minimum(1., .17 / np.maximum(.001, abs(matrix @ estimate - target))))
        return estimate if np.abs(estimate) @ half <= .14 else None

    def score(groups, estimate):
        errors = []
        for a, b in groups:
            difference = a / (1 - a @ estimate)[:, None] - b / (1 - b @ estimate)[:, None]
            errors.extend(np.linalg.norm(difference - np.median(difference, axis=0), axis=1))
        return float(np.quantile(errors, .75))

    trained = fit([pair for i, pair in enumerate(pairs) if i % 4 != 0])
    held_out = pairs[::4]
    before = score(held_out, np.zeros(2))
    if trained is None or before < .10 or score(held_out, trained) > .84 * before:
        return None
    estimate = fit(pairs)
    if estimate is None:
        return None
    shift = np.eye(3)
    shift[:2, 2] = center
    perspective = np.eye(3)
    perspective[2, :2] = -estimate
    return shift @ perspective @ np.linalg.inv(shift)


def refine_mosaic_placement(tiles, calibration, paper=None, *, stationary=False, correct_perspective=False):
    positions = np.asarray([position for _, position in tiles], dtype=float)
    w, h = calibration.resolution
    corners = calibration.local_points([[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1]])
    center, span = corners.mean(axis=0), np.ptp(corners, axis=0)
    for_field = len(tiles) >= 12 and calibration.camera_matrix is None
    matches = list(_overlap_matches(tiles, calibration, positions, span, paper, for_field))
    perspective = _camera_perspective(matches, center, span / 2) if correct_perspective else None
    if perspective is not None:
        calibration = replace(calibration, pixel_to_local=perspective @ calibration.pixel_to_local)
        matches = [(i, j, transform_points(a, perspective), transform_points(b, perspective), support)
                   for i, j, a, b, support in matches]
        corners = transform_points(corners, perspective)
        center, span = corners.mean(axis=0), np.ptp(corners, axis=0)
    shared = (_shared_field_fit(matches, positions, center, span / 2)
              if for_field else None)
    if shared is None:
        adjustment = _translation_adjustment(matches, positions, stationary=stationary)
        return calibration, positions + adjustment, None, None
    coefficients, adjustment = shared
    maps, valid = _field_remap(calibration, coefficients.astype(np.float32), center, span / 2)
    return calibration, positions + adjustment, maps, valid


def assemble_mosaic(tiles, calibration, area_mm, dpi=300, *, return_mask=False, max_size=None, align=False,
                    stationary=False, paper_hint=None):
    if not tiles or len(tiles) > MAX_SCAN_TILES or not 50 <= dpi <= 600 or not all(math.isfinite(v) and 1 <= v <= 3000 for v in area_mm):
        raise ValueError("Некорректная мозаика, размер или DPI.")
    width, height = [round(v / 25.4 * dpi) for v in area_mm]
    if max_size is not None:
        factor = min(1., max_size[0] / max(1, width), max_size[1] / max(1, height))
        width, height = round(width * factor), round(height * factor)
    if width * height > MAX_SCAN_PIXELS or min(width, height) < 16:
        raise ValueError("Размер мозаики должен быть от 16 пикселей по стороне и не больше 15 Мп.")
    total = np.zeros((height, width, 3), np.float32)
    weights = np.zeros((height, width), np.float32)
    if not all(len(position) == 2 and all(math.isfinite(v) for v in position) for _, position in tiles):
        raise ValueError("Некорректная позиция кадра.")
    refine = align and calibration.approximate and len(tiles) >= 2
    preserve_ink = stationary or paper_hint is not None
    maps = valid = None
    if refine:
        paper = ordered_quad(paper_hint) if paper_hint is not None else None
        if paper is None and len(tiles) >= 12 and calibration.camera_matrix is None:
            try:
                # The unaligned preview can split bright paper into thin stripes.
                # A normal merge first gives the stationary pass a usable page
                # outline for matching ink instead of reflections at its edges.
                preview, _, coverage = assemble_mosaic(tiles, calibration, area_mm, dpi,
                    return_mask=True, max_size=(1704, 1704) if stationary else (960, 960),
                    align=stationary)
                paper = detect_paper(preview, coverage) * (np.asarray(area_mm) / (np.asarray(preview.shape[:2][::-1]) - 1))
            except ValueError:
                pass
        if paper is not None:
            calibration = _level_camera_plane(tiles, calibration, paper)
        calibration, positions, maps, valid = refine_mosaic_placement(
            tiles, calibration, paper, stationary=stationary, correct_perspective=preserve_ink)
    else:
        positions = [position for _, position in tiles]
    if refine:
        detail = np.zeros_like(total)
        if not preserve_ink:
            blended_detail = np.zeros_like(total)
        preferred = np.zeros_like(weights)
    for (image, _), position in zip(tiles, positions):
        image = calibration.undistort(tile_image(image))
        if maps is not None:
            image = cv2.remap(image, *maps, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        sx, sy = (width - 1) / area_mm[0], (height - 1) / area_mm[1]
        placement = np.eye(3)
        placement[:2, 2] = position
        matrix = np.diag([sx, sy, 1.]) @ placement @ calibration.pixel_to_local
        ih, iw = image.shape[:2]
        edge_x = np.minimum(np.arange(iw) + 1, iw - np.arange(iw)) / max(1, iw / 10)
        edge_y = np.minimum(np.arange(ih) + 1, ih - np.arange(ih)) / max(1, ih / 10)
        mask = np.minimum(np.minimum(edge_y[:, None], edge_x[None, :]), 1).astype(np.float32)
        if valid is not None:
            mask *= valid
        if refine:
            # Keep the more central view in overlaps to reduce faint doubled strokes.
            cx = np.cos(np.linspace(-math.pi / 2, math.pi / 2, iw))
            cy = np.cos(np.linspace(-math.pi / 2, math.pi / 2, ih))
            mask *= .12 + .88 * (cy[:, None] * cx[None, :]) ** 2
        footprint = transform_points([[-1,-1], [iw,-1], [iw,ih], [-1,ih]], matrix)
        x0, y0 = np.maximum(np.floor(footprint.min(axis=0)).astype(int), 0)
        x1, y1 = np.minimum(np.ceil(footprint.max(axis=0)).astype(int) + 1, (width, height))
        if x1 <= x0 or y1 <= y0:
            continue
        local = np.array([[1, 0, -x0], [0, 1, -y0], [0, 0, 1]]) @ matrix
        size = int(x1 - x0), int(y1 - y0)
        pixels = image.astype(np.float32)
        base = pixels
        weight = cv2.warpPerspective(mask, local, size)
        if refine:
            # Mix illumination between overlapping photos, while keeping pen
            # strokes from a single view so a small mismatch does not double them.
            scale = math.sqrt(abs(np.linalg.det(local[:2, :2])))
            sigma = min(24., 2.4 / max(.1, scale))
            base = cv2.GaussianBlur(image, (0, 0), sigma).astype(np.float32)
            region = np.s_[y0:y1, x0:x1]
            best = weight > preferred[region]
            texture = cv2.warpPerspective((pixels - base) * mask[:, :, None], local, size)
            if not preserve_ink:
                blended_detail[region] += texture
            detail[region][best] = texture[best] / np.maximum(weight[best, None], .00001)
            preferred[region][best] = weight[best]
        warped = cv2.warpPerspective(base * mask[:, :, None], local, size)
        total[y0:y1, x0:x1] += warped
        weights[y0:y1, x0:x1] += weight
    threshold = .00001 if refine else .001
    covered = weights > threshold
    coverage = float(np.mean(covered))
    composite = total / np.maximum(weights[:, :, None], threshold)
    if refine and preserve_ink:
        # Blend the lighting, but take sharp ink from one aligned view.
        composite += detail
    elif refine:
        # Feather strong borders but keep small marks from the more central photo.
        gray = cv2.cvtColor(composite, cv2.COLOR_BGR2GRAY)
        dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, scale=.125)
        dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, scale=.125)
        edge = np.clip((cv2.magnitude(dx, dy) - 5.) / 10., 0, 1)
        edge = cv2.dilate(edge, np.ones((5, 5), np.uint8))[:, :, None]
        composite += (1 - edge) * detail + edge * blended_detail / np.maximum(weights[:, :, None], threshold)
    result = np.uint8(np.clip(composite, 0, 255))
    result[~covered] = (220, 0, 220)  # Missing pixels are never silently turned into white paper.
    return (result,coverage,covered) if return_mask else (result,coverage)


def load_tiles(path):
    """Offline input is strictly confined to files beside its manifest."""
    from camera_client import decode_image, MAX_FRAME_BYTES
    from geometry import Sheet
    path = Path(path).resolve()
    if path.stat().st_size > 200_000:
        raise ValueError("Слишком большое описание прохода.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"format", "version", "area_mm", "tiles"} or data['format'] != 'plotter-scan-tiles' or data['version'] != 1:
        raise ValueError("Некорректное описание прохода.")
    area = data['area_mm']
    if not isinstance(area, list) or len(area) != 2 or any(type(v) not in (float, int) for v in area):
        raise ValueError("Некорректный размер прохода.")
    Sheet(*area)
    calibration = PlanarCalibration.load(path.parent / 'calibration.camera.json')
    records = data['tiles']
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_SCAN_TILES:
        raise ValueError(f"В проходе должно быть от 1 до {MAX_SCAN_TILES} кадров.")
    tiles = []
    for item in records:
        if not isinstance(item, dict) or set(item) != {'file', 'pen_position_mm'} or not isinstance(item['file'], str):
            raise ValueError("Некорректный кадр прохода.")
        name = item['file']
        if Path(name).name != name or any(character in name for character in ('/', '\\', ':')):
            raise ValueError("Путь кадра должен быть только именем файла.")
        source = (path.parent / name).resolve()
        if source.parent != path.parent or source.stat().st_size > MAX_FRAME_BYTES:
            raise ValueError("Файл кадра вне папки или больше 8 МБ.")
        position = item['pen_position_mm']
        if not isinstance(position, list) or len(position) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) for v in position):
            raise ValueError("Некорректная позиция кадра.")
        image = decode_image(source.read_bytes())
        calibration.check(image)
        tiles.append((source, tuple(position)))
    return tiles, calibration, tuple(area)
