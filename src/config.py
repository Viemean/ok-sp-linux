"""Pure Linux configuration for ok-sp on ok-script-linux (Gamescope + Vulkan + libei)."""
import os
import re


VERSION = 'v0.0.38'
MIRRORCHYAN_RID = 'Xicheng-Z_ok-sp'

# 来自实机核对的客户端标识。窗口标题可能带尾部空格，交给 OK 时保留原值。
GAME_EXE = 'SilverPalaceClient-Win64-Shipping.exe'
GAME_CLASS = 'UnrealWindow'
GAME_TITLE_RE = re.compile(r'^\s*SilverPalace\s*\Z')


def blur_area(width, height):
    """屏幕左下 UID 区域的模糊遮挡，供「设置 → 基础选项 → 启用模糊」使用。

    区域取自左下 UID 框，按参考分辨率 1920x1080 等比换算。
    """
    from ok import Box
    return Box(width * 30 / 1920, height * 1045 / 1080,
                to_x=width * 240 / 1920, to_y=height * 1078 / 1080)


# 普通手动任务，按首屏顺序排列。顺序不代表命令行编号，旧编号由 main.resolve_task_args 换成类名。
MANUAL_TASKS = (
    ('src.tasks.DailyUnifiedTask', 'DailyUnifiedTask'),
    ('src.tasks.CombatTask', 'CombatTask'),
    ('src.tasks.TrainingTask', 'TrainingTask'),
    ('src.tasks.ActivityTask', 'CoffeeTask'),
    ('src.tasks.ActivityTask', 'CoffeeIdleTask'),
    ('src.tasks.ActivityTask', 'VineTask'),
    ('src.tasks.HotelTask', 'HotelTask'),
    ('src.tasks.BountyTask', 'BountyTask'),
    ('src.tasks.StreetHuntTask', 'StreetHuntTask'),
)

# 只由左侧自己的页面启动的任务，不出现在任务列表里；页面一直在，所以哪种启动方式都带着。
PAGE_TASKS = (('src.tasks.GachaTask', 'GachaTask'),)

# 实时辅助：开着就一直看画面，出现对应场景才动手。默认都不开。
ASSIST_TASKS = (
    ('src.tasks.AssistTask', 'CombatAssist'),
    ('src.tasks.AssistTask', 'AxisTask'),
    ('src.tasks.AssistTask', 'StoryAssist'),
    ('src.tasks.AssistTask', 'TravelAssist'),
)


def build_config(exe: str, hwnd_class: str = '', title: str | re.Pattern = '', *, diagnostics=False) -> dict:
    exe = exe.strip()
    if not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+\.exe', exe, re.I):
        raise ValueError('请填写任务管理器中的实际进程文件名（含 .exe），不要填写路径。')
    # [LINUX-PORT-CRITICAL] Expose Vulkan (obs-vkcapture) and PipeWire (Gamescope) with libei/UInput on Linux
    windows = {
        'exe': [exe],
        'audio_targets': ['silverpalaceclient', 'silverpalace'],
        'start_exe': False,
        'capture_method': ['Vulkan', 'PipeWire'],
        'interaction': ['libei', 'UInput'],
        'require_bg': False,
    }
    if hwnd_class.strip():
        windows['hwnd_class'] = hwnd_class.strip()
    if title:
        if not isinstance(title, (str, re.Pattern)):
            raise ValueError('窗口标题必须是字符串或正则表达式。')
        windows['title'] = title
    return {
        'gui': {'type': 'qt', 'window_size': {'width': 1200, 'height': 800, 'min_width': 900, 'min_height': 560}},
        'gui_title': 'ok-sp助手',
        'gui_icon': 'assets/ok-sp.png',
        'version': VERSION,
        'mirrorchyan_rid': MIRRORCHYAN_RID,
        'debug': False,
        'custom_tasks': False,
        'plugin': not diagnostics,  # 启用原生插件管理，不开启 ok_tasks 脚本目录。
        'mcp': {'enabled': False},
        'config_folder': 'configs',
        'screenshots_folder': 'screenshots',
        'blur_area': blur_area,
        'windows': windows,
        'my_app': ['src.preview', 'Preview'],
        'locale': 'zh_CN',
        'ocr': {'auto_simplify': True, 'default': {'lib': 'onnxocr', 'params': {'use_openvino': True}}},
        'template_matching': {'coco_feature_json': 'assets/features.json', 'template_folder': 'assets/templates'},
        'about': 'QQ 交流群 698130590\n基于 ok-script（Copyright 2026 ok-oldking）\nhttps://github.com/ok-oldking/ok-script',
        'links': {'default': {'github': 'https://github.com/Viemean/ok-sp-linux'}},
        'git_update': {'upstream_url': 'https://github.com/Viemean/ok-sp-linux.git'},
        'onetime_tasks': [list(item) for item in (*MANUAL_TASKS, *PAGE_TASKS)] if not diagnostics else [
                          ['src.tasks.PreviewTask', 'PreviewTask'], ['src.tasks.ScreenReadTask', 'ScreenReadTask'],
                          ['src.tasks.DailyReadTask', 'DailyReadTask'],
                          ['src.tasks.DailyRoundTask', 'DailyRoundTask'],
                          ['src.tasks.SignInTask', 'SignInTask'],
                          ['src.tasks.MailReadTask', 'MailReadTask'],
                          ['src.tasks.TrainingReadTask', 'TrainingReadTask'],
                          ['src.tasks.DailyInspectionTask', 'DailyInspectionTask'],
                          ['src.tasks.EstateTask', 'EstateTask']],
        'trigger_tasks': [['src.tasks.FramePumpTask', 'FramePumpTask'],
                          *([] if diagnostics else [list(item) for item in ASSIST_TASKS])],
    }


def config_from_env() -> dict:
    return build_config(os.getenv('OK_SP_GAME_EXE', ''), os.getenv('OK_SP_WINDOW_CLASS', ''),
                        os.getenv('OK_SP_WINDOW_TITLE', ''), diagnostics=True)
