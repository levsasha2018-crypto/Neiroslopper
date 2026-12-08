"""A scanned page and its placement behind the editable pen paths."""
from base64 import b64decode, b64encode
from dataclasses import dataclass
from functools import cached_property, lru_cache
from io import BytesIO
import json


@dataclass(frozen=True)
class ScannedSheet:
    jpeg: bytes
    dimensions_mm: tuple
    corners_mm: tuple
    placement: tuple | None

    @classmethod
    def fitted(cls, jpeg, dimensions, sheet):
        scale = min(sheet.width / dimensions[0], sheet.height / dimensions[1])
        width, height = (side * scale for side in dimensions)
        x, y = (sheet.width - width) / 2, (sheet.height - height) / 2
        corners = ((x, y), (x + width, y), (x + width, y + height), (x, y + height))
        return cls(jpeg, tuple(dimensions), corners, None)

    def save_draft(self, path):
        from editor_project import atomic_json

        atomic_json(path, {"version": 1, "dimensions_mm": self.dimensions_mm,
                           "jpeg": b64encode(self.jpeg).decode("ascii")})

    @classmethod
    def load_draft(cls, path):
        from geometry import Sheet

        if path.stat().st_size > 6_000_000:
            raise ValueError("Сохранённый скан слишком велик.")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != 1:
            raise ValueError("Неизвестный формат сохранённого скана.")
        dimensions = tuple(data["dimensions_mm"])
        scan = cls.fitted(b64decode(data["jpeg"], validate=True), dimensions, Sheet(*dimensions))
        if not 2 <= min(scan.image_size_px) <= max(scan.image_size_px) <= 1920:
            raise ValueError("Некорректный размер фото листа.")
        return scan

    @cached_property
    def image_size_px(self):
        from PIL import Image

        with Image.open(BytesIO(self.jpeg)) as image:
            return image.size

    @cached_property
    def image_to_editor_mm(self):
        import cv2
        import numpy as np

        width, height = self.image_size_px
        source = np.float32(((0, 0), (width - 1, 0), (width - 1, height - 1), (0, height - 1)))
        return tuple(map(tuple, cv2.getPerspectiveTransform(source, np.float32(self.corners_mm))))

    @cached_property
    def image_to_machine_mm(self):
        if self.placement is None or self.placement[-1] is None:
            return None
        import numpy as np

        axes = self.placement[-2]
        _, origin = self.placement[-1]
        change = np.eye(3)
        change[:2, :2] = np.asarray([axes.machine((1, 0)), axes.machine((0, 1))]).T
        change[:2, 2] = origin
        return tuple(map(tuple, change @ self.image_to_editor_mm))

    def context(self):
        result = {"dimensions_mm": self.dimensions_mm, "image_corners_in_editor_mm": self.corners_mm,
                  "image_size_px": self.image_size_px, "image_to_editor_mm": self.image_to_editor_mm,
                  "registered_for_plotting": self.placement is not None}
        if self.image_to_machine_mm is not None:
            result["image_to_machine_mm"] = self.image_to_machine_mm
        return result

    def point_coordinates(self, point):
        import numpy as np

        if (not isinstance(point, (list, tuple)) or len(point) != 2 or
                any(type(value) not in (int, float) or not 0 <= value <= size - 1
                    for value, size in zip(point, self.image_size_px))):
            raise ValueError("Координаты точки должны быть внутри приложенного скана.")
        editor = self.map_image_paths(((point,),))[0][0]
        matrix = self.image_to_machine_mm
        if matrix is None:
            return editor, None
        x, y, w = np.asarray(matrix) @ (*point, 1)
        return editor, (x / w, y / w)

    def map_image_paths(self, paths):
        import cv2
        import numpy as np

        transform = np.asarray(self.image_to_editor_mm)
        return [[(float(x), float(y)) for x, y in cv2.perspectiveTransform(
            np.asarray(path, dtype=np.float64)[None], transform)[0]] for path in paths]

    def check_paths(self, paths, placement):
        import cv2
        import numpy as np

        if self.placement is None or self.placement != placement:
            raise ValueError("Для нанесения на этот скан заново привяжите лист и передайте его из камеры.")
        outline = np.float32(self.corners_mm)
        if any(cv2.pointPolygonTest(outline, tuple(point), True) < -.001 for path in paths for point in path):
            raise ValueError("Штрихи выходят за край снятого листа.")


@lru_cache(maxsize=3)
def _render(scan, pixels, scale):
    import cv2
    import numpy as np
    from PIL import Image

    image = cv2.imdecode(np.frombuffer(scan.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    transform = np.diag((scale, scale, 1)) @ np.asarray(scan.image_to_editor_mm)
    projected = cv2.warpPerspective(image, transform, pixels,
                                    borderValue=(255, 255, 255))
    return Image.fromarray(cv2.cvtColor(projected, cv2.COLOR_BGR2RGB))


def paint_scan(canvas, scan, left, top, width, height, scale):
    canvas.scan_photo = None
    if scan is None or scale <= 0:
        return
    from PIL import ImageTk

    pixels = max(1, round(width * scale)), max(1, round(height * scale))
    canvas.scan_photo = ImageTk.PhotoImage(_render(scan, pixels, scale), master=canvas)
    canvas.create_image(left, top, anchor="nw", image=canvas.scan_photo)
