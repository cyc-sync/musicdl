# MusicDL 5.0

macOS 原生曲库、播放和音频体检工具。SwiftUI 负责桌面界面，CoreAudio 负责播放，Python 按需执行曲库扫描、体检、搜索、下载及部分格式的解码。

## 打开应用

在「应用程序」中双击 MusicDL。独立版适用于 Apple 芯片 Mac，最低系统版本为 macOS 14。应用已内置 Python、音频解码库及后端，无需安装开发工具或保留项目目录。从 [GitHub Releases](https://github.com/cyc-sync/musicdl/releases/latest) 下载 macOS arm64 发行附件。分段磁盘映像需要将全部 .dmg 和 .dmgpart 放在同一目录，双击 .dmg 打开。将 MusicDL.app 拖入「应用程序」即可。升级前先退出应用。

首次使用请连接存储设备，进入「全部歌曲」，按 ⌘R 扫描曲库。底部显示当前存储状态，点击已连接的磁盘名称可在访达打开目录。

- 默认曲库为 `/Volumes/Sandisk TF/音乐`。临时指定其他目录时，先完全退出应用，然后从终端运行 `MUSICDL_MUSIC_DIR="/绝对路径" /Applications/MusicDL.app/Contents/MacOS/MusicDLNative`。切换曲库后扫描会更新同一份索引。
- 应用数据位于 `~/Library/Application Support/MusicDL/data/`。在访达按 ⇧⌘G 输入此路径即可查看。备份时先退出应用，复制整个数据目录。音频文件仍在原曲库，需要单独备份。
- 构建产物使用本机临时签名，未做开发者公证。旧 Web 界面和 PyWebView 启动方式已停用。

## 常用操作

| 快捷键 | 操作 |
| --- | --- |
| ⌘F | 在曲库或搜歌页聚焦搜索框 |
| ⌘R | 增量扫描曲库 |
| ⌘N | 新建歌单 |
| ⌘J | 显示或收起播放队列 |
| ⌘L | 定位当前歌曲 |
| 空格或 ⌘P | 播放或暂停 |
| ⌘← / ⌘→ | 上一首 / 下一首 |
| ⇧⌘H | 曲库体检 |
| ⇧⌘D | 搜歌与下载 |
| ⌘, | 音频设置 |

「音频设置」显示音源、播放器输出及设备采样率。原采样率直通会跳过 EQ、ReplayGain 和应用重采样，保留音量保护、静音和淡入淡出。设备或系统仍可能转换音频。

「搜歌与下载」最多同时执行 3 项任务。清理已结束任务只移除列表中的完成与取消记录。网络中断后会保留断点，服务器未提供可靠版本信息时会重新下载。同名文件会自动编号。

[曲库体检使用说明](曲库体检使用说明.md) 介绍快速扫描、完整解码、指纹匹配、频谱证据、标签备份与回滚。检测本身不会修改歌曲。应用支持目录中的 `data/` 包含索引、歌单、进度、体检报告和完整文件备份，升级时请保留。

## 安装与打包

只有开发和重新构建需要 Xcode Command Line Tools 与 uv。以下命令使用 uv 管理的 Apple 芯片版 Python 3.12。

```bash
uv sync --locked --extra dev --python 3.12 --managed-python
bash scripts/build_native_app.sh
.venv/bin/musicdl-tool doctor
```

打包脚本按 `pyproject.toml` 中的版本生成应用，内嵌运行时并检查动态库、签名、隔离启动、曲库扫描、静音解码和深度体检。旧应用移至 `dist/backups/<时间>/MusicDL.app`。应用包不含个人曲库数据。

从旧项目版首次迁移时，先退出应用，在项目根目录运行 `.venv/bin/python -m scripts.install_native`。它会安装独立包，使用 SQLite 快照复制索引，并复制歌单、设置、播放进度和体检记录，跳过可再生成的缓存。已有同名应用时停止，已有用户数据时保留。原项目数据继续留存，之后两份数据各自更新。

## 命令行

```bash
.venv/bin/musicdl-tool --help
.venv/bin/musicdl-tool check-lossless "/路径/样本.flac"
.venv/bin/musicdl-tool compare-audio "/路径/a.wav" "/路径/b.wav"
.venv/bin/musicdl-tool health --dir "/路径/音乐" --deep
.venv/bin/musicdl-tool scan-tags --dir "/路径/音乐" --output "/路径/新报告.json"
.venv/bin/musicdl-tool search "关键词"
```

体检默认输出摘要，添加 `--full` 输出完整报告。标签清单要求新的 JSON 路径。搜索需要联网。应用内部使用 `python -m musicdl_tool.native_bridge` 传递结构化事件及解码数据。

## 验证

```bash
.venv/bin/python -m pytest -q
uv pip check
PYTHONPATH=. .venv/bin/python tests/layout_check.py
PYTHONPATH=. .venv/bin/python tests/silent_playback.py
```

常规回归测试使用临时曲库和模拟网络。布局检查在临时目录输出六张原生界面截图。最后一项会使用实际默认音频设备播放静音测试文件，不切换设备或采样率。

## 项目结构

- `native_app/Sources/MusicDLNative/` 包含应用状态、播放引擎、DSP、数据读写和 Python 桥接。
- `Views.swift` 管理导航，`Views/` 按功能划分曲目、专辑、歌手、下载、设置、队列及播放栏。体检状态和界面在 `HealthCenter.swift`、`HealthView.swift`。
- `musicdl_tool/` 包含 CLI、曲库索引、体检、标签、音频分析和下载后端。
- `scripts/` 提供构建、图标生成和应用包验证，`tests/` 包含 Python 与 Swift 回归测试。
