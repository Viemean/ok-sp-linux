"""玩家最近一次键盘或鼠标输入。基于只读 Linux evdev 监听，不拦截、不发送输入。"""
import time
from collections import deque

from src import linux_input_watch, linux_overlay_host

_KEY_CODES = {
    '1': 0x31, '2': 0x32, '3': 0x33, '4': 0x34,
    'w': 0x57, 'a': 0x41, 's': 0x53, 'd': 0x44,
    'e': 0x45, 'q': 0x51, 'f': 0x46, 'esc': 0x1B, 'space': 0x20,
    'shift': 0x10, 'rshift': 0xA1, 'ctrl': 0x11, 'rctrl': 0xA3,
    'alt': 0x12, 'ralt': 0xA5,
}
_MOUSE_BUTTONS = {'lmb': 1, 'rmb': 2, 'mmb': 4, 'mb4': 0x10, 'mb5': 0x40}


def f10_down():
    """Linux 分支统一复用框架原生启停热键，不再轮询 Windows 全局 F10。"""
    return False


def remember_f10(task, started):
    """Linux 分支不轮询 Windows 全局 F10，保持空操作以兼容上游调用签名。"""
    return None


def stopped_by_f10(task):
    """Linux 分支不轮询 Windows 全局 F10，始终返回 False。"""
    return False


def check_f10(task):
    """Linux 分支统一复用框架原生启停热键，不轮询 Windows 全局 F10。"""
    return None


take_f10 = stopped_by_f10


def last_input_tick():
    """最后一次物理输入的时间戳（毫秒）；游戏不在前台时返回 0。"""
    if not linux_overlay_host.is_game_foreground():
        return 0
    ts = linux_input_watch.last_input_time()
    return int(ts * 1000) if ts > 0 else 0


def player_idle():
    """距最后一次物理键盘或鼠标输入的秒数；游戏不在前台时不阻塞后台任务。"""
    if not linux_overlay_host.is_game_foreground():
        return float('inf')
    ts = linux_input_watch.last_input_time()
    if ts <= 0:
        return float('inf')
    return max(0.0, time.monotonic() - ts)


class PlayerInput:
    """接手期间留意玩家亲手的键盘和鼠标操作，持续操作才算要接管，碰一两下不算。"""
    HOLD = .4
    TAPS, SPAN = 3, 1.5
    TURN, STEP, GAP = .25, 200, .15
    IGNORED = ()

    def __init__(self, *, foreground_target=None):
        self.foreground_target = foreground_target
        self._touched = False
        self.yield_on_press = False  # 需要单次按下就让开的入口显式开启
        self.ignore_motion = False  # 仍更新真实移动时间，不累计接管距离
        self.any_input = False  # 设置页连一次轻触也要让开，战斗仍按持续操作判断
        self.clicked = False
        self.movement_pressed = False  # 即便方向键在两次取帧之间已松开，也保留本次接管信号。
        self.held = {}
        self.taps = deque(maxlen=self.TAPS)
        self.moved = 0
        self.move_from = self.move_last = 0.

    def _on_evdev(self, name, down, now):
        if name in self.IGNORED:
            return
        if not linux_overlay_host.is_game_foreground():
            if not down:
                if name in _MOUSE_BUTTONS:
                    self.held.pop(('mouse', _MOUSE_BUTTONS[name]), None)
                elif name in _KEY_CODES:
                    self.held.pop(('key', _KEY_CODES[name]), None)
            return
        self.any_input = True
        if name in _MOUSE_BUTTONS:
            btn = _MOUSE_BUTTONS[name]
            self._press(('mouse', btn), down, now)
            if name == 'lmb' and not down:
                self.clicked = True
        elif name in _KEY_CODES:
            if name in ('w', 'a', 's', 'd') and down:
                self.movement_pressed = True
            self._press(('key', _KEY_CODES[name]), down, now)

    def _press(self, key, down, now):
        if not down:
            began = self.held.pop(key, now)
            self._touched |= now - began >= self.HOLD
        elif key not in self.held:  # 按住时系统会反复报告按下，只算一次
            if self.yield_on_press:
                self._touched = True
            self.held[key] = now
            self.taps.append(now)
            self._touched |= len(self.taps) == self.TAPS and now - self.taps[0] <= self.SPAN

    @property
    def moving(self):
        """最近一段真实鼠标移动还没停稳。和 feed 的时钟及分段间隔相同。"""
        return time.monotonic() - self.move_last < self.GAP

    def acting(self, now=None):
        """玩家是否在持续操作。成立后一直为真，由外层让开后重新开始。"""
        now = time.monotonic() if now is None else now
        self._touched |= any(now - began >= self.HOLD for began in list(self.held.values()))
        return self._touched

    touched = property(lambda self: self.acting())

    def take_click(self):
        """玩家是否点过左键。游戏会把这次松开当成普攻松开，助手须重新按住。"""
        clicked, self.clicked = self.clicked, False
        return clicked

    def __enter__(self):
        linux_input_watch.subscribe(self._on_evdev)
        return self

    def __exit__(self, *_):
        linux_input_watch.unsubscribe(self._on_evdev)
