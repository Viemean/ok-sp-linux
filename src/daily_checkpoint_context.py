"""Linux 桌面一键日常的只读取图适配。未连接时不启动客户端、不重连、不切换截图方式。"""
from dataclasses import dataclass

from src.daily_flow.checkpoint_identity import CheckpointIdentity, observe_identity
from src.daily_flow.window_lease import LeaseBusy, acquire_window_lease


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    started: float
    size: tuple
    switch: int


def _binding(task, capture):
    from ok import og

    dm = getattr(og, 'device_manager', None)
    if not dm or task.executor.method is not capture:
        return None
    hw = getattr(capture, 'hwnd_window', None) or getattr(dm, 'hwnd_window', None)
    if hw is None or not getattr(hw, 'exists', False):
        return None
    if hasattr(capture, 'connected') and not capture.connected():
        return None
    w = int(getattr(hw, 'width', 0) or 0)
    h = int(getattr(hw, 'height', 0) or 0)
    if w <= 0 or h <= 0:
        return None
    hwnd = int(getattr(hw, 'hwnd', 0) or 0)
    pid = int(getattr(hw, 'pid', 0) or 0)
    return _Window(hwnd, pid, 0.0, (w, h), getattr(dm, '_ok_switch_seq', 0))


def read_bound_identity(task, path, *, create=False, cancelled=None):
    """须在已有租约内调用。只取绑定窗口的新画面，不走会点击模式弹窗的 task.next_frame。"""
    try:
        capture = task.executor.method
        hw = getattr(capture, 'hwnd_window', None)
        has_window = bool(hw is not None and getattr(hw, 'exists', False))
        has_hwnd = type(getattr(capture, 'capture_hwnd', None)) is int and bool(capture.capture_hwnd)
        if capture is None or not (has_window or has_hwnd):
            return CheckpointIdentity()
    except (AttributeError, RuntimeError):
        return CheckpointIdentity()

    from ok.task.exceptions import FinishedException, TaskDisabledException

    try:
        from src.gacha.record_ui import uid

        def binding():
            if cancelled is not None and cancelled():
                return None
            return _binding(task, capture)

        def fresh_frame():
            before = capture.last_frame_time
            frame = capture.get_frame()
            stamp = capture.last_frame_time
            if not stamp > before:
                return None, None
            return frame, stamp

        return observe_identity(
            path, binding=binding, capture=fresh_frame,
            read_uid=lambda frame: uid(frame, task), create=create,
        )
    except (FinishedException, TaskDisabledException):
        raise
    except Exception:
        return CheckpointIdentity()


def preview_identity(task, path, cancelled):
    """预览不借用其他任务的窗口，不创建密钥，也不触发游戏输入。"""
    try:
        with acquire_window_lease():
            return read_bound_identity(task, path, cancelled=cancelled)
    except LeaseBusy:
        return CheckpointIdentity()
