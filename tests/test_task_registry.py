"""#386 核对任务注册表、无界面启动和计划任务映射（Linux 纯入口版）。"""
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import main
from src import task_registry as registry

# OK 登记顺序，含高级设置里的单场战斗。
MANUAL = ['DailyUnifiedTask', 'CombatTask', 'WeeklyReviewTask', 'TrainingTask', 'CoffeeTask', 'CoffeeIdleTask',
          'VineTask', 'HotelTask', 'BountyTask', 'StreetHuntTask', 'GatherTask', 'HerdTask', 'WorkshopRouteTask',
          'ExploreTask']
ONETIME = [*MANUAL[:-2], 'GachaTask', 'WorkshopRouteTask', 'ExploreTask']
ASSIST = ['CombatAssist', 'AxisTask', 'StoryAssist', 'TravelAssist', 'NearbyAssist']
TOOLS = ['PreviewTask', 'ScreenReadTask', 'DailyReadTask', 'DailyRoundTask',
         'SignInTask', 'MailReadTask', 'TrainingReadTask', 'DailyInspectionTask', 'EstateTask']
# 参数、框架单次任务、常驻开关、旧编号从 1 起。空位必须拒绝，不能交给框架按位置启动。
ROUTES = [
    ([], ONETIME, ASSIST,
     ['DailyUnifiedTask', None, 'CoffeeTask', 'VineTask', None, 'CombatTask', 'TrainingTask', 'HotelTask']),
    (['--combat'], ['CombatTask', 'GachaTask'], [], ['CombatTask']),
    (['--activities'], ['CoffeeTask', 'CoffeeIdleTask', 'VineTask', 'GachaTask'], [],
     ['CoffeeTask', 'VineTask', None]),
    (['--tools'], TOOLS, [], TOOLS),
]


def start(args, exe=''):
    """停在交给框架的那一步，不连接设备。"""
    with (patch.dict(os.environ, OK_SP_GAME_EXE=exe), patch.object(os, 'chdir'),
          patch.object(sys, 'argv', ['main.py', *args]),
          patch.object(main, 'create_app') as create):
        main.main()
        return create.call_args.args[0], sys.argv[1:]


class EntryTests(unittest.TestCase):
    def test_registration_and_effective_numbers(self):
        for flags, once, live, numbers in ROUTES:
            for mode in ([], ['--headless']):
                with self.subTest(flags=flags, mode=mode):
                    config, rest = start(flags + mode)
                    self.assertEqual(rest, mode)
                    self.assertEqual([n for _, n in config['onetime_tasks']], once)
                    self.assertEqual([n for _, n in config['trigger_tasks']], ['FramePumpTask', *live])
                    for number, target in enumerate(numbers, 1):
                        args = [*flags, *mode, '-t', str(number)]
                        if target is None:
                            with self.assertRaisesRegex(RuntimeError, '已移除'):
                                start(args)
                            continue
                        config, rest = start(args)
                        value = rest[-1]
                        names = [n for _, n in config['onetime_tasks']]
                        self.assertEqual(names[int(value) - 1] if value.isdecimal() else value, target, args)
                        self.assertEqual(names.count(target), 1)

    def test_diagnostic_environment_keeps_its_own_numbers(self):
        cfg, rest = start(['--headless', '--activities', '-t', '3'], exe='test.exe')
        self.assertEqual(rest, ['--headless', '-t', '3'])
        self.assertEqual([name for _, name in cfg['onetime_tasks']], TOOLS)
        self.assertEqual([name for _, name in cfg['trigger_tasks']], ['FramePumpTask'])

    def test_new_task_and_plugin_have_fallbacks(self):
        import runpy
        from src import config

        class SampleTask:
            pass

        class Plugin:
            pass

        sample, plugin = SampleTask(), Plugin()
        item = registry.Task('SampleTask', registry.MANUAL)
        with patch.dict(registry.TASKS, registry.index([item])):
            build = runpy.run_path(config.__file__)['build_config']
            cfg = build('test.exe')
            self.assertEqual(cfg['onetime_tasks'].count(['src.tasks.SampleTask', 'SampleTask']), 1)
            self.assertNotIn(list(item.entry), build('test.exe', diagnostics=True)['onetime_tasks'])
            self.assertEqual(registry.grouped([sample, plugin], []),
                             [('其他任务', [(sample, False), (plugin, False)])])
            self.assertEqual(registry.definition(sample).icon, 'dots')

    def test_bad_entries_name_the_task(self):
        task = registry.Task('SampleTask', registry.MANUAL)
        with self.assertRaisesRegex(ValueError, 'SampleTask'):
            registry.index([task, task])
        for other in (task._replace(kind='错别字'), task._replace(module='坏.路径'),
                      task._replace(mode='错别字'), task._replace(kind=registry.PAGE, number=3),
                      task._replace(number=2), task._replace(number=5),
                      task._replace(mode='activities', activity_number=3)):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, 'SampleTask'):
                registry.index([other])
        for name in ('MissingTask', 'GachaTask'):
            with self.assertRaisesRegex(ValueError, name):
                registry.manual(name)
        for fields in (dict(number=3), dict(old_name='旧任务'), dict(mode='activities', activity_number=2)):
            first = task._replace(**fields)
            with self.assertRaisesRegex(ValueError, 'NextTask.*SampleTask'):
                registry.index([first, first._replace(name='NextTask')])

    def test_registry_points_to_real_classes_without_importing_them(self):
        import ast
        for task in registry.TASKS.values():
            path, name = task.entry
            source = Path(main.__file__).parent.joinpath(*path.split('.')).with_suffix('.py')
            with self.subTest(task=name):
                classes = [node.name for node in ast.parse(source.read_bytes()).body if isinstance(node, ast.ClassDef)]
                self.assertEqual(classes.count(name), 1, path)

    def test_offline_import(self):
        import subprocess
        code = """
import sys
def block(event, args):
    blocked = ('ok', 'PySide6', 'src.look', 'src.tasks', 'src.windows')
    if event.startswith('socket.') or event == 'import' and args[0].startswith(blocked):
        raise RuntimeError(event)
sys.addaudithook(block)
import main
from src import task_registry as registry
from src.config import build_config
from src.task_registry import TASKS
main.register_tasks(build_config('test.exe'), activities=True)
"""
        subprocess.run([sys.executable, '-B', '-S', '-c', code], cwd=Path(main.__file__).parent, check=True)


if __name__ == '__main__':
    unittest.main()
