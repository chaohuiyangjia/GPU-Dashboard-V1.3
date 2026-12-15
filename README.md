<div align="center">

<img src="logo.png" alt="GPU 显卡仪表盘" width="96">

# GPU 显卡仪表盘 V1.3

**本地 LLM 推理实时监控面板 · 多显卡自适应 · Token 用量精确统计**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Port](https://img.shields.io/badge/Port-8091-green)](#快速开始)

</div>

一个跑在本机的 GPU + llama.cpp 监控面板。终端即程序，双击 EXE 就打开一个带实时滚动日志的窗口，浏览器里是一块深海军蓝霓虹风格的全屏仪表盘。**所有数值都来自本机真实数据，没有任何模拟值。**

<p align="center">
  <img src="docs/screenshots/dashboard.jpg" alt="仪表盘界面预览" width="100%">
</p>

---

## ✨ 特性

- **多显卡自适应**：1 / 2 / 4 / 8 卡自动适配布局，不做「固定双卡」假设。卡数完全由 `nvidia-smi` 决定，有几张画几张。
- **硬件读数直取 nvml.dll**：温度、功耗、风扇、核心/显存频率、显存占用、利用率全部实时读取；`nvidia-smi` 与 WMI 显存作多级兜底，NVML 罢工时显存照样显示。
- **Token 统计精确对账**：V1.3 把统计搬回后端，每秒读一次 llama-server 的 `/metrics` 与 `/slots`，只认服务端计数器，账本落盘 `data/stats_v13.json`，浏览器只负责显示。
- **实时速度**：后端 0.5 秒采样、2 秒窗口计算，单一轮询写入，不在 0 与真实值之间闪烁。
- **缓存命中率**：按 `/metrics` 的累计口径显示 KV / prompt cache 命中率，不编造数据。
- **单文件 EXE**：Nuitka 编译成机器码，包内不含 `.py` / `.pyc`，双击即用，无需安装任何依赖。
- **零依赖后端**：源码运行也只用 Python 标准库；前端是单页 HTML，不联网。
- **每日消耗日历**：按卡统计当日输入/输出 token、API 请求数与等效成本，数据保存在后端账本，可导出 CSV。

## 🚀 快速开始

### 方式 A：单文件 EXE（推荐）

双击 `dist/GPU显卡仪表盘V1.3.exe`，程序自动启动服务并打开浏览器访问 `http://127.0.0.1:8091`。

- 出现的终端窗口本身就是程序：启动信息、服务上下线、心跳都在里面滚动；
- 关掉窗口即退出程序、端口立刻释放，不需要额外点停止脚本；
- 面板已在运行时再双击，只提示「已在运行」并打开页面，不会起第二份服务。

可选参数：

```bat
GPU显卡仪表盘V1.3.exe --no-browser    :: 只起服务，不开浏览器（开机自启用）
GPU显卡仪表盘V1.3.exe --open          :: 面板已在跑时，只把页面打开一次
set MONITOR_PORT=8093                 :: 换端口（默认 8091）
```

### 方式 B：源码运行

```bat
python main_v13.py
```

或双击 `————启动我的显卡仪表盘V1.3.bat`（有 EXE 时优先跑 EXE）。
停止：双击 `————停止我的显卡仪表盘V1.3.bat` / 关窗口 / `Ctrl+C`。

> 两种方式不要同时开：同一个 8091 端口。程序启动前会先探测端口，占用了就只提示、不硬绑。

## 🖥️ 面板上有什么

| 区域 | 内容 |
|---|---|
| 顶栏 | 显卡型号 × 卡数 · 总显存 · llama.cpp 在线服务数 · 端口；各卡实时 tok/s、缓存命中率 |
| GPU 卡片 | 温度环、功耗、显存、风扇/频率、P-State、GPU 利用率、当日输入/输出、API 请求数、Token 速度、Profill 速度、缓存命中率 + 历史曲线 |
| GPU MATRIX | 3 卡以上出现的热力小卡，一眼看全所有卡的温度/显存/功耗 |
| TOKEN 日历 | 每日 token 消耗、API 调用、峰谷分项与等效成本，支持导出 CSV |
| 监控日志 | 服务上下线、告警、心跳等事件流，可在中栏拖拽调整宽度 |

布局为 1240px 起的一屏宽屏设计，支持「一屏模式」收起日志；卡多时可纵向滚动，顶栏吸顶不遮挡。

## ⚙️ 配置

服务绑定在 `llm_monitor.py` 顶部的 `SERVERS` 中配置，单卡独占用 `gpu`，多卡跑同一服务（tensor-split / TP）用 `gpus`：

```python
SERVERS = [
    # 单卡独占一个 llama-server
    {"port": 8083, "gpu": 0, "label": "GPU0 · Coder390",
     "model": "Qwen3.8-27B-Coder390", "quant": "Q8_0", "ctx": 99000},

    # 4 卡 3090 跑一个 TP4 服务
    {"port": 8084, "gpus": [1, 2, 3, 4], "label": "3090×4 · TP4",
     "model": "Llama-70B", "quant": "Q4_K_M", "ctx": 32768},
]
```

- 没写进 `SERVERS` 的卡不会被忽略，只是不显示 tok/s，卡片标「未绑定」；
- TP 服务会标 `TP4` 徽章，避免把整机吞吐误读成单卡吞吐；
- 监控面板端口在 `llm_monitor.py` 顶部 `MONITOR_PORT`，默认 8091。

> 重要：llama-server 启动参数里要加 `--metrics`，累计 token 才会走服务端计数器（最准）。不加也能看温度、功耗、显存、瞬时速度和 slot 状态，只是累计口径变成「自监控启动以来」。

## 📁 文件结构

```text
.
├── main_v13.py          # EXE 入口：单实例判断、起服务、开浏览器
├── llm_monitor.py       # 后端：nvml.dll + llama.cpp 数据聚合、HTTP 服务、账本落盘
├── router.py            # 本地模型路由 / 转发
├── index.html           # 前端单页仪表盘，零依赖
├── three.min.js         # 历史遗留（当前布局不使用，打包配置兼容）
├── logo.png / logo.ico / favicon.svg
├── dist/
│   └── GPU显卡仪表盘V1.3.exe   # Nuitka 编译的单文件成品
├── data/
│   ├── stats_v13.json   # V1.3 账本（每天的 token 统计，唯一权威）
│   └── v12_history.json # V1.2 历史存档
├── ————启动我的显卡仪表盘V1.3.bat
├── ————停止我的显卡仪表盘V1.3.bat
├── ————切换到V1.3（关掉V1.2）.bat
├── 打包V1.3.bat         # 重新编译 EXE（需 Python 3.13 + Nuitka）
├── docs/
│   ├── DEVELOPMENT.md        # 完整开发记录与修复日志
│   ├── STATS-FIX-V1.3.md     # 统计口径修正说明
│   └── screenshots/          # 界面截图
└── README.md
```

### 数据放哪

全部收进 `data/` 文件夹。备份只需拷 `data/`；把 EXE 单独拷到别的目录双击，它会在自己旁边新建 `data/`。根目录若还留着老账本，首次启动会自动搬进 `data/`（不覆盖已有文件）。

## 🔧 重新打包

```bat
:: 首次安装依赖
py -3.13 -m pip install nuitka zstandard ordered-set

:: 双击打包脚本
打包V1.3.bat
```

Nuitka C 后端把源码编译成机器码，首次会下载 Zig 工具链（约 100 MB），之后走缓存。产物在 `dist/`。

## 📖 文档

- [开发记录与修复日志](docs/DEVELOPMENT.md) —— V1.1 至 V1.3 的完整演进、问题根因与实测数据
- [V1.3 统计口径修正说明](docs/STATS-FIX-V1.3.md) —— 为什么重写统计、改了哪些口径、已知边界

## ⚠️ 说明

- 本项目为个人本地工具，面向 Windows + NVIDIA 显卡 + llama.cpp 场景；`SERVERS` 里的端口/模型是作者机器的示例配置，请按自己的环境修改。
- 面板只在本地回环地址监听，不对外暴露服务。
- README 与项目文档部分内容由 AI 辅助生成，关键结论均经本机实测验证。

## 📄 许可证

[MIT](LICENSE) © 2026 chaohuiyangjia
