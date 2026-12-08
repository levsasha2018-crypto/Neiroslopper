"""Camera workspace. Image analysis is read-only; Start scan runs a validated route."""
import json
import math
from pathlib import Path
import queue
import shutil
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from urllib.error import HTTPError

import cv2
import numpy as np
from PIL import Image, ImageTk

from camera_client import (CameraClient, capture, capture_bytes, camera_control, decode_image,
                           read_image, endpoint, xiao_endpoints, discover_xiao, saved_xiao_address, set_xiao_view,
                           VIDEO_HD, VIDEO_FHD)
from camera_video_scan import SCAN_RESOLUTIONS, VideoScan
from camera_vision import (PlanarCalibration, calibrate_plane, calibrate_lens, detect_paper,
    paper_metrics, calibration_residual, rectify_document, clean_document, frame_quality, save_scan, scan_plan, assemble_mosaic,
    StoredTile, tile_image, tile_pixels, covered_quad, scan_bounds, fit_scan_dpi, measured_field_calibration)
from editor_project import atomic_json
from geometry import MAX_SCAN_TILES


R8_CAMERA_FIELD_MM = (63., 34.)
# R8 optics are right of the pen and closer to the front of the machine.
R8_CAMERA_CENTER_MM = (26.34, 16.13)


def scan_pen_notice(context):
    """One scan confirmation must not promise a powered pen stays up in a wait."""
    if context.get('pen_lift_enabled') and context.get('pen_power_raises') is True and context.get('pen_continuous'):
        return "Перо будет удерживаться поднятым во время движения и съёмки. "
    if context.get('pen_lift_enabled') and context.get('pen_power_raises') is True:
        return ("СНИМИТЕ РУЧКУ ИЛИ ЗАКРЕПИТЕ ЕЁ ПОДНЯТОЙ МЕХАНИЧЕСКИ. "
                "Питание поднимает её только на коротких переходах. Во время остановок "
                "на охлаждение и съёмку питание выключается, установленная ручка "
                "опускается и может оставлять точки на документе. ")
    if (context.get('pen_lift_ready') and context.get('pen_lift_enabled') and
            context.get('pen_power_raises') is False):
        return "Пульт отключит соленоид; ручку должен поднимать проверенный возвратный механизм. "
    return "СНИМИТЕ ИЛИ ПОДНИМИТЕ РУЧКУ ВРУЧНУЮ. "


