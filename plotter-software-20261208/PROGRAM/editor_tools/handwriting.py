"""Lay out Neiroslopper pen strokes on a sheet in millimetres."""
from __future__ import annotations

from functools import lru_cache
import gzip
import json
from pathlib import Path
import random
import re
from threading import Lock
import unicodedata

from geometry import flatten_svg_curve
from svgelements import Matrix, Move, Path as SvgPath

from .text_block import number
from .text_paths import MAX_CHARACTERS, MAX_LINES, MAX_POINTS, _FONT
from .neiroslopper726.punctuation import SUPPORTED as NATIVE_PUNCTUATION

FONT_VERSION = "7.2.6"
LEGACY_FONT_VERSION = "legacy"
_NATIVE_ALPHABET = frozenset("абвгдеёжзийклмнопрстуфхцчшщъыьэюя") | NATIVE_PUNCTUATION
_NATIVE_RUNS = re.compile(f"[{re.escape(''.join(sorted(_NATIVE_ALPHABET)))}]+|.")
_NATIVE_LOCK = Lock()


@lru_cache(maxsize=1)
def _legacy_font():
    with gzip.open(Path(__file__).with_suffix(".json.gz"), "rt", encoding="utf-8") as stream:
        return json.load(stream)


@lru_cache(maxsize=256)
def _legacy_ink(key, variant, height):
    font = _legacy_font()
    table = font["glyphs"] if len(key) == 1 else font["ligatures"]
    if key not in table:
        return _printed_ink(key, height)

    advance, (a, b, c, d, tx, ty), curves = table[key][variant]
    scale = height / font["x_height"]
    matrix = Matrix(a * scale, -b * scale, c * scale, -d * scale, tx * scale, -ty * scale)
    strokes = []
    for curve in curves:
        path = SvgPath(curve)
        path *= matrix
        path.reify()
        points = []
        for segment in path:
            if isinstance(segment, Move):
                if len(points) > 1:
                    strokes.append(tuple(points))
                points = [(float(segment.end.x), float(segment.end.y))]
            else:
                points.extend(flatten_svg_curve(segment, lambda p: (float(p.x), float(p.y)), 0.025, 1.0))
        if len(points) > 1:
            strokes.append(tuple(points))
    return advance * scale, tuple(strokes)


def _printed_ink(key, height):
    glyph = _FONT[key]
    cap_height = height / 0.7
    return glyph.advance * cap_height, tuple(
        tuple((x * cap_height, (y - 1) * cap_height) for x, y in stroke)
        for stroke in glyph.strokes
    )


def _legacy_word(word, height, spacing, rng):
    font = _legacy_font()
    offset = 0.0
    paths = []
    index = 0
    while index < len(word):
        pair = word[index:index + 2]
        key = pair if pair in font["ligatures"] else word[index]
        variants = font["ligatures"].get(key) if len(key) == 2 else font["glyphs"].get(key)
        advance, strokes = _legacy_ink(key, rng.randrange(len(variants)) if variants else 0, height)
        paths.extend(tuple((x + offset, y) for x, y in stroke) for stroke in strokes)
        offset += advance + spacing
        index += len(key)
    left = min(x for stroke in paths for x, _ in stroke)
    right = max(x for stroke in paths for x, _ in stroke)
    return paths, offset, left, right


