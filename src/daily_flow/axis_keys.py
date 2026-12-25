"""打轴用：通过只读 evdev 监听玩家物理按键（不拦截、不发送、跳过虚拟设备）。"""
import threading
import time
from collections import deque

from src import linux_input_watch, linux_overlay_host
from src.daily_flow.player_input import PlayerInput

KEYS = {'1': 0x31, '2': 0x32, '3': 0x33, '4': 0x34, 'e': 0x45, 'q': 0x51, 'shift': 0x10, 'lmb': 0x01}
STEP = .008


class Watch:
    """监听物理键盘与鼠标左键，仅在游戏窗口位于宿主前台时触发 pressed(key, now)、released(key, now)。"""

    def __init__(self, pressed, released, read=None, held=None):
        self.pressed, self.released = pressed, released
        self.read = read or self._read
        self._custom_read = read is not None
        self.held = {key for key in KEYS if self.read(key)} if held is None else set(held)
        self._stop = threading.Event()
        self.thread = None
        if self._custom_read:
            self.thread = threading.Thread(target=self._loop, name='AxisKeys', daemon=True)
            self.thread.start()
        else:
            linux_input_watch.subscribe(self._on_event)

    @staticmethod
    def _read(key):
        return linux_input_watch.is_down(key)

    def _on_event(self, name, down, now):
        if self._stop.is_set() or name not in KEYS:
            return
        if not linux_overlay_host.is_game_foreground():
            return
        if down and name not in self.held:
            self.held.add(name)
            self.pressed(name, now)
        elif not down and name in self.held:
            self.held.discard(name)
            self.released(name, now)

    def _loop(self):
        while not self._stop.wait(STEP):
            now = time.monotonic()
            for key in KEYS:
                down = self.read(key)
                if down and key not in self.held:
                    self.held.add(key)
                    self.pressed(key, now)
                elif not down and key in self.held:
                    self.held.discard(key)
                    self.released(key, now)

    def stop(self):
        self._stop.set()
        if not self._custom_read:
            linux_input_watch.unsubscribe(self._on_event)


class Hands(PlayerInput):
    """程序打的时候盯着玩家的手。除了持续操作，按一下切人或技能键也算接管。"""
    NAMES = {('mouse', 1) if name == 'lmb' else ('key', code): name for name, code in KEYS.items()}

    def __init__(self):
        super().__init__()
        self.keys = deque(maxlen=20)
        self.sent = {}
        self.took = False

    def _on_evdev(self, name, down, now):
        if not linux_overlay_host.is_game_foreground():
            return
        if name in KEYS:
            key = ('mouse', 1) if name == 'lmb' else ('key', KEYS[name])
            self._press(key, down, now)
            if name == 'lmb' and not down:
                self.clicked = True
        else:
            super()._on_evdev(name, down, now)

    def _press(self, key, down, now):
        name = self.NAMES.get(key)
        if name and down != (key in self.held):
            self.keys.append((name, down, now))
            self.took |= down and name not in ('shift', 'lmb')
        super()._press(key, down, now)

    def acting(self, now=None):
        return self.took or super().acting(now)
