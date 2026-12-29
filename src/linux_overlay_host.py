"""Window geometry and foreground tracking helpers for Linux Qt overlays."""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

_tracker = None
_tracker_lock = threading.Lock()


def _get_tracker():
    global _tracker
    with _tracker_lock:
        if _tracker is None:
            try:
                import os
                if os.environ.get('QT_QPA_PLATFORM') == 'offscreen':
                    return None
                from PySide6.QtCore import QCoreApplication, QThread
                app = QCoreApplication.instance()
                if app is not None and QThread.currentThread() is not app.thread():
                    return None
                from ok.device.capture_methods.linux_window import GamescopeHostTracker
                _tracker = GamescopeHostTracker()
            except Exception:
                logger.debug('GamescopeHostTracker unavailable', exc_info=True)
                _tracker = False
        return _tracker or None


def _current_window():
    try:
        from ok import og
        dm = getattr(og, 'device_manager', None)
        return getattr(dm, 'hwnd_window', None)
    except Exception:
        return None


def is_game_foreground(window=None) -> bool:
    """Return True when the game/Gamescope window is active on the host desktop."""
    win = _current_window() if window is None else window
    if win is not None and callable(getattr(win, 'is_foreground', None)):
        try:
            return bool(win.is_foreground())
        except Exception:
            pass
    tracker = _get_tracker()
    if tracker is not None:
        try:
            state = tracker.is_gamescope_foreground()
            if state is not None:
                return bool(state)
        except Exception:
            pass
    return False


def _x11_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not hwnd:
        return None
    disp = None
    try:
        from Xlib import display, X
        disp = display.Display()
        win = disp.create_resource_object('window', int(hwnd))
        attrs = win.get_attributes()
        if attrs.map_state != X.IsViewable:
            return None
        geom = win.get_geometry()
        coords = win.translate_coords(disp.screen().root, 0, 0)
        return (-int(coords.x), -int(coords.y), int(geom.width), int(geom.height))
    except Exception:
        return None
    finally:
        if disp is not None:
            try:
                disp.close()
            except Exception:
                pass


def game_window_rect(hwnd: int | None = None, window=None) -> tuple[int, int, int, int] | None:
    """Return (left, top, width, height) of the visible game client area on screen."""
    win = _current_window() if window is None else window
    if win is None:
        return None
    if not getattr(win, 'exists', False):
        return None
    if hwnd is None:
        hwnd = int(getattr(win, 'hwnd', 0) or 0)
    rect = _x11_window_rect(hwnd)
    if rect is not None and rect[2] > 0 and rect[3] > 0:
        return rect
    w = int(getattr(win, 'width', 0) or 0)
    h = int(getattr(win, 'height', 0) or 0)
    if w <= 0 or h <= 0:
        return None
    x = int(getattr(win, 'x', 0) or 0)
    y = int(getattr(win, 'y', 0) or 0)
    return (x, y, w, h)


def place_overlay(widget, place: tuple[int, int, int, int]) -> None:
    """Position and show a frameless, click-through Qt overlay without stealing focus."""
    left, top, right, bottom = place
    width = max(1, right - left)
    height = max(1, bottom - top)
    if widget.geometry().getRect() != (left, top, width, height):
        widget.setGeometry(left, top, width, height)
    if not widget.isVisible():
        widget.show()


def cursor_client_pos(hwnd: int | None = None, window=None) -> tuple[int, int, int, int] | None:
    """Return (x, y, width, height) of the cursor inside the visible game client area, or None."""
    rect = game_window_rect(hwnd, window=window)
    if rect is None or not is_game_foreground(window):
        return None
    gx, gy, w, h = rect
    if w <= 0 or h <= 0:
        return None
    try:
        from PySide6.QtGui import QCursor
        pos = QCursor.pos()
    except Exception:
        return None
    x, y = int(pos.x()) - gx, int(pos.y()) - gy
    if not (0 <= x < w and 0 <= y < h):
        return None
    return (x, y, w, h)


_wl_lib = None
_wl_lib_lock = threading.Lock()


def _load_wl_overlay_lib():
    global _wl_lib
    with _wl_lib_lock:
        if _wl_lib is not None:
            return _wl_lib or None
        import ctypes
        import os
        from pathlib import Path
        if os.environ.get('QT_QPA_PLATFORM') == 'offscreen' or not os.environ.get('WAYLAND_DISPLAY'):
            _wl_lib = False
            return None
        so_path = Path(__file__).resolve().parent / 'native' / 'libwl_overlay.so'
        if not so_path.is_file():
            _wl_lib = False
            return None
        try:
            lib = ctypes.CDLL(str(so_path))
            lib.wl_overlay_create.argtypes = [ctypes.c_char_p]
            lib.wl_overlay_create.restype = ctypes.c_void_p
            lib.wl_overlay_present.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int,
            ]
            lib.wl_overlay_present.restype = ctypes.c_int
            lib.wl_overlay_hide.argtypes = [ctypes.c_void_p]
            lib.wl_overlay_hide.restype = None
            lib.wl_overlay_destroy.argtypes = [ctypes.c_void_p]
            lib.wl_overlay_destroy.restype = None
            _wl_lib = lib
            return lib
        except Exception:
            logger.debug('libwl_overlay.so unavailable', exc_info=True)
            _wl_lib = False
            return None


class LayerOverlaySurface:
    """Click-through, focus-free Wayland zwlr_layer_shell_v1 overlay surface."""

    def __init__(self, lib, handle: int):
        self._lib = lib
        self._handle = handle
        self.visible = False

    def present_image(self, place: tuple[int, int, int, int], image) -> bool:
        if not self._handle:
            return False
        import ctypes
        from PySide6.QtGui import QImage
        left, top, right, bottom = place
        width = max(1, int(right - left))
        height = max(1, int(bottom - top))
        if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
            image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        ptr = image.bits()
        addr = ctypes.c_void_p(
            int(ptr) if isinstance(ptr, int) else ctypes.addressof(ctypes.c_char.from_buffer(ptr))
        )
        rc = self._lib.wl_overlay_present(
            self._handle, max(0, int(left)), max(0, int(top)),
            width, height, addr, int(image.bytesPerLine()),
        )
        self.visible = rc == 0
        return self.visible

    def hide(self) -> None:
        if self._handle and self.visible:
            self._lib.wl_overlay_hide(self._handle)
            self.visible = False

    def close(self) -> None:
        if self._handle:
            self._lib.wl_overlay_destroy(self._handle)
            self._handle = None
            self.visible = False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def create_layer_overlay(namespace: str = 'ok-sp-overlay') -> LayerOverlaySurface | None:
    """Create a Wayland layer-shell overlay if available; returns None otherwise."""
    lib = _load_wl_overlay_lib()
    if lib is None:
        return None
    handle = lib.wl_overlay_create(namespace.encode('utf-8'))
    if not handle:
        return None
    return LayerOverlaySurface(lib, handle)
