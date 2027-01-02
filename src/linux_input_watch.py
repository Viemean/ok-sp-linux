"""Read-only Linux evdev physical keyboard/mouse watcher (no grab, skips virtual devices)."""
from __future__ import annotations

import logging
import os
import selectors
import threading
import time
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

_SKIP_NAME_PARTS = ('ok-linux', 'ok-sp', 'uinput', 'libei', 'ydotool', 'xdotool', 'virtual')

KEY_NAMES: dict[int, str] = {}
_CODE_BY_NAME: dict[str, int] = {}

try:
    import evdev
    from evdev import ecodes as _ecodes

    _MAP = {
        '1': _ecodes.KEY_1,
        '2': _ecodes.KEY_2,
        '3': _ecodes.KEY_3,
        '4': _ecodes.KEY_4,
        'w': _ecodes.KEY_W,
        'a': _ecodes.KEY_A,
        's': _ecodes.KEY_S,
        'd': _ecodes.KEY_D,
        'e': _ecodes.KEY_E,
        'q': _ecodes.KEY_Q,
        'f': _ecodes.KEY_F,
        'esc': _ecodes.KEY_ESC,
        'tab': _ecodes.KEY_TAB,
        'enter': _ecodes.KEY_ENTER,
        'space': _ecodes.KEY_SPACE,
        'shift': _ecodes.KEY_LEFTSHIFT,
        'rshift': _ecodes.KEY_RIGHTSHIFT,
        'ctrl': _ecodes.KEY_LEFTCTRL,
        'rctrl': _ecodes.KEY_RIGHTCTRL,
        'alt': _ecodes.KEY_LEFTALT,
        'ralt': _ecodes.KEY_RIGHTALT,
        'super': _ecodes.KEY_LEFTMETA,
        'rsuper': _ecodes.KEY_RIGHTMETA,
        'lmb': _ecodes.BTN_LEFT,
        'rmb': _ecodes.BTN_RIGHT,
        'mmb': _ecodes.BTN_MIDDLE,
        'mb4': _ecodes.BTN_SIDE,
        'mb5': _ecodes.BTN_EXTRA,
    }
    _CODE_BY_NAME.update(_MAP)
    for _name, _code in _MAP.items():
        KEY_NAMES[_code] = _name
    _EV_KEY = _ecodes.EV_KEY
    _TRACKED_CODES = frozenset(KEY_NAMES)
except Exception:  # pragma: no cover - optional runtime guard for minimal test envs
    evdev = None
    _ecodes = None
    _EV_KEY = 1
    _TRACKED_CODES = frozenset()

_ALIASES: dict[str, tuple[str, ...]] = {
    'shift': ('shift', 'rshift'),
    'ctrl': ('ctrl', 'rctrl'),
    'alt': ('alt', 'ralt'),
    'super': ('super', 'rsuper'),
}

_PLAYER_HOLD_KEYS = ('w', 'a', 's', 'd', 'e', 'q', 'f', '1', '2', '3', '4', 'space',
                     'shift', 'rshift', 'ctrl', 'rctrl', 'alt', 'ralt', 'lmb', 'rmb', 'mmb')


def _is_virtual_device(dev) -> bool:
    name = (getattr(dev, 'name', '') or '').lower()
    return any(part in name for part in _SKIP_NAME_PARTS)


def _open_input_devices() -> list:
    if evdev is None or not _TRACKED_CODES:
        return []
    devices = []
    for path in evdev.list_devices():
        dev = None
        try:
            dev = evdev.InputDevice(path)
            if _is_virtual_device(dev):
                dev.close()
                continue
            caps = dev.capabilities().get(_EV_KEY, ())
            if any(code in caps for code in _TRACKED_CODES):
                devices.append(dev)
            else:
                dev.close()
        except Exception:
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass
    return devices


