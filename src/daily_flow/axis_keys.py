"""打轴用：通过只读 evdev 监听玩家物理按键（不拦截、不发送、跳过虚拟设备）。"""
import threading
import time
from collections import deque

from src import linux_input_watch, linux_overlay_host
from src.daily_flow.axis import DEFENCE, KINDS
from src.daily_flow.player_input import PlayerInput

KEYS = {key: ord(key) for key in '1234'}
KEYS.update({info.key: ord(info.key.upper()) for info in KINDS.values() if len(info.key) == 1})
KEYS.update(shift=0x10, lmb=0x01)
STEP = .008


class Watch:
    """监听物理键盘与鼠标按键，仅在游戏窗口位于宿主前台时触发 pressed(key, now)、released(key, now)。"""
    codes = KEYS

    def __init__(self, pressed, released, read=None, held=None, *, right=False):
        """held：已经记过、还按着的键。不给时，开始时就按着的都不算新按下。"""
        self.pressed, self.released = pressed, released
        self.read = read or self._read
        self._custom_read = read is not None
        self.keys = (*self.codes, 'rmb') if right else self.codes
        self.held = {key for key in self.keys if self.read(key)} if held is None else set(held)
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
        if self._stop.is_set() or name not in self.keys:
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
            for key in self.keys:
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
    NAMES.update({('mouse', 4): 'rmb', ('key', 0xa0): 'shift', ('key', 0xa1): 'shift'})

    def __init__(self, track=None, reaction=None):
        super().__init__()
        self.track, self.reaction = track, reaction
        self.defending = set()
        self.keys = deque(maxlen=20)
        self.sent = {}
        self.took = False

    def _on_evdev(self, name, down, now):
        if not linux_overlay_host.is_game_foreground():
            return
        if name == 'rmb':
            self._press(('mouse', 4), down, now)
        elif name in KEYS:
            key = ('mouse', 1) if name == 'lmb' else ('key', KEYS[name])
            self._press(key, down, now)
            if name == 'lmb' and not down:
                self.clicked = True
        else:
            super()._on_evdev(name, down, now)

    def _press(self, key, down, now):
        name = self.NAMES.get(key)
        step = self.track and self.track.step  # 只读一次：发送线程可能正好走完启动的最后一格，再读就没有下一格了
        # 已接管时，前一个键可能刚好走到闪避格，交给提醒按顺序补记。
        planned = name == 'shift' and (self.took or step and step.kind == 'dodge')
        if name in DEFENCE and (key in self.defending or not planned):
            held = bool(self.defending)
            (self.defending.add if down else self.defending.discard)(key)
            if held != bool(self.defending) and (react := self.reaction):
                react(bool(self.defending))
            return
        if name and down != (key in self.held):  # 按住时系统会反复报告按下，只算一次
            self.keys.append((name, down, now))
            self.took |= down and name != 'lmb'
        super()._press(key, down, now)

    def acting(self, now=None):
        return self.took or super().acting(now)
