"""Linux/Gamescope 窗口绑定、抓帧守卫与输入适配层（替换 Windows estate_live / estate_input / windows）。"""
# [LINUX-PORT-CRITICAL] Pure Linux driver adapter for ok-sp on Gamescope (Vulkan + libei)
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time

import psutil

from src.config import GAME_EXE
from src.daily_flow.camera_turn import check_run, check_view_turn, turn
from src.estate_run import BONUS, ESC, INCOME, button
from src.resolution import client_point, supported_size

try:
    from ok.util.logger import Logger
    logger = Logger.get_logger(__name__)
except ImportError:
    import logging
    logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LinuxWindowIdentity:
    hwnd: int
    pid: int
    started: float
    path: str
    title: str
    size: tuple[int, int]

    @classmethod
    def identify(cls, hwnd_window) -> LinuxWindowIdentity:
        if hwnd_window is None or not getattr(hwnd_window, 'exists', False):
            raise RuntimeError('游戏窗口未连接或已关闭。')
        hwnd = int(getattr(hwnd_window, 'hwnd', 0) or 0)
        if hwnd <= 0:
            raise RuntimeError('游戏窗口句柄无效。')
        pid = int(getattr(hwnd_window, 'pid', 0) or 0)
        if pid <= 0:
            pid = _find_game_pid()
        if pid <= 0 or pid == os.getpid():
            raise RuntimeError('未找到可绑定的白银之城进程 PID。')
        try:
            proc = psutil.Process(pid)
            exe_path = proc.exe()
            started = proc.create_time()
        except (psutil.Error, OSError) as exc:
            raise RuntimeError(f'无法读取游戏进程信息：{exc}') from exc
        title = str(getattr(hwnd_window, 'title', '') or '').strip()
        if not title:
            title = str(getattr(hwnd_window, 'name', '') or '').strip()
        w = int(getattr(hwnd_window, 'width', 0) or 0)
        h = int(getattr(hwnd_window, 'height', 0) or 0)
        if not h or abs(w / h - 16 / 9) > 0.015:
            raise RuntimeError(f'需要完整的 16:9 游戏画面，当前检测到 {w}×{h}。')
        return cls(hwnd=hwnd, pid=pid, started=started, path=exe_path, title=title, size=(w, h))


def _find_game_pid() -> int:
    target = GAME_EXE.casefold()
    for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
        try:
            name = (proc.info.get('name') or '').casefold()
            if name == target:
                return int(proc.info['pid'])
            cmdline = ' '.join(proc.info.get('cmdline') or ()).casefold()
            if target in cmdline:
                return int(proc.info['pid'])
        except (psutil.Error, OSError):
            continue
    return 0


def ensure_window_compat(hwnd_window) -> None:
    """Ensure LinuxWindow exposes attributes expected by ok-sp tasks."""
    if hwnd_window is not None and not hasattr(hwnd_window, 'visible_monitors'):
        hwnd_window.visible_monitors = []


_LIBEI_EXTRA_KEY_CODES = {
    'up': 103,
    'left': 105,
    'right': 106,
    'down': 108,
    'backspace': 14,
    'delete': 111,
    'home': 102,
    'end': 107,
    'pageup': 104,
    'pagedown': 109,
    'capslock': 58,
    'shift_l': 42,
    'shift_r': 54,
    'ctrl_l': 29,
    'ctrl_r': 97,
    'alt_l': 56,
    'alt_r': 100,
}


class _BackendKeyDevice:
    """Adapt ok-script-linux interaction backend into (.press(code), .release(code)) pair."""

    def __init__(self, backend, lock: threading.Lock, held: set[str], is_mouse: bool = False):
        self._backend = backend
        self._lock = lock
        self._held = held
        self._is_mouse = is_mouse

    def press(self, code):
        with self._lock:
            self._held.add(f'm:{code}' if self._is_mouse else f'k:{code}')
            if self._is_mouse:
                self._backend.mouse_down(key=code)
            else:
                self._backend.send_key_down(code)

    def release(self, code):
        with self._lock:
            token = f'm:{code}' if self._is_mouse else f'k:{code}'
            self._held.discard(token)
            if self._is_mouse:
                self._backend.mouse_up(key=code)
            else:
                self._backend.send_key_up(code)


