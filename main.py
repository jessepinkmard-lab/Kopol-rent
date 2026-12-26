import sys
import sqlite3
import html
from array import array
from collections import OrderedDict
from functools import lru_cache
from hashlib import blake2b
from pathlib import Path
from datetime import datetime, timedelta
from time import perf_counter

from PySide2.QtCore import Qt, QTimer, QSizeF, QSize, QRectF
from PySide2.QtGui import (
    QFont, QKeySequence, QTextDocument, QFontDatabase, QPageSize,
    QPageLayout, QPixmap, QIcon, QPainter, QPen, QColor, QImage, qRgb
)
from PySide2.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFrame, QLabel, QPushButton,
    QToolButton, QVBoxLayout, QHBoxLayout, QGridLayout, QListWidget,
    QListWidgetItem, QMessageBox, QShortcut, QDialog, QCheckBox,
    QSpinBox, QLineEdit, QTextBrowser, QFormLayout, QDialogButtonBox,
    QGroupBox, QScrollArea, QSizePolicy, QGraphicsScene, QGraphicsView, QGraphicsTextItem,
    QGraphicsPixmapItem, QFileDialog, QInputDialog, QColorDialog, QFontDialog,
    QMenu, QComboBox
)
from PySide2.QtPrintSupport import QPrinter, QPrinterInfo
from rental_store import RentalStore, migrate_legacy_json


BASE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".tif", ".tiff")


THERMAL_WORK_DPI = 203      # typical 80 mm thermal printer head
THERMAL_TONE = 0.85         # <1 lightens mid-tones (thermal paper prints dark)

# Bounded, true LRU cache. Include the source signature and tone so replacing an
# image (even outside the device manager) cannot reuse an outdated conversion.
_THERMAL_MONO_CACHE = OrderedDict()
_CACHE_MAX_SIZE = 128
_RECEIPT_FIT_CACHE = OrderedDict()
_FIT_CACHE_MAX_SIZE = 512

# The same floating-point operations as the original quality-preserving path,
# but without one Python -> Qt call per input/output pixel.
_RED = tuple(0.299 * value for value in range(256))
_GREEN = tuple(0.587 * value for value in range(256))
_BLUE = tuple(0.114 * value for value in range(256))
_ALPHA = tuple(value / 255.0 for value in range(256))
_WHITE = tuple(255.0 * (1.0 - alpha) for alpha in _ALPHA)


def _image_buffer(image, writable=False):
    """Expose QImage storage on both older and newer PySide2 builds."""
    bits = image.bits() if writable else image.constBits()
    if hasattr(bits, "setsize"):
        size = image.sizeInBytes() if hasattr(image, "sizeInBytes") else image.byteCount()
        bits.setsize(size)
    return memoryview(bits).cast("B")


def thermal_mono_image(path, width_px, height_px):
    """Aspect-fit, white-composite, contrast-stretch and dither an icon once.

    Smooth scaling, the 1%/99% contrast limits, thermal tone and Qt's original
    1-bit diffusion are unchanged. Cache hits do no decoding/pixel processing.
    """
    width_px, height_px = max(1, int(width_px)), max(1, int(height_px))
    path = Path(path)
    try:
        stat = path.stat()
        fingerprint = None
        if sys.platform == "win32":
            # Windows ctime is creation time. A same-size edit that preserves
            # mtime must still invalidate the image, including on Windows 7.
            digest = blake2b(digest_size=16)
            with path.open("rb") as source:
                for block in iter(lambda: source.read(256 * 1024), b""):
                    digest.update(block)
            fingerprint = digest.digest()
    except OSError:
        return None
    cache_key = (str(path.absolute()), stat.st_size, stat.st_mtime_ns,
                 stat.st_ctime_ns, fingerprint, width_px, height_px, THERMAL_TONE)
    cached = _THERMAL_MONO_CACHE.get(cache_key)
    if cached is not None:
        _THERMAL_MONO_CACHE.move_to_end(cache_key)
        return cached

    image = QImage(str(path))
    if image.isNull():
        return None
    scale = min(width_px / float(image.width()), height_px / float(image.height()))
    out_w = max(1, int(round(image.width() * scale)))
    out_h = max(1, int(round(image.height() * scale)))
    scaled = image.scaled(out_w, out_h, Qt.IgnoreAspectRatio,
                          Qt.SmoothTransformation).convertToFormat(QImage.Format_ARGB32)
    # ARGB32 stores native-endian 0xAARRGGBB words, with exactly width*4 bytes/row.
    pixels = _image_buffer(scaled).cast("I")
    red, green, blue, alpha, white = _RED, _GREEN, _BLUE, _ALPHA, _WHITE
    grays = [
        (red[(argb >> 16) & 255] + green[(argb >> 8) & 255] + blue[argb & 255])
        * alpha[argb >> 24] + white[argb >> 24]
        for argb in pixels
    ]
    ordered = sorted(grays)
    low = ordered[int(len(ordered) * 0.01)]
    high = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
    span = max(1.0, high - low)

    toned = array("I")
    append = toned.append
    tone = THERMAL_TONE
    for gray in grays:
        value = (gray - low) / span
        value = 0.0 if value < 0 else (1.0 if value > 1 else value)
        level = int(round(255 * (value ** tone)))
        append(0xff000000 | (level * 0x010101))
    flat = QImage(out_w, out_h, QImage.Format_RGB32)
    _image_buffer(flat, writable=True)[:] = toned.tobytes()
    mono = flat.convertToFormat(QImage.Format_Mono, Qt.MonoOnly | Qt.DiffuseDither)
    _THERMAL_MONO_CACHE[cache_key] = mono
    if len(_THERMAL_MONO_CACHE) > _CACHE_MAX_SIZE:
        _THERMAL_MONO_CACHE.popitem(last=False)
    return mono


def clear_thermal_cache():
    """Call when device images or the receipt design change."""
    _THERMAL_MONO_CACHE.clear()
    _RECEIPT_FIT_CACHE.clear()


@lru_cache(maxsize=1)
def receipt_font_families():
    available = set(QFontDatabase().families())
    return tuple(f for f in ordered_font_families(
        ("SF Pro Display", "SF Pro Text", "Vazirmatn", "Vazir", "Tahoma"))
        if f in available) or ("Tahoma",)


def clear_receipt_font_cache():
    receipt_font_families.cache_clear()
    _RECEIPT_FIT_CACHE.clear()


def find_asset_image(asset_name):
    """Find an asset by base name, regardless of supported extension/case."""
    if not ASSETS_DIR.is_dir():
        return None

    wanted = asset_name.lower().replace(" ", "").replace("-", "").replace("_", "")
    accepted = (wanted,)
    try:
        candidates = []
        for path in ASSETS_DIR.iterdir():
            if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            stem = path.stem.lower().replace(" ", "").replace("-", "").replace("_", "")
            if stem in accepted:
                return path
            if any(alias in stem for alias in accepted if len(alias) >= 5):
                candidates.append(path)
        if len(candidates) == 1:
            return candidates[0]
    except Exception:
        return None
    return None


def load_asset_pixmap(asset_name, target_size):
    """Load and proportionally scale an image; return None if unavailable."""
    path = find_asset_image(asset_name)
    if path is None:
        return None

    pixmap = QPixmap(str(path))
    if pixmap.isNull():
        return None

    return pixmap.scaled(
        target_size,
        Qt.KeepAspectRatio,
        Qt.SmoothTransformation
    )


APP_LOADED_FAMILIES = []


def ordered_font_families(extra=()):
    """Fonts bundled in /fonts first (SF Pro, then Vazir), then safe fallbacks."""
    def rank(name):
        low = name.lower().replace(" ", "").replace("-", "")
        if "sfpro" in low:
            return 0
        if "vazir" in low:
            return 1
        return 2

    names = sorted(APP_LOADED_FAMILIES, key=rank)
    names += list(extra)
    result = []
    for name in names:
        if name not in result:
            result.append(name)
    return result


def load_app_fonts(app):
    """Load optional bundled Persian font and prefer available UI fonts."""
    font_dir = BASE_DIR / "fonts"

    if font_dir.exists():
        for pattern in ("*.ttf", "*.otf"):
            for font_file in sorted(font_dir.glob(pattern)):
                font_id = QFontDatabase.addApplicationFont(str(font_file))
                if font_id >= 0:
                    for family in QFontDatabase.applicationFontFamilies(font_id):
                        if family not in APP_LOADED_FAMILIES:
                            APP_LOADED_FAMILIES.append(family)

    available = set(QFontDatabase().families())
    families = []
    for family in ordered_font_families(
            ("SF Pro Text", "SF Pro Display", "Vazirmatn", "Vazir", "Tahoma", "Segoe UI")):
        if family in available and family not in families:
            families.append(family)

    app_font = QFont()
    # setFamilies is available in the Qt 5.15 builds commonly bundled with PySide2.
    # setFamily is retained as a fallback for older Qt 5 builds.
    try:
        app_font.setFamilies(families or ["Tahoma", "Segoe UI"])
    except AttributeError:
        app_font.setFamily(families[0] if families else "Tahoma")
    app_font.setPointSize(10)
    app.setFont(app_font)
    clear_receipt_font_cache()
    return families


APP_STYLE = """
QMainWindow, QWidget#root {
    background: #F1F4F8;
    color: #202633;
    font-family: "SF Pro Text", "SF Pro Display", "Vazirmatn", "Tahoma", "Segoe UI";
}
QFrame#sidebar, QFrame#panel {
    background: rgba(248, 250, 255, 232);
    border: 1px solid rgba(255, 255, 255, 245);
    border-top: 1px solid rgba(255, 255, 255, 255);
    border-radius: 22px;
}
QFrame#softPanel {
    background: rgba(231, 237, 248, 220);
    border: 1px solid rgba(255, 255, 255, 245);
    border-radius: 17px;
}
QLabel#brand { color: #D87945; font-size: 28px; font-weight: 800; }
QLabel#muted { color: #687386; font-size: 12px; }
QLabel#sectionTitle { color: #202633; font-size: 19px; font-weight: 700; }
QLabel#metricValue { color: #B96535; font-size: 17px; font-weight: 800; }
QPushButton {
    background: rgba(226, 233, 245, 235);
    color: #273144;
    border: 1px solid rgba(255, 255, 255, 245);
    border-radius: 12px;
    padding: 10px 14px;
    font-size: 13px;
}
QPushButton:hover {
    background: rgba(211, 224, 245, 250);
    border: 1px solid #C2D0E5;
}
QToolButton#scooterButton {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:1,
        stop:0 rgba(255,255,255,250),
        stop:0.55 rgba(239,244,252,245),
        stop:1 rgba(222,231,245,245));
    color: #202A3A;
    border: 1px solid rgba(255,255,255,255);
    border-top: 1px solid #FFFFFF;
    border-radius: 18px;
    min-height: 164px;
    padding: 10px 7px;
    font-size: 13px;
    font-weight: 700;
}
QToolButton#scooterButton:hover {
    background: rgba(225, 235, 250, 255);
    border: 1px solid #B9CBE5;
}
QPushButton#primary {
    background: #E99A68;
    color: #342116;
    border: 1px solid #F3C5A7;
    border-radius: 14px;
    padding: 14px;
    font-size: 14px;
    font-weight: 800;
}
QPushButton#primary:hover { background: #F1B187; }
QPushButton#danger {
    background: #F4DDE2;
    border: 1px solid #EBC2CB;
    color: #963F50;
}
QListWidget {
    background: rgba(241, 245, 252, 245);
    color: #202A3A;
    border: 1px solid #D7E0EE;
    border-radius: 15px;
    padding: 7px;
    outline: none;
}
QListWidget::item {
    background: rgba(255, 255, 255, 245);
    color: #202A3A;
    border: 1px solid #E0E7F1;
    border-radius: 10px;
    padding: 11px;
    margin: 4px;
}
QListWidget::item:selected {
    background: #F6DCCB;
    color: #382719;
    border: 1px solid #E7B995;
}
"""