@lru_cache(maxsize=1)
def _native_font():
    asset = Path(__file__).with_name("neiroslopper726") / "Neiroslopper_Handwriting_strokes.json.gz"
    with gzip.open(asset, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def _simplify_stroke(stroke, tolerance):
    import numpy as np

    points = np.asarray(stroke, dtype=float)
    last = len(points) - 1
    # Keep the ink bounds and endpoints, including those of a closed stroke.
    stops = sorted({0, last, *points.argmin(axis=0), *points.argmax(axis=0)})
    keep = set(stops)
    segments = list(zip(stops, stops[1:]))
    while segments:
        begin, end = segments.pop()
        if end - begin < 2:
            continue
        span = points[end] - points[begin]
        delta = points[begin + 1:end] - points[begin]
        length_sq = span @ span
        if length_sq:
            position = np.clip((delta @ span) / length_sq, 0, 1)
            delta -= position[:, None] * span
        distances_sq = np.einsum("ij,ij->i", delta, delta)
        index = int(distances_sq.argmax())
        if distances_sq[index] > tolerance ** 2:
            split = begin + index + 1
            keep.add(split)
            segments.extend(((begin, split), (split, end)))
    return tuple(map(tuple, points[sorted(keep)].tolist()))


@lru_cache(maxsize=128)
def _native_ink(run, height, spacing):
    try:
        from .neiroslopper726 import Neiroslopper_Handwriting_render as renderer

        # The source engine maintains a shared bank of glyph joins and traces.
        with _NATIVE_LOCK:
            try:
                font = _native_font()
                paths = renderer.stroke_paths(run, font, seed=0)
            finally:
                renderer.SOURCE_CHAIN_TRACE.clear()
                renderer.OVERLAP_TRACE.clear()
    except ModuleNotFoundError as exc:
        if exc.name not in {"numpy", "scipy", "scipy.signal", "scipy.spatial"}:
            raise
        raise ValueError("Для рукописи 7.2.6 запустите INSTALL_FULL.cmd.") from exc

    # Use the same physical lowercase height as the source renderer. Spread
    # joined letters along X when requested, keeping each pen stroke continuous.
    scale = height / font["x_height"]
    right = max(x for path in paths for x, _ in path)
    width = right * scale
    if width:
        scale_x = scale * (1 + (len(run) - 1) * spacing / width)
    else:
        scale_x = scale
    tolerance = min(0.012, height * 0.003)
    strokes = tuple(
        _simplify_stroke([(x * scale_x, y * scale) for x, y in path], tolerance)
        for path in paths if len(path) >= 2
    )
    return right * scale_x, strokes


def _native_word(word, height, spacing, _rng):
    paths = []
    offset = 0.0
    gap = height * (65 / 500)
    for run in _NATIVE_RUNS.findall(word):
        if run[0] in _NATIVE_ALPHABET:
            width, strokes = _native_ink(run, height, spacing)
        else:
            width, strokes = _printed_ink(run, height)
        if paths:
            offset += gap + spacing
        paths.extend(tuple((x + offset, y) for x, y in stroke) for stroke in strokes)
        offset += width
    left = min(x for stroke in paths for x, _ in stroke)
    right = max(x for stroke in paths for x, _ in stroke)
    return paths, max(offset, right), left, right


def handwriting_paths(text, height_mm, spacing_mm=None, *, width_mm=None, block_height_mm=None,
                      font_version=FONT_VERSION):
    """Return deterministic, separate pen strokes in millimetres."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARACTERS:
        raise ValueError(f"Введите непустой текст до {MAX_CHARACTERS} знаков.")
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    if font_version == FONT_VERSION:
        alphabet = _NATIVE_ALPHABET
        word_paths, word_space = _native_word, 470 / 500
        if '"' in text:
            quotes = iter('«»' * text.count('"'))
            text = ''.join(next(quotes) if ch == '"' else ch for ch in text)
    elif font_version == LEGACY_FONT_VERSION:
        alphabet = _legacy_font()["glyphs"]
        word_paths, word_space = _legacy_word, 0.6
    else:
        raise ValueError("Неизвестная версия рукописного шрифта.")
    missing = set(text).difference(alphabet, _FONT, " \n\t")
    if missing:
        raise ValueError("Нет символов для плоттера: " + ", ".join(map(repr, sorted(missing)[:8])))
    height = number(height_mm, 1, 100, "Высота строчных, мм")
    spacing = 0 if spacing_mm is None else number(spacing_mm, 0, 100, "Интервал, мм")
    if width_mm is not None or block_height_mm is not None:
        width_mm = number(width_mm, 1, 3000, "Ширина блока, мм")
        block_height_mm = number(block_height_mm, 1, 3000, "Высота блока, мм")

    # The same source text always opens with the same variants and stroke order.
    rng = random.Random(text)
    space = word_space * height + spacing
    out = []
    row = 0
    point_count = 0
    for paragraph in text.split("\n"):
        offset = 0.0
        line_has_ink = False
        for token in re.findall(r"[^ \t]+|[ \t]+", paragraph):
            if not token.strip():
                offset += (token.count(" ") + 4 * token.count("\t")) * space
                continue
            strokes, advance, left, right = word_paths(token, height, spacing, rng)
            if width_mm is not None:
                if right - min(0.0, left) > width_mm + 1e-8:
                    raise ValueError(f"Слово «{token}» шире блока. Увеличьте ширину или уменьшите высоту строчных.")
                if offset + right > width_mm + 1e-8:
                    if not line_has_ink:
                        raise ValueError("Отступ перед словом не помещается в блок.")
                    row += 1
                    offset = 0.0
            if row >= MAX_LINES:
                raise ValueError(f"В надписи больше {MAX_LINES} строк.")
            baseline = row * height * 3.4
            for stroke in strokes:
                point_count += len(stroke)
                if point_count > MAX_POINTS:
                    raise ValueError(f"В надписи больше {MAX_POINTS:,} точек.".replace(",", " "))
                out.append([(x + offset, y + baseline) for x, y in stroke])
            offset += advance
            line_has_ink = True
        row += 1
        if row > MAX_LINES:
            raise ValueError(f"В надписи больше {MAX_LINES} строк.")

    left = min(x for stroke in out for x, _ in stroke)
    top = min(y for stroke in out for _, y in stroke)
    if block_height_mm is not None:
        used_height = max(max(y for stroke in out for _, y in stroke), (row - 1) * height * 3.4) - top
        if used_height > block_height_mm + 1e-8:
            raise ValueError(f"Надписи нужно {used_height:.1f} мм высоты. Увеличьте блок или уменьшите буквы.")
        left = min(0.0, left)
    return [[(float(x - left), float(y - top)) for x, y in stroke] for stroke in out]

