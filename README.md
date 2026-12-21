# MusicDL Studio (`musicdl-tool`)

面向 macOS 的本地无损音乐库维护、多源最优音质下载与一体化播放工具。

## 核心功能

- **多源搜索与下载**：支持 `pymusicdl` 与 `go-music-dl` 后端，自动匹配最优音质源，内置下载队列、断点续传与音乐源健康状态追踪。
- **真无损检测与替换**：基于频谱分析检测真/假无损音频，支持双文件音频内容相似度比对，以及假无损曲目的计划生成、备份与批量替换。
- **元数据与曲库维护**：支持本地曲库标签扫描、批量修复与备份回滚、在线专辑与封面补全、歌词抓取、重复曲目查找及歌单导入管理。
- **高解析播放与 macOS 原生集成**：内置音频播放器与 DSP/CoreAudio 处理管线，提供 Web UI、PyWebView 原生桌面应用、状态栏控制及 macOS 系统媒体键联动。

## 环境要求与安装

- Python >= 3.11（推荐使用 `uv` 管理虚拟环境）
- macOS 12+（用于桌面应用、CoreAudio 及系统媒体控制特性）

```bash
uv sync
```

## 快速开始

### 启动 Web UI / 桌面端

```bash
# 启动本地 Web UI（默认监听 0.0.0.0:18765）
uv run musicdl-tool web

# 启动原生 macOS 桌面应用
uv run musicdl-tool desktop

# 打包 dist/MusicDL Studio.app
uv run python scripts/build_app.py
```

也可以直接双击项目根目录的 `MusicDL Studio.command` 启动 Web 服务。

### 常用 CLI 命令

```bash
# 搜索歌曲
uv run musicdl-tool search "关键词"

# 查找最优音质源并下载（自动执行无损频谱校验）
uv run musicdl-tool best "关键词"
uv run musicdl-tool download "关键词"

# 校验单个音频文件的真无损频谱 / 比对两首音频内容相似度
uv run musicdl-tool check-lossless /path/to/track.flac
uv run musicdl-tool compare-audio /path/to/a.flac /path/to/b.flac

# 扫描与补全曲库标签、专辑及封面
uv run musicdl-tool scan-tags --dir /path/to/music
uv run musicdl-tool enrich-scan --dir /path/to/music
```

## 目录结构

- `musicdl_tool/`：核心模块（播放引擎、CoreAudio/DSP、曲库数据库、下载队列、无损校验、标签与歌词处理、Web/桌面端）
- `scripts/build_app.py`：生成原生 `MusicDL Studio.app` 打包脚本
- `tests/`：单元测试与回归测试套件
- `MusicDL Studio.command`：macOS 双击启动脚本

## 测试

```bash
uv run pytest
```