PRICE_PER_DEVICE = 3_000_000
MINUTES_PER_DEVICE = 10
RECEIPT_WIDTH_MM = 80
RECEIPT_HEIGHT_MM = 60


def receipt_tile_size(visible_count):
    """Use the same physical image sizes for printing and idle preloading."""
    band_h = RECEIPT_HEIGHT_MM - 0.5 - 25.0 - 0.7 - 11.0
    gap = 1.5
    if visible_count <= 4:
        count = max(1, visible_count)
        return min(band_h - 1.0, (76.0 - (count - 1) * gap) / count)
    return min((band_h - 1.0 - gap) / 2.0, (76.0 - 3 * gap) / 4.0)


def receipt_image_side_mm(tile, amount=1):
    pad = 0.05 * tile
    name_h = max(2.1, 0.17 * tile)
    qty_h = 0.14 * tile if amount > 1 else 0.0
    return min(tile - 2 * pad, tile - 2 * pad - name_h - qty_h)


def database_path():
    if sys.platform == "win32":
        base = Path.home() / "AppData" / "Local" / "KopolRent"
    else:
        base = Path.home() / ".kopolrent"
    base.mkdir(parents=True, exist_ok=True)
    return base / "kopol_rent.db"


class KopolRent(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("KOPOL RENT | Rental Management")
        self.resize(1240, 790)
        self.setMinimumSize(1080, 700)
        self._normal_geometry = None
        self.fullscreen_shortcut = QShortcut(QKeySequence("F11"), self)
        self.fullscreen_shortcut.activated.connect(self.toggle_fullscreen)
        # Keep the window opaque: Windows 7 can render translucent gaps as black.
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setStyleSheet("QMainWindow { background-color: #F1F4F8; }")

        self.db_path = database_path()
        self.store = RentalStore(self.db_path)
        self.receipt_design = self.load_receipt_design()
        self.init_database()
        self.devices = self.load_devices()
        self.cart = []
        self.receipt_number = self.get_next_receipt_number()
        self.shortcuts = []

        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(12)
        outer.addWidget(self.make_sidebar())
        outer.addWidget(self.make_catalog_panel(), 4)
        outer.addWidget(self.make_cart_panel(), 3)

        self.install_shortcuts()
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self.update_clock)
        self.clock_timer.start(1000)
        self.update_clock()
        self.refresh_cart()
        self.rental_timer = QTimer(self)
        self.rental_timer.timeout.connect(self.update_active_rentals)
        self.rental_timer.start(1000)
        self.update_active_rentals()
        self._thermal_preload_timer = QTimer(self)
        self._thermal_preload_timer.timeout.connect(self._preload_next_thermal_image)
        self.schedule_thermal_preload()

    def schedule_thermal_preload(self):
        # Yield between images so keyboard/cart interaction stays responsive.
        # Eight-device sizes come first; printing can always fill any cache miss.
        def jobs():
            paths = [self.device_image_path(device) for device in self.devices]
            logo = find_asset_image("logo")
            seen = set()
            for dpi in (THERMAL_WORK_DPI, 300):
                sizes = [(logo, max(1, int(round(9.0 * dpi / 25.4))))]
                for count in (8, 4, 1):
                    tile = receipt_tile_size(count)
                    for amount in (1, 2):
                        side = max(1, int(round(receipt_image_side_mm(tile, amount) * dpi / 25.4)))
                        sizes.extend((path, side) for path in paths)
                for path, side in sizes:
                    if path is None:
                        continue
                    key = (str(path.absolute()), side)
                    if key in seen:
                        continue
                    # Never evict the high-priority conversions merely by
                    # warming lower-priority sizes for a large device catalog.
                    if len(seen) >= _CACHE_MAX_SIZE:
                        return
                    seen.add(key)
                    yield path, side, side

        self._thermal_preload_jobs = jobs()
        self._thermal_preload_timer.start(15)

    def _preload_next_thermal_image(self):
        try:
            job = next(self._thermal_preload_jobs)
        except StopIteration:
            self._thermal_preload_timer.stop()
            return
        try:
            thermal_mono_image(*job)
        except Exception:
            # Preloading is optional. A real print still reports any error.
            pass

    def init_database(self):
        with sqlite3.connect(self.db_path) as con:
            con.execute("""
                CREATE TABLE IF NOT EXISTS rentals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_number INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    devices_json TEXT NOT NULL,
                    device_count INTEGER NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    total_amount INTEGER NOT NULL
                )
            """)
            # Older versions declared receipt_number UNIQUE. A 24-hour reset
            # requires repeated visible receipt numbers, so migrate safely.
            indexes = con.execute("PRAGMA index_list(rentals)").fetchall()
            has_unique_receipt = False
            for index in indexes:
                if int(index[2]) == 1:
                    columns = con.execute(
                        "PRAGMA index_info({})".format(index[1])
                    ).fetchall()
                    if any(column[2] == "receipt_number" for column in columns):
                        has_unique_receipt = True
                        break
            if has_unique_receipt:
                con.execute("""
                    CREATE TABLE rentals_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        receipt_number INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        devices_json TEXT NOT NULL,
                        device_count INTEGER NOT NULL,
                        duration_minutes INTEGER NOT NULL,
                        total_amount INTEGER NOT NULL
                    )
                """)
                con.execute("""
                    INSERT INTO rentals_new
                    (id, receipt_number, created_at, devices_json, device_count,
                     duration_minutes, total_amount)
                    SELECT id, receipt_number, created_at, devices_json,
                           device_count, duration_minutes, total_amount
                    FROM rentals
                """)
                con.execute("DROP TABLE rentals")
                con.execute("ALTER TABLE rentals_new RENAME TO rentals")

            con.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            con.execute(
                "INSERT OR IGNORE INTO app_settings(key, value) VALUES('next_receipt', '1')"
            )
            con.execute(
                "INSERT OR IGNORE INTO app_settings(key, value) VALUES('receipt_reset_at', ?)",
                (datetime.now().isoformat(timespec="seconds"),)
            )

        self.ensure_receipt_cycle()

    def device_for_ref(self, reference):
        return next((device for device in self.devices
                     if device.get("id") == reference or device["name"] == reference), None)

    def device_name(self, reference):
        device = self.device_for_ref(reference)
        return device["name"] if device else str(reference)

    def cart_names(self, items=None):
        return [self.device_name(reference) for reference in (self.cart if items is None else items)]

    def rental_minutes(self, items):
        return max((max(1, int((self.device_for_ref(reference) or {}).get(
            "duration", MINUTES_PER_DEVICE))) for reference in items), default=0)

    def device_price(self, reference):
        device = self.device_for_ref(reference)
        return int(device.get("price", PRICE_PER_DEVICE)) if device else PRICE_PER_DEVICE

    def cart_total(self, items=None):
        items = self.cart if items is None else items
        return sum(self.device_price(name) for name in items)

    def reset_receipt_number(self):
        answer = QMessageBox.question(
            self, "ریست شماره فاکتور",
            "شماره فاکتور بعدی به ۱ برگردانده شود؟\n"
            "اجاره‌های ذخیره‌شده تغییری نمی‌کنند.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if answer != QMessageBox.Yes:
            return
        now = datetime.now()
        with sqlite3.connect(self.db_path) as con:
            con.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES('next_receipt', '1')"
            )
            con.execute(
                "INSERT OR REPLACE INTO app_settings(key, value) VALUES('receipt_reset_at', ?)",
                (now.isoformat(timespec="seconds"),)
            )
        self.receipt_number = 1
        self.refresh_cart()

    def ensure_receipt_cycle(self):
        """Reset the visible invoice sequence after each elapsed 24-hour period."""
        now = datetime.now()
        with sqlite3.connect(self.db_path) as con:
            row = con.execute(
                "SELECT value FROM app_settings WHERE key='receipt_reset_at'"
            ).fetchone()
            try:
                reset_at = datetime.fromisoformat(row[0]) if row else now
            except (TypeError, ValueError):
                reset_at = now

            if now - reset_at >= timedelta(hours=24) or now < reset_at:
                con.execute(
                    "UPDATE app_settings SET value='1' WHERE key='next_receipt'"
                )
                con.execute(
                    "INSERT OR REPLACE INTO app_settings(key, value) VALUES('receipt_reset_at', ?)",
                    (now.isoformat(timespec="seconds"),)
                )

    def get_next_receipt_number(self):
        with sqlite3.connect(self.db_path) as con:
            row = con.execute(
                "SELECT value FROM app_settings WHERE key='next_receipt'"
            ).fetchone()
        return int(row[0]) if row else 1

    def save_rental(self):
        import json
        self.ensure_receipt_cycle()
        now = datetime.now()
        count = len(self.cart)
        duration = self.rental_minutes(self.cart)
        total = self.cart_total(self.cart)
        devices_json = json.dumps(self.cart_names(), ensure_ascii=False)
        created_text = now.isoformat(timespec="seconds")

        units = []
        for reference in self.cart:
            device = self.device_for_ref(reference)
            if device is None or device.get("status", "Available") != "Available":
                raise ValueError("A selected device is unavailable")
            units.append({"id": device["id"], "name": device["name"],
                          "duration": device.get("duration", MINUTES_PER_DEVICE),
                          "price": device.get("price", PRICE_PER_DEVICE)})
        receipt_no = self.get_next_receipt_number()
        rental_id, session_ids = self.store.stage_rental(units, receipt_no, now)
        self._pending_session_ids = session_ids
        self._last_saved_rental_id = rental_id
        self.receipt_number = receipt_no + 1
        return receipt_no, now, duration, total

    def rollback_rental(self, receipt_no, created_at, rental_id=None):
        """Undo only the rental created by this print attempt if printing fails."""
        with sqlite3.connect(self.db_path) as con:
            if rental_id is not None:
                self.store.rollback_staged_rental(rental_id, receipt_no)
            else:
                con.execute(
                    "DELETE FROM rentals WHERE receipt_number=? AND created_at=?",
                    (receipt_no, created_at.isoformat(timespec="seconds"))
                )
            row = con.execute(
                "SELECT value FROM app_settings WHERE key='next_receipt'"
            ).fetchone()
            if row and row[0] == str(receipt_no + 1):
                con.execute(
                    "UPDATE app_settings SET value=? WHERE key='next_receipt'",
                    (str(receipt_no),)
                )
                self.receipt_number = receipt_no

    def showEvent(self, event):
        super().showEvent(event)
        self.apply_windows_glass_backdrop()

    def apply_windows_glass_backdrop(self):
        # Windows 7 has no Windows 11 Mica/Acrylic backdrop API.
        if sys.platform != "win32":
            return
        try:
            if sys.getwindowsversion().major < 10:
                return
        except Exception:
            return
        try:
            import ctypes
            from ctypes import wintypes
            hwnd = int(self.winId())
            dwmapi = ctypes.windll.dwmapi
            backdrop_type = ctypes.c_int(3)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), 38, ctypes.byref(backdrop_type),
                ctypes.sizeof(backdrop_type)
            )
            dark_mode = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), 20, ctypes.byref(dark_mode),
                ctypes.sizeof(dark_mode)
            )
        except Exception:
            pass

    def make_sidebar(self):
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(76)
        layout = QVBoxLayout(side)
        layout.setContentsMargins(10, 15, 10, 15)
        layout.addStretch()
        settings = QPushButton("⚙")
        settings.setToolTip("تنظیمات برنامه")
        settings.setFixedHeight(52)
        settings.setStyleSheet(
            "font-size:22px; color:#354258; background:#E4EAF4; "
            "border:1px solid #D5DFEC; border-radius:13px;"
        )
        settings.clicked.connect(self.open_settings)
        layout.addWidget(settings)

        fullscreen_btn = QPushButton("⛶")
        fullscreen_btn.setToolTip("تمام‌صفحه کردن برنامه (F11)")
        fullscreen_btn.setFixedHeight(52)
        fullscreen_btn.setStyleSheet(
            "font-size:23px; color:#354258; background:#E4EAF4; "
            "border:1px solid #D5DFEC; border-radius:13px;"
        )
        fullscreen_btn.clicked.connect(self.toggle_fullscreen)
        layout.addWidget(fullscreen_btn)
        return side

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            if self._normal_geometry is not None:
                self.setGeometry(self._normal_geometry)
        else:
            self._normal_geometry = self.geometry()
            self.showFullScreen()

    def exit_fullscreen(self):
        if self.isFullScreen():
            self.toggle_fullscreen()

    def open_settings(self):
        QMessageBox.information(
            self, "تنظیمات",
            f"مسیر ذخیره اطلاعات اجاره‌ها:\n{self.db_path}\n\n"
            "فونت رابط: SF Pro در صورت نصب؛ فونت فارسی Vazirmatn "
            "در صورت وجود در پوشه fonts یا نصب در ویندوز."
        )

    def make_catalog_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(28, 26, 28, 26)
        layout.setSpacing(15)

        header = QHBoxLayout()
        logo_label = QLabel()
        logo_label.setFixedSize(58, 58)
        logo_label.setAlignment(Qt.AlignCenter)
        logo_pixmap = load_asset_pixmap("logo", QSize(54, 54))
        if logo_pixmap is not None:
            logo_label.setPixmap(logo_pixmap)
        else:
            logo_label.setText("KR")
            logo_label.setStyleSheet(
                "color:#D87945; background:#F8E8DE; border:1px solid #F0D2C0;"
                "border-radius:14px; font-size:18px; font-weight:800;"
            )
        header.addWidget(logo_label)

        titles = QVBoxLayout()
        brand = QLabel("KOPOL RENT")
        brand.setObjectName("brand")
        subtitle = QLabel("KOPOL SCOOTER  |  سیستم مدیریت اجاره")
        subtitle.setObjectName("muted")
        titles.addWidget(brand)
        titles.addWidget(subtitle)
        header.addLayout(titles)
        header.addStretch()

        self.clock_label = QLabel("--:--:--")
        self.clock_label.setStyleSheet(
            "color:#263247; background:#E8EEF7; border:1px solid #D4DEEC;"
            "border-radius:11px; padding:10px 14px; font-size:14px;"
            "font-weight:700;"
        )
        header.addWidget(self.clock_label)
        layout.addLayout(header)

        section_row = QHBoxLayout()
        section = QLabel("انتخاب دستگاه")
        section.setObjectName("sectionTitle")
        section_row.addWidget(section)
        section_row.addStretch()
        self.manage_devices_button = QPushButton("+")
        self.manage_devices_button.setToolTip("مدیریت نام، تصویر و کلید میانبر اسکوترها")
        self.manage_devices_button.setFixedSize(42, 42)
        self.manage_devices_button.setStyleSheet(
            "QPushButton { background:#E8EEF7; color:#263247; border:1px solid #D4DEEC;"
            "border-radius:12px; font-size:25px; font-weight:700; }"
            "QPushButton:hover { background:#DCE6F3; }"
        )
        self.manage_devices_button.clicked.connect(self.open_add_device_dialog)
        section_row.addWidget(self.manage_devices_button)
        layout.addLayout(section_row)

        hint = QLabel("برای افزودن دستگاه، روی کارت آن کلیک کن یا کلید میانبرش را بزن.")
        hint.setObjectName("muted")
        layout.addWidget(hint)

        self.device_grid = QGridLayout()
        self.device_grid.setHorizontalSpacing(18)
        self.device_grid.setVerticalSpacing(16)
        self.device_grid.setColumnStretch(0, 1)
        self.device_grid_host = QWidget()
        self.device_grid_host.setLayout(self.device_grid)
        self.device_scroll = QScrollArea()
        self.device_scroll.setWidgetResizable(True)
        self.device_scroll.setFrameShape(QFrame.NoFrame)
        self.device_scroll.setWidget(self.device_grid_host)
        layout.addWidget(self.device_scroll, 1)
        self.rebuild_device_cards()

        info = QFrame()
        info.setObjectName("softPanel")
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(15, 13, 15, 13)
        info_layout.setSpacing(5)
        note = QLabel("تعرفه اجاره")
        note.setStyleSheet("color:#687386; font-size:12px;")
        rate = QLabel("تعرفه هر دستگاه در تنظیمات همان دستگاه تعیین می‌شود")
        rate.setStyleSheet("color:#B96535; font-size:13px; font-weight:800;")
        info_layout.addWidget(note)
        info_layout.addWidget(rate)
        layout.addWidget(info)
        return panel

    def rebuild_device_cards(self):
        available_width = max(250, self.device_scroll.viewport().width())
        columns = max(1, available_width // 270)
        if (getattr(self, "_device_grid_columns", None) == columns and
                self.device_grid.count() == len(self.devices)):
            self.update_active_rentals()
            return
        self._device_grid_columns = columns
        self._device_buttons = {}
        while self.device_grid.count():
            item = self.device_grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        for index, device in enumerate(self.devices):
            name = device["name"]
            key = device["shortcut"]
            button = QToolButton()
            button.setObjectName("scooterButton")
            button.setLayoutDirection(Qt.RightToLeft)
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            status = device.get("status", "Available")
            status_label = {"Available": "آماده", "Broken": "خراب", "Under Maintenance": "در تعمیر"}.get(status, status)
            button.setText("{}\nمیانبر: {}\n{}".format(name, key or "—", status_label))
            button.setCursor(Qt.PointingHandCursor)
            button.setFocusPolicy(Qt.NoFocus)
            button.setIconSize(QSize(112, 94))
            button.setMinimumSize(238, 122)
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            if status != "Available":
                button.setStyleSheet("QToolButton { color:#717987; background:#E5E8ED; border:1px solid #D4D9E1; border-radius:16px; padding:10px; text-align:left; }")

            image_path = self.device_image_path(device)
            if image_path and image_path.exists():
                pixmap = QPixmap(str(image_path))
                if not pixmap.isNull():
                    button.setIcon(QIcon(pixmap.scaled(
                        QSize(112, 94), Qt.KeepAspectRatio, Qt.SmoothTransformation
                    )))
            if button.icon().isNull():
                button.setText("{}\nمیانبر: {}\n{}".format(name, key or "—", status_label))

            button.clicked.connect(lambda checked=False, d=device: self.add_device(d["id"]))
            button.setContextMenuPolicy(Qt.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda point, b=button, d=device: self.open_device_context_menu(b, point, d))
            self._device_buttons[device["id"]] = button
            self.device_grid.addWidget(button, index // columns, index % columns)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "device_scroll"):
            columns = max(1, self.device_scroll.viewport().width() // 270)
            if columns != getattr(self, "_device_grid_columns", None):
                self.rebuild_device_cards()

    def open_add_device_dialog(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("افزودن دستگاه")
        dialog.setLayoutDirection(Qt.RightToLeft)
        form = QFormLayout(dialog)
        name_edit = QLineEdit()
        shortcut_edit = QLineEdit()
        shortcut_edit.setMaxLength(1)
        image_edit = QLineEdit()
        image_edit.setReadOnly(True)
        image_button = QPushButton("انتخاب تصویر")
        image_row = QHBoxLayout()
        image_row.addWidget(image_edit, 1)
        image_row.addWidget(image_button)
        image_button.clicked.connect(lambda: self._choose_device_image(dialog, image_edit))
        group_box = QComboBox()
        group_box.addItems(["Adult", "Child"])
        price_box = QSpinBox()
        price_box.setRange(0, 2_000_000_000)
        price_box.setValue(PRICE_PER_DEVICE)
        duration_box = QSpinBox()
        duration_box.setRange(1, 10080)
        duration_box.setValue(MINUTES_PER_DEVICE)
        status_box = QComboBox()
        status_box.addItems(["Available", "Broken", "Under Maintenance"])
        form.addRow("نام دستگاه", name_edit)
        form.addRow("تصویر", image_row)
        form.addRow("میانبر (اختیاری)", shortcut_edit)
        form.addRow("گروه", group_box)
        form.addRow("قیمت هر واحد (ریال)", price_box)
        form.addRow("مدت هر واحد (دقیقه)", duration_box)
        form.addRow("وضعیت", status_box)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if not dialog.exec_():
            return
        name = name_edit.text().strip()
        shortcut = shortcut_edit.text().strip()
        if not name or (shortcut and (not shortcut.isascii() or not shortcut.isalnum())):
            QMessageBox.warning(self, "اطلاعات نامعتبر", "نام لازم است و میانبر باید یک حرف یا عدد انگلیسی باشد.")
            return
        if shortcut and any(item.get("shortcut", "").casefold() == shortcut.casefold()
                            for item in self.devices):
            QMessageBox.warning(self, "میانبر تکراری", "این میانبر قبلاً استفاده شده است.")
            return
        import uuid
        self.devices.append({"id": uuid.uuid4().hex, "name": name,
            "shortcut": shortcut, "image_name": "", "image_path": image_edit.text(),
            "builtin": False, "price": price_box.value(), "duration": duration_box.value(),
            "group": group_box.currentText(), "status": status_box.currentText()})
        self.save_devices()
        self._device_grid_columns = None
        self.rebuild_device_cards()
        self.install_shortcuts()

    def _choose_device_image(self, parent, target):
        source, _ = QFileDialog.getOpenFileName(parent, "انتخاب تصویر دستگاه", "", "تصاویر (*.png *.jpg *.jpeg *.bmp *.webp)")
        if source:
            try:
                target.setText(self.copy_device_image(source))
            except Exception as exc:
                QMessageBox.warning(parent, "تصویر نامعتبر", str(exc))

    def open_device_context_menu(self, button, point, device):
        menu = QMenu(button)
        edit_menu = menu.addMenu("ویرایش دستگاه")
        for label, field in (("نام", "name"), ("تصویر", "image_path"),
                             ("میانبر", "shortcut"), ("گروه", "group"),
                             ("قیمت", "price"), ("مدت اجاره", "duration"),
                             ("وضعیت", "status")):
            action = edit_menu.addAction("ویرایش " + label)
            action.triggered.connect(lambda checked=False, d=device, f=field: self.edit_device_property(d, f))
        delete_action = menu.addAction("حذف دستگاه")
        delete_action.triggered.connect(lambda checked=False, d=device: self.delete_device(d))
        with sqlite3.connect(self.db_path) as con:
            active = con.execute("SELECT id FROM rental_sessions WHERE device_id=? AND status='active'", (device["id"],)).fetchall()
        if active:
            cancel_action = menu.addAction("لغو اجاره فعال")
            cancel_action.triggered.connect(lambda checked=False, d=device: self.cancel_device_rentals(d))
        menu.exec_(button.mapToGlobal(point))

    def edit_device_property(self, device, field):
        if device not in self.devices:
            return
        if field == "image_path":
            source, _ = QFileDialog.getOpenFileName(self, "انتخاب تصویر", "", "تصاویر (*.png *.jpg *.jpeg *.bmp *.webp)")
            if not source:
                return
            try:
                device[field] = self.copy_device_image(source)
            except Exception as exc:
                QMessageBox.warning(self, "تصویر نامعتبر", str(exc))
                return
        elif field in ("name", "shortcut"):
            value, ok = QInputDialog.getText(self, "ویرایش دستگاه", "نام:" if field == "name" else "میانبر (اختیاری):", QLineEdit.Normal, device.get(field, ""))
            if not ok:
                return
            value = value.strip()
            if field == "name" and not value:
                return
            if field == "shortcut" and value and (len(value) != 1 or not value.isascii() or not value.isalnum()):
                QMessageBox.warning(self, "میانبر نامعتبر", "یک حرف یا عدد انگلیسی وارد کنید.")
                return
            if field == "shortcut" and value and any(
                    other is not device and
                    other.get("shortcut", "").casefold() == value.casefold()
                    for other in self.devices):
                QMessageBox.warning(self, "میانبر تکراری", "این میانبر قبلاً استفاده شده است.")
                return
            device[field] = value
        elif field == "group":
            values = ["Adult", "Child"]
            value, ok = QInputDialog.getItem(self, "گروه دستگاه", "گروه:", values, values.index(device.get("group", "Adult")), False)
            if not ok:
                return
            device[field] = value
        elif field == "status":
            values = ["Available", "Broken", "Under Maintenance"]
            labels = ["آماده", "خراب", "در تعمیر"]
            index = values.index(device.get("status", "Available"))
            value, ok = QInputDialog.getItem(self, "وضعیت دستگاه", "وضعیت:", labels, index, False)
            if not ok:
                return
            device[field] = values[labels.index(value)]
        else:
            current = int(device.get(field, MINUTES_PER_DEVICE if field == "duration" else 0))
            label = "مدت هر واحد (دقیقه):" if field == "duration" else "قیمت هر واحد (ریال):"
            value, ok = QInputDialog.getInt(self, "تعرفه دستگاه", label, current, 1 if field == "duration" else 0, 10080 if field == "duration" else 2_000_000_000)
            if not ok:
                return
            device[field] = value
        self.save_devices()
        self._device_grid_columns = None
        self.rebuild_device_cards()
        self.install_shortcuts()
        self.refresh_cart()

    def delete_device(self, device):
        if self.store.has_active_sessions_for_device(device["id"]):
            QMessageBox.warning(self, "دستگاه در حال اجاره", "این دستگاه اجاره فعال دارد و تا پایان یا لغو آن حذف نمی‌شود.")
            return
        if QMessageBox.question(self, "حذف دستگاه", "دستگاه «{}» از فهرست حذف شود؟\nسوابق اجاره حفظ می‌شوند.".format(device["name"]), QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.devices = [item for item in self.devices if item["id"] != device["id"]]
        self.cart = [reference for reference in self.cart if reference != device["id"]]
        self.save_devices()
        self._device_grid_columns = None
        self.rebuild_device_cards()
        self.install_shortcuts()
        self.refresh_cart()

    def cancel_device_rentals(self, device):
        sessions = [session["id"] for session in self.store.active_sessions() if session["device_id"] == device["id"]]
        if not sessions:
            return
        if QMessageBox.question(self, "لغو اجاره", "اجاره فعال لغو شود؟ سوابق مالی حفظ می‌شوند.", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        for session_id in sessions:
            self.store.cancel_session(session_id)
        self.update_active_rentals()

    def open_extension_dialog(self):
        sessions = self.store.active_sessions()
        if not sessions:
            QMessageBox.information(self, "تمدید اجاره", "اجاره فعالی برای تمدید وجود ندارد.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("تمدید اجاره فعال")
        dialog.setLayoutDirection(Qt.RightToLeft)
        layout = QVBoxLayout(dialog)
        listing = QListWidget()
        for session in sessions:
            try:
                remaining = max(0, int((datetime.fromisoformat(session["expires_at"]) - datetime.now()).total_seconds()))
            except (TypeError, ValueError):
                remaining = 0
            item = QListWidgetItem("{} | {:02d}:{:02d} | +{} دقیقه".format(
                session["device_name"], remaining // 60, remaining % 60, session["duration"]))
            item.setData(Qt.UserRole, session["id"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            listing.addItem(item)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if not dialog.exec_():
            return
        selected = [listing.item(i).data(Qt.UserRole) for i in range(listing.count())
                    if listing.item(i).checkState() == Qt.Checked]
        if selected:
            self.print_extension_invoice(selected)

    def print_extension_invoice(self, session_ids):
        sessions = [session for session in self.store.active_sessions() if session["id"] in session_ids]
        if not sessions:
            QMessageBox.information(self, "تمدید اجاره", "اجاره‌های انتخاب‌شده دیگر فعال نیستند.")
            return
        printer_info = QPrinterInfo.defaultPrinter()
        if printer_info.isNull():
            QMessageBox.warning(self, "چاپگر پیدا نشد", "ابتدا چاپگر پیش‌فرض را تنظیم کنید.")
            return
        receipt_no = self.get_next_receipt_number()
        now = datetime.now()
        names = [session["device_name"] for session in sessions]
        duration = max((int(session["duration"]) + max(1, int(next((
            device.get("duration", MINUTES_PER_DEVICE) for device in self.devices
            if device["id"] == session["device_id"]), MINUTES_PER_DEVICE)))
                        for session in sessions), default=0)
        total = sum(int(next((device["price"] for device in self.devices
                              if device["id"] == session["device_id"]), session["amount"]))
                    for session in sessions)
        extension_receipt_id = None
        extension_printed = False
        printer = QPrinter(QPrinter.HighResolution)
        printer.setPrinterName(printer_info.printerName())
        printer.setDocName("KOPOL rental extension")
        printer.setPageSize(QPageSize(QSizeF(RECEIPT_WIDTH_MM, RECEIPT_HEIGHT_MM),
                                      QPageSize.Unit.Millimeter, "KOPOL 80x60mm"))
        printer.setPageOrientation(QPageLayout.Portrait)
        printer.setFullPage(True)
        printer.setPageMargins(0, 0, 0, 0, QPrinter.Millimeter)
        try:
            extension_receipt_id, unused_rows = self.store.stage_extension(session_ids, receipt_no, now)
            self.paint_receipt(printer, receipt_no, now, duration, total, cart_items=names)
            if printer.printerState() in (QPrinter.Error, QPrinter.Aborted):
                raise RuntimeError("چاپ فاکتور تمدید ناموفق بود.")
            extension_printed = True
            self.store.commit_extension(extension_receipt_id, datetime.now())
            extension_receipt_id = None
            self.receipt_number = self.get_next_receipt_number()
            self.refresh_cart()
            self.update_active_rentals()
        except Exception as exc:
            if extension_receipt_id is not None and not extension_printed:
                try:
                    self.store.rollback_staged_extension(extension_receipt_id, receipt_no)
                except Exception:
                    pass
            if extension_printed:
                message = "فاکتور چاپ شد، اما به‌روزرسانی اجاره در پایگاه داده کامل نشد. رکورد چاپ‌شده حفظ شده است.\n\n{}".format(exc)
            else:
                message = str(exc)
            QMessageBox.critical(self, "تمدید انجام نشد", message)

    def update_active_rentals(self):
        expired = self.store.mark_expired()
        active = self.store.active_sessions()
        grouped = {}
        for session in active:
            try:
                remaining = max(0, int((datetime.fromisoformat(session["expires_at"]) - datetime.now()).total_seconds()))
            except (TypeError, ValueError):
                remaining = 0
            grouped.setdefault(session["device_id"], []).append(remaining)
        for device in self.devices:
            button = self._device_buttons.get(device["id"]) if hasattr(self, "_device_buttons") else None
            if button is None:
                continue
            remaining = grouped.get(device["id"], [])
            status = {"Available": "آماده", "Broken": "خراب", "Under Maintenance": "در تعمیر"}.get(device.get("status", "Available"), "آماده")
            if remaining:
                status = "زمان: " + " | ".join("{:02d}:{:02d}".format(value // 60, value % 60) for value in remaining)
            button.setText("{}\nمیانبر: {}\n{}".format(device["name"], device.get("shortcut") or "—", status))
        if expired:
            QApplication.beep()
            QMessageBox.warning(self, "پایان زمان اجاره", "زمان اجاره به پایان رسید: " + "، ".join(row[1] for row in expired))

    def make_cart_panel(self):
        panel = QFrame()
        panel.setObjectName("panel")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(20, 22, 20, 20)
        layout.setSpacing(13)
        title = QLabel("سبد اجاره")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        self.cart_count = QLabel("۰ دستگاه انتخاب شده")
        self.cart_count.setObjectName("muted")
        layout.addWidget(self.cart_count)
        self.cart_list = QListWidget()
        self.cart_list.setSpacing(3)
        layout.addWidget(self.cart_list, 1)

        remove_row = QHBoxLayout()
        remove_btn = QPushButton("حذف مورد انتخاب‌شده")
        remove_btn.setStyleSheet("font-weight:700;")
        remove_btn.clicked.connect(self.remove_selected)
        clear_btn = QPushButton("خالی‌کردن سبد")
        clear_btn.setStyleSheet("font-weight:700;")
        clear_btn.setObjectName("danger")
        clear_btn.clicked.connect(self.clear_cart)
        remove_row.addWidget(remove_btn)
        remove_row.addWidget(clear_btn)
        layout.addLayout(remove_row)

        summary = QFrame()
        summary.setObjectName("softPanel")
        summary_layout = QVBoxLayout(summary)
        summary_layout.setContentsMargins(15, 13, 15, 13)
        summary_layout.setSpacing(10)
        self.total_label = QLabel("۰ ریال")
        self.total_label.setObjectName("metricValue")
        self.duration_label = QLabel("۰ دقیقه")
        self.duration_label.setObjectName("metricValue")
        self.end_label = QLabel("--:--:--")
        self.end_label.setObjectName("metricValue")
        summary_layout.addWidget(self.make_summary_row("مبلغ کل", self.total_label))
        summary_layout.addWidget(self.make_summary_row("مدت اجاره", self.duration_label))
        summary_layout.addWidget(self.make_summary_row("ساعت پایان تخمینی", self.end_label))
        layout.addWidget(summary)

        self.receipt_label = QLabel()
        self.receipt_label.setStyleSheet("color:#B96535; font-weight:700;")
        self.receipt_label.setAlignment(Qt.AlignRight)
        layout.addWidget(self.receipt_label)

        print_btn = QPushButton("ثبت و چاپ فاکتور")
        print_btn.setObjectName("primary")
        print_btn.clicked.connect(self.register_and_print)
        layout.addWidget(print_btn)
        extend_btn = QPushButton("+ تمدید اجاره فعال")
        extend_btn.setObjectName("primary")
        extend_btn.clicked.connect(self.open_extension_dialog)
        layout.addWidget(extend_btn)
        reset_btn = QPushButton("ریست شماره فاکتور")
        reset_btn.clicked.connect(self.reset_receipt_number)
        layout.addWidget(reset_btn)
        foot = QLabel("اطلاعات اجاره‌ها در پایگاه داده محلی ذخیره می‌شود.")
        foot.setObjectName("muted")
        foot.setWordWrap(True)
        layout.addWidget(foot)
        return panel

    def make_summary_row(self, title, value_label):
        row = QHBoxLayout()
        name = QLabel(title)
        name.setStyleSheet("color:#687386; font-size:12px;")
        row.addWidget(name)
        row.addStretch()
        row.addWidget(value_label)
        wrapper = QWidget()
        wrapper.setLayout(row)
        return wrapper

    def install_shortcuts(self):
        for shortcut in getattr(self, "shortcuts", []):
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self.shortcuts = []

        for device in self.devices:
            name = device["name"]
            key = device["shortcut"]
            if not key:
                continue
            shortcut = QShortcut(QKeySequence(key.upper()), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(lambda device_id=device.get("id"): self.add_device(device_id))
            self.shortcuts.append(shortcut)

        for key, callback in [
            (Qt.Key_Escape, self.remove_selected),
            (Qt.Key_Delete, self.clear_cart),
            (Qt.Key_Return, self.register_and_print),
            (Qt.Key_Enter, self.register_and_print),
        ]:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(callback)
            self.shortcuts.append(shortcut)

    @staticmethod
    def clean_price(value):
        try:
            price = int(value)
        except (TypeError, ValueError):
            return PRICE_PER_DEVICE
        return price if price >= 0 else PRICE_PER_DEVICE

    def device_store_path(self):
        return self.db_path.parent / "devices.json"

    def load_devices(self):
        migrate_legacy_json(self.store, self.device_store_path())
        devices = []
        for item in self.store.list_devices():
            item.update(image_name="", builtin=False)
            devices.append(item)
        self._loaded_device_ids = {item["id"] for item in devices}
        return devices

    def save_devices(self):
        previous_ids = getattr(self, "_loaded_device_ids", set())
        self.devices = self.store.save_catalog(self.devices, previous_ids)
        self._loaded_device_ids = {device["id"] for device in self.devices}
        for device in self.devices:
            device.update(image_name="", builtin=False)
        clear_thermal_cache()
        if hasattr(self, "_thermal_preload_timer"):
            self.schedule_thermal_preload()

    def device_image_path(self, device):
        custom = device.get("image_path", "")
        if custom:
            path = Path(custom)
            if path.exists() and path.is_file():
                return path
        image_name = device.get("image_name", "")
        return find_asset_image(image_name) if image_name else None

    def copy_device_image(self, source_path):
        import shutil
        import uuid
        source = Path(source_path)
        if not source.is_file():
            raise ValueError("فایل تصویر پیدا نشد.")
        pixmap = QPixmap(str(source))
        if pixmap.isNull():
            raise ValueError("فایل انتخاب‌شده تصویر معتبر نیست.")
        target_dir = self.db_path.parent / "device_images"
        target_dir.mkdir(parents=True, exist_ok=True)
        suffix = source.suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg", ".bmp", ".webp"):
            suffix = ".png"
        target = target_dir / ("device_" + uuid.uuid4().hex + suffix)
        shutil.copy2(str(source), str(target))
        clear_thermal_cache()  # Invalidate cached mono images
        return str(target)

    def open_device_manager(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("مدیریت اسکوترها")
        dialog.setLayoutDirection(Qt.RightToLeft)
        dialog.resize(520, 460)
        root = QVBoxLayout(dialog)

        description = QLabel(
            "نام، تصویر، کلید میانبر و قیمت هر اسکوتر را تغییر بده. تغییرات بعد از بستن برنامه هم باقی می‌مانند."
        )
        description.setWordWrap(True)
        root.addWidget(description)

        listing = QListWidget()
        root.addWidget(listing, 1)

        def refresh_listing(select_index=None):
            listing.clear()
            for device in self.devices:
                image_status = " • تصویر اختصاصی" if device.get("image_path") else ""
                listing.addItem("{}   |   میانبر: {}   |   {:,} تومان{}".format(
                    device["name"], device["shortcut"],
                    int(device.get("price", PRICE_PER_DEVICE)) // 10, image_status
                ))
            if select_index is not None and 0 <= select_index < listing.count():
                listing.setCurrentRow(select_index)

        def valid_identity(name, key, current_index=None):
            if not name:
                QMessageBox.warning(dialog, "نام نامعتبر", "نام اسکوتر نمی‌تواند خالی باشد.")
                return False
            if len(key) != 1 or not key.isascii() or not key.isalnum():
                QMessageBox.warning(
                    dialog, "میانبر نامعتبر",
                    "کلید میانبر باید فقط یک حرف یا عدد انگلیسی باشد."
                )
                return False
            for index, device in enumerate(self.devices):
                if index == current_index:
                    continue
                if device["name"].casefold() == name.casefold():
                    QMessageBox.warning(dialog, "نام تکراری", "این نام قبلاً استفاده شده است.")
                    return False
                if device["shortcut"].casefold() == key.casefold():
                    QMessageBox.warning(dialog, "میانبر تکراری", "این کلید برای اسکوتر دیگری ثبت شده است.")
                    return False
            return True

        def add_device_dialog():
            name, ok = QInputDialog.getText(dialog, "اسکوتر جدید", "نام اسکوتر:")
            if not ok:
                return
            name = name.strip()
            key, ok = QInputDialog.getText(dialog, "کلید میانبر", "یک حرف یا عدد انگلیسی:")
            if not ok:
                return
            key = key.strip()
            if not valid_identity(name, key):
                return
            price_toman, ok = QInputDialog.getInt(
                dialog, "قیمت اسکوتر", "قیمت پیش‌فرض (تومان):",
                PRICE_PER_DEVICE // 10, 0, 1_000_000_000, 1000
            )
            if not ok:
                return

            image_path = ""
            source, _ = QFileDialog.getOpenFileName(
                dialog, "انتخاب تصویر اسکوتر (اختیاری)", "",
                "تصاویر (*.png *.jpg *.jpeg *.bmp *.webp)"
            )
            if source:
                try:
                    image_path = self.copy_device_image(source)
                except Exception as exc:
                    QMessageBox.warning(dialog, "تصویر نامعتبر", str(exc))
                    return

            self.devices.append({
                "name": name, "shortcut": key, "image_name": "",
                "image_path": image_path, "builtin": False,
                "price": price_toman * 10
            })
            self.save_devices()
            refresh_listing(len(self.devices) - 1)

        def edit_device_dialog():
            index = listing.currentRow()
            if index < 0 or index >= len(self.devices):
                QMessageBox.information(dialog, "انتخاب اسکوتر", "ابتدا یک اسکوتر را انتخاب کن.")
                return
            device = self.devices[index]
            name, ok = QInputDialog.getText(
                dialog, "تغییر نام اسکوتر", "نام جدید:", QLineEdit.Normal, device["name"]
            )
            if not ok:
                return
            name = name.strip()
            key, ok = QInputDialog.getText(
                dialog, "تغییر میانبر", "یک حرف یا عدد انگلیسی:",
                QLineEdit.Normal, device["shortcut"]
            )
            if not ok:
                return
            key = key.strip()
            if not valid_identity(name, key, index):
                return
            price_toman, ok = QInputDialog.getInt(
                dialog, "قیمت اسکوتر", "قیمت پیش‌فرض (تومان):",
                int(device.get("price", PRICE_PER_DEVICE)) // 10,
                0, 1_000_000_000, 1000
            )
            if not ok:
                return

            updated_image = device.get("image_path", "")
            change_image = QMessageBox.question(
                dialog, "تصویر اسکوتر",
                "می‌خواهی تصویر این اسکوتر را هم تغییر بدهی؟",
                QMessageBox.Yes | QMessageBox.No
            )
            if change_image == QMessageBox.Yes:
                source, _ = QFileDialog.getOpenFileName(
                    dialog, "انتخاب تصویر اسکوتر", "",
                    "تصاویر (*.png *.jpg *.jpeg *.bmp *.webp)"
                )
                if source:
                    try:
                        updated_image = self.copy_device_image(source)
                    except Exception as exc:
                        QMessageBox.warning(dialog, "تصویر نامعتبر", str(exc))
                        return

            old_name = device["name"]
            device["name"] = name
            device["shortcut"] = key
            device["image_path"] = updated_image
            device["price"] = price_toman * 10
            if old_name != name:
                self.cart = [name if item == old_name else item for item in self.cart]
            self.save_devices()
            refresh_listing(index)

        def remove_device_dialog():
            index = listing.currentRow()
            if index < 0 or index >= len(self.devices):
                return
            device = self.devices[index]
            if device.get("builtin"):
                QMessageBox.information(
                    dialog, "اسکوتر پیش‌فرض",
                    "اسکوترهای اصلی برنامه حذف نمی‌شوند؛ اما می‌توانی نام، تصویر و میانبرشان را تغییر بدهی."
                )
                return
            answer = QMessageBox.question(
                dialog, "حذف اسکوتر",
                "اسکوتر «{}» از فهرست حذف شود؟".format(device["name"]),
                QMessageBox.Yes | QMessageBox.No
            )
            if answer != QMessageBox.Yes:
                return
            self.devices.pop(index)
            self.cart = [item for item in self.cart if item != device.get("id")]
            self.save_devices()
            refresh_listing(min(index, len(self.devices) - 1))

        buttons = QHBoxLayout()
        add_button = QPushButton("افزودن اسکوتر")
        edit_button = QPushButton("ویرایش انتخاب‌شده")
        remove_button = QPushButton("حذف اسکوتر")
        close_button = QPushButton("بستن")
        add_button.clicked.connect(add_device_dialog)
        edit_button.clicked.connect(edit_device_dialog)
        remove_button.clicked.connect(remove_device_dialog)
        close_button.clicked.connect(dialog.accept)
        buttons.addWidget(add_button)
        buttons.addWidget(edit_button)
        buttons.addWidget(remove_button)
        buttons.addWidget(close_button)
        root.addLayout(buttons)

        refresh_listing()
        dialog.exec_()
        self._device_grid_columns = None
        self.rebuild_device_cards()
        self.install_shortcuts()
        self.refresh_cart()

    def add_device(self, device_id):
        device = self.device_for_ref(device_id)
        if device is None or device.get("status", "Available") != "Available":
            return
        if device_id in self.cart:
            return
        with sqlite3.connect(self.db_path) as con:
            active = con.execute("SELECT 1 FROM rental_sessions WHERE device_id=? AND status='active' LIMIT 1", (device["id"],)).fetchone()
        if active:
            return
        self.cart.append(device["id"])
        self.refresh_cart()

    def remove_selected(self):
        item = self.cart_list.currentItem()
        if item is None:
            return
        reference = item.data(Qt.UserRole)
        if reference in self.cart:
            self.cart.remove(reference)
            self.refresh_cart()

    def clear_cart(self):
        if self.cart:
            self.cart.clear()
            self.refresh_cart()

    def refresh_cart(self):
        self.cart_list.clear()
        counts = {}
        for reference in self.cart:
            device = self.device_for_ref(reference)
            if device:
                counts[reference] = (device["name"], 1)
        for reference, (name, count) in counts.items():
            item = QListWidgetItem(
                f"{name}   × {count}     |     {count * self.device_price(reference):,} ریال"
            )
            item.setData(Qt.UserRole, reference)
            self.cart_list.addItem(item)

        total_devices = len(self.cart)
        self.cart_count.setText(f"{total_devices} دستگاه انتخاب شده")
        self.total_label.setText(f"{self.cart_total(self.cart):,} ریال")
        self.duration_label.setText(f"{self.rental_minutes(self.cart)} دقیقه")
        self.end_label.setText(
            (datetime.now() + timedelta(minutes=self.rental_minutes(self.cart))).strftime("%H:%M:%S")
            if total_devices else "--:--:--"
        )
        self.receipt_label.setText(
            f"شماره فاکتور بعدی: {self.to_persian_digits(self.receipt_number)}"
        )

    def update_clock(self):
        now = datetime.now()
        self.clock_label.setText(now.strftime("%H:%M:%S"))
        if self.cart:
            self.end_label.setText(
                (now + timedelta(minutes=self.rental_minutes(self.cart))).strftime("%H:%M:%S")
            )

        last_check = getattr(self, "_last_receipt_cycle_check", None)
        if last_check is None or (now - last_check).total_seconds() >= 60:
            self._last_receipt_cycle_check = now
            self.ensure_receipt_cycle()
            current_number = self.get_next_receipt_number()
            if current_number != self.receipt_number:
                self.receipt_number = current_number
                self.refresh_cart()

    @staticmethod
    def to_persian_digits(value):
        return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))

    def load_receipt_design(self):
        defaults = {
            "title": "KOPOL SCOOTER",
            "subtitle": "KOPOL RENT",
            "footer": "با تشکر از انتخاب شما",
            "font_size": 9,
            "title_size": 17,
            "margin": 4,
            "show_receipt": True,
            "show_date": True,
            "show_table": True,
            "show_count": True,
            "show_duration": True,
            "show_total": True,
            "show_footer": True,
            "elements": None,
        }
        try:
            import json
            path = database_path().parent / "receipt_design.json"
            if path.exists():
                with path.open("r", encoding="utf-8") as file:
                    saved = json.load(file)
                for key in defaults:
                    if key in saved:
                        defaults[key] = saved[key]
        except Exception:
            pass
        return defaults

    def save_receipt_design(self):
        import json
        path = database_path().parent / "receipt_design.json"
        with path.open("w", encoding="utf-8") as file:
            json.dump(self.receipt_design, file, ensure_ascii=False, indent=2)
        clear_thermal_cache()  # Invalidate cached mono images (logo may have changed)

    def _default_receipt_elements(self):
        return [
            {"type": "text", "text": "KOPOL SCOOTER", "x": 18, "y": 18,
             "size": 20, "bold": True, "align": "center", "color": "#202633", "width": 265},
            {"type": "text", "text": "KOPOL RENT", "x": 18, "y": 55,
             "size": 13, "bold": False, "align": "center", "color": "#687386", "width": 265},
            {"type": "text", "text": "شماره فاکتور: {receipt}", "x": 12, "y": 105,
             "size": 10, "bold": False, "align": "right", "color": "#202633", "width": 275},
            {"type": "text", "text": "تاریخ: {date}   ساعت: {time}", "x": 12, "y": 140,
             "size": 10, "bold": False, "align": "right", "color": "#202633", "width": 275},
            {"type": "text", "text": "جدول دستگاه‌ها: {table}", "x": 12, "y": 190,
             "size": 10, "bold": False, "align": "right", "color": "#202633", "width": 275},
            {"type": "text", "text": "تعداد کل دستگاه: {count}", "x": 12, "y": 300,
             "size": 10, "bold": False, "align": "right", "color": "#202633", "width": 275},
            {"type": "text", "text": "مدت اجاره: {duration} دقیقه", "x": 12, "y": 335,
             "size": 10, "bold": False, "align": "right", "color": "#202633", "width": 275},
            {"type": "text", "text": "مبلغ کل: {total} ریال", "x": 12, "y": 385,
             "size": 15, "bold": True, "align": "center", "color": "#202633", "width": 275},
            {"type": "text", "text": "با تشکر از انتخاب شما", "x": 12, "y": 450,
             "size": 10, "bold": False, "align": "center", "color": "#687386", "width": 275},
        ]

    def _load_receipt_elements(self):
        elements = self.receipt_design.get("elements")
        if isinstance(elements, list) and elements:
            return elements
        return self._default_receipt_elements()

    def open_receipt_designer(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("طراحی آزاد فیش KOPOL RENT")
        dialog.resize(1080, 760)
        dialog.setLayoutDirection(Qt.RightToLeft)

        root = QVBoxLayout(dialog)
        toolbar = QHBoxLayout()
        canvas = QGraphicsScene(0, 0, 302, 820)
        canvas.setBackgroundBrush(Qt.white)
        view = QGraphicsView(canvas)
        view.setRenderHints(view.renderHints())
        view.setMinimumWidth(390)
        view.setStyleSheet("QGraphicsView { background:#E8EDF4; border:1px solid #CCD5E2; }")

        info = QLabel(
            "برای جابه‌جایی، عنصر را با ماوس بکش. برای تغییر متن یا ظاهر، ابتدا عنصر را انتخاب کن."
        )
        info.setWordWrap(True)

        def add_text_item(data):
            item = QGraphicsTextItem(str(data.get("text", "متن جدید")))
            item.setPos(float(data.get("x", 15)), float(data.get("y", 15)))
            item.setTextWidth(float(data.get("width", 270)))
            font = QFont("Tahoma")
            font.setPointSize(int(data.get("size", 10)))
            font.setBold(bool(data.get("bold", False)))
            item.setFont(font)
            item.setDefaultTextColor(__import__("PySide2.QtGui", fromlist=["QColor"]).QColor(
                data.get("color", "#202633")
            ))
            item.setTextInteractionFlags(Qt.NoTextInteraction)
            item.setFlag(QGraphicsTextItem.ItemIsMovable, True)
            item.setFlag(QGraphicsTextItem.ItemIsSelectable, True)
            item.setData(0, "text")
            canvas.addItem(item)
            return item

        def add_image_item(path, x=20, y=20, width=100):
            pix = QPixmap(path)
            if pix.isNull():
                QMessageBox.warning(dialog, "تصویر نامعتبر", "این فایل تصویر قابل باز شدن نیست.")
                return None
            item = QGraphicsPixmapItem(pix)
            scale = width / max(1, pix.width())
            item.setScale(scale)
            item.setPos(x, y)
            item.setFlag(QGraphicsPixmapItem.ItemIsMovable, True)
            item.setFlag(QGraphicsPixmapItem.ItemIsSelectable, True)
            item.setData(0, "image")
            item.setData(1, str(path))
            canvas.addItem(item)
            return item

        # Load persisted layout, otherwise populate a sensible editable default.
        saved_elements = self._load_receipt_elements()
        for element in saved_elements:
            if element.get("type") == "image":
                stored_path = element.get("path", "")
                if stored_path and Path(stored_path).exists():
                    image_item = add_image_item(
                        stored_path, element.get("x", 20),
                        element.get("y", 20), element.get("width", 100)
                    )
                    if image_item:
                        image_item.setData(2, element.get("saved_name", ""))
            elif element.get("type") == "line":
                item = add_text_item({
                    "text": "────────────────────────",
                    "x": element.get("x", 10), "y": element.get("y", 10),
                    "size": element.get("size", 10), "color": element.get("color", "#8994A5"),
                    "width": 280, "align": "center"
                })
                item.setData(0, "line")
            else:
                add_text_item(element)

        def selected_item():
            items = canvas.selectedItems()
            return items[0] if items else None

        def add_text():
            text, ok = QInputDialog.getMultiLineText(
                dialog, "افزودن متن", "متن یا متغیر فاکتور را وارد کن:",
                "متن جدید"
            )
            if ok:
                item = add_text_item({"text": text, "x": 18, "y": 500,
                                      "size": 10, "width": 265})
                item.setSelected(True)

        def edit_text():
            item = selected_item()
            if item is None or item.data(0) not in ("text", "line"):
                QMessageBox.information(dialog, "انتخاب متن", "ابتدا یک عنصر متنی انتخاب کن.")
                return
            text, ok = QInputDialog.getMultiLineText(
                dialog, "ویرایش متن", "متن را ویرایش کن:", item.toPlainText()
            )
            if ok:
                item.setPlainText(text)

        def style_text():
            item = selected_item()
            if item is None or item.data(0) not in ("text", "line"):
                QMessageBox.information(dialog, "انتخاب متن", "ابتدا یک عنصر متنی انتخاب کن.")
                return
            current_font = item.font()
            font, ok = QFontDialog.getFont(current_font, dialog, "فونت و اندازه")
            if ok:
                item.setFont(font)
            color = QColorDialog.getColor(item.defaultTextColor(), dialog, "رنگ متن")
            if color.isValid():
                item.setDefaultTextColor(color)

        def add_picture():
            path, _ = QFileDialog.getOpenFileName(
                dialog, "انتخاب لوگو یا تصویر", "",
                "تصاویر (*.png *.jpg *.jpeg *.bmp)"
            )
            if path:
                item = add_image_item(path, 20, 520, 120)
                if item:
                    item.setSelected(True)

        def add_line():
            item = add_text_item({
                "text": "────────────────────────",
                "x": 10, "y": 500, "size": 10, "width": 280,
                "color": "#8994A5"
            })
            item.setData(0, "line")
            item.setSelected(True)

        def add_table():
            item = add_text_item({
                "text": "جدول دستگاه‌ها: {table}",
                "x": 12, "y": 540, "size": 10, "width": 275
            })
            item.setSelected(True)

        def remove_selected():
            for item in canvas.selectedItems():
                canvas.removeItem(item)

        def move_up():
            item = selected_item()
            if item:
                item.setZValue(item.zValue() + 1)

        def move_down():
            item = selected_item()
            if item:
                item.setZValue(item.zValue() - 1)

        actions = [
            ("افزودن متن", add_text),
            ("افزودن لوگو/عکس", add_picture),
            ("افزودن خط", add_line),
            ("افزودن محل جدول", add_table),
            ("ویرایش متن", edit_text),
            ("فونت و رنگ", style_text),
            ("جلوتر", move_up),
            ("عقب‌تر", move_down),
            ("حذف عنصر", remove_selected),
        ]
        for label, callback in actions:
            button = QPushButton(label)
            button.clicked.connect(callback)
            toolbar.addWidget(button)

        root.addLayout(toolbar)
        root.addWidget(info)
        root.addWidget(view, 1)

        footer = QHBoxLayout()
        save_btn = QPushButton("ذخیره طراحی")
        save_btn.setObjectName("primary")
        reset_btn = QPushButton("بازگشت به طرح اولیه")
        close_btn = QPushButton("بستن")
        footer.addWidget(save_btn)
        footer.addWidget(reset_btn)
        footer.addWidget(close_btn)
        root.addLayout(footer)

        def collect_elements():
            result = []
            app_data = database_path().parent
            image_dir = app_data / "receipt_images"
            image_dir.mkdir(parents=True, exist_ok=True)

            for item in canvas.items():
                pos = item.pos()
                kind = item.data(0)
                if kind in ("text", "line"):
                    font = item.font()
                    result.append({
                        "type": kind,
                        "text": item.toPlainText(),
                        "x": round(pos.x(), 2), "y": round(pos.y(), 2),
                        "size": font.pointSize() if font.pointSize() > 0 else 10,
                        "bold": font.bold(),
                        "color": item.defaultTextColor().name(),
                        "width": round(item.textWidth(), 2),
                    })
                elif kind == "image":
                    original = item.data(1)
                    if original and Path(original).exists():
                        src = Path(original)
                        dest = image_dir / src.name
                        try:
                            if src.resolve() != dest.resolve():
                                import shutil
                                shutil.copy2(str(src), str(dest))
                        except Exception:
                            dest = src
                        pix = item.pixmap()
                        result.append({
                            "type": "image", "path": str(dest),
                            "x": round(pos.x(), 2), "y": round(pos.y(), 2),
                            "width": round(pix.width() * item.scale(), 2),
                        })
            result.sort(key=lambda e: e.get("y", 0))
            return result

        def save_layout():
            self.receipt_design["elements"] = collect_elements()
            try:
                self.save_receipt_design()
                QMessageBox.information(
                    dialog, "ذخیره شد",
                    "چیدمان فیش ذخیره شد و از این پس برای چاپ استفاده می‌شود."
                )
                dialog.accept()
            except Exception as exc:
                QMessageBox.critical(dialog, "خطا", f"ذخیره طراحی انجام نشد:\n{exc}")

        def reset_layout():
            answer = QMessageBox.question(
                dialog, "بازنشانی", "چیدمان فعلی با طرح اولیه جایگزین شود؟",
                QMessageBox.Yes | QMessageBox.No
            )
            if answer == QMessageBox.Yes:
                canvas.clear()
                for element in self._default_receipt_elements():
                    add_text_item(element)

        save_btn.clicked.connect(save_layout)
        reset_btn.clicked.connect(reset_layout)
        close_btn.clicked.connect(dialog.reject)
        dialog.exec_()

    def build_receipt_html(self, receipt_no, created_at, duration, total,
                           cart_items=None, preview_mode=False):
        """Create a compact 80 x 90 mm receipt with fixed 2/3/4 cm sections."""
        from collections import Counter
        from PySide2.QtCore import QUrl

        items = cart_items if cart_items is not None else self.cart_names()
        counts = Counter(items)

        ordered_names = []
        for name in counts:
            if name not in ordered_names:
                ordered_names.append(name)
        for name in counts:
            if name not in ordered_names:
                ordered_names.append(name)

        def fa(value):
            return html.escape(str(self.to_persian_digits(value)))

        # Each visible scooter card is a true 15 x 15 mm square.
        # Four cards fit across the 80 mm paper, with two rows (30 mm total).
        tile_cells = []
        for name in ordered_names[:8]:
            amount = counts[name]
            device = next(
                (entry for entry in self.devices if entry["name"] == name),
                None
            )
            image_path = self.device_image_path(device) if device else None

            if image_path and image_path.exists():
                image_url = QUrl.fromLocalFile(
                    str(image_path.resolve())
                ).toString()
                image_html = (
                    f'<img class="scooter-image" '
                    f'src="{html.escape(image_url, quote=True)}">'
                )
            else:
                image_html = '<div class="scooter-fallback">🛵</div>'

            quantity_html = (
                f'<div class="quantity">× {fa(amount)}</div>'
                if amount > 1 else ""
            )
            tile_cells.append(
                '<td class="device-slot"><div class="device-tile">'
                f'{image_html}'
                f'<div class="device-name">{html.escape(name)}</div>'
                f'{quantity_html}'
                '</div></td>'
            )

        # Keep the 4-column grid centered when the last row is incomplete.
        tile_rows = []
        for row_start in range(0, len(tile_cells), 4):
            row = tile_cells[row_start:row_start + 4]
            missing = 4 - len(row)
            left_empty = missing // 2
            right_empty = missing - left_empty
            empty = '<td class="device-slot"></td>'
            row = [empty] * left_empty + row + [empty] * right_empty
            tile_rows.append('<tr>' + ''.join(row) + '</tr>')

        devices_html = (
            '<table class="devices-grid">' + ''.join(tile_rows) + '</table>'
            if tile_rows else
            '<div class="empty-devices">بدون اسکوتر</div>'
        )

        logo_path = find_asset_image("logo")
        if logo_path and logo_path.exists():
            logo_url = QUrl.fromLocalFile(
                str(logo_path.resolve())
            ).toString()
            logo_html = (
                f'<img class="logo-image" '
                f'src="{html.escape(logo_url, quote=True)}">'
            )
        else:
            logo_html = '<span class="logo-fallback">K</span>'

        count = len(items)
        unit_price_toman = (self.device_price(self.cart[0]) if self.cart else PRICE_PER_DEVICE) // 10
        total_toman = total // 10
        time_text = created_at.strftime("%H:%M")

        # The receipt is deliberately fixed at 90 mm high.
        self._receipt_page_height_mm = 90

        return f"""
        <html>
        <head><meta charset="utf-8">
        <style>
          @page {{ size: 80mm 90mm; margin: 0; }}
          html, body {{
            width:302px; height:340px;
            margin:0; padding:0; overflow:hidden;
            font-family:Tahoma, 'Vazirmatn', sans-serif;
            color:#111; background:#fff;
          }}
          body {{
            width:302px; height:340px;
            font-size:9pt; direction:rtl; text-align:center;
          }}
          table {{ border-collapse:collapse; border-spacing:0; }}

          /* Section 1: exactly 20 mm, logo and title on one horizontal line. */
          .header {{
            width:302px; height:75px; table-layout:fixed;
            direction:ltr; margin:0; padding:0;
          }}
          .header td {{ height:75px; vertical-align:middle; padding:0; }}
          .logo-cell {{ width:62px; text-align:center; }}
          .logo-image {{
            display:block; width:48px; height:48px;
            object-fit:contain; margin:0 auto;
          }}
          .logo-fallback {{ font-size:24pt; font-weight:bold; }}
          .brand-cell {{
            text-align:left; direction:ltr; white-space:nowrap;
            font-size:17pt; font-weight:900; letter-spacing:0;
            padding-left:2px !important;
          }}

          /* Section 2: exactly 30 mm; 4 columns x 2 rows.
             Each inner card is a 56.7 px square (15 mm x 15 mm). */
          .devices-grid {{
            width:302px; height:113px; table-layout:fixed;
            direction:ltr; margin:0; padding:0;
          }}
          .device-slot {{
            width:25%; height:56.5px; padding:0;
            text-align:center; vertical-align:middle;
          }}
          .device-tile {{
            box-sizing:border-box; width:56px; height:56px;
            margin:0 auto; padding:2px 1px;
            border:1px solid #222;
            display:block; overflow:hidden;
            text-align:center; direction:rtl;
          }}
          .scooter-image {{
            display:block; width:34px; height:34px;
            object-fit:contain; margin:0 auto;
          }}
          .scooter-fallback {{
            width:34px; height:34px; line-height:34px;
            margin:0 auto; font-size:17pt;
          }}
          .device-name {{
            height:11px; line-height:11px; overflow:hidden;
            white-space:nowrap; font-size:6.5pt;
            font-weight:bold; direction:rtl;
          }}
          .quantity {{
            height:8px; line-height:8px; font-size:6pt;
            direction:rtl;
          }}
          .empty-devices {{
            height:113px; line-height:113px; font-size:8pt;
          }}

          /* Section 3: exactly 40 mm; values left, Persian labels right. */
          .details {{
            width:302px; height:152px; table-layout:fixed;
            direction:ltr; margin:0; padding:0;
          }}
          .details tr {{ height:25px; }}
          .details td {{
            box-sizing:border-box; width:50%; height:25px;
            border:1px solid #222; padding:1px 3px;
            font-size:8pt; line-height:1.05;
            vertical-align:middle; text-align:center;
          }}
          .value {{
            direction:ltr; unicode-bidi:embed;
            text-align:center; white-space:nowrap;
          }}
          .label {{
            direction:rtl; unicode-bidi:embed;
            font-weight:bold; text-align:center; white-space:nowrap;
          }}
          .money {{ font-weight:bold; font-size:8.5pt; }}
          .total-row td {{
            border-width:2px; height:27px; font-weight:bold;
          }}
        </style></head>
        <body>
          <table class="header">
            <tr>
              <td class="logo-cell">{logo_html}</td>
              <td class="brand-cell">KOPOL SCOOTER</td>
            </tr>
          </table>

          {devices_html}

          <table class="details">
            <tr>
              <td class="value">{fa(receipt_no)}</td>
              <td class="label">شماره فاکتور</td>
            </tr>
            <tr>
              <td class="value">{fa(count)}</td>
              <td class="label">تعداد اسکوتر</td>
            </tr>
            <tr>
              <td class="value money">{fa(f'{unit_price_toman:,}')} تومان</td>
              <td class="label">مبلغ هر اسکوتر</td>
            </tr>
            <tr>
              <td class="value">{fa(time_text)}</td>
              <td class="label">زمان شروع</td>
            </tr>
            <tr>
              <td class="value">{fa(duration)} دقیقه</td>
              <td class="label">مدت اجاره</td>
            </tr>
            <tr class="total-row">
              <td class="value money">{fa(f'{total_toman:,}')} تومان</td>
              <td class="label">مبلغ کل</td>
            </tr>
          </table>
        </body></html>
        """

    def paint_receipt(self, printer, receipt_no, created_at, duration, total,
                      cart_items=None):
        """Draw the 80 x 60 mm receipt directly with QPainter as ONE page.

        Layout in millimetres: header 0-11, scooter grid 11-34, info 34.5-59.5.
        No QTextDocument pagination is involved, so no page can be split.
        """
        from collections import Counter

        items = cart_items if cart_items is not None else self.cart_names()
        counts = Counter(items)
        ordered_names = []
        for name in counts:
            if name not in ordered_names:
                ordered_names.append(name)
        for name in counts:
            if name not in ordered_names:
                ordered_names.append(name)

        def fa(value):
            return str(self.to_persian_digits(value))

        painter = QPainter()
        begin_started = perf_counter()
        if not painter.begin(printer):
            raise RuntimeError("شروع چاپ ممکن نشد؛ چاپگر در دسترس نیست.")
        drawing_started = perf_counter()
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
            px_per_mm = float(printer.resolution()) / 25.4
            header_h = 11.0
            table_h = 25.0
            table_top = RECEIPT_HEIGHT_MM - 0.5 - table_h
            grid_bottom = table_top - 0.7
            band_h = grid_bottom - header_h
            font_families = receipt_font_families()

            def mm(value):
                return value * px_per_mm

            def rect(x, y, w, h):
                return QRectF(mm(x), mm(y), mm(w), mm(h))

            _font_cache = {}
            def make_font(pt, bold):
                key = (pt, bold)
                if key not in _font_cache:
                    font = QFont(font_families[0])
                    try:
                        font.setFamilies(font_families)
                    except AttributeError:
                        pass
                    font.setPointSizeF(pt)
                    font.setBold(bold)
                    _font_cache[key] = font
                return _font_cache[key]

            def fit_font(text, max_w_mm, start_pt, min_pt, bold=True):
                # Cache static labels/device names across receipts as well as
                # within one page. Device DPI is part of the metric identity.
                key = (font_families, printer.logicalDpiX(), printer.logicalDpiY(),
                       px_per_mm, text, max_w_mm, start_pt, min_pt, bold)
                cached = _RECEIPT_FIT_CACHE.get(key)
                if cached is not None:
                    _RECEIPT_FIT_CACHE.move_to_end(key)
                    return cached
                lo, hi = min_pt, start_pt
                best_font = make_font(min_pt, bold)
                painter.setFont(best_font)
                best_w_mm = painter.boundingRect(
                    QRectF(0, 0, mm(400), mm(50)),
                    int(Qt.AlignLeft) | int(Qt.TextSingleLine), text
                ).width() / px_per_mm
                while lo <= hi:
                    mid = (lo + hi) / 2.0
                    font = make_font(mid, bold)
                    painter.setFont(font)
                    width = painter.boundingRect(
                        QRectF(0, 0, mm(400), mm(50)),
                        int(Qt.AlignLeft) | int(Qt.TextSingleLine), text
                    ).width()
                    w_mm = width / px_per_mm
                    if w_mm <= max_w_mm:
                        best_font, best_w_mm = font, w_mm
                        lo = mid + 0.25
                    else:
                        hi = mid - 0.25
                _RECEIPT_FIT_CACHE[key] = (best_font, best_w_mm)
                if len(_RECEIPT_FIT_CACHE) > _FIT_CACHE_MAX_SIZE:
                    _RECEIPT_FIT_CACHE.popitem(last=False)
                return best_font, best_w_mm

            def draw_text(x, y, w, h, text, font, rtl=False, align=None):
                # fit_font also changes QPainter's current font. Always apply
                # the requested one; skipping it based on stale state is unsafe.
                painter.setFont(font)
                painter.setLayoutDirection(Qt.RightToLeft if rtl else Qt.LeftToRight)
                flags = int(align if align is not None else Qt.AlignCenter)
                painter.drawText(rect(x, y, w, h), flags | int(Qt.TextSingleLine), text)

            # Pre-load all mono images needed for this receipt
            device_dpi = float(printer.resolution())
            work_dpi = device_dpi if device_dpi <= 305 else float(THERMAL_WORK_DPI)
            ratio = device_dpi / work_dpi

            # Logo
            logo_size_mm = 9.0
            logo_w_px = max(1, int(round(logo_size_mm * work_dpi / 25.4)))
            logo_path = find_asset_image("logo")
            logo_mono = None
            if logo_path and logo_path.exists():
                logo_mono = thermal_mono_image(logo_path, logo_w_px, logo_w_px)

            # Device images
            visible = ordered_names[:8]
            device_monos = {}
            gap = 1.5
            tile = receipt_tile_size(len(visible))
            if len(visible) <= 4:
                rows_layout = [visible]
            else:
                rows_layout = [visible[4:], visible[:4]]

            pad_ratio = 0.05
            name_h_ratio = 0.17
            qty_h_ratio = 0.14
            for name in visible:
                amount = counts[name]
                pad = pad_ratio * tile
                name_h = max(2.1, name_h_ratio * tile)
                qty_h = qty_h_ratio * tile if amount > 1 else 0.0
                img_side = receipt_image_side_mm(tile, amount)
                img_side_px = max(1, int(round(img_side * work_dpi / 25.4)))
                device = next((d for d in self.devices if d["name"] == name), None)
                image_path = self.device_image_path(device) if device else None
                if image_path and image_path.exists():
                    mono = thermal_mono_image(image_path, img_side_px, img_side_px)
                    if mono:
                        device_monos[name] = (mono, img_side_px, img_side_px)

            black_pen = QPen(QColor("#111111"))
            painter.setPen(black_pen)
            painter.setBrush(Qt.NoBrush)

            # ══════════════════════════════════════════════════════════════
            # Section 1: Header (0–11 mm)
            # ══════════════════════════════════════════════════════════════
            logo_gap = 2.0
            brand_font, brand_w = fit_font("KOPOL SCOOTER", 76.0 - logo_size_mm - logo_gap, 13.0, 7.0)
            start_x = (80.0 - (logo_size_mm + logo_gap + brand_w)) / 2.0
            logo_y = (header_h - logo_size_mm) / 2.0

            if logo_mono:
                dw, dh = logo_mono.width() * ratio, logo_mono.height() * ratio
                target = QRectF(mm(start_x) + (mm(logo_size_mm) - dw) / 2.0,
                                mm(logo_y) + (mm(logo_size_mm) - dh) / 2.0, dw, dh)
                painter.drawImage(target, logo_mono, QRectF(logo_mono.rect()))
            else:
                draw_text(start_x, logo_y, logo_size_mm, logo_size_mm, "K", make_font(16, True))

            draw_text(start_x + logo_size_mm + logo_gap, 0.0, brand_w + 1.0, header_h,
                      "KOPOL SCOOTER", brand_font, align=Qt.AlignLeft | Qt.AlignVCenter)

            # \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
            # Section 2: Scooter grid (11\u201334 mm)
            # \u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550\u2550
            tile_pen = QPen(QColor("#111111"))
            tile_pen.setWidthF(mm(0.2))
            row_count = len(rows_layout)

            for row_index, row_names in enumerate(rows_layout):
                row_w = len(row_names) * tile + (len(row_names) - 1) * gap
                ty = grid_bottom - (row_count - row_index) * tile \
                    - (row_count - 1 - row_index) * gap
                for col, name in enumerate(row_names):
                    tx = (80.0 - row_w) / 2.0 + col * (tile + gap)
                    painter.setPen(tile_pen)
                    painter.drawRect(rect(tx, ty, tile, tile))
                    painter.setPen(black_pen)

                    amount = counts[name]
                    pad = pad_ratio * tile
                    name_h = max(2.1, name_h_ratio * tile)
                    qty_h = qty_h_ratio * tile if amount > 1 else 0.0
                    img_side = receipt_image_side_mm(tile, amount)
                    img_x = tx + (tile - img_side) / 2.0
                    img_y = ty + pad

                    # Draw device image (pre-cached mono)
                    mono_data = device_monos.get(name)
                    if mono_data:
                        mono, mono_w, mono_h = mono_data
                        dw, dh = mono_w * ratio, mono_h * ratio
                        target = QRectF(mm(img_x) + (mm(img_side) - dw) / 2.0,
                                        mm(img_y) + (mm(img_side) - dh) / 2.0, dw, dh)
                        painter.drawImage(target, mono, QRectF(mono.rect()))
                    else:
                        draw_text(img_x, img_y, img_side, img_side, name[:1],
                                  make_font(img_side * 1.5, True))

                    # Device name
                    name_pt = min(14.0, name_h / 0.3528 * 0.95)
                    name_font, _ = fit_font(name, tile - 2 * pad, name_pt, 4.5)
                    draw_text(tx + pad, img_y + img_side, tile - 2 * pad,
                              name_h, name, name_font, rtl=True)

                    # Quantity
                    if amount > 1:
                        qty_font = make_font(max(5.0, qty_h / 0.3528 * 0.9), False)
                        draw_text(tx + pad, img_y + img_side + name_h,
                                  tile - 2 * pad, qty_h,
                                  "\u00d7 " + fa(amount), qty_font, rtl=True)

            # ══════════════════════════════════════════════════════════════
            # Section 3: Info table (34.5–59.5 mm)
            # ══════════════════════════════════════════════════════════════
            count = len(items)
            unit_prices = []
            for item_name in items:
                value = self.device_price(item_name) // 10
                if value not in unit_prices:
                    unit_prices.append(value)
            if len(unit_prices) <= 1:
                unit_text = fa(f"{(unit_prices or [0])[0]:,}") + " تومان"
            elif len(unit_prices) <= 3:
                unit_text = " / ".join(fa(f"{v:,}") for v in unit_prices)
            else:
                unit_text = "متفاوت"
            total_toman = total // 10
            rows = [
                ("زمان شروع", fa(created_at.strftime("%H:%M:%S")), False),
                ("مدت اجاره", fa(duration) + " دقیقه", False),
                ("تعداد اسکوتر", fa(count), False),
                ("مبلغ هر اسکوتر", unit_text, True),
                ("مبلغ کل", fa(f"{total_toman:,}") + " تومان", True),
            ]
            table_x, value_w, label_w = 1.0, 38.0, 40.0
            row_h, total_h = 4.9, 5.4
            y = table_top
            thin_pen = QPen(QColor("#111111"))
            thin_pen.setWidthF(mm(0.15))
            thick_pen = QPen(QColor("#111111"))
            thick_pen.setWidthF(mm(0.35))

            for number, (label, value, money) in enumerate(rows):
                is_total = number == len(rows) - 1
                h = total_h if is_total else row_h
                painter.setPen(thick_pen if is_total else thin_pen)
                painter.drawRect(rect(table_x, y, value_w, h))
                painter.drawRect(rect(table_x + value_w, y, label_w, h))
                painter.setPen(black_pen)
    
                value_font, _ = fit_font(value, value_w - 2.0,
                                         9.5 if is_total else 8.5, 5.5, bold=True)
                draw_text(table_x + 1.0, y, value_w - 2.0, h, value, value_font)

                label_font, _ = fit_font(label, label_w - 2.0, 8.0, 5.0)
                draw_text(table_x + value_w + 1.0, y, label_w - 2.0, h, label,
                          label_font, rtl=True)
                y += h
        finally:
            drawing_finished = perf_counter()
            painter.end()
            self._last_receipt_timings = {
                "painter_begin_seconds": drawing_started - begin_started,
                "drawing_seconds": drawing_finished - drawing_started,
                "spool_finish_seconds": perf_counter() - drawing_finished,
            }

    def _write_print_diagnostics(self, printer, timings, error=None):
        self.last_print_timings = dict(timings)
        try:
            log_path = self.db_path.parent / "print_debug.log"
            with log_path.open("w", encoding="utf-8") as log:
                if printer is not None:
                    paper = printer.paperRect(QPrinter.Millimeter)
                    log.write(
                        "printer={}\nresolution_dpi={}\npaper_mm={:.1f} x {:.1f}\n".format(
                            printer.printerName(), printer.resolution(),
                            paper.width(), paper.height()))
                for name, seconds in timings.items():
                    log.write("{}={:.6f}\n".format(name, seconds))
                log.write("physical_print_completion=not_measured\n")
                if error is not None:
                    log.write("error={}\n".format(error))
        except Exception:
            # Diagnostics must never fail a print or undo a saved rental.
            pass

    def register_and_print(self):
        if not self.cart:
            QMessageBox.information(self, "سبد خالی", "ابتدا حداقل یک دستگاه انتخاب کن.")
            return

        started = perf_counter()
        default_printer = QPrinterInfo.defaultPrinter()
        timings = {"printer_lookup_seconds": perf_counter() - started}
        if default_printer.isNull():
            QMessageBox.warning(
                self, "چاپگر پیدا نشد",
                "هیچ چاپگر پیش‌فرضی در ویندوز تنظیم نشده است. ابتدا چاپگر فیش را در تنظیمات ویندوز به‌عنوان Default Printer انتخاب کن."
            )
            return

        receipt_no = None
        created_at = None
        printer = None
        invoice_printed = False
        self._last_receipt_timings = {}
        try:
            stage_started = perf_counter()
            receipt_no, created_at, duration, total = self.save_rental()
            timings["database_seconds"] = perf_counter() - stage_started

            stage_started = perf_counter()
            printer = QPrinter(QPrinter.HighResolution)
            printer.setPrinterName(default_printer.printerName())
            printer.setDocName("KOPOL receipt")
            printer.setPageSize(QPageSize(
                QSizeF(RECEIPT_WIDTH_MM, RECEIPT_HEIGHT_MM), QPageSize.Unit.Millimeter,
                "KOPOL 80x{}mm".format(RECEIPT_HEIGHT_MM)
            ))
            printer.setPageOrientation(QPageLayout.Portrait)
            printer.setFullPage(True)
            printer.setPageMargins(0, 0, 0, 0, QPrinter.Millimeter)
            timings["printer_setup_seconds"] = perf_counter() - stage_started

            self.paint_receipt(printer, receipt_no, created_at, duration, total,
                               cart_items=self.cart_names())
            timings.update(self._last_receipt_timings)

            if printer.printerState() in (QPrinter.Error, QPrinter.Aborted):
                raise RuntimeError(
                    "ویندوز نتوانست فیش را به چاپگر پیش‌فرض ارسال کند. وضعیت چاپگر را بررسی کن."
                )
            invoice_printed = True
            self.store.activate_rental(self._last_saved_rental_id, self._pending_session_ids)

        except Exception as exc:
            if receipt_no is not None and created_at is not None and not invoice_printed:
                try:
                    self.rollback_rental(receipt_no, created_at, getattr(self, "_last_saved_rental_id", None))
                except Exception:
                    pass
            timings.update(self._last_receipt_timings)
            timings["application_seconds"] = perf_counter() - started
            self._write_print_diagnostics(printer, timings, error=exc)
            QMessageBox.critical(
                self, "خطا در ثبت یا چاپ",
                ("فیش چاپ شد، اما فعال‌سازی تایمر کامل نشد. رکورد مالی حفظ شده است؛"
                 " وضعیت این اجاره باید بررسی شود.\n\n{}" if invoice_printed else
                 "چاپ فیش با خطا روبه‌رو شد و در صورت امکان ثبت اجاره هم برگردانده شد.\n\n{}").format(exc)
            )
            self.refresh_cart()
            return

        self.cart.clear()
        self.update_active_rentals()
        self.refresh_cart()
        timings["application_seconds"] = perf_counter() - started
        self._write_print_diagnostics(printer, timings)


def main():
    app = QApplication(sys.argv)
    app.fontDatabaseChanged.connect(clear_receipt_font_cache)
    load_app_fonts(app)
    app.setStyleSheet(APP_STYLE)
    window = KopolRent()
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
