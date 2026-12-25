# ok-sp Linux

基于 [ok-script-linux](https://github.com/Viemean/ok-script-linux)，直接用 `uv` 从源码运行。

## 运行环境

- Linux + Gamescope（游戏与输出分辨率均为 `1920x1080`）
- `obs-vkcapture`、`libei`
- `git`、`uv`

## 游戏启动配置

参考 Proton 版本：`dwproton-11.0-20`，在 Lutris 中启用 Gamescope。

前缀命令（`prefix_command`，用于挂载 Vulkan 采集层）：

```sh
env OBS_VKCAPTURE=1
```

环境变量：

```sh
VKD3D_CONFIG=no_descriptor_heap
WINE_DISABLE_VULKAN_OPWR=1
```

## 运行

```sh
git clone --recurse-submodules https://github.com/Viemean/ok-sp-linux.git
cd ok-sp-linux
uv run main.py
```

如果克隆时忘了加 `--recurse-submodules`，先执行：

```sh
git submodule update --init --recursive
```