class LinuxLiveInput:
    """Guarded live input adapter backed by ok-script-linux (libei / UInput / Pynput)."""

    uses_driver_guard = True

    def __init__(self, capture, backend, *, refresh: bool = False, background: bool = False):
        if capture is None:
            raise RuntimeError('缺少截图后端，未发送输入。')
        if backend is None:
            raise RuntimeError('缺少输入后端，未发送输入。')
        hwnd_window = getattr(capture, 'hwnd_window', None)
        ensure_window_compat(hwnd_window)
        self.capture = capture
        self.backend = backend
        self.hwnd_window = hwnd_window
        self.identity = LinuxWindowIdentity.identify(hwnd_window)
        self.target = self.identity.hwnd
        self.size = self.identity.size
        self.is_background = bool(background)
        if not supported_size(self.size):
            raise RuntimeError(
                f'暂不支持分辨率 {self.size}。请使用 1280×720、1600×900、1920×1080、2560×1440 或 3840×2160。'
            )
        self.point = None
        self.pending = None
        self._training_scrolled = False
        self._lock = threading.Lock()
        self._held: set[str] = set()
        if self not in self.hwnd_window.visible_monitors:
            self.hwnd_window.visible_monitors.append(self)

    def check_window(self, window=None):
        win = self.hwnd_window if window is None else window
        if win is not self.hwnd_window or not getattr(win, 'exists', False):
            raise RuntimeError('游戏窗口已关闭或重新连接，停止操作。')
        if int(getattr(win, 'hwnd', 0) or 0) != self.target:
            raise RuntimeError('游戏窗口句柄已变化，未发送输入。')
        w = int(getattr(win, 'width', 0) or 0)
        h = int(getattr(win, 'height', 0) or 0)
        if (w, h) != self.size:
            raise RuntimeError(f'游戏窗口尺寸已变化：{self.size} → {(w, h)}。')

    def check(self):
        self.check_window(self.hwnd_window)
        if not psutil.pid_exists(self.identity.pid):
            raise RuntimeError('游戏进程已退出，停止操作。')

    def clickable(self):
        self.check()
        if hasattr(self.backend, 'clickable') and not self.backend.clickable():
            raise RuntimeError('输入后端不可用，未发送输入。')
        return True

    def _wait_keys_clear(self, guard, *, ours=None, retries=1) -> bool:
        """兼容上游按键清理检查契约；返回是否曾等待人工松键（Linux 不阻塞，始终 False）。"""
        guard()
        self.clickable()
        return False

    @property
    def busy(self) -> bool:
        """当前有按住的键或鼠标键时返回 True，避免弹窗自动点击插队。"""
        with self._lock:
            return bool(self._held)

    def manual_keys_pressed(self) -> tuple[int, ...]:
        # Gamescope isolates the game session from host desktop keyboard/mouse.
        # Keep the contract explicit so combat/riding guards never call Win32 stubs.
        return ()

    def get_mouse_button(self, key: str) -> str:
        name = str(key).lower()
        if name not in ('left', 'right', 'middle'):
            raise ValueError(f'不支持的鼠标按键：{key}')
        return name

    def _normalize_key(self, key):
        if isinstance(key, int):
            return key
        low = str(key).lower()
        if low in _LIBEI_EXTRA_KEY_CODES and type(self.backend).__name__ == 'LinuxGamescopeEIInteraction':
            return _LIBEI_EXTRA_KEY_CODES[low]
        return low

    def _key_controller(self, key):
        low = str(key).lower()
        if low in ('left_mouse', 'right_mouse', 'middle_mouse'):
            btn = low.split('_', 1)[0]
            return _BackendKeyDevice(self.backend, self._lock, self._held, is_mouse=True), btn
        if low in ('left', 'right', 'middle'):
            return _BackendKeyDevice(self.backend, self._lock, self._held, is_mouse=True), low
        return _BackendKeyDevice(self.backend, self._lock, self._held, is_mouse=False), self._normalize_key(key)

    def move(self, x: int, y: int):
        self.check()
        self.backend.move(int(x), int(y))

    def move_relative(self, dx: int, dy: int):
        self.check()
        if hasattr(self.backend, 'move_rel'):
            self.backend.move_rel(float(dx), float(dy))
        elif hasattr(self.backend, 'move_relative'):
            self.backend.move_relative(int(dx), int(dy))
        else:
            raise RuntimeError(f'当前输入后端 {type(self.backend).__name__} 不支持相对视角移动，请切换为 libei 或 UInput。')

    def click(self, x: int = -1, y: int = -1, move_back: bool = False, name=None,
              down_time: float = 0.05, move: bool = True, key: str = 'left'):
        self.clickable()
        tx, ty = int(x), int(y)
        if tx >= 0 and ty >= 0:
            self.point = (tx, ty)
        self.backend.click(tx, ty, move_back=move_back, name=name, move=move, down_time=down_time, key=key)

    def send_reward_esc(self, guard):
        self.point = None
        guard()
        self.clickable()
        self.send_key('esc', down_time=0.06)

    def send_reward_point(self, action, point, guard):
        from src.daily_flow.click_policy import check_reward
        check_reward(action, point)
        self.click_client(action, point, guard)

    @contextmanager
    def _emulation_scope(self):
        lock = getattr(self.backend, '_lock', None)
        begin = getattr(self.backend, '_begin_emulation_locked', None)
        end = getattr(self.backend, '_end_emulation_locked', None)
        if lock is not None and callable(begin) and callable(end):
            with lock:
                started = bool(begin())
            try:
                yield started
            finally:
                if started:
                    with lock:
                        end()
            return
        start = getattr(self.backend, '_start_emulating', None)
        stop = getattr(self.backend, '_stop_emulating', None)
        was_active = bool(getattr(self.backend, '_is_emulating', False))
        started = False
        if callable(start) and callable(stop) and not was_active:
            started = bool(start())
        try:
            yield started
        finally:
            if started and bool(getattr(self.backend, '_is_emulating', False)):
                stop()

    def click_client(self, action, point, guard, *, once=None):
        x, y = point
        if not (0 <= x < 1920 and 0 <= y < 1080):
            raise RuntimeError('目标超出客户区')
        self.point = None
        guard()
        self.clickable()
        w, h = self.size
        client = round(x * w / 1920), round(y * h / 1080)
        if not (0 <= client[0] < w and 0 <= client[1] < h):
            raise RuntimeError('目标超出实际客户区')
        hover_wait = .045 if action == 'activity_hand' and y in (780, 938, 965) else .09
        down_time = .06
        if action.startswith(('story_', 'map_')):
            hover_wait, down_time = .02, .04
        with self._emulation_scope() as ready:
            if ready is False:
                logger.warning(f'libei emulation unavailable before click action={action} client={client}')
            self.move(*client)
            self.point = client
            time.sleep(hover_wait)
            guard()
            self.clickable()
            # 在同一次 libei 模拟周期及锁/帧内重发目标坐标并按下；进入 once 后不撤回。
            with once or nullcontext():
                self.click(*client, name=action, down_time=down_time)

    def _check_binding(self):
        """核对窗口绑定与尺寸仍有效（与 estate_live 接口对齐）。"""
        return self.check()

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        """通过 libei 左键拖拽客户区坐标（如地图拖动），复用框架 drag 曲线。"""
        from ok.device.interaction_methods.drag import perform_drag
        if not supported_size(self.size):
            raise RuntimeError('拖拽尺寸不明')
        self.point = None
        self.clickable()
        w, h = self.size
        start = max(0, min(w - 1, int(x1))), max(0, min(h - 1, int(y1)))
        end = max(0, min(w - 1, int(x2))), max(0, min(h - 1, int(y2)))
        with self._emulation_scope():
            perform_drag(
                start[0], start[1], end[0], end[1],
                duration / 1000.0, settle_time=settle_time,
                move_held=lambda x, y: self.backend.move(int(x), int(y)),
                down=lambda x, y: self.backend.mouse_down(int(x), int(y), key='left'),
                up=lambda x, y: self.backend.mouse_up(key='left'),
            )

    def training_turn(self, direction, guard, *, divisor=1):
        step = {'left': -500, 'right': 500, 'left_small': -500, 'right_small': 500,
                'left_edge': -1500, 'right_edge': 1500,
                'left_far': -1500, 'right_far': 1500}.get(direction)
        if step is None or divisor not in (1, 2, 4, 8, 16) or not supported_size(self.size):
            raise RuntimeError('历练视角方向、步长或尺寸不明')
        turn(self, round(step / divisor), guard)
        return 'turned'

    def training_aim_sweep_available(self):
        return not self.is_background

    def training_aim_sweep(self, direction, guard, observe, *, max_seconds=10.0, speed=None):
        """通过 libei 相对横移连续平滑对中，并行观察；命中或到时立即停止。"""
        from contextvars import copy_context
        from src.daily_flow.training_aim import check_aim_sweep
        sign, speed = check_aim_sweep(direction, guard, observe, max_seconds, speed,
                                      self.size, bool(supported_size(self.size)))
        if self.is_background:
            raise RuntimeError('后台输入模式不支持历练连续对中，未调整视角')
        self.point = None
        guard()
        self.clickable()
        max_units = max(1, int(round(speed * max_seconds)))
        stop_event = threading.Event()
        worker_error: list[BaseException | None] = [None]

        def rotate():
            moved = 0
            started = time.monotonic()
            try:
                with self._emulation_scope():
                    while not stop_event.is_set() and moved < max_units:
                        guard()
                        self.clickable()
                        target = min(max_units, int((time.monotonic() - started + 0.016) * speed))
                        delta = min(40, target - moved)
                        if delta > 0:
                            self.move_relative(sign * delta, 0)
                            moved += delta
                        if stop_event.wait(0.012):
                            break
            except BaseException as exc:
                worker_error[0] = exc
                stop_event.set()

        rotator = threading.Thread(target=copy_context().run, args=(rotate,), daemon=True,
                                   name='ok-sp-training-smooth-aim')
        rotator.start()
        answer = None
        observer_error = None
        try:
            while rotator.is_alive() and not stop_event.is_set():
                answer = observe()
                if answer is not None:
                    stop_event.set()
                    break
        except BaseException as exc:
            observer_error = exc
        finally:
            stop_event.set()
            rotator.join(1.0)
        if rotator.is_alive():
            rotator.join(.5)
        if rotator.is_alive():
            raise RuntimeError('历练连续转向线程未按时停止，已停止输入')
        if worker_error[0] is not None:
            raise worker_error[0]
        if observer_error is not None:
            raise observer_error
        if answer is not None:
            return answer
        return observe()

    def center_cursor(self, units, guard):
        """libei 相对位移不撞屏边，无需绝对回中；仅做守卫与 70ms 间隔防游戏甩鼠标放大。"""
        if not supported_size(self.size):
            raise RuntimeError('视角调整尺寸不明')
        self.point = None
        guard()
        self.clickable()
        time.sleep(.07)
        guard()
        self.clickable()

    def hotel_turn_step(self, step, guard):
        """按 libei 相对步长分片转动视角（保持与原 Linux 标定一致，不照搬 Windows ×2 缩放）。"""
        if type(step) is not int or step == 0 or abs(step) > 1600 or not supported_size(self.size):
            raise RuntimeError('旅馆视角步长或尺寸不明')
        max_chunk = 60
        sign = 1 if step > 0 else -1
        remaining = abs(step)
        self.point = None
        with self._emulation_scope():
            while remaining > 0:
                chunk = sign * min(remaining, max_chunk)
                guard()
                self.clickable()
                self.move_relative(chunk, 0)
                guard()
                remaining -= abs(chunk)
                if remaining > 0:
                    time.sleep(.016)
        return 'turned'

    def view_turn(self, units, guard, *, observing=False):
        """发一次 libei 纯相对横移转视角（右正左负），不发送多余的绝对光标回中。"""
        check_view_turn(units, self.size)
        self.point = None
        guard()
        self.check()
        self.move_relative(units, 0)

    def hotel_steer(self, step, guard):
        """按住 W 走门期间的轻量单次水平纠偏（<=60）。"""
        if type(step) is not int or step == 0 or abs(step) > 60 or not supported_size(self.size):
            raise RuntimeError('旅馆行进微调步长或尺寸不明')
        return self.hotel_turn_step(step, guard)

    def training_scroll(self, point, guard):
        if self._training_scrolled:
            raise RuntimeError('本次已下翻历练列表，不重复滚动')
        if (not supported_size(self.size) or not isinstance(point, tuple) or len(point) != 2
                or not all(type(n) is int for n in point)
                or not (1120 <= point[0] < 1190 and 650 <= point[1] < 690)):
            raise RuntimeError('历练滚动位置超出已确认区域')
        self._scroll_once(point, guard, training=True)

    def hotel_scroll(self, guard, ticks, still_list):
        if type(ticks) is not int or not 1 <= ticks <= 3 or not callable(still_list):
            raise RuntimeError('旅馆滚动范围或目录复核无效')
        return self._scroll_once((190, 740), guard, ticks=ticks, still_list=still_list)

    def option_scroll(self, guard):
        """大世界里的互动列表下移一项。"""
        return self._scroll_once((960, 540), guard)

    def goal_scroll(self, guard, ticks, still_list):
        """历练页「培养目标」列表滚动。"""
        if type(ticks) is not int or not 1 <= ticks <= 3 or not callable(still_list):
            raise RuntimeError('培养目标滚动范围或列表复核无效')
        return self._scroll_once((900, 650), guard, ticks=ticks, still_list=still_list)

    def _scroll_once(self, point, guard, *, training=False, ticks=1, still_list=None):
        target = client_point(point, self.size)
        self.point = None
        guard()
        self.clickable()
        with self._emulation_scope():
            self.move(*target)
            self.point = target
            try:
                for i in range(ticks):
                    time.sleep(0.045 if i else 0.09)
                    if still_list and not still_list():
                        return i
                    guard()
                    self.clickable()
                    if training:
                        self._training_scrolled = True
                    self.scroll(*target, -1)
                return ticks
            finally:
                self.point = None

    def activity_keys(self, keys, seconds, guard, release_when=None):
        if keys == ('space',):
            allowed = seconds in (0.07, 0.95) or (seconds == 1.1 and release_when is not None)
        elif keys in (('f',), ('1',), ('2',), ('3',)):
            allowed = (seconds == 0.06 and release_when is None
                       or keys == ('f',) and seconds == 2.2 and callable(release_when))
        elif keys in (('esc',), ('v',), ('m',)):
            allowed = seconds == 0.06 and release_when is None
        elif keys in (('a',), ('d',)):
            allowed = seconds == 0.12 and release_when is None
        elif keys == ('s',):
            allowed = 0 < seconds <= 1.2 and (release_when is None or callable(release_when))
        elif keys in (('w',), ('w', 'a'), ('w', 'd')) and release_when is not None:
            allowed = callable(release_when) and 0 < seconds <= 6.0
        elif keys == ('w', 'shift') and release_when is not None:
            allowed = callable(release_when) and 0 < seconds <= 12.0
        else:
            allowed = keys in (('w',), ('w', 'a'), ('w', 'd'), ('w', 'shift')) and 0 < seconds <= 0.12
        if not allowed:
            raise RuntimeError('不支持的操作')
        self._guarded_activity_keys(keys, seconds, guard, release_when)

    def activity_tap_during_hold(self, key, guard, *, down_time=0.06):
        """在 activity_keys 长按移动期间点按独立交互键（如奔跑中按 F 领奖）。"""
        from src.daily_flow.key_runtime import activity_tap_during_hold, check_activity_tap
        check_activity_tap(key, down_time)
        activity_tap_during_hold(self._key_controller, key, guard, down_time=down_time,
                                 before_press=self.check)

    def run_route_action(self, direction, extra, guard, next_keys):
        """定位跟随期间维持按键组合。只允许前台移动、空格与 Shift。"""
        from contextlib import ExitStack
        if self.is_background:
            raise RuntimeError('动作回放只支持前台')
        guard()
        self.clickable()
        current = (direction, extra)
        until = time.monotonic() + 11
        held = {}
        with ExitStack() as cleanup:
            while current:
                guard()
                if time.monotonic() >= until:
                    raise RuntimeError('连续动作超时，已停止')
                step, modifiers = current
                if (step not in ('', 'w', 'a', 's', 'd', 'wa', 'wd') or (step == '' and not modifiers)
                        or modifiers not in ((), ('space',), ('shift',), ('shift', 'space'))):
                    raise RuntimeError('无效移动组合')
                wanted = tuple(step) + modifiers
                for key in list(held):
                    if key not in wanted:
                        held.pop(key).close()
                for key in wanted:
                    if key in held:
                        continue
                    guard()
                    controller, code = self._key_controller(key)
                    held[key] = cleanup.enter_context(ExitStack())
                    held[key].callback(controller.release, code)
                    controller.press(code)
                time.sleep(0.008)
                before = time.monotonic()
                current = next_keys(step)
                if time.monotonic() - before > 0.6:
                    raise RuntimeError('移动动作取位过慢，已停止')

    def run(self, keys, seconds, guard, release_when):
        """按住方向键跑到 release_when 成立或时间到。"""
        check_run(keys, seconds, release_when)
        self.point = None
        guard()
        self.clickable()
        from src.daily_flow.key_runtime import hold_keys
        hold_keys(self._key_controller, keys, seconds, guard, release_when)

    def _guarded_activity_keys(self, keys, seconds, guard, release_when):
        self.point = None
        guard()
        self.clickable()
        from src.daily_flow.key_runtime import hold_keys
        if keys in (('w', 'a'), ('w', 'd')) and release_when is not None:
            from contextlib import ExitStack
            with ExitStack() as held:
                keyboard, code = self._key_controller('w')
                guard()
                held.callback(keyboard.release, code)
                keyboard.press(code)
                end = time.monotonic() + seconds
                side = held.enter_context(ExitStack())
                keyboard, code = self._key_controller(keys[1])
                guard()
                side.callback(keyboard.release, code)
                keyboard.press(code)
                until = time.monotonic() + .065
                while time.monotonic() < end:
                    guard()
                    if time.monotonic() >= until:
                        side.close()
                    if release_when():
                        break
                    time.sleep(.005)
            return
        hold_keys(self._key_controller, keys, seconds, guard, release_when)

    def send_key(self, key, down_time: float = 0.05):
        self.clickable()
        self.backend.send_key(self._normalize_key(key), down_time=down_time)

    def send_key_down(self, key):
        self.clickable()
        self.backend.send_key_down(self._normalize_key(key))

    def send_key_up(self, key):
        self.backend.send_key_up(self._normalize_key(key))

    def scroll(self, x: int, y: int, amount: int):
        self.clickable()
        self.backend.scroll(int(x), int(y), int(amount))

    def release_all(self):
        with self._lock:
            tokens = list(self._held)
            self._held.clear()
        for token in tokens:
            is_mouse, code = token.split(':', 1)
            try:
                if is_mouse == 'm':
                    self.backend.mouse_up(key=code)
                else:
                    self.backend.send_key_up(int(code) if code.isdigit() else code)
            except Exception:
                pass

    def on_visible(self, visible: bool) -> None:
        """接收 OK 的窗口可见性通知（前台状态在每次输入前实时核对）。"""

    def close(self):
        self.release_all()
        if self.hwnd_window is not None:
            monitors = getattr(self.hwnd_window, 'visible_monitors', None)
            if isinstance(monitors, list) and self in monitors:
                monitors.remove(self)

    on_destroy = close