class CameraWindow:
    def __init__(self, parent, get_context, start_scan=None, stop_motion=None, place_sketch=None,
                 connection_file=None, start_offset_calibration=None, start_video_scan=None, use_document=None):
        self.root = tk.Toplevel(parent)
        self.root.title("Камера плоттера — видео и сканирование")
        self.root.geometry("1160x880")
        self.root.minsize(850, 560)
        self.get_context = get_context
        self.start_motion_scan = start_scan
        self.start_video_motion = start_video_scan
        self.video_job = None
        self.boundary_corners = None
        self.boundary_machine = None
        self.start_offset_motion=start_offset_calibration
        self.offset_job=None
        self.offset_context=None
        self.stop_motion = stop_motion
        self.place_sketch = place_sketch
        self.use_document = use_document
        self.document_binding = None
        self.connection_file = Path(connection_file) if connection_file else None
        self.calibration_file=self.connection_file.with_name('camera-calibration.json') if self.connection_file else None
        self.scan_active = False
        self.scan_token = None
        self.scan_preview_client = None
        self.xiao_field_pending = False
        self.scan_events = queue.Queue()
        self.scan_count = 0
        self._scan_previous = None
        self._scan_received = 0
        self.reference_position = None
        self.reference_revision = None
        self.calibration_anchor = None
        self.closed = False
        self.client = None
        self.events = queue.Queue()
        self.token = None
        self.token_camera = False
        self.on_done = None
        self.operation_error = None
        self.busy = False
        self.timer = None
        self.photo = None
        self.dot_marker=None
        self.raw_image = self.image = self.document = self.original_document = None
        self.document_dimensions = None
        self.image_position = None
        self.image_revision = None
        self.calibration = None
        self.document_calibration = None
        self.offline_area = None
        self.lens = None
        self.corners = []
        self.clicking = False
        self.frozen = True
        self.last_sequence = 0
        self.display_transform = None
        self.tiles = []
        self.tile_pixel_count = 0
        self.tile_revision = None
        self.tile_area = None  # Captured data survives a STOP; never a restored machine zero.
        self.tile_origin = (0., 0.)  # Mosaic origin in the current drawing coordinates, if set.
        self.tile_calibration=None
        self.tile_target = None
        self.tile_stationary = False
        self.incomplete_mosaic = False
        self.coverage_mask = None
        self.metric_report = None
        self.white_reference = None
        self.use_white_reference = tk.BooleanVar(value=False)
        self.stream_url = tk.StringVar(value="http://192.168.1.50:81/stream")
        self.capture_url = tk.StringVar(value="http://192.168.1.50/capture")
        self.telemetry_url = tk.StringVar(value="")
        self.saved_camera_host, self.saved_camera_address = saved_xiao_address(self.connection_file)
        self.xiao_host = tk.StringVar(value=self.saved_camera_host)
        if self.connection_file and self.connection_file.exists():
            stream, still, telemetry = xiao_endpoints(self.saved_camera_address or self.saved_camera_host)
            self.stream_url.set(stream)
            self.capture_url.set(still)
            self.telemetry_url.set(telemetry)
        self.width_mm = tk.StringVar(value="210")
        self.height_mm = tk.StringVar(value="297")
        self.ref_width = tk.StringVar(value="63")
        self.ref_height = tk.StringVar(value="34")
        self.offset_x = tk.StringVar(value="0")
        self.offset_y = tk.StringVar(value="0")
        self.dpi = tk.StringVar(value="300")
        self.overlap = tk.StringVar(value="40")
        self.scan_speed = tk.StringVar(value="25")
        self.stationary_scan = tk.BooleanVar(value=False)
        self.scan_resolution = tk.StringVar(value=next(iter(SCAN_RESOLUTIONS)))
        self.mode = tk.StringVar(value="Цветной")
        self.strength = tk.DoubleVar(value=.7)
        self.status = tk.StringVar(value="Камера не подключена. Можно открыть изображение и проверить обработку.")
        self.telemetry = tk.StringVar(value="Телеметрия не подключена; её данные не управляют станком.")
        self.video_stats = tk.StringVar(value="")
        self.video_stats_at = time.monotonic()
        self.calibration_status = tk.StringVar(value="Калибровки нет: размеры в мм автоматически не определяются.")
        self.tile_status = tk.StringVar(value="Снимков прохода: 0. Автоматическое движение не включено.")
        self.load_saved_calibration()
        self.build()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.timer = self.root.after(80, self.pump)

    def build(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Видео, положение листа и скан", font=("Segoe UI", 17, "bold")).pack(anchor="w")
        ttk.Label(outer, text="Анализ фото не меняет ноль и не двигает станок. Автоматический проход "
                  "запускается отдельной кнопкой; ручка должна быть поднята или снята.", wraplength=1100).pack(anchor="w", pady=(4, 8))
        connection = ttk.LabelFrame(outer, text="Камера ESP · подключение только по кнопке", padding=8)
        connection.pack(fill="x")
        for index, (label, variable) in enumerate((("Видео", self.stream_url), ("Фото", self.capture_url),
                                                  ("WebSocket (необязательно)", self.telemetry_url))):
            ttk.Label(connection, text=label).grid(row=index, column=0, sticky="w")
            ttk.Entry(connection, textvariable=variable, width=65).grid(row=index, column=1, sticky="ew", padx=6)
        connection.columnconfigure(1, weight=1)
        ttk.Label(connection, text="XIAO · имя или IP").grid(row=3, column=0, sticky="w")
        ttk.Entry(connection, textvariable=self.xiao_host).grid(row=3, column=1, sticky="ew", padx=6)
        ttk.Button(connection, text="Подключить XIAO", command=self.connect_xiao).grid(row=3, column=2, padx=4)
        ttk.Button(connection, text="Подключить", command=self.connect).grid(row=0, column=2, padx=4)
        ttk.Button(connection, text="Отключить", command=self.disconnect).grid(row=1, column=2, padx=4)
        ttk.Button(connection, text="Видео Full HD", command=lambda: self.set_camera(framesize=VIDEO_FHD)).grid(row=0, column=3, padx=4)
        ttk.Button(connection, text="Зафиксировать свет", command=lambda: self.set_camera(awb=0, aec=0, agc=0)).grid(row=1, column=3, padx=4)
        ttk.Button(connection, text="Автоэкспозиция / ББ", command=lambda: self.set_camera(awb=1, aec=1, agc=1)).grid(row=2, column=3, padx=4)
        ttk.Button(connection, text="Видео 720p", command=lambda: self.set_camera(framesize=VIDEO_HD)).grid(row=3, column=3, padx=4)
        ttk.Button(connection, text="Сфокусироваться", command=lambda: self.set_camera(focus=1)).grid(row=0, column=4, padx=4)
        ttk.Button(connection, text="Фиксировать фокус", command=lambda: self.set_camera(autofocus=0)).grid(row=1, column=4, padx=4)
        ttk.Button(connection, text="Автофокус", command=lambda: self.set_camera(autofocus=1)).grid(row=2, column=4, padx=4)
        ttk.Label(outer, textvariable=self.video_stats).pack(anchor="w", pady=(6, 0))
        ttk.Label(outer, textvariable=self.telemetry, wraplength=1100, font=("Segoe UI", 9)).pack(anchor="w", pady=(0, 4))
        body = ttk.Frame(outer)
        body.pack(fill="both", expand=True)
        tabs = ttk.Notebook(body, width=340)
        tabs.pack(side="left", fill="y", padx=(0, 10))
        scan = self.scroll_tab(tabs, "Документ")
        calibration = self.scroll_tab(tabs, "Калибровка")
        tiles = self.scroll_tab(tabs, "Проходы")
        ttk.Label(scan, text="Разрешение скана").pack(anchor="w", pady=(2, 0))
        ttk.Combobox(scan, textvariable=self.scan_resolution, values=tuple(SCAN_RESOLUTIONS),
                     state="readonly").pack(fill="x", pady=(2, 4))
        ttk.Label(scan, text="Скорость скана, мм/с").pack(anchor="w")
        ttk.Combobox(scan, textvariable=self.scan_speed, values=("18", "25", "30", "40")).pack(fill="x", pady=(2, 4))
        ttk.Checkbutton(scan, text="Съёмка с остановками · microSD", variable=self.stationary_scan).pack(anchor="w")
        ttk.Button(scan, text="Скан рабочей области", command=self.start_scan).pack(fill="x", pady=(2, 8))
        ttk.Button(scan, text="Быстрый скан", command=self.start_quick_scan).pack(fill="x", pady=(0, 8))
        for label, command in (("Открыть фото…", self.open_image), ("Зафиксировать свежий кадр", self.freeze),
                               ("Сохранить фото…", self.save_frame),
                               ("Снимок для скана", self.snapshot), ("Вернуться к видео", self.resume),
                               ("Снять и найти лист", lambda: self.snapshot(locate=True)),
                               ("Найти четыре угла листа", self.find_paper), ("Отметить 4 угла вручную", self.select_corners)):
            ttk.Button(scan, text=label, command=command).pack(fill="x", pady=2)
        if self.use_document is not None:
            ttk.Button(scan, text="Взять весь лист за эскиз",
                       command=lambda: self.process_document(send=True)).pack(fill="x", pady=4)
        ttk.Label(scan, text="Размер документа, мм · укажите вручную\nили получите из калиброванного изображения.",
                  wraplength=320).pack(anchor="w", pady=(8, 2))
        self.fields(scan, (("Ширина", self.width_mm), ("Высота", self.height_mm), ("DPI экспорта", self.dpi)))
        ttk.Label(scan, text="Режим очистки").pack(anchor="w", pady=(8, 2))
        ttk.Combobox(scan, textvariable=self.mode, values=("Оригинал", "Цветной", "Серый", "Ч/б текст"),
                     state="readonly", width=20).pack(fill="x")
        ttk.Label(scan, text="Сила очистки · 0 — без выравнивания фона").pack(anchor="w", pady=(6, 0))
        ttk.Scale(scan, variable=self.strength, from_=0, to=1).pack(fill="x")
        ttk.Button(scan, text="Открыть белый эталон…", command=self.open_white_reference).pack(fill="x", pady=2)
        ttk.Checkbutton(scan, text="Выравнивать по белому эталону", variable=self.use_white_reference).pack(anchor="w")
        ttk.Button(scan, text="Собрать / очистить документ", command=self.process_document).pack(fill="x", pady=6)
        ttk.Button(scan, text="Сохранить документ PNG / PDF…", command=self.export).pack(fill="x")
        ttk.Button(scan, text="Показать исходный скан", command=self.show_original).pack(fill="x", pady=4)
        ttk.Label(scan, text="Исходный скан сохраняется рядом с результатом.\nDPI не добавляет отсутствующие детали. "
                  "Очистка может ослаблять карандаш; проверьте оригинал.", wraplength=320).pack(anchor="w", pady=8)
        ttk.Label(calibration, textvariable=self.calibration_status, wraplength=320).pack(anchor="w", pady=4)
        ttk.Button(calibration, text="Масштаб скана по полю 63 × 34 мм",
                   command=self.use_measured_field).pack(fill="x", pady=4)
        ttk.Label(calibration, text="1. Поставьте перо в центр эталона.\n2. Запомните центр, затем наведите камеру.\n3. Снимите эталон и отметьте его углы.",
                  wraplength=320).pack(anchor='w',pady=4)
        ttk.Button(calibration,text='1. Запомнить центр под пером',command=self.remember_reference).pack(fill='x',pady=3)
        ttk.Button(calibration,text='2. Снимок эталона в режиме скана',command=self.snapshot).pack(fill='x',pady=3)
        ttk.Label(calibration, text="Эталонный прямоугольник должен лежать\nпараллельно направлениям вправо/вниз. "
                  "Отметьте его 4 угла на неподвижном кадре.", wraplength=320).pack(anchor="w", pady=6)
        self.fields(calibration, (("Ширина эталона, мм", self.ref_width), ("Высота эталона, мм", self.ref_height),
                                 ("Центр эталона от пера X, мм", self.offset_x), ("Центр эталона от пера Y, мм", self.offset_y)))
        ttk.Button(calibration, text="Отметить углы эталона", command=self.select_reference_corners).pack(fill="x", pady=4)
        ttk.Button(calibration, text="Рассчитать плоскость / мм", command=self.calibrate).pack(fill="x", pady=4)
        ttk.Button(calibration, text="Смещение камеры по точке пера", command=self.start_offset_calibration).pack(fill="x", pady=4)
        ttk.Label(calibration,text='Оставит маленькую точку на бумаге: снимки до → точка → снимки после. Выберите чистое место внутри области.',
                  wraplength=320).pack(anchor='w',pady=3)
        ttk.Button(calibration, text="Проверить по новому снимку эталона", command=self.verify_calibration).pack(fill="x", pady=4)
        ttk.Button(calibration, text="Калибровать объектив по фото…", command=self.calibrate_optics).pack(fill="x", pady=4)
        ttk.Label(calibration, text="Для объектива: ≥8 разных снимков шахматной доски 9×6 внутренних углов, "
                  "клетка 10 мм, одно разрешение. Затем заново калибруйте плоскость на исправленном кадре.",
                  wraplength=320).pack(anchor="w", pady=6)
        ttk.Button(calibration, text="Сохранить калибровку…", command=self.save_calibration).pack(fill="x", pady=4)
        ttk.Button(calibration, text="Открыть калибровку…", command=self.open_calibration).pack(fill="x", pady=4)
        ttk.Button(calibration, text="Сохранить углы / размеры JSON…", command=self.export_metrics).pack(fill="x", pady=4)
        ttk.Label(tiles, text="После «Домой» сканируется измеренный ход. При ручной привязке "
                  "задайте в пульте два внешних угла зоны, которую нужно снять.", wraplength=320).pack(anchor="w", pady=6)
        self.fields(tiles, (("Перекрытие, %", self.overlap),))
        ttk.Button(tiles, text="Показать / сохранить план…", command=self.export_plan).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Скан рабочей области", command=self.start_scan).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Забрать запись microSD…", command=self.recover_card_scan).pack(fill="x", pady=4)
        ttk.Button(tiles, text="СТОП прохода / ESC", command=self.stop_scan).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Добавить свежий кадр на месте", command=self.add_tile).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Убрать последний кадр", command=self.remove_tile).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Склеить по координатам", command=self.mosaic).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Сохранить исходные кадры…", command=self.save_tiles).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Открыть сохранённый проход…", command=self.open_tiles).pack(fill="x", pady=4)
        ttk.Button(tiles, text="Очистить проход", command=self.clear_tiles_confirmed).pack(fill="x", pady=4)
        ttk.Label(tiles, textvariable=self.tile_status, wraplength=320).pack(anchor="w", pady=8)
        ttk.Label(tiles, text="Нужны калибровка, неизменный ноль и остановленная каретка. "
                  "Пропуски пурпурные: лист можно обработать, только если он целиком попал в снятую область.", wraplength=320).pack(anchor="w", pady=8)
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(right, background="#263445", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _: self.render())
        self.canvas.bind("<Button-1>", self.click)
        self.root.bind("<Escape>", lambda _: self.stop_scan())
        ttk.Label(outer, textvariable=self.status, wraplength=1100, foreground="#225ea8").pack(anchor="w", pady=(8, 0))

    def fields(self, parent, fields):
        for label, variable in fields:
            row = ttk.Frame(parent)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=label).pack(side="left")
            ttk.Entry(row, textvariable=variable, width=9).pack(side="right")

    def scroll_tab(self, notebook, title):
        wrapper = ttk.Frame(notebook)
        notebook.add(wrapper, text=title)
        scrollbar = ttk.Scrollbar(wrapper, orient="vertical")
        scrollbar.pack(side="right", fill="y")
        canvas = tk.Canvas(wrapper, width=320, highlightthickness=0, yscrollcommand=scrollbar.set, background="#eef2f6")
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.configure(command=canvas.yview)
        content = ttk.Frame(canvas, padding=8)
        item = canvas.create_window(0, 0, window=content, anchor="nw")
        content.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(item, width=event.width))
        def scroll(event):
            widget = event.widget
            while widget is not None:
                if widget is wrapper:
                    canvas.yview_scroll(-int(event.delta / 120), "units")
                    return "break"
                widget = getattr(widget, "master", None)
        self.root.bind("<MouseWheel>", scroll, add="+")
        return content

    def number(self, variable, lower, upper):
        try:
            value = float(variable.get().replace(",", "."))
        except (ValueError, AttributeError):
            raise ValueError("Введите числовые значения.") from None
        if not math.isfinite(value) or not lower <= value <= upper:
            raise ValueError(f"Число должно быть от {lower:g} до {upper:g}.")
        return value

    def work(self, function, done, *, camera=False):
        if self.closed:
            return
        if self.busy:
            self.status.set("Дождитесь завершения текущей обработки.")
            return
        token = self.token = object()
        self.on_done = done
        self.operation_error = None
        self.token_camera = camera
        events = self.events
        self.busy = True
        self.status.set("Обработка… интерфейс и СТОП в пульте остаются доступны.")
        def worker():
            try:
                events.put((token, function(), None))
            except Exception as exc:
                events.put((token, None, str(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def fail(self, exc):
        self.operation_error = str(exc)
        self.status.set(self.operation_error)

    def connect_xiao(self):
        if self.busy:
            return
        try:
            host = self.xiao_host.get().strip()
            xiao_endpoints(host)
            previous_address = self.saved_camera_address if host == self.saved_camera_host else None
            def identify():
                found, status = discover_xiao(host, previous_address)
                if status.get("api_version") == 3:
                    set_xiao_view(xiao_endpoints(found)[1])
                return found, status

            def complete(result):
                found, status = result
                stream, still, telemetry = xiao_endpoints(found)
                self.stream_url.set(stream)
                self.capture_url.set(still)
                self.telemetry_url.set(telemetry)
                previous_client = self.client
                self.connect()
                if self.client is previous_client or self.client is None:
                    return
                self.saved_camera_host, self.saved_camera_address = host, status.get("address")
                if self.connection_file:
                    self.connection_file.parent.mkdir(parents=True, exist_ok=True)
                    atomic_json(self.connection_file, {"host": host, "address": self.saved_camera_address})
                self.xiao_field_pending = (status.get("sensor") == "OV5640" and
                                           (self.calibration is None or self.calibration.approximate))
                if status.get("scan_sd_api") == 1:
                    self.note_card_status(status.get("scan_sd_ready") is True)
            self.work(identify, complete, camera=True)
        except ValueError as exc:
            self.fail(exc)

    def await_camera(self, ready, rejected):
        deadline = time.monotonic() + 10
        try:
            if self.client is None:
                raise ValueError
            self.client.get_frame()
        except ValueError:
            self.connect_xiao()
        else:
            if not self.busy:
                self.root.after_idle(ready)
                return

        def check():
            if self.closed or self.operation_error:
                rejected(self.operation_error or "Окно камеры закрыто.")
            elif time.monotonic() >= deadline:
                rejected("От камеры нет свежего кадра. Проверьте Wi-Fi.")
            elif self.busy or self.client is None:
                self.root.after(90, check)
            else:
                try:
                    self.client.get_frame()
                except ValueError:
                    self.root.after(90, check)
                else:
                    ready()

        self.root.after_idle(check)

    def connect(self):
        if self.busy:
            return
        try:
            endpoint(self.stream_url.get())
            client = CameraClient()
            client.start(self.stream_url.get(), self.telemetry_url.get().strip())
            self.disconnect()
            self.last_sequence = 0
            self.client = client
            self.resume()
        except ValueError as exc:
            self.fail(exc)

    def note_card_status(self, ready):
        detail = "Скан будет записан на microSD." if ready else "microSD не видна. Скан использует видеопоток."
        self.tile_status.set(detail)

    def disconnect(self):
        self.stop_scan()
        if self.token_camera:
            self.token = None
            self.on_done = None
            self.token_camera = False
            self.busy = False
        if self.client is not None:
            self.client.close()
            self.client = None
        self.status.set("Камера отключена. Открытие окна не подключает её автоматически.")
        self.telemetry.set("Телеметрия отключена; старые данные не используются.")
        self.video_stats.set("")

    def set_camera(self, **settings):
        if self.busy:
            return
        try:
            url = endpoint(self.capture_url.get())
            geometry_changed=any(key in settings for key in ("autofocus", "focus", "hmirror", "vflip"))
            if geometry_changed and not self.replace_tiles_allowed():
                return
            if geometry_changed:
                # The device may apply a change before a network timeout. Invalidate
                # the calibration before issuing the command and keep old scan data.
                self.invalidate_calibration()
                if "hmirror" in settings or "vflip" in settings:
                    self.lens = None
            def complete(_):
                if geometry_changed:
                    self.clear_tiles()
                if "framesize" in settings and (self.calibration is None or self.calibration.approximate):
                    self.xiao_field_pending = True
                self.status.set("Настройки камеры применены.")
            self.work(lambda: camera_control(url, **settings), complete, camera=True)
        except (OSError, ValueError) as exc:
            self.fail(exc)

    def calibration_invalidation_path(self):
        return self.calibration_file.with_suffix(".invalid") if self.calibration_file else None

    def load_saved_calibration(self):
        if not self.calibration_file:
            return
        try:
            if self.calibration_invalidation_path().exists():
                self.calibration_status.set("Параметры камеры изменились. Повторите калибровку плоскости.")
            elif self.calibration_file.exists():
                self.calibration = PlanarCalibration.load(self.calibration_file)
                self.calibration_status.set(f"Загружена калибровка {self.calibration.resolution}. Проверьте высоту, фокус и контрольный эталон.")
        except (OSError, ValueError, KeyError, TypeError):
            self.calibration_status.set("Сохранённая калибровка повреждена. Рассчитайте новую по эталону.")

    def invalidate_calibration(self):
        marker = self.calibration_invalidation_path()
        if marker is not None and self.calibration_file.exists():
            atomic_json(marker, {"reason": "camera_geometry_changed"})
        if self.tiles:
            self.tile_calibration = self.tile_calibration or self.calibration
            self.offline_area = self.tile_area
        self.calibration = None
        self.calibration_anchor = None
        self.image_position = self.image_revision = None
        self.document_calibration = None
        self.corners = []
        self.metric_report = None
        self.calibration_status.set("Параметры камеры изменились. Повторите калибровку плоскости.")

    def write_calibration(self, calibration, path):
        calibration.save(path)
        marker = self.calibration_invalidation_path()
        if marker is not None and Path(path).resolve() == self.calibration_file.resolve():
            marker.unlink(missing_ok=True)

    def use_measured_field(self):
        if self.busy or (self.calibration is not None and not self.calibration.approximate):
            return
        try:
            client = self.client
            if client is None:
                raise ValueError("Подключите XIAO, чтобы получить размер кадра сканирования.")
            url = self.scan_capture_url()

            def complete(calibration):
                if self.client is not client or self.scan_capture_url() != url:
                    raise ValueError("Камера изменилась во время настройки поля.")
                self.apply_measured_field(calibration)
                self.status.set("Масштаб для склейки готов. После «Домой» можно запускать скан рабочей области.")

            self.work(lambda: measured_field_calibration(capture(url), R8_CAMERA_FIELD_MM, R8_CAMERA_CENTER_MM),
                      complete, camera=True)
        except ValueError as exc:
            self.fail(exc)

    def apply_measured_field(self, calibration):
        if self.calibration_file is not None:
            self.write_calibration(calibration, self.calibration_file)
        self.calibration = calibration
        self.calibration_status.set("Поле 63 × 34 мм по замеру. Для точной центровки нужен эталон.")

    def display_frame(self, raw, context=None):
        self.document_binding = None
        self.dot_marker=None
        self.raw_image = raw.copy()
        if self.calibration is not None and (raw.shape[1], raw.shape[0]) == self.calibration.resolution:
            self.image = self.calibration.undistort(raw)
        elif self.lens is not None:
            camera, distortion, size = self.lens
            self.image = cv2.undistort(raw, camera, distortion) if (raw.shape[1], raw.shape[0]) == size else raw.copy()
        else:
            self.image = raw.copy()
        self.document = self.original_document = None
        self.document_dimensions = None
        self.metric_report = None
        self.incomplete_mosaic = False
        self.coverage_mask = None
        self.document_calibration = None
        self.corners = []
        self.image_position = context.get("position") if context is not None else None
        self.image_revision = context.get("revision") if context is not None else None
        self.render()

    def open_image(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("Изображения", "*.png *.jpg *.jpeg")])
        if not path:
            return
        self.frozen = True
        self.work(lambda: read_image(path), lambda result: self.display_frame(result))

    def open_white_reference(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Белый эталон той же геометрии, размера и освещения",
            filetypes=[("Изображения", "*.png *.jpg *.jpeg")])
        if not path:
            return
        def complete(image):
            self.white_reference = image
            self.use_white_reference.set(True)
            self.status.set("Белый эталон загружен. Он должен быть снят в тех же условиях и иметь размер исходного скана.")
        self.work(lambda: read_image(path), complete)

    def freeze(self):
        if self.busy:
            return
        try:
            if self.client is None:
                raise ValueError("Подключите камеру или откройте фото.")
            context = self.get_context()
            if context.get("busy"):
                raise ValueError("Дождитесь остановки каретки.")
            frame = self.client.get_frame()
            self.frozen = True
            self.display_frame(frame.image)
            quality = frame_quality(frame.image)
            self.status.set(f"Кадр {frame.sequence}: {frame.image.shape[1]}×{frame.image.shape[0]}; "
                            f"резкость {quality['sharpness']:.0f} (оценка, не гарантия).")
        except ValueError as exc:
            self.fail(exc)

    def snapshot(self, *, locate=False):
        if self.busy:
            return
        try:
            context, url = self.get_context(), endpoint(self.scan_capture_url())
        except ValueError as exc:
            self.fail(exc)
            return
        if context.get("busy"):
            self.status.set("Дождитесь остановки каретки.")
            return
        self.frozen = True
        def complete(image):
            current = self.get_context()
            if (current.get("busy") or current.get("revision") != context.get("revision") or
                    current.get("pose_revision") != context.get("pose_revision") or
                    current.get("position") != context.get("position")):
                raise ValueError("Положение изменилось во время съёмки. Кадр не привязан к координатам; повторите.")
            self.display_frame(image, context)
            self.status.set(f"Снимок получен: {image.shape[1]}×{image.shape[0]}.")
            if locate:
                self.find_paper()
        self.work(lambda: capture(url), complete, camera=True)

    def scan_capture_url(self):
        # Use the camera's selected still resolution for setup and every tile.
        # A manually supplied capture URL can request the camera's 5 MP mode.
        return endpoint(self.capture_url.get())

    def resume(self):
        if self.busy:
            return
        self.frozen = False
        self.corners = []
        self.clicking = False
        self.status.set("Живое видео. При потере связи кадр помечается устаревшим.")

    def select_corners(self):
        if self.busy:
            return
        if not self.frozen:
            self.freeze()
            if not self.frozen:
                return
        if self.image is None:
            self.status.set("Сначала откройте или зафиксируйте изображение.")
            return
        self.clicking = True
        self.corners = []
        self.metric_report = None
        self.status.set("Отметьте четыре угла по порядку: верхний левый, верхний правый, нижний правый, нижний левый.")
        self.render()

    def click(self, event):
        if not self.clicking or self.display_transform is None or self.image is None or self.busy:
            return
        ox, oy, scale = self.display_transform
        point = ((event.x - ox) / scale, (event.y - oy) / scale)
        if 0 <= point[0] < self.image.shape[1] and 0 <= point[1] < self.image.shape[0]:
            self.corners.append(point)
            self.render()
            if len(self.corners) == 4:
                self.clicking = False
                self.status.set("Четыре угла отмечены. Выберите обработку документа или калибровку эталона.")

    def select_reference_corners(self):
        self.select_corners()
        if self.clicking:
            self.status.set("Углы эталона по осям СТАНКА: левый верхний → правый верхний → правый нижний → левый нижний. "
                            "При повёрнутой камере это не обязательно углы экрана.")

    def find_paper(self):
        if self.busy:
            return
        if not self.frozen:
            self.freeze()
            if not self.frozen:
                return
        if self.image is None:
            return
        image = self.image.copy()
        calibration = self.document_calibration or self.calibration
        if calibration is not None and calibration.resolution != (image.shape[1], image.shape[0]):
            calibration = None
        coverage = self.coverage_mask
        self.work(lambda: detect_paper(image, coverage),
                  lambda corners: self.status.set(self.show_paper_corners(corners, calibration)))

    def show_paper_corners(self, corners, calibration):
        self.corners = corners.tolist()
        self.render()
        if calibration is None:
            return "Найдены четыре угла. Проверьте рамку и укажите размеры листа."
        calibration.check(self.image)
        self.metric_report = paper_metrics(corners, calibration, self.image_position or (0, 0))
        self.width_mm.set(f"{self.metric_report['width_mm']:.3f}")
        self.height_mm.set(f"{self.metric_report['height_mm']:.3f}")
        return (f"Лист ≈ {self.metric_report['width_mm']:.2f} × {self.metric_report['height_mm']:.2f} мм, "
                f"поворот {self.metric_report['rotation_deg']:.2f}°.")

    def center_on_paper(self):
        if self.busy or self.place_sketch is None:
            return False
        try:
            context = self.get_context()
            if (self.image_position is None or
                    self.image_revision != context.get("revision")):
                raise ValueError("Для привязки нужен новый сетевой снимок или полный проход с текущей областью пульта.")
            calibration = self.document_calibration or self.calibration
            if calibration is None or self.image is None or len(self.corners) != 4:
                raise ValueError("Нужна калибровка и четыре угла листа.")
            if calibration.approximate:
                raise ValueError("Для центровки пера откалибруйте камеру по эталону и снимите лист заново.")
            calibration.check(self.image)
            if self.incomplete_mosaic and not covered_quad(self.corners,self.coverage_mask):
                raise ValueError("Часть листа не снята. Добавьте кадры; скрытые углы и линии не достраиваются.")
            corners = paper_metrics(self.corners, calibration, self.image_position)["corners_mm"]
            self.place_sketch(self.image_revision, corners)
            self.status.set("Эскиз размещён по центру листа с учётом угла и поля 3 мм. Проверьте его в пульте.")
            return True
        except ValueError as exc:
            self.fail(exc)
            return False

    def calibrate(self):
        if self.busy:
            return
        try:
            if self.image is None or len(self.corners) != 4:
                raise ValueError("Отметьте четыре угла эталона.")
            dims = self.number(self.ref_width, 1, 3000), self.number(self.ref_height, 1, 3000)
            offset = self.number(self.offset_x, -3000, 3000), self.number(self.offset_y, -3000, 3000)
            if self.reference_position is not None:
                current=self.get_context()
                if (self.image_position is None or self.image_revision!=self.reference_revision or
                        current.get('revision')!=self.reference_revision):
                    raise ValueError('После запоминания центра изменились координаты пульта. Запомните центр и снимите эталон заново.')
                offset=tuple(a-b for a,b in zip(self.reference_position,self.image_position))
                self.offset_x.set(f'{offset[0]:.4f}');self.offset_y.set(f'{offset[1]:.4f}')
            lens = self.lens[:2] if self.lens is not None else (
                (self.calibration.camera_matrix, self.calibration.distortion) if self.calibration is not None else None)
            lens_size=self.lens[2] if self.lens is not None else (self.calibration.resolution if self.calibration is not None else None)
            if lens is not None and lens[0] is not None and lens_size!=(self.image.shape[1],self.image.shape[0]):
                raise ValueError("Объектив откалиброван для другого разрешения. Используйте эталон в разрешении скана.")
            calibration = calibrate_plane(self.image, self.corners, dims, offset, lens,preserve_order=True)
            if not self.replace_tiles_allowed():
                return
            self.calibration = calibration
            self.calibration_anchor=(tuple(np.asarray(self.image_position)+offset),dims,
                                     self.image_position,self.image_revision) if self.image_position is not None else None
            self.metric_report = None
            self.document_calibration = None
            self.clear_tiles(force=True)
            self.calibration_status.set(f"Калибровка: {self.calibration.resolution}; объектив " +
                ("исправлен" if self.calibration.camera_matrix is not None else "не калиброван"))
            self.status.set("Плоскость калибрована. При изменении высоты, фокуса или крепления калибруйте заново.")
        except ValueError as exc:
            self.fail(exc)

    def remember_reference(self):
        if self.busy:return
        context=self.get_context()
        if not context.get('connected') or context.get('busy') or context.get('position') is None:
            self.status.set('Поставьте перо в центр эталона на размеченном листе и дождитесь остановки.')
            return
        self.reference_position=tuple(context['position'])
        self.reference_revision=context['revision']
        self.status.set('Центр эталона запомнен. Наведите камеру на эталон, сделайте снимок для скана и отметьте четыре угла. Смещение от пера рассчитается автоматически.')

    def verify_calibration(self):
        if self.busy:return
        try:
            if self.calibration is None or self.calibration_anchor is None:
                raise ValueError('Для проверки нужен эталон, только что откалиброванный в текущих координатах.')
            center,dims,previous,revision=self.calibration_anchor
            if (self.image_position is None or self.image_revision!=revision or
                    self.get_context().get('revision')!=revision):
                raise ValueError('Изменился ноль или область. Запомните центр и снимите эталон заново.')
            if math.dist(previous,self.image_position)<5:
                raise ValueError('Сдвиньте каретку на 5–10 мм, снова снимите тот же неподвижный эталон и отметьте его углы.')
            self.calibration.check(self.image)
            report=calibration_residual(self.calibration,self.corners,self.image_position,center,dims)
            self.status.set(f"Проверка эталона: максимальная ошибка {report['max_error_mm']:.3f} мм; "
                            f"среднеквадратичная {report['rms_error_mm']:.3f} мм. " +
                            ('Для центровки проверьте ещё другую часть поля.' if report['max_error_mm']<=.5 else
                             'Проверьте порядок углов, фокус, люфт, шаги/мм и высоту камеры; повторите калибровку.'))
        except (ValueError,TypeError) as exc:self.fail(exc)

    def start_offset_calibration(self, *, panel_request=None):
        if self.busy:
            return False
        try:
            from camera_offset import CameraOffsetJob

            context = self.get_context()
            workspace = context.get('calibration_workspace')
            if self.start_offset_motion is None or context.get('busy') or not context.get('connected'):
                raise ValueError('Калибровка пера ждёт связи с MKS и остановки каретки.')
            if not context.get('pen_lift_enabled') or not context.get('pen_lift_ready') or not context.get('pen_continuous'):
                raise ValueError('Точка требует настроенного автоматического подъёма пера.')
            if workspace:
                area, position = workspace['area'], workspace['position']
                if position is None or any(not 12 <= v <= side - 12 for v, side in zip(position, area)):
                    position = tuple(side / 2 for side in area)
            else:
                context, area = self.area()
                position = context.get('position')
                if position is None:
                    raise ValueError('Калибровка пера ждёт подтверждённого положения каретки.')
            job = CameraOffsetJob(endpoint(self.scan_capture_url()), self.calibration, position, area)
            options = {'panel_request': panel_request} if panel_request is not None else {}
            if workspace:
                options['machine_area'] = True
            if not self.start_offset_motion(job, **options):
                raise ValueError('Пульт занят; точка не нарисована.')
            self.offset_job=job;self.offset_context=context
            self.scan_token=None
            self._scan_previous=None;self._scan_received=0
            self.scan_active=self.busy=True;self.frozen=True
            self.status.set('Калибровка пера…')
            return True
        except (ValueError,OSError) as exc:
            self.fail(exc)
            return False

    def finish_offset_calibration(self,context):
        job,self.offset_job=self.offset_job,None
        previous,self.offset_context=self.offset_context,None
        same_frame = previous is not None and (context.get('camera_machine') == previous.get('camera_machine')
                     if previous.get('camera_machine') is not None else context.get('revision') == previous['revision'])
        if (not same_frame or
                context.get("needs_home") or context.get("camera_motion_ok") is False or
                self.calibration is not getattr(job, 'initial_calibration', job.calibration)):
            self.fail(context.get("camera_motion_error") or
                      'Калибровка не применена: прежнее смещение сохранено.')
            return
        if job.result is None or not job.confirmed:
            self.fail(job.error or 'Калибровка прервана. Старое смещение сохранено.')
            return
        try:
            if self.calibration_file:
                self.write_calibration(job.result.calibration, self.calibration_file)
            if self.tiles:
                self.tile_calibration=self.tile_calibration or self.calibration
                self.offline_area=self.tile_area
            self.calibration=job.result.calibration
            self.calibration_anchor=None
            workspace = (context.get('calibration_workspace') or {}) if previous.get('calibration_workspace') else {}
            origin = workspace.get('sheet_origin')
            position = (tuple(a + b for a, b in zip(job.final_position, origin)) if origin is not None
                        else None if workspace else job.final_position)
            w,h=self.calibration.resolution
            if getattr(self, 'document', None) is None and getattr(self, 'coverage_mask', None) is None:
                self.display_frame(job.final_image, {'position':position, 'revision':context.get('revision')})
                self.dot_marker=((w-1)/2,(h-1)/2)
                self.render()
            cx,cy=self.calibration.local_points([[(w-1)/2,(h-1)/2]])[0]
            self.calibration_status.set(f'Камера от пера: X={cx:.3f}, Y={cy:.3f} мм. Наблюдений: {job.result.observations}.')
            self.status.set(f'Смещение уточнено по точке; разброс {job.result.spread_mm:.3f} мм. '+
                            ('Профиль сохранён автоматически.' if self.calibration_file else 'Сохраните профиль кнопкой «Сохранить калибровку».'))
        except (OSError,ValueError) as exc:self.fail('Профиль не применён: '+str(exc))

    def calibrate_optics(self):
        if self.busy:
            return
        paths = filedialog.askopenfilenames(parent=self.root, title="≥8 фото шахматной доски 9×6 внутренних углов",
                                           filetypes=[("Изображения", "*.png *.jpg *.jpeg")])
        if not paths:
            return
        if len(paths) > 40:
            self.status.set("Выберите не более 40 снимков.")
            return
        if not self.replace_tiles_allowed():
            return
        def calculation():
            images, pixels = [], 0
            for path in paths:
                image = read_image(path)
                pixels += image.shape[0] * image.shape[1]
                if pixels > 100_000_000:
                    raise ValueError("Калибровочные снимки слишком большие; уменьшите их число.")
                images.append(image)
            return calibrate_lens(images)
        def complete(result):
            camera, distortion, error, count, size = result
            self.invalidate_calibration()
            self.lens = camera, distortion, size
            self.clear_tiles(force=True)
            self.calibration_status.set(f"Объектив: {count} снимков, ошибка {error:.3f} px; заново калибруйте плоскость.")
            if self.raw_image is not None:
                self.display_frame(self.raw_image)
        self.frozen = True
        self.work(calculation, complete)

    def save_calibration(self):
        if self.calibration is None or self.busy:
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".camera.json", filetypes=[("Калибровка", "*.camera.json")])
        if path:
            try:
                self.write_calibration(self.calibration, path)
                self.status.set("Калибровка сохранена. Она не сохраняет физический ноль станка.")
            except (OSError, ValueError) as exc:
                self.fail(exc)

    def open_calibration(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("Калибровка", "*.camera.json")])
        if not path:
            return
        try:
            calibration = PlanarCalibration.load(path)
            if self.raw_image is not None:
                calibration.check(self.raw_image)
            if not self.replace_tiles_allowed():
                return
            self.calibration = calibration
            self.calibration_anchor=None
            self.lens = None
            self.clear_tiles()
            self.calibration_status.set(f"Калибровка загружена: {calibration.resolution}. Проверьте высоту и крепление.")
            if self.raw_image is not None:
                self.display_frame(self.raw_image)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.fail(exc)

    def save_frame(self):
        if self.busy or self.image is None:
            return
        name = filedialog.asksaveasfilename(parent=self.root, title="Сохранить фото", defaultextension=".png",
                                           filetypes=(("PNG", "*.png"), ("JPEG", "*.jpg")))
        if not name:
            return
        try:
            path = Path(name)
            suffix = path.suffix.lower()
            if suffix not in (".png", ".jpg", ".jpeg"):
                raise ValueError("Выберите PNG или JPEG.")
            ok, data = cv2.imencode(suffix, self.image)
            if not ok:
                raise ValueError("Не удалось записать фото.")
            path.write_bytes(data.tobytes())
            self.status.set(f"Фото сохранено в {path.name}.")
        except (OSError, ValueError, cv2.error) as exc:
            self.fail(exc)

    def process_document(self, *, send=False, open_editor=True):
        if self.busy:
            return
        try:
            if self.image is None:
                raise ValueError("Нет изображения.")
            if not self.frozen:
                self.freeze()
                if not self.frozen:
                    return
            dimensions = self.number(self.width_mm, 1, 3000), self.number(self.height_mm, 1, 3000)
            dpi = self.number(self.dpi, 50, 600)
            image, corners = self.image.copy(), list(self.corners)
            mode = {"Оригинал": "original", "Цветной": "color", "Серый": "gray", "Ч/б текст": "bw"}[self.mode.get()]
            strength = self.strength.get()
            white = self.white_reference.copy() if self.use_white_reference.get() and self.white_reference is not None else None
            document_ready = self.original_document.copy() if self.original_document is not None else None
            binding = self.document_binding
            coverage = self.coverage_mask
            calibration = self.document_calibration or self.calibration
            position, revision = self.image_position, self.image_revision
            size_limit = SCAN_RESOLUTIONS[self.scan_resolution.get()][1] if coverage is not None else None
            locate = send and binding is None and len(corners) != 4
            if document_ready is not None and not locate and len(corners) != 4 and dimensions != self.document_dimensions:
                raise ValueError("Размер подготовленного документа изменён. Вернитесь к исходному фото и подготовьте документ заново.")
            def calculation():
                quad = corners
                automatic = locate
                if len(quad) == 4:
                    from camera_vision import ordered_quad
                    try:
                        quad = ordered_quad(quad)
                    except ValueError:
                        if not send:
                            raise
                        quad = []
                        automatic = binding is None or document_ready is None
                if automatic:
                    quad = detect_paper(image, coverage)
                measured = (paper_metrics(quad, calibration, position or (0, 0))
                            if len(quad) == 4 and calibration is not None else None)
                document_size = ((measured["width_mm"], measured["height_mm"])
                                 if automatic and measured else dimensions)
                if len(quad) == 4:
                    if not covered_quad(quad, coverage):
                        raise ValueError("Внутри листа есть неснятые участки.")
                    original = rectify_document(image, quad, document_size, dpi, max_size=size_limit)
                    registration = ((measured["corners_mm"], revision) if measured and not calibration.approximate
                                    and position is not None else (None, None))
                elif document_ready is not None:
                    original, registration = document_ready, binding
                else:
                    raise ValueError("Найдите или отметьте четыре угла документа.")
                return original, clean_document(original, mode, strength, white), document_size, registration
            def complete(result):
                self.original_document, self.document, self.document_dimensions, self.document_binding = result
                dimensions = self.document_dimensions
                self.width_mm.set(f"{dimensions[0]:.3f}")
                self.height_mm.set(f"{dimensions[1]:.3f}")
                self.image = self.document
                self.image_position = self.image_revision = None
                self.coverage_mask=None
                self.incomplete_mosaic=False
                self.metric_report = None
                height, width = self.image.shape[:2]
                self.document_calibration = PlanarCalibration((width, height),
                    np.array([[dimensions[0] / (width - 1), 0, 0],
                              [0, dimensions[1] / (height - 1), 0], [0, 0, 1]]), dimensions)
                self.corners = []
                self.render()
                if send:
                    image = self.document
                    if max(width, height) > 1920:
                        scale = 1920 / max(width, height)
                        image = cv2.resize(image, (round(width * scale), round(height * scale)),
                                           interpolation=cv2.INTER_AREA)
                    ok, raster = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 93])
                    if not ok:
                        raise ValueError("Не удалось передать фото листа в редактор.")
                    self.use_document(raster.tobytes(), dimensions, *self.document_binding, open_editor=open_editor)
                    self.status.set("Обрезанный лист открыт в редакторе.")
                else:
                    self.status.set("Документ подготовлен к сохранению.")
            self.work(calculation, complete)
        except (ValueError, KeyError) as exc:
            self.fail(exc)

    def show_original(self):
        if self.original_document is not None and not self.busy:
            self.image = self.original_document
            self.render()
            self.status.set("Показан исходный скан до очистки. Экспорт по-прежнему сохраняет выбранную обработку.")

    def export(self):
        if self.document is None or self.busy:
            self.status.set("Сначала подготовьте документ.")
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="Сохранить результат и исходный скан",
            defaultextension=".png", filetypes=[("PNG", "*.png"), ("PDF", "*.pdf")])
        if not path:
            return
        destination = Path(path)
        siblings = [destination, destination.with_name(destination.stem + ".original.png"),
                    destination.with_name(destination.stem + ".scan.json")]
        if any(p.exists() for p in siblings) and not messagebox.askokcancel("Перезаписать файлы?",
                "Будут перезаписаны результат, исходный скан и описание с таким именем.", parent=self.root):
            return
        image, original, dims = self.document.copy(), self.original_document.copy(), self.document_dimensions
        try:
            dpi = self.number(self.dpi, 50, 600)
        except ValueError as exc:
            self.fail(exc)
            return
        self.work(lambda: save_scan(path, image, original, dims, dpi),
                  lambda _: self.status.set("Сохранены результат, исходный скан и JSON-описание."))

    def export_metrics(self):
        if self.metric_report is None:
            self.status.set("Сначала найдите лист с калибровкой.")
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".json", filetypes=[("Углы / размеры", "*.json")])
        if path:
            try:
                atomic_json(path, self.metric_report)
            except (ValueError, OSError) as exc:
                self.fail(exc)

    def area(self, *, workspace=False):
        context = self.get_context()
        if context.get("active_limits"):
            inputs = ", ".join(context["active_limits"])
            raise ValueError(f"Активны входы {inputs}. Выполните «Домой» и дождитесь освобождения концевиков.")
        if context.get("needs_home"):
            raise ValueError("Сначала нажмите «Домой» и дождитесь освобождения обоих концевиков.")
        if context.get("busy") or not context.get("connected"):
            raise ValueError("Подключите пульт к MKS и дождитесь остановки.")
        if self.calibration is None:
            raise ValueError("На вкладке «Калибровка» задайте масштаб по полю 63 × 34 мм или по эталону.")
        if workspace and context.get("work_scan"):
            return context, context["work_scan"]["area"]
        sheet = context.get("sheet")
        if sheet is None:
            raise ValueError("Для ручного режима отметьте в пульте два внешних угла рабочей зоны.")
        return context, (sheet.width, sheet.height)

    def export_plan(self):
        try:
            context, area = self.area(workspace=True)
            if self.offline_area is not None:
                raise ValueError("Открыт сохранённый проход. Очистите его перед съёмкой нового.")
            positions = scan_plan(area, self.calibration, self.number(self.overlap, 10, 50) / 100)
            self.status.set(f"План: {len(positions)} кадров внутри области {area[0]:g}×{area[1]:g} мм. Движение не запускалось.")
            path = filedialog.asksaveasfilename(parent=self.root, title="План координат · не G-code", defaultextension=".json")
            if path:
                atomic_json(path, {"format": "plotter-scan-plan", "version": 1, "area_mm": list(area),
                    "pen_positions_mm": positions, "note": "Не исполнительная программа. Без концевиков нужен проверенный ручной ноль."})
        except (OSError, ValueError) as exc:
            self.fail(exc)

    def add_tile(self):
        if self.busy:
            return
        try:
            context, area = self.area()
            if self.offline_area is not None:
                raise ValueError("Открыт сохранённый проход. Очистите его перед съёмкой нового.")
            if context.get("position") is None:
                raise ValueError("Нет позиции каретки.")
            if not context['sheet'].contains(context['position']):
                raise ValueError("Каретка вне заданной области. Повторите установку углов.")
            if self.client is None:
                raise ValueError("Для прохода нужна подключённая камера; фото из файла не привязывается к позиции автоматически.")
            if self.tiles and self.tile_revision != context["revision"]:
                raise ValueError("Ноль, область или эскиз изменились. Очистите проход и начните заново.")
            if self.tiles and self.tile_calibration is not self.calibration:
                raise ValueError('Кадры сняты со старой калибровкой. Сохраните проход или начните новый.')
            # A direct capture after stopping avoids reusing a buffered preview frame.
            url = endpoint(self.scan_capture_url())
            calibration = self.calibration
            def complete(tile):
                current = self.get_context()
                if current.get("busy") or current.get("revision") != context["revision"] or current.get("position") != context["position"]:
                    raise ValueError("Каретка или ноль изменились во время съёмки. Кадр прохода отклонён.")
                if self.calibration is not calibration:
                    raise ValueError("Калибровка изменилась во время съёмки.")
                self.tiles.append((tile, tuple(context["position"])))
                self.tile_pixel_count += tile.pixels
                self.tile_revision = context["revision"]
                self.tile_area = area
                self.tile_origin = (0., 0.)
                self.tile_calibration=calibration
                self.tile_status.set(f"Кадров: {len(self.tiles)}; X={context['position'][0]:.2f}, Y={context['position'][1]:.2f} мм.")
                self.status.set("Снимок добавлен по программной позиции. Проверьте остановку и отсутствие пропусков шагов.")
            if len(self.tiles) >= MAX_SCAN_TILES:
                raise ValueError(f"В проходе уже {MAX_SCAN_TILES} кадров. Сохраните исходники или удалите лишний кадр.")
            self.work(lambda: self.capture_tile(url, calibration), complete, camera=True)
        except ValueError as exc:
            self.fail(exc)

    @staticmethod
    def capture_tile(url, calibration):
        try:
            raw = capture_bytes(url, timeout=4)
        except OSError as exc:
            if isinstance(exc, HTTPError) and exc.code < 500:
                raise
            raw = capture_bytes(url, timeout=4)
        calibration.check(decode_image(raw))
        return StoredTile(raw, calibration.resolution)

    def start_quick_scan(self):
        context = self.get_context()
        if not context.get("connected") or context.get("busy"):
            self.fail("Подключите пульт к MKS и дождитесь остановки.")
        elif not self.busy:
            self.await_camera(lambda: self.start_scan(quick=True), self.fail)

    def start_boundary_scan(self, *, panel_request=None):
        if self.busy:
            return False
        try:
            from camera_border import BorderWalk

            context, _ = self.area(workspace=True)
            if self.start_video_motion is None or (self.client is None and panel_request is None):
                raise ValueError("Для обхода листа подключите камеру и плоттер.")
            if context.get('pen_lift_enabled') and not context.get('pen_lift_ready'):
                raise ValueError("Перед обходом листа проверьте настройки подъёма пера.")
            url = endpoint(self.scan_capture_url())
            feed = 60 * self.number(self.scan_speed, 1, 150)
            job = BorderWalk(self.client, url, self.calibration, feed)
            options = {'panel_request': panel_request} if panel_request is not None else {}
            if not self.start_video_motion(job, machine_area=bool(context.get('work_scan')), **options):
                raise ValueError("Пульт занят.")
            self.operation_error = None
            self.video_job = job
            self.boundary_corners = None
            workspace = context.get('work_scan')
            self.boundary_origin = workspace['sheet_origin'] if workspace else (0., 0.)
            self.boundary_revision = context['revision']
            self.scan_active = self.busy = True
            self.frozen = True
            self.status.set(job.status)
            return True
        except (OSError, ValueError) as exc:
            self.fail(exc)
            return False

    def start_scan(self, *, quick=False, panel_request=None):
        if self.busy:
            return False
        try:
            context, area = self.area(workspace=True)
            client, calibration = self.client, self.calibration
            start_video = self.start_video_motion
            if client is None or (start_video is None and self.start_motion_scan is None):
                raise ValueError("Для автоматического прохода нужны подключённые камера и пульт.")
            client.get_frame()
            from geometry import Sheet
            workspace = context.get("work_scan")
            position = workspace["position"] if workspace else context.get("position")
            if position is None or ((workspace or not context.get("referenced_travel")) and
                                    not Sheet(*area).contains(position)):
                raise ValueError("Каретка вне проверенной области.")
            overlap = self.number(self.overlap, 10, 50) / 100
            bounds=scan_bounds(area,calibration)
            dpi=fit_scan_dpi(area,self.number(self.dpi,50,600))
            url = endpoint(self.scan_capture_url())  # Reject malformed capture URLs before any G1.
            if context.get('pen_lift_enabled') and not context.get('pen_lift_ready'):
                raise ValueError("Проверьте настройки соленоида в пульте. Камера не измеряет положение ручки.")
            current = self.get_context()
            if (current.get('busy') or not current.get('connected') or
                    current.get('revision') != context['revision'] or
                    current.get('position') != context['position'] or current.get('work_scan') != workspace):
                raise ValueError("Состояние пульта изменилось при подготовке прохода.")
            if self.client is not client or self.calibration is not calibration or self.scan_capture_url() != url:
                raise ValueError("Камера или её калибровка изменились во время подтверждения.")
            client.get_frame()
            events, token = self.scan_events, object()

            def keep(index, tile, position):
                events.put((token, index, tile, position))

            def take_photo(index, position):
                if index < 0:
                    client.wait_preview_idle()
                tile = CameraWindow.capture_tile(url, calibration)
                if index >= 0:
                    keep(index, tile, position)
            options = {"machine_area": True} if workspace else {}
            if panel_request is not None:
                options["panel_request"] = panel_request
            if start_video is not None:
                card_root = self.connection_file.parent / "camera-scans" if self.connection_file else None
                scan_mode = SCAN_RESOLUTIONS[self.scan_resolution.get()]
                scan_feed = None if quick else 60 * self.number(self.scan_speed, 1, 150)
                boundary = None
                if quick:
                    from camera_border import BorderWalk

                    machine = context.get("camera_machine")
                    previous = self.boundary_corners if machine is not None and machine == self.boundary_machine else None
                    boundary = BorderWalk(client, url, calibration, scan_feed, previous=previous)
                video = VideoScan(client, url, calibration, overlap, keep, card_root=card_root,
                                  mode=scan_mode, feed_limit=scan_feed,
                                  stationary=self.stationary_scan.get() and not quick, boundary=boundary)
                if not start_video(video, **options):
                    raise ValueError("Пульт занят; проход не запущен.")
                self.video_job = video
                self.frozen = False
                self.scan_count = 0
            else:
                if quick:
                    raise ValueError("Для быстрого скана нужен видеопроход.")
                positions = scan_plan(area, calibration, overlap, start=position)
                client.pause_preview()
                try:
                    if not self.start_motion_scan(positions, take_photo, **options):
                        raise ValueError("Пульт занят; проход не запущен.")
                except Exception:
                    client.resume_preview()
                    raise
                self.scan_preview_client = client
                self.scan_count = len(positions)
            self.operation_error = None
            self._scan_previous=(list(self.tiles),self.tile_pixel_count,self.tile_revision,self.tile_area,
                                 self.offline_area,self.tile_calibration,self.tile_origin,self.tile_target,
                                 self.tile_stationary)
            self._scan_received=0
            self.clear_tiles()
            self.scan_token = token
            self.scan_active = self.busy = True
            self.tile_revision = context['revision']
            self.tile_area = area
            self.tile_origin = workspace["sheet_origin"] if workspace else (0., 0.)
            self.tile_calibration=calibration
            self.dpi.set(f'{dpi:g}')
            title = "Видеоскан по линиям" if self.video_job else f"Проход: {self.scan_count} кадров"
            self.status.set(f"{title}; сборка {dpi:g} DPI. Доступно X={bounds[0]:.1f}–{bounds[2]:.1f}, "
                            f"Y={bounds[1]:.1f}–{bounds[3]:.1f} мм. " + scan_pen_notice(context))
            return True
        except (ValueError, OSError) as exc:
            self.fail(exc)
            return False

    def fetch_card_scan(self, card, *, client=None, live=False):
        def transfer():
            try:
                if client is not None:
                    client.pause_preview()
                    client.wait_preview_idle()
                return card.collect(), None
            except (OSError, ValueError) as exc:
                return None, str(exc)
            finally:
                if client is not None:
                    client.resume_preview()

        def complete(result):
            located, error = result
            if error:
                self.restore_unstarted_scan()
                self.fail(f"{error} Координаты проезда: {card.directory}.")
                return
            self.tiles, missed = located
            self._scan_previous = None
            self._scan_received = len(self.tiles)
            self.tile_calibration = card.calibration
            lines = getattr(card, 'lines', ())
            self.tile_stationary = bool(lines) and all(len(line.targets) == len(line.samples) == 1 for line in lines)
            self.tile_pixel_count = sum(tile_pixels(image, card.calibration.resolution) for image, _ in self.tiles)
            self.tile_area = card.area
            self.offline_area = None if live and self.tile_revision == self.get_context().get("revision") else card.area
            self.frozen = True
            detail = f" · пропущено линий {missed}" if missed else ""
            self.tile_status.set(f"С microSD получено {len(self.tiles)} кадров для склейки{detail}.")
            self.mosaic(locate=True, use_as_sketch=live)

        self.work(transfer, complete)
        self.status.set("Получаю кадры с microSD для склейки…")

    def recover_card_scan(self):
        if self.busy or not self.connection_file:
            return
        from camera_sd_scan import CardScan
        folder = self.connection_file.parent / "camera-scans"
        folder.mkdir(parents=True, exist_ok=True)
        pending = max(folder.glob("scan-*/route.json"), key=lambda path: path.stat().st_mtime, default=None)
        if pending is None:
            self.status.set("Сохранённых проездов microSD пока нет.")
            return
        try:
            card = CardScan.open_route(pending, endpoint(self.capture_url.get()), endpoint(self.stream_url.get()))
            self.fetch_card_scan(card, client=self.client)
        except (OSError, ValueError) as exc:
            self.fail(exc)

    def stop_scan(self):
        if self.scan_active:
            self.offset_job=self.offset_context=None
            self.scan_token = None
            self.video_job = None
            self.scan_active = self.busy = False
            if self.stop_motion is not None:
                self.stop_motion()
            restored=self.restore_unstarted_scan()
            if self.tiles and not restored:
                self.offline_area=self.tile_area
            self.status.set("Проход остановлен. Ноль станка сброшен; сохраните полученные исходники отдельно.")

    def restore_unstarted_scan(self):
        previous=self._scan_previous
        self._scan_previous=None
        if previous is not None and self._scan_received==0:
            self.tiles,self.tile_pixel_count,self.tile_revision,self.tile_area,self.offline_area=previous[:5]
            self.tile_calibration=previous[5] if len(previous)>5 else None
            self.tile_origin=previous[6] if len(previous)>6 else (0., 0.)
            self.tile_target=previous[7] if len(previous)>7 else None
            self.tile_stationary=previous[8] if len(previous)>8 else False
            self.tile_status.set(f'Кадров: {len(self.tiles)}. Предыдущий проход сохранён: новый не получил ни одного кадра.')
            return True
        return False

    def remove_tile(self):
        if self.tiles and not self.busy:
            calibration = self.tile_calibration or self.calibration
            image, _ = self.tiles.pop()
            self.tile_pixel_count -= tile_pixels(image, calibration.resolution)
            self.tile_status.set(f"Кадров: {len(self.tiles)}.")

    def clear_tiles(self, force=False):
        if self.busy and not force:
            return
        self.tiles.clear()
        self.tile_pixel_count = 0
        self.tile_revision = None
        self.tile_area = None
        self.tile_origin = (0., 0.)
        self.offline_area = None
        self.tile_calibration=None
        self.tile_target=None
        self.tile_stationary=False
        self.tile_status.set("Кадров: 0. Координаты станка не изменены.")

    def replace_tiles_allowed(self):
        return not self.tiles or messagebox.askokcancel("Исходники прохода в памяти",
            "Эта операция заменит или очистит текущий проход. Сохраните исходные кадры, "
            "если они нужны. Продолжить?", parent=self.root)

    def clear_tiles_confirmed(self):
        if not self.busy and self.replace_tiles_allowed():
            self.clear_tiles()

    def mosaic(self, *, locate=False, use_as_sketch=False):
        if self.busy:
            return
        try:
            area = self.offline_area or self.tile_area
            if area is None or not self.tiles:
                raise ValueError("Нет снимков прохода.")
            revision = self.tile_revision if self.offline_area is None else None
            tiles, calibration = list(self.tiles), self.tile_calibration or self.calibration
            tile_origin = self.tile_origin
            paper = None
            target = getattr(self, "tile_target", None)
            if target:
                (left, top, right, bottom), corners = target
                shift = np.array((left, top))
                area = right - left, bottom - top
                tiles = [(frame, tuple(np.asarray(point) - shift)) for frame, point in tiles]
                tile_origin = tuple(np.asarray(tile_origin) + shift) if tile_origin is not None else None
                paper = np.asarray(corners) - shift
            dpi = fit_scan_dpi(area,self.number(self.dpi, 50, 600))
            self.dpi.set(f'{dpi:g}')
            _, size_limit = SCAN_RESOLUTIONS[self.scan_resolution.get()]
            stationary = self.tile_stationary
            def calculation():
                image, coverage, mask = assemble_mosaic(tiles, calibration, area, dpi, return_mask=True,
                                                        max_size=tuple(value * 2 for value in size_limit),
                                                        align=True, stationary=stationary, paper_hint=paper)
                corners = None
                error = ""
                if locate:
                    try:
                        corners = detect_paper(image, mask)
                    except ValueError as exc:
                        error = str(exc)
                    if paper is not None:
                        prior = paper * ((np.asarray(image.shape[1::-1]) - 1) / area)
                        if corners is None or np.max(np.linalg.norm(corners - prior, axis=1)) > 12 * (image.shape[1] - 1) / area[0]:
                            if covered_quad(prior, mask):
                                corners = prior
                            else:
                                corners = None
                                error = "Кадры не покрывают измеренные границы листа."
                return image, coverage, mask, corners, error
            def complete(result):
                image, coverage, covered, corners, error = result
                self.frozen = True
                self.image = image
                live = revision is not None and self.get_context().get("revision") == revision
                self.image_position = tile_origin if live else None
                self.image_revision = revision if self.image_position is not None else None
                self.metric_report = None
                self.document_dimensions = None
                self.document_binding = None
                mh, mw = image.shape[:2]
                self.document_calibration = PlanarCalibration((mw, mh),
                    np.array([[area[0] / (mw - 1), 0, 0], [0, area[1] / (mh - 1), 0], [0, 0, 1]]), area,
                    approximate=calibration.approximate)
                self.corners = []
                self.document = self.original_document = None
                self.coverage_mask=covered
                self.raw_image=None
                self.incomplete_mosaic = not covered.all()
                if not self.incomplete_mosaic:
                    factor = min(1., size_limit[0] / mw, size_limit[1] / mh)
                    bounded = (cv2.resize(image, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
                               if factor < 1 else image)
                    self.original_document = self.document = bounded
                    self.document_dimensions = area
                    self.width_mm.set(f"{area[0]:g}")
                    self.height_mm.set(f"{area[1]:g}")
                if corners is None:
                    self.render()
                detail = (self.show_paper_corners(corners, self.document_calibration) if corners is not None else
                          error or "Найдите края листа или отметьте углы.")
                self.status.set(f"Склеено {len(tiles)} кадров. Покрытие {coverage * 100:.2f}%. " + detail)
                if use_as_sketch and corners is not None and self.use_document is not None:
                    self.process_document(send=True, open_editor=False)
                elif use_as_sketch:
                    self.fail(error or "Границы листа отсутствуют в отснятой области.")
            self.status.set("Склеиваю кадры и ищу края листа…" if locate else "Склеиваю кадры…")
            self.work(calculation, complete)
        except ValueError as exc:
            self.fail(exc)

    def save_tiles(self):
        if not self.tiles or self.busy:
            return
        folder = filedialog.askdirectory(parent=self.root, title="Папка для новой подпапки исходных снимков")
        if not folder:
            return
        tiles, calibration = list(self.tiles), self.tile_calibration or self.calibration
        try:
            area = self.offline_area or self.tile_area
            if area is None or calibration is None:
                raise ValueError("У прохода нет сохранённой области или калибровки камеры.")
        except ValueError as exc:
            self.fail(exc)
            return
        def calculation():
            import tempfile
            destination = Path(tempfile.mkdtemp(prefix="scan-", dir=folder))
            manifest = []
            for index, (image, position) in enumerate(tiles):
                if isinstance(image, StoredTile):
                    name = f"tile-{index + 1:03d}.jpg"
                    shutil.copyfile(image.path, destination / name)
                elif isinstance(image, Path):
                    name = f"tile-{index + 1:03d}{image.suffix}"
                    shutil.copyfile(image, destination / name)
                else:
                    name = f"tile-{index + 1:03d}.png"
                    Image.fromarray(cv2.cvtColor(tile_image(image), cv2.COLOR_BGR2RGB)).save(destination / name)
                manifest.append({"file": name, "pen_position_mm": list(position)})
            calibration.save(destination / "calibration.camera.json")
            atomic_json(destination / "tiles.json", {"format": "plotter-scan-tiles", "version": 1,
                "area_mm": list(area), "tiles": manifest})
            return destination
        self.work(calculation, lambda path: self.status.set("Исходные кадры сохранены: " + str(path)))

    def open_tiles(self):
        if self.busy:
            return
        path = filedialog.askopenfilename(parent=self.root, title="Открыть tiles.json · без восстановления нуля станка",
                                         filetypes=[("Проход камеры", "tiles.json")])
        if not path:
            return
        if not self.replace_tiles_allowed():
            return
        def calculation():
            from camera_vision import load_tiles
            return load_tiles(path)
        def complete(result):
            self.tiles, self.tile_calibration, self.offline_area = result
            self.tile_area = self.offline_area
            self.tile_origin = None
            self.tile_pixel_count = sum(tile_pixels(image, self.tile_calibration.resolution) for image, _ in self.tiles)
            self.tile_revision = None
            self.frozen = True
            self.tile_status.set(f"Открыт сохранённый проход: {len(self.tiles)} кадров. Только обработка, не калибровка станка.")
        self.work(calculation, complete)

    def render(self):
        if self.closed:
            return
        self.canvas.delete("all")
        if self.image is None:
            return
        width, height = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        ih, iw = self.image.shape[:2]
        scale = min(width / iw, height / ih)
        dw, dh = max(1, round(iw * scale)), max(1, round(ih * scale))
        resized = cv2.resize(self.image, (dw, dh), interpolation=cv2.INTER_AREA)
        self.photo = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)), master=self.root)
        ox, oy = (width - dw) / 2, (height - dh) / 2
        self.display_transform = ox, oy, scale
        self.canvas.create_image(ox, oy, anchor="nw", image=self.photo)
        if self.dot_marker is not None:
            x,y=ox+self.dot_marker[0]*scale,oy+self.dot_marker[1]*scale
            self.canvas.create_line(x-12,y,x+12,y,fill='#00ff99',width=2)
            self.canvas.create_line(x,y-12,x,y+12,fill='#00ff99',width=2)
            self.canvas.create_text(x+16,y-16,text='точка пера',anchor='w',fill='#00ff99')
        for index, point in enumerate(self.corners):
            x, y = ox + point[0] * scale, oy + point[1] * scale
            self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5, outline="#00ff99", width=2)
            self.canvas.create_text(x + 10, y - 10, text=str(index + 1), fill="#00ff99", font=("Segoe UI", 12, "bold"))
        if len(self.corners) == 4:
            points = [v for p in [*self.corners, self.corners[0]] for v in (ox + p[0] * scale, oy + p[1] * scale)]
            self.canvas.create_line(*points, fill="#00ff99", width=2)

    def pump(self):
        if self.closed:
            return
        for _ in range(32):
            if self.client is None:
                break
            try:
                kind, data = self.client.events.get_nowait()
            except queue.Empty:
                break
            if kind == "telemetry":
                rssi = data.get("rssi_dbm")
                detail = f"Сигнал XIAO {rssi} дБм" if type(rssi) is int else json.dumps(data, ensure_ascii=False)[:150]
                self.telemetry.set(detail)
            elif kind == "telemetry_error":
                self.telemetry.set("Нет данных о сигнале камеры.")
            elif kind == "state" and not self.scan_active and not self.frozen:
                self.status.set(str(data))
        if self.client is not None and self.client.telemetry is not None:
            when, data = self.client.telemetry
            if time.monotonic() - when > 3:
                self.telemetry.set("Данные о сигнале устарели.")
        if self.client is not None and time.monotonic() - self.video_stats_at >= .8:
            self.video_stats_at = time.monotonic()
            stats = self.client.stream_metrics()
            if self.video_job is not None and self.video_job.card is not None:
                self.video_stats.set("Кадры записываются на microSD")
            elif stats is None:
                self.video_stats.set("Жду кадры…")
            else:
                (width, height), fps, gap = stats
                self.video_stats.set(f"{width}×{height} · {fps:.1f} кадр/с · пауза до {gap:.2f} с за последние 5 с")
        video = self.video_job
        if video is not None:
            self.status.set(video.status)
        for _ in range(MAX_SCAN_TILES):
            try:
                token, index, image, position = self.scan_events.get_nowait()
            except queue.Empty:
                break
            if token is not self.scan_token:
                continue
            self._scan_received+=1
            self._scan_previous=None
            self.tiles.append((image, position))
            if video is not None:
                self.tile_calibration = video.calibration
                self.tile_status.set(f"Сохранено кадров видеопрохода: {index + 1}.")
            else:
                self.tile_status.set(f"Автоматический проход: {index + 1}/{self.scan_count} кадров.")
            self.tile_pixel_count += tile_pixels(image, self.tile_calibration.resolution)
        context = self.get_context() if self.scan_active or self.scan_preview_client is not None else {}
        if self.scan_preview_client is not None and not context.get('scan_running', context.get('busy')):
            self.scan_preview_client.resume_preview()
            self.scan_preview_client = None
        if self.scan_active and not context.get('scan_running', context.get('busy')):
            self.scan_active = self.busy = False
            self.scan_token = None
            self.video_job = None
            if (video is not None and getattr(video, "region", None) is not None
                    and context.get("camera_motion_ok") is True):
                self.tile_target = video.region, video.boundary.corners
                self.boundary_corners = video.boundary.corners
                self.boundary_machine = context.get("camera_machine")
            if self.offset_job is not None:
                self.finish_offset_calibration(context)
            elif video is not None and hasattr(video, 'corners'):
                if video.corners is not None and context.get('camera_motion_ok') is True:
                    self.boundary_corners = video.corners
                    self.boundary_machine = context.get("camera_machine")
                    a, b, c, d = video.corners
                    width = (math.dist(a, b) + math.dist(d, c)) / 2
                    height = (math.dist(a, d) + math.dist(b, c)) / 2
                    self.width_mm.set(f"{width:.3f}")
                    self.height_mm.set(f"{height:.3f}")
                    detail = f"Контур замкнут. Лист {width:.1f} × {height:.1f} мм."
                    if (self.coverage_mask is not None and self.document_calibration is not None
                            and self.image_position is not None and self.boundary_origin is not None
                            and self.image_revision == self.boundary_revision == context.get('revision')):
                        from camera_vision import covered_quad

                        local = np.asarray(video.corners) + self.boundary_origin - np.asarray(self.image_position)
                        inverse = np.linalg.inv(self.document_calibration.pixel_to_local)
                        quad = cv2.perspectiveTransform(local[None], inverse)[0]
                        try:
                            covered = covered_quad(quad, self.coverage_mask)
                        except ValueError:
                            covered = False
                        if covered:
                            self.show_paper_corners(quad, self.document_calibration)
                        else:
                            detail += " Углы выходят за покрытие текущего снимка."
                    self.status.set(detail)
                else:
                    self.fail(context.get('camera_motion_error') or "Обход края прерван.")
            elif video is not None and video.card is not None and context.get("camera_motion_ok") is True:
                self.fetch_card_scan(video.card, client=video.client, live=True)
            else:
                complete = (context.get("camera_motion_ok") is not False and
                            (bool(self._scan_received) if video else self._scan_received == self.scan_count))
                restored=self.restore_unstarted_scan()
                if self.tiles and not restored and (not complete or self.tile_revision!=context.get('revision')):
                    self.offline_area=self.tile_area
                if complete:
                    self.mosaic(locate=True, use_as_sketch=True)
                else:
                    message = ("Предыдущие кадры сохранены." if restored else
                               "Снятые кадры можно сохранить.")
                    reason = context.get("camera_motion_error") or "Проход прерван."
                    self.fail(f"{reason} {message}")
        live_scan = self.video_job is not None and self.video_job.card is None
        if self.client is not None and not self.frozen and (not self.busy or live_scan):
            try:
                frame = self.client.get_frame(after_sequence=self.last_sequence)
                if frame is not None:
                    self.last_sequence = frame.sequence
                    if self.xiao_field_pending and not self.scan_active:
                        self.xiao_field_pending = False
                        height, width = frame.image.shape[:2]
                        if self.calibration is None or self.calibration.resolution != (width, height):
                            try:
                                self.apply_measured_field(measured_field_calibration(
                                    frame.image, R8_CAMERA_FIELD_MM, R8_CAMERA_CENTER_MM))
                            except (OSError, ValueError) as exc:
                                self.fail(exc)
                    self.display_frame(frame.image)
            except ValueError:
                self.canvas.delete("stale")
                self.canvas.create_text(15, 20, anchor="w", text="НЕТ СВЕЖЕГО КАДРА · не используйте изображение для измерений",
                                        fill="#ffcc66", tags="stale")
        for _ in range(8):
            try:
                token, result, error = self.events.get_nowait()
            except queue.Empty:
                break
            if token is not self.token:
                continue
            self.busy = False
            self.token = None
            self.token_camera = False
            done, self.on_done = self.on_done, None
            if error:
                self.fail("Не выполнено: " + error)
            else:
                try:
                    done(result)
                except Exception as exc:
                    self.fail(exc)
        self.timer = self.root.after(80, self.pump)

    def close(self):
        if self.closed:
            return
        self.stop_scan()
        self.closed = True
        self.token = None
        self.on_done = None
        self.disconnect()
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        self.root.destroy()
