"""Pure Linux configuration for ok-sp on ok-script-linux (Gamescope + Vulkan + libei)."""
import os
import re

from src import task_registry as registry

VERSION = 'v0.0.45'
# 仅在 Mirror酱分配并核实资源 ID 后启用 OK 原生更新源。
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


MANUAL_TASKS = registry.entries(registry.MANUAL)
PAGE_TASKS = registry.entries(registry.PAGE)
# 保留包括抽卡专页在内的已有任务编号。新手动任务可以登记在专页之后。
ONETIME_TASKS = tuple(t.entry for t in registry.TASKS.values() if t.kind in (registry.MANUAL, registry.PAGE))
ASSIST_TASKS = registry.entries(registry.ASSIST)
TOOL_TASKS = registry.entries(registry.TOOL)
BACKGROUND_TASKS = registry.entries(registry.BACKGROUND)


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
        'onetime_tasks': [list(item) for item in (TOOL_TASKS if diagnostics else ONETIME_TASKS)],
        'trigger_tasks': [list(item) for item in (BACKGROUND_TASKS if diagnostics else BACKGROUND_TASKS + ASSIST_TASKS)],
    }


def config_from_env() -> dict:
    return build_config(os.getenv('OK_SP_GAME_EXE', ''), os.getenv('OK_SP_WINDOW_CLASS', ''),
                        os.getenv('OK_SP_WINDOW_TITLE', ''), diagnostics=True)