class LinuxEstateInput(LinuxLiveInput):
    """地产专用：独占提交账本与回执校验（与 Windows EstateInput 契约一致）。"""

    def send(self, action, boxes):
        self.check()
        self.point = None
        if action == ESC:
            self.send_key('esc', down_time=0.06)
            return
        point = button(action, boxes)
        if point is None:
            raise RuntimeError('缺少唯一的目标按钮，未点击。')
        x, y = point
        w, h = self.size
        client = round(x * w / 1920), round(y * h / 1080)
        logger.info(f'estate click action={action} client={client} norm={point} size={self.size}')
        with self._emulation_scope():
            self.move(*client)
            self.point = client
            # Give Unreal UI extra hover settle time on claim buttons after page loads.
            time.sleep(0.15 if action in (BONUS, INCOME) else 0.09)
            self.clickable()
            if action in (BONUS, INCOME):
                if self.pending is not None:
                    raise RuntimeError('上一笔提交尚未核验，未点击。')
                self.pending = action
            self.click(*client, name=action, down_time=0.06)

    def confirmed(self, action):
        if self.pending != action:
            raise RuntimeError('提交与回执不匹配。')
        self.pending = None


class LinuxInteractionFacade:
    """Wrap ok-script-linux interaction instance to provide ok-sp driver factories."""

    def __init__(self, device_manager):
        self._dm = device_manager

    @property
    def _backend(self):
        return getattr(self._dm, 'interaction', None)

    def __getattr__(self, name):
        backend = self._backend
        if backend is None:
            raise AttributeError(name)
        return getattr(backend, name)

    def foreground_input(self, *, no_steal_focus: bool = False) -> LinuxLiveInput:
        capture = self._dm.capture_method
        backend = self._raw_backend()
        return LinuxLiveInput(capture, backend)

    def post_enabled(self) -> bool:
        return False

    def background_input(self) -> LinuxLiveInput:
        capture = self._dm.capture_method
        backend = self._raw_backend()
        return LinuxLiveInput(capture, backend, background=True)

    def estate_input(self) -> LinuxEstateInput:
        capture = self._dm.capture_method
        backend = self._raw_backend()
        return LinuxEstateInput(capture, backend)

    def _raw_backend(self):
        backend = self._dm.interaction
        if isinstance(backend, _BoundInteractionProxy):
            return backend._raw
        return backend


