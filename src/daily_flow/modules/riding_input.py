"""骑术前台按键。只有新赛道帧能延长按键，独立看护只负责松键。"""
from threading import Condition, Thread
from time import monotonic


_ALLOWED = (('w',), ('w', 'a'), ('w', 'd'), ('w', 'shift'),
            ('w', 'a', 'shift'), ('w', 'd', 'shift'))


_OWNED_VK = {
    'w': {87}, 'a': {65}, 'd': {68}, 'shift': {16, 160},
}


def _manual_guard(owned, native=None):
    # OK 的 shift 在 Windows 上使用左 Shift。右 Shift 始终视为人工介入。
    if getattr(native, 'is_child_session', False) or getattr(native, 'uses_driver_guard', False):
        # The child-session probe reports held keys in the game's session, not the host.
        # Keys the driver itself holds are passed as owned; anything else stops.
        down = set(native.manual_keys_pressed())
        allowed = set()
        for key in owned:
            allowed |= _OWNED_VK.get(key, set())
        if down - allowed:
            raise RuntimeError('检测到手动按键或鼠标操作，停止骑术控制')
        return
    from win32api import GetAsyncKeyState

    # Keep the ordinary host-mode guard exactly as upstream: only the original
    # blocked keys and unowned driving keys. Do not widen it with E/Q, side
    # mouse buttons or F10 here.
    blocked = [1, 2, 4, 17, 18, 27, 32, 70, 83, 91, 92, 0xA1]
    if 'shift' not in owned:
        blocked.extend((16, 0xA0))
    blocked.extend(code for key, code in (('w', 87), ('a', 65), ('d', 68)) if key not in owned)
    if any(GetAsyncKeyState(code) & 0x8000 for code in blocked):
        raise RuntimeError('检测到手动按键或鼠标操作，停止骑术控制')


class RaceKeys:
    def __init__(self, native, guard):
        self.native = native
        self.guard = guard
        self._cv = Condition()
        self._thread = None
        self._held = {}
        self._until = 0.
        self._checked = 0.
        self._closed = False
        self._error = None

    def __enter__(self):
        return self

    def _drop(self, keep=()):
        # 不依赖前台状态。某一键松开失败也必须尝试松开其它键。
        for key in reversed(tuple(self._held)):
            if key in keep:
                continue
            device, code = self._held[key]
            try:
                device.release(code)
            except Exception as exc:
                if self._error is None:
                    self._error = exc
            else:
                del self._held[key]

    def _check(self):
        if self._error is not None:
            raise self._error
        if self._closed:
            raise RuntimeError('骑术键盘控制已关闭')

    def _watch(self):
        with self._cv:
            while not self._closed and self._error is None:
                if not self._held:
                    self._cv.wait()
                    continue
                remaining = self._until - monotonic()
                if remaining <= 0:
                    self._drop()
                    continue
                self._cv.wait(min(.025, remaining))
                if self._closed or not self._held:
                    continue
                now = monotonic()
                if now >= self._until:
                    self._drop()
                    continue
                if now - self._checked < .020:
                    continue
                try:
                    self.guard()
                    _manual_guard(self._held, self.native)
                    self._checked = now
                except BaseException as exc:
                    self._error = exc
                    self._drop()

    def release(self):
        with self._cv:
            self._drop()
            self._check()

    def update(self, keys, seconds):
        """每个新画面调用一次，不睡眠。未知画面、结束或切换到点击前调用 release。"""
        if not keys:
            self.release()
            return
        try:
            if keys not in _ALLOWED or seconds not in (.08, .12):
                raise RuntimeError('不支持的骑术按键组合或时长')
            self.guard()
            with self._cv:
                self._check()
                self._checked = monotonic()
                if self._held and self._checked >= self._until:
                    self._drop()
                    self._check()
                _manual_guard(self._held, self.native)
                self._drop(keys)
                self._check()
                if self._thread is None:
                    self._thread = Thread(target=self._watch, name='ok-sp-race-release', daemon=True)
                    self._thread.start()
                self._until = self._checked + seconds
                if len(self._held) == len(keys):
                    return
            for key in keys:
                with self._cv:
                    if key in self._held:
                        continue
                device, code = self.native._key_controller(key)
                self.guard()
                with self._cv:
                    self._check()
                    if monotonic() >= self._until:
                        self._drop()
                        return
                    _manual_guard(self._held, self.native)
                    self._held[key] = device, code
                    if len(self._held) == 1:
                        self._cv.notify()
                # 不持锁调用按下，保证即使后端阻塞，看护也能尝试释放。
                try:
                    device.press(code)
                finally:
                    with self._cv:
                        if key not in self._held:
                            device.release(code)
                        self._check()
        except BaseException:
            with self._cv:
                self._drop()
            raise

    def __exit__(self, kind, error, traceback):
        with self._cv:
            self._closed = True
            self._drop()
            self._cv.notify()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join()
        if error is None and self._error is not None:
            raise self._error
