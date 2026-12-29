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