class _BoundInteractionProxy:
    """Transparent proxy attached to DeviceManager.interaction exposing ok-sp driver methods."""

    def __init__(self, raw, device_manager):
        self._raw = raw
        self._dm = device_manager

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def foreground_input(self, *, no_steal_focus: bool = False) -> LinuxLiveInput:
        return LinuxLiveInput(self._dm.capture_method, self._raw)

    def post_enabled(self) -> bool:
        return False

    def background_input(self) -> LinuxLiveInput:
        return LinuxLiveInput(self._dm.capture_method, self._raw, background=True)

    def estate_input(self) -> LinuxEstateInput:
        return LinuxEstateInput(self._dm.capture_method, self._raw)


_ADAPTED_CLASSES: dict[type, type] = {}


def attach_capture_compat(capture) -> None:
    """Ensure Linux capture backends expose get_frame_for_probe(timeout)."""
    if capture is None or hasattr(capture, 'get_frame_for_probe'):
        return

    def get_frame_for_probe(timeout: float):
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            frame = capture.get_frame()
            if frame is not None:
                return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.005, remaining))

    capture.get_frame_for_probe = get_frame_for_probe


def adapt_interaction_class(base_cls):
    """Return a subclass of base_cls exposing ok-sp driver factories.

    Subclassing preserves isinstance(dm.interaction, dm.win_interaction_class)
    checks inside ok-script-linux DeviceManager.do_start().
    """
    if base_cls is None or getattr(base_cls, '_oksp_adapted', False):
        return base_cls
    cached = _ADAPTED_CLASSES.get(base_cls)
    if cached is not None:
        return cached

    class _OkSpLinuxInteraction(base_cls):
        _oksp_adapted = True

        def foreground_input(self, *, no_steal_focus: bool = False) -> LinuxLiveInput:
            attach_capture_compat(self.capture)
            return LinuxLiveInput(self.capture, self)

        def post_enabled(self) -> bool:
            return False

        def estate_input(self) -> LinuxEstateInput:
            attach_capture_compat(self.capture)
            return LinuxEstateInput(self.capture, self)

    _OkSpLinuxInteraction.__name__ = f'OkSp{base_cls.__name__}'
    _OkSpLinuxInteraction.__qualname__ = _OkSpLinuxInteraction.__name__
    _ADAPTED_CLASSES[base_cls] = _OkSpLinuxInteraction
    return _OkSpLinuxInteraction


