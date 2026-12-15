<div align="center">

<img src="logo.png" alt="GPU 显卡仪表盘" width="110">

# GPU 显卡仪表盘 · V1.3

### 本地 LLM 推理的实时神经中枢 —— 多显卡自适应 · Token 精确计量 · 单文件零依赖

<br>

[![License: MIT](https://img.shields.io/badge/License-MIT-ffd700.svg?style=for-the-badge)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg?style=for-the-badge&logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Python](https://img.shields.io/badge/Python-3.13-3776AB.svg?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Port](https://img.shields.io/badge/Local_Port-8091-00C853.svg?style=for-the-badge)](README.md#-快速开始)
[![Nuitka](https://img.shields.io/badge/Built_with-Nuitka-1F6FEB.svg?style=for-the-badge)](README.md#-重新打包)

<br>

> **「所有数值来自本机真实硬件，没有任何模拟值。」**
> 这不是一句口号 —— 温度直读 `nvml.dll`，Token 只认 llama-server 服务端计数器，每一个字节都能对上账。

<br>

<picture>
  <img src="docs/screenshots/dashboard.jpg" alt="GPU 显卡仪表盘 V1.3 实机界面" width="100%">
</picture>

<p align="center">
  <sub>▲ 实机截图 · 双 RTX 5090 · 双 llama-server 在线 · 数据取自 <code>data/stats_v13.json</code></sub>
</p>

</div>

---

## 📊 By the Numbers

作者本机 **47 天**真实运行账本（2026-10-27 → 2026-12-16），每一个数字都由服务端计数器逐笔累计：

| 累计输出 Token | 累计输入 Token | API 调用次数 | 观测峰值速度 |
|:---:|:---:|:---:|:---:|
| **2.96 亿** | **5.11 亿** | **47,964** | **291** tok/s |
| `295,790,268` | `511,332,265` | `req 47,964` | `max_tps 291` |

> 数据口径见 [`docs/STATS-FIX-V1.3.md`](docs/STATS-FIX-V1.3.md)。V1.2 曾因前端重复累加出现「单日几百亿」的污染数据，V1.3 已彻底重写统计链路，这些是修正后的净数。

---

## ✨ 为什么是它

<details open>
<summary><b>🖥️ 真·多显卡自适应 —— 不是「固定双卡」的假自适应</b></summary>

卡数完全由 `nvidia-smi` 决定，有几张画几张，布局自动切换：

| 卡数 | 布局 | 密度 |
|:---:|---|:---|
| 1 | 单列居中 | 完整（温度环 + 全部指标） |
| 2 | 2 列一行 | 完整 |
| 3 | 3 列一行 | 紧凑 + GPU MATRIX 热力条 |
| 4 | 2×2 | 紧凑（4×3090 推荐） |
| 5–8 | 4 列 | 超紧凑 + 聚合曲线 |

底部曲线在 3 卡以上自动从「按卡」切换为「全部卡最高值 / 平均值」聚合线 —— 不会只画前两张就完事。

</details>

<details open>
<summary><b>⚡ 硬件读数走 fast path —— 比 nvidia-smi 快 100 倍</b></summary>

直接 `ctypes` 调 `nvml.dll` 取温度、功耗、风扇、核心/显存频率、显存占用、利用率，绕开 `nvidia-smi` 进程启动开销；`nvidia-smi` 只作备选，WMI 显存作最后兜底。**NVML 罢工时温度功耗显示 `--`，但显存占用照常显示**（走 Windows 性能计数器，不经过 NVML）。

</details>

<details open>
<summary><b>🧮 Token 统计 —— 把口径这件事做到极致</b></summary>

- 每秒读一次 `/metrics` 与 `/slots`，只认服务端计数器，账本落盘 `data/stats_v13.json`；
- 实时速度后端 0.5 秒采样、2 秒窗口，单一轮询写入，**不在 0 和真实值之间反复闪**；
- 服务重启 = 基线重置 + 已生成部分补齐，**永远不等于清零**；
- 缓存命中率按 `prompt_tokens_cached_total / (cached + total)` 算，分母含命中部分，杜绝 >100% 的非法值。

V1.3 修掉了 V1.2 「后端给累计值 + 前端再累加一遍」的双重计数，以及两个服务被误判到同一张卡的问题。详见 [`docs/STATS-FIX-V1.3.md`](docs/STATS-FIX-V1.3.md)。

</details>

<details>
<summary><b>📦 单文件 EXE + 零依赖源码双形态</b></summary>

`dist/GPU显卡仪表盘V1.3.exe` 用 **Nuitka 编译成机器码**，包里没有 `.py` / `.pyc`，PyInstaller 解包类工具反不出源码。双击即启动，终端窗口本身就是程序（启动信息、服务上下线、心跳全在里面滚）。

源码运行也只要 Python 标准库 + 单页 HTML，不联网、不装包。

</details>

<details>
<summary><b>🎛️ 一屏宽屏 + 可拖拽中栏</b></summary>

1240px 起的一屏设计，顶栏吸顶；Token 日历与监控日志之间是可拖拽分隔条（宽度记忆在 localStorage，双击复位 65%）；「一屏模式」一键收起日志。所有卡片数字同源，日历 = 各卡之和，逐项对得上。

</details>

---

## 🏗️ 架构

```mermaid
flowchart LR
    subgraph HW["🖥️ 本机硬件"]
        GPU0["GPU 0\nRTX 5090"]
        GPU1["GPU 1\nRTX 5090"]
    end

    subgraph LLAMA["⚙️ llama.cpp 服务"]
        S1["llama-server :5090\n--metrics"]
        S2["llama-server :5091\n--metrics"]
    end

    subgraph CORE["🧠 V1.3 后端 llm_monitor.py"]
        NVML["nvml.dll 直读\n温度/功耗/频率/显存"]
        METRIC["/metrics + /slots\n服务端计数器"]
        LEDGER[("账本\nstats_v13.json")]
    end

    subgraph UI["🌐 前端 index.html"]
        DASH["实时仪表盘"]
        CAL["每日 Token 日历"]
        LOG["监控日志"]
    end

    GPU0 --> NVML
    GPU1 --> NVML
    S1 --> METRIC
    S2 --> METRIC
    NVML --> DASH
    METRIC --> LEDGER
    LEDGER --> CAL
    LEDGER --> DASH
    METRIC --> LOG
    DASH -.HTTP 8091.-> CORE
```

**数据链路单向下行**：硬件与服务 → 后端采样 → 账本落盘 → 浏览器只负责显示。前端不再参与任何累计计算，这是 V1.3 统计准确性的根本保证。

---

## 🚀 快速开始

### 方式 A · 单文件 EXE（推荐）

从 [Releases](https://github.com/chaohuiyangjia/GPU-Dashboard-V1.3/releases) 下载 `GPU显卡仪表盘V1.3.exe`，双击即可。

- 终端窗口就是程序本体，关窗即退出、端口立刻释放；
- 自动打开浏览器访问 `http://127.0.0.1:8091`；
- 已在运行时再双击只提示「已在运行」并打开页面，不会起第二份服务。

```bat
GPU显卡仪表盘V1.3.exe --no-browser    :: 只起服务，不开浏览器（开机自启）
GPU显卡仪表盘V1.3.exe --open          :: 面板已在跑时，只打开页面
set MONITOR_PORT=8093                 :: 换端口（默认 8091）
```

### 方式 B · 源码运行

```bat
python main_v13.py
```

或双击 `————启动我的显卡仪表盘V1.3.bat`（有 EXE 时优先跑 EXE）。停止用 `————停止我的显卡仪表盘V1.3.bat` / 关窗口 / `Ctrl+C`。

> ⚠️ 两种方式不要同时开 —— 同一个 8091 端口。程序启动前会先探测，占用了只提示、不硬绑（Windows 的 `SO_REUSEADDR` 允许两个进程绑同端口，是「数字忽大忽小」的经典成因）。

---

## 🖥️ 面板导览

| 区域 | 你能看到的 |
|---|---|
| **顶栏** | 显卡型号 × 卡数 · 总显存 · llama.cpp 在线服务数 · 端口；各卡实时 tok/s、缓存命中率 |
| **GPU 卡片** | 温度环、功耗、显存、风扇/频率、P-State、利用率、当日输入/输出、API 请求、Token 速度、Profill 速度、缓存命中率 + 历史曲线 |
| **GPU MATRIX** | 3 卡以上出现的热力小卡，一眼看全所有卡的温度/显存/功耗 |
| **TOKEN 日历** | 每日 token / API 调用 / 峰谷分项 / 等效成本，支持导出 CSV |
| **监控日志** | 服务上下线、告警、心跳事件流，可拖拽调宽 |

---

## ⚙️ 配置：换成你自己的机器

服务绑定在 `llm_monitor.py` 顶部 `SERVERS`，单卡独占用 `gpu`，多卡跑同一服务（tensor-split / TP）用 `gpus`：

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
- TP 服务标 `TP4` 徽章，避免把整机吞吐误读成单卡吞吐；
- 监控端口在 `llm_monitor.py` 顶部 `MONITOR_PORT`，默认 8091；
- **llama-server 启动参数务必加 `--metrics`**，累计 token 才会走服务端计数器（最准）。不加也能看温度、功耗、显存、瞬时速度和 slot 状态，只是累计口径退化为「自监控启动以来」。

---

## 📁 文件结构

```text
.
├── main_v13.py          # EXE 入口：单实例判断、起服务、开浏览器
├── llm_monitor.py       # 后端：nvml.dll + llama.cpp 聚合、HTTP 服务、账本落盘
├── router.py            # 本地模型路由 / 转发
├── index.html           # 前端单页仪表盘，零依赖
├── three.min.js         # 历史遗留（当前布局不使用，打包配置兼容）
├── logo.png / logo.ico / favicon.svg
├── dist/
│   └── GPU显卡仪表盘V1.3.exe   # Nuitka 机器码单文件成品
├── data/
│   ├── stats_v13.json   # V1.3 账本（唯一权威，每秒写）
│   └── v12_history.json # V1.2 历史存档
├── ————启动我的显卡仪表盘V1.3.bat
├── ————停止我的显卡仪表盘V1.3.bat
├── ————切换到V1.3（关掉V1.2）.bat
├── 打包V1.3.bat         # 重新编译 EXE
├── docs/
│   ├── DEVELOPMENT.md        # 完整开发记录与修复日志
│   ├── STATS-FIX-V1.3.md     # 统计口径修正说明
│   └── screenshots/          # 实机截图
└── README.md
```

**数据放哪**：全部收进 `data/`，备份只拷这个文件夹。把 EXE 单独拷到别的目录双击，它会在自己旁边新建 `data/`。根目录若还留着老账本，首次启动自动搬进 `data/`（不覆盖已有文件）。

---

## 🔧 重新打包

```bat
py -3.13 -m pip install nuitka zstandard ordered-set
```

然后双击 `打包V1.3.bat`。Nuitka C 后端把源码编译成机器码，首次会下载 Zig 工具链（约 100 MB），之后走缓存。产物在 `dist/`。

---

## 📖 深入阅读

- [**开发记录与修复日志**](docs/DEVELOPMENT.md) —— V1.1 → V1.3 完整演进、问题根因与实测数据（含 7 轮迭代）
- [**V1.3 统计口径修正说明**](docs/STATS-FIX-V1.3.md) —— 为什么重写统计、改了哪些口径、已知边界

---

## ⚠️ 说明

- 面向 **Windows + NVIDIA 显卡 + llama.cpp** 场景；`SERVERS` 里的端口/模型是作者机器的示例配置，请按自己的环境修改。
- 面板只在本地回环地址监听（`127.0.0.1`），不对外暴露服务。
- README 与项目文档部分内容由 AI 辅助生成，关键结论均经本机实测验证。

## 📄 许可证

[MIT](LICENSE) © 2026 chaohuiyangjia

<div align="center">
  <sub>Built with ☕ + CUDA + 较真精神</sub>
</div>
