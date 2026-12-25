"""AST gate forbidding Windows-only APIs and deleted Windows modules in main.py and src/."""
import ast
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_IMPORTS = frozenset({
    'win32api',
    'win32con',
    'win32gui',
    'win32process',
    'win32event',
    'win32file',
    'win32com',
    'win32clipboard',
    'pywintypes',
    'pythoncom',
    'msvcrt',
    'winreg',
    'ok.child_session',
    'src.child_session_runtime',
    'src.child_session_agent',
    'src.child_session_guard',
    'src.child_session_paths',
    'src.child_start',
    'src.child_title',
    'src.windows',
    'src.estate_live',
    'src.estate_local',
    'src.estate_input',
    'src.estate_window',
    'src.game_start',
    'src.connection_check',
    'src.launcher',
    'src.launcher_check',
    'src.start_queue',
    'src.startup_resize',
    'src.update_notice',
    'src.log_overlay',
    'src.overlay_keys',
    'src.tasks.LauncherTask',
    'src.tasks.ConnectionCheckTask',
})

FORBIDDEN_NAMES = frozenset({
    'PostMessageInteraction',
    'PynputInteraction',
})

FORBIDDEN_ATTRS = frozenset({
    'windll',
    'WinError',
})


def _source_files():
    yield ROOT / 'main.py'
    yield from sorted((ROOT / 'src').rglob('*.py'))


def _is_forbidden_module(name: str) -> bool:
    if not name:
        return False
    return any(name == bad or name.startswith(bad + '.') for bad in FORBIDDEN_IMPORTS)


class NoWindowsDepsTests(TestCase):
    def test_no_windows_imports_or_apis_in_main_and_src(self):
        violations = []
        for path in _source_files():
            rel = path.relative_to(ROOT)
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if _is_forbidden_module(alias.name):
                            violations.append(f'{rel}:{node.lineno}: import {alias.name}')
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ''
                    if _is_forbidden_module(mod):
                        violations.append(f'{rel}:{node.lineno}: from {mod} import ...')
                    for alias in node.names:
                        full = f'{mod}.{alias.name}' if mod else alias.name
                        if _is_forbidden_module(full) or alias.name in FORBIDDEN_NAMES:
                            violations.append(f'{rel}:{node.lineno}: from {mod} import {alias.name}')
                elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
                    violations.append(f'{rel}:{node.lineno}: .{node.attr}')
        self.assertEqual(violations, [], '\n'.join(violations))