def _ensure_adapted_classes(device_manager) -> None:
    if getattr(device_manager, 'window_interaction_class', None) is not None:
        device_manager.window_interaction_class = adapt_interaction_class(
            device_manager.window_interaction_class
        )
    if getattr(device_manager, 'win_interaction_class', None) is not None:
        device_manager.win_interaction_class = adapt_interaction_class(
            device_manager.win_interaction_class
        )


def attach_device_manager(device_manager) -> None:
    """Keep LinuxWindow, capture, and interaction classes adapted across refreshes."""
    ensure_window_compat(getattr(device_manager, 'hwnd_window', None))
    attach_capture_compat(getattr(device_manager, 'capture_method', None))
    _ensure_adapted_classes(device_manager)

    current = getattr(device_manager, 'interaction', None)
    if current is not None and not getattr(type(current), '_oksp_adapted', False):
        try:
            current.close()
        except Exception:
            pass
        device_manager.interaction = None

    if not getattr(device_manager, '_oksp_do_start_wrapped', False):
        orig_do_start = device_manager.do_start

        def wrapped_do_start(*args, **kwargs):
            _ensure_adapted_classes(device_manager)
            ensure_window_compat(getattr(device_manager, 'hwnd_window', None))
            result = orig_do_start(*args, **kwargs)
            ensure_window_compat(getattr(device_manager, 'hwnd_window', None))
            attach_capture_compat(getattr(device_manager, 'capture_method', None))
            return result

        device_manager.do_start = wrapped_do_start
        device_manager._oksp_do_start_wrapped = True