class LinuxInputWatch:
    """Singleton read-only evdev listener shared by overlays, hotkeys, and axis watch."""

    def __init__(self, *, autostart: bool = True):
        self._lock = threading.RLock()
        self._down: set[str] = set()
        self._last_input = 0.0
        self._subscribers: list[Callable[[str, bool, float], None]] = []
        self._stop = threading.Event()
        self._started = False
        self._warned = False
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._thread: threading.Thread | None = None
        self._devices: list = []
        self.available = False
        if autostart:
            self.start()

    def start(self) -> bool:
        with self._lock:
            if self._started:
                return self.available
            self._started = True
            self._stop.clear()
            devices = _open_input_devices()
            if not devices:
                if not self._warned:
                    self._warned = True
                    logger.warning('No readable evdev input device found; physical key listening disabled')
                self.available = False
                return False
            self._devices = devices
            self._wake_r, self._wake_w = os.pipe()
            self.available = True
            self._thread = threading.Thread(target=self._run, name='LinuxInputWatch', daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            wake_w = self._wake_w
        if wake_w is not None:
            try:
                os.write(wake_w, b'\x01')
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and threading.current_thread() is not thread:
            thread.join(timeout=1.0)
        with self._lock:
            for dev in self._devices:
                try:
                    dev.close()
                except Exception:
                    pass
            self._devices.clear()
            for fd in (self._wake_r, self._wake_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._wake_r = self._wake_w = None
            self._thread = None
            self._started = False
            self.available = False
            self._down.clear()

    def subscribe(self, callback: Callable[[str, bool, float], None]) -> None:
        self.start()
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[str, bool, float], None]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

    def is_down(self, key: str) -> bool:
        self.start()
        names = _ALIASES.get(key, (key,))
        with self._lock:
            return any(name in self._down for name in names)

    def any_down(self, keys: Iterable[str] = _PLAYER_HOLD_KEYS) -> bool:
        self.start()
        with self._lock:
            for key in keys:
                if any(name in self._down for name in _ALIASES.get(key, (key,))):
                    return True
            return False

    def last_input_time(self) -> float:
        self.start()
        with self._lock:
            return self._last_input

    def _emit(self, name: str, down: bool, now: float) -> None:
        with self._lock:
            if down:
                self._down.add(name)
            else:
                self._down.discard(name)
            self._last_input = now
            callbacks = list(self._subscribers)
        for callback in callbacks:
            try:
                callback(name, down, now)
            except Exception:
                logger.exception('LinuxInputWatch subscriber failed for %s', name)

    def _run(self) -> None:
        selector = selectors.DefaultSelector()
        try:
            if self._wake_r is not None:
                selector.register(self._wake_r, selectors.EVENT_READ, data=None)
            for dev in self._devices:
                selector.register(dev.fd, selectors.EVENT_READ, data=dev)
            while not self._stop.is_set():
                for key, _ in selector.select(timeout=1.0):
                    dev = key.data
                    if dev is None:
                        return
                    try:
                        for event in dev.read():
                            if event.type != _EV_KEY or event.value not in (0, 1):
                                continue
                            name = KEY_NAMES.get(event.code)
                            if name is not None:
                                self._emit(name, event.value == 1, time.monotonic())
                    except OSError:
                        try:
                            selector.unregister(dev.fd)
                        except Exception:
                            pass
                        try:
                            dev.close()
                        except Exception:
                            pass
        finally:
            selector.close()


_watcher: LinuxInputWatch | None = None
_watcher_lock = threading.Lock()


def get_watcher() -> LinuxInputWatch:
    global _watcher
    with _watcher_lock:
        if _watcher is None:
            _watcher = LinuxInputWatch()
        return _watcher


def is_down(key: str) -> bool:
    return get_watcher().is_down(key)


def any_down(keys: Iterable[str] = _PLAYER_HOLD_KEYS) -> bool:
    return get_watcher().any_down(keys)


def last_input_time() -> float:
    return get_watcher().last_input_time()


def subscribe(callback: Callable[[str, bool, float], None]) -> None:
    get_watcher().subscribe(callback)


def unsubscribe(callback: Callable[[str, bool, float], None]) -> None:
    with _watcher_lock:
        watcher = _watcher
    if watcher is not None:
        watcher.unsubscribe(callback)


def player_holding() -> bool:
    return any_down(_PLAYER_HOLD_KEYS)


def list_readable_devices() -> list[str]:
    """Diagnostic helper listing readable non-virtual input devices without keeping handles open."""
    devices = _open_input_devices()
    names = []
    for dev in devices:
        try:
            names.append(f'{dev.path}: {dev.name}')
        finally:
            try:
                dev.close()
            except Exception:
                pass
    return names
