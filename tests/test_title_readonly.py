"""本机与子会话共用标题识别。冷启动验证不创建真实窗口或输入驱动。"""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest


class TitleReaderTests(unittest.TestCase):
    def isolated(self, code):
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', '-X', 'utf8', '-c',
             'import sys; sys.path.insert(0, sys.argv[1])\n' + code, str(Path(__file__).resolve().parents[1])],
            capture_output=True, encoding='utf-8', timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reader_is_portable_without_input_or_ocr_runtime(self):
        self.isolated("""
from src import title_readonly as reader
assert reader.title_screen(None, None) == ('unreadable', ())
assert not reader.title_entry_snapshot(None, None)
assert reader.task_start_page(None, None) is None
assert reader.global_title_target(()) == (None, None)
blocked = {'src.launcher', 'src.game_start', 'src.child_session_runtime', 'src.child_session_agent',
           'src.child_title', 'src.estate_live', 'ok', 'numpy', 'cv2', 'win32gui', 'PySide6'}
assert not blocked.intersection(sys.modules), sorted(blocked.intersection(sys.modules))
""")
