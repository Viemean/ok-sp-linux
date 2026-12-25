import os
import sys
from pathlib import Path

from src.config import GAME_CLASS, GAME_EXE, build_config, config_from_env


# [LINUX-PORT-CRITICAL] Pure Linux entry on ok-script-linux (Gamescope + Vulkan + libei)
def create_app(config):
    os.environ.setdefault('OK_DISABLE_PYAPPIFY', '1')
    from ok import OK, ConfigOption
    from ok.util.GlobalConfig import basic_options
    from ok.ui.qt.common.config import cfg, Language

    from src.task_settings import install as install_task_settings
    install_task_settings()
    from src.template_scale import install as install_template_scale
    install_template_scale()
    from src.ocr_button import install as install_ocr_button
    install_ocr_button()
    config['global_configs'] = [ConfigOption(
        '高级', default={'红藤重新识别次数': 3, '红藤重试次数': 3, '红藤重试间隔（秒）': 2},
        description='重新识别只读取新画面。补点限于红藤挑战入口和选牌。出牌、弃牌和领奖不重复提交。',
        config_type={'红藤重试次数': {'min': 1, 'max': 5},
                     '红藤重新识别次数': {'min': 1, 'max': 5},
                     '红藤重试间隔（秒）': {'min': 1, 'max': 5}},
    )]
    if not Path(cfg.path).exists():
        cfg.set_language(Language.CHINESE_SIMPLIFIED)
    first = not Path(config['config_folder'], basic_options.name + '.json').exists()
    app = OK(config)
    from src.linux_live import prepare_linux_defaults
    prepare_linux_defaults(app.device_manager)
    basic_cfg_opt = app.global_config.config_options[basic_options.name]
    basic_cfg_opt.config_type['Auto Resize Game Window'] = {'hidden': True}
    if first:
        options = app.global_config.get_config(basic_options)
        options['Auto Resize Game Window'] = False
    return app


def register_tasks(config, *, combat=False, activities=False):
    """普通入口的任务由 build_config 按首屏顺序给出；这里只为 --combat、--activities 收窄。诊断入口不改。"""
    tasks = config['onetime_tasks']
    if not any(item[1] == 'DailyUnifiedTask' for item in tasks):
        return
    if combat:
        config['onetime_tasks'] = [['src.tasks.CombatTask', 'CombatTask']]
    elif activities:
        config['onetime_tasks'] = [['src.tasks.ActivityTask', name] for name in ('CoffeeTask', 'CoffeeIdleTask', 'VineTask')]
    if combat or activities:  # 只做单项任务，不带实时辅助
        from src.config import ASSIST_TASKS, PAGE_TASKS
        config['onetime_tasks'] += [list(item) for item in PAGE_TASKS]
        config['trigger_tasks'] = [item for item in config.get('trigger_tasks', []) if tuple(item) not in ASSIST_TASKS]


# v0.0.33 的外部编号。默认列表顺序已按首屏重排，旧编号一律换成类名，不按新位置解释。
LEGACY_NUMBERS = {3: 'CoffeeTask', 4: 'VineTask',
                  6: 'CombatTask', 7: 'TrainingTask', 8: 'HotelTask'}
LEGACY_NAMES = {'自动战斗（单场测试）': 'CombatTask', '自动历练（最高已解锁）': 'TrainingTask'}
RIDING = ('RidingTask', '皇家骑术竞技赛', '皇家骑术竞技赛（测试）')
ESTATE = ('GameEstateTask', 'AutoEstateTask', '自动地产收益领取', '自动地产收益领取（独立窗口）')


def resolve_task_args(argv, *, combat=False, activities=False):
    """保留专项和旧任务映射，防止旧计划任务因列表变化而启动另一项。"""
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('-t', '--task')
    args, rest = parser.parse_known_args(argv)
    if args.task is None:
        return False
    value = args.task.strip()
    number = int(value) if value.isdecimal() else None
    name = value.rsplit('.', 1)[-1] if value.startswith('src.tasks.') else value
    if name in RIDING or (not combat and number == (3 if activities else 5)):
        raise RuntimeError('骑术任务已移除，请删除或调整旧计划任务。未启动游戏。')
    if name in ESTATE or (not combat and not activities and number == 2):
        raise RuntimeError('独立地产入口已移除，地产收益请用一键日常领取。请删除或调整旧计划任务。未启动游戏。')
    target = LEGACY_NAMES.get(name)
    if not combat and not activities and number in LEGACY_NUMBERS:
        target = LEGACY_NUMBERS[number]
    if target:
        argv[:] = [*rest, '--task', target]
    return True


def _consume_flag(argv, flag):
    """移除本项目参数的全部出现，避免泄漏给 OK/Qt 运行时；返回是否出现。"""
    found = False
    while flag in argv:
        argv.remove(flag)
        found = True
    return found


def main():
    os.chdir(Path(__file__).resolve().parent)
    argv = sys.argv
    tools = _consume_flag(argv, '--tools')
    combat = _consume_flag(argv, '--combat')
    activities = _consume_flag(argv, '--activities')
    if tools:
        config = build_config(GAME_EXE, GAME_CLASS, 'SilverPalace', diagnostics=True)
    elif os.getenv('OK_SP_GAME_EXE', '').strip():
        config = config_from_env()
    else:
        resolve_task_args(argv, combat=combat, activities=activities)
        config = build_config(GAME_EXE, GAME_CLASS, 'SilverPalace')
        register_tasks(config, combat=combat, activities=activities)
    create_app(config).start()


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        import traceback
        Path('logs').mkdir(exist_ok=True)
        Path('logs/startup.log').write_text(traceback.format_exc(), encoding='utf-8')
        print(f'ok-sp 启动失败: {exc}\n详情见 logs/startup.log', file=sys.stderr)
        raise
