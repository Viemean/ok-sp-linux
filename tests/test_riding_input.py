"""骑术按键的本机模拟测试。所有键态与按键后端均为替身。"""
from threading import Event
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from src.daily_flow.modules.riding_input import RaceKeys


class RaceInputTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.manual = set()
        self.held = set()
        self.released = Event()
        self.interrupted = None
        fake = SimpleNamespace(GetAsyncKeyState=self.key_state)
        self.enterContext(patch.dict(sys.modules, {'win32api': fake}))

    def key_state(self, code):
        own = {'w': 87, 'a': 65, 'd': 68, 'shift': 0xA0}
        pressed = {own[key] for key in self.held} | self.manual
        if pressed.intersection((0xA0, 0xA1)):
            pressed.add(16)
        return 0x8000 if code in pressed else 0

    def guard(self):
        if self.interrupted:
            raise RuntimeError(self.interrupted)

    def _key_controller(self, key):
        return self, key

    def press(self, key):
        self.sent.append('+' + key)
        self.held.add(key)
        self.released.clear()

    def release(self, key):
        self.sent.append('-' + key)
        self.held.discard(key)
        if not self.held:
            self.released.set()

    def test_turn_keeps_forward_and_shift_and_empty_releases(self):
        with RaceKeys(self, self.guard) as keys:
            keys.update(('w', 'a', 'shift'), .12)
            keys.update(('w', 'a', 'shift'), .08)
            keys.update(('w', 'd', 'shift'), .12)
            keys.update(('w', 'shift'), .08)
            self.assertEqual(self.sent, ['+w', '+a', '+shift', '-a', '+d', '-d'])
            keys.update((), 0)
            keys.release()
        self.assertEqual(self.sent[-2:], ['-shift', '-w'])
        self.assertFalse(self.held)

    def test_invalid_update_releases_prior_keys(self):
        for combo, sec in [(('shift',), .08), (('w','a','d'), .12),
                           (('w','f'), .08), (('w',), .3)]:
            with RaceKeys(self, self.guard) as keys:
                keys.update(('w',), .08)
                with self.assertRaisesRegex(RuntimeError, '不支持'):
                    keys.update(combo, sec)
                self.assertFalse(self.held)

    def test_timeout_without_next_frame_and_resume(self):
        with RaceKeys(self, self.guard) as keys:
            keys.update(('w', 'd'), .08)
            self.assertTrue(self.released.wait(1))
            self.assertFalse(self.held)
            keys.update(('w',), .12)
            self.assertEqual(self.sent, ['+w', '+d', '-d', '-w', '+w'])
        self.assertFalse(self.held)

    def test_pause_f10_or_lost_focus_stops_without_next_frame(self):
        for reason in ('暂停', 'F10', '失焦'):
            self.interrupted = None
            with self.assertRaisesRegex(RuntimeError, reason):
                with RaceKeys(self, self.guard) as keys:
                    keys.update(('w', 'a', 'shift'), .12)
                    self.interrupted = reason
                    self.assertTrue(self.released.wait(1))
            self.assertFalse(self.held)

    def test_ordinary_mode_keeps_original_guard_and_ignores_e_q_side_mouse_f10(self):
        from src.daily_flow.modules.riding_input import _manual_guard
        native = SimpleNamespace(manual_keys_pressed=lambda: set(self.manual))
        for code in (87,):
            self.manual = {code}
            _manual_guard({'w': (None, 'w')}, native)
        with self.assertRaisesRegex(RuntimeError, '手动'):
            _manual_guard({}, native)
        for code in (0xA1, 0xA0):
            self.manual = {code}
            with self.assertRaisesRegex(RuntimeError, '手动'):
                _manual_guard({'w': (None, 'w')}, native)

    def test_manual_shift_not_released(self):
        self.manual_keys_pressed = lambda: set(self.manual)
        self.manual.add(0xA0)
        with RaceKeys(self, self.guard) as keys:
            with self.assertRaisesRegex(RuntimeError, '手动'):
                keys.update(('w', 'shift'), .12)
            self.assertEqual(self.sent, [])
        self.manual.clear()
        with RaceKeys(self, self.guard) as keys:
            keys.update(('w', 'shift'), .12)
            self.manual.add(0xA1)
            with self.assertRaisesRegex(RuntimeError, '手动'):
                keys.update(('w', 'shift'), .08)
        self.assertFalse(self.held)
        self.assertEqual(self.manual, {0xA1})

    def test_exception_and_late_press_return(self):
        def delayed(key):
            self.assertTrue(self.released.wait(1))
            self.held.add(key)
        with patch.object(self, 'press', delayed), RaceKeys(self, self.guard) as keys:
            keys.update(('w',), .08)
            self.assertFalse(self.held)
        with self.assertRaisesRegex(ValueError, '读帧失败'):
            with RaceKeys(self, self.guard) as keys:
                keys.update(('w', 'a'), .12)
                raise ValueError('读帧失败')
        self.assertFalse(self.held)

    def test_partial_press_and_release_failure_still_release_other_keys(self):
        normal_press = self.press
        def fail_press(key):
            normal_press(key)
            if key == 'a':
                raise OSError('按下异常')
        with patch.object(self, 'press', fail_press), self.assertRaisesRegex(OSError, '按下异常'):
            with RaceKeys(self, self.guard) as keys:
                keys.update(('w', 'a'), .08)
        self.assertFalse(self.held)
        normal_release = self.release
        def fail_release(key):
            normal_release(key)
            if key == 'a':
                raise OSError('松开异常')
        with patch.object(self, 'release', fail_release), self.assertRaisesRegex(OSError, '松开异常'):
            with RaceKeys(self, self.guard) as keys:
                keys.update(('w', 'a'), .12)
        self.assertFalse(self.held)
        self.assertEqual(self.sent[-2:], ['-a','-w'])
