import os
import sys
from pathlib import Path

from src import task_registry as registry
from src.config import ASSIST_TASKS, GAME_CLASS, GAME_EXE, MANUAL_TASKS, PAGE_TASKS, build_config, config_from_env


# [LINUX-PORT-CRITICAL] Pure Linux entry on ok-script-linux (Gamescope + Vulkan + libei)
def create_app(config):
    os.environ.setdefault('OK_DISABLE_PYAPPIFY', '1')
    from ok import OK, ConfigOption
    from ok.util.GlobalConfig import basic_options
    from ok.ui.qt.common.config import cfg, Language

    from src.task_settings import install as install_task_settings, install_advanced
    install_task_settings()
    install_advanced()
    from src.template_scale import install as install_template_scale
    install_template_scale()
    from src.ocr_button import install as install_ocr_button
    install_ocr_button()
    from src.ocr_threads import install_executor as install_ocr_threads
    install_ocr_threads()
    from src.log_export import install as install_log_export
    install_log_export()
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
    apply_daily_startup(app, config)
    return app


def apply_daily_startup(app, config):
    if not (config.get('oksp_start_from_ui')
            and not app.args.get('task') and not app.args.get('headless')
            and any(name == 'DailyUnifiedTask' for _, name in config.get('onetime_tasks', ()))
            and app.global_config.get_config('高级').get('启动助手后自动运行一键日常') is True):
        return
    app.args['task'] = 'DailyUnifiedTask'


def register_tasks(config, *, combat=False, activities=False):
    """专项入口保留专页，不带实时辅助。诊断入口不改。"""
    if not (combat or activities) or not any(tuple(item) in MANUAL_TASKS for item in config['onetime_tasks']):
        return
    manual = registry.entries(registry.MANUAL, 'combat' if combat else 'activities')
    config['onetime_tasks'] = [list(item) for item in manual + PAGE_TASKS]
    config['trigger_tasks'] = [item for item in config.get('trigger_tasks', []) if tuple(item) not in ASSIST_TASKS]


LEGACY_NUMBERS = {t.number: t.name for t in registry.TASKS.values() if t.number}
ACTIVITY_NUMBERS = {t.activity_number: t.name for t in registry.TASKS.values() if t.activity_number}
LEGACY_NAMES = {t.old_name: t.name for t in registry.TASKS.values() if t.old_name}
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
    if not combat and number is not None:
        # 活动 2 仍指向红藤，不能按新增速清后的列表位置启动。
        numbers = ACTIVITY_NUMBERS if activities else LEGACY_NUMBERS
        target = numbers.get(number)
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