def window_ready(require_release: bool = True, native=None) -> str | None:
    """Read-only check whether the bound Linux game window exists and is foreground."""
    win = getattr(native, 'hwnd_window', None) if native is not None else None
    if win is None:
        try:
            from ok import og
            dm = getattr(og, 'device_manager', None)
            cap = getattr(dm, 'capture_method', None) if dm is not None else None
            win = getattr(cap, 'hwnd_window', None) if cap is not None else None
        except Exception:
            return None
    if win is None:
        return '未绑定游戏窗口'
    if not getattr(win, 'exists', False):
        return '游戏窗口已关闭'
    if callable(getattr(win, 'is_foreground', None)) and not win.is_foreground():
        return '游戏不在前台'
    return None


def prepare_linux_defaults(device_manager) -> None:
    """Select Vulkan capture and libei interaction by default when unconfigured or unsupported."""
    from ok.device.capture_methods.linux_vulkan_capture import LinuxVulkanCaptureMethod
    from ok.device.interaction_methods.linux_gamescope_ei import LinuxGamescopeEIInteraction

    ensure_window_compat(getattr(device_manager, 'hwnd_window', None))
    saved_capture = device_manager.config.get('capture')
    if not saved_capture or saved_capture == 'X11_Direct':
        device_manager.config['capture'] = 'Vulkan'
        device_manager.capture_method = LinuxVulkanCaptureMethod(
            getattr(device_manager, 'hwnd_window', None),
            getattr(device_manager, 'exit_event', None),
        ) if getattr(device_manager, 'hwnd_window', None) is not None else device_manager.capture_method
    saved = device_manager.config.get('interaction')
    if not saved or saved == 'ProtonPostMessage':
        device_manager.config['interaction'] = 'libei'
        device_manager.window_interaction_class = LinuxGamescopeEIInteraction
        device_manager.win_interaction_class = LinuxGamescopeEIInteraction
    attach_device_manager(device_manager)
