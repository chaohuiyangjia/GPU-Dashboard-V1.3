#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本地 LLM 监控后端 (纯 Python 标准库, 无需 pip 安装任何包)
================================================================
数据源 (全部本机, 不联网):
  1. nvidia-smi : 温度 / 风扇 / 功耗 / 显存 / 利用率 / 频率 / P-State
  2. llama-server: /health /slots /props, 以及 (如果启动时加了 --metrics) /metrics

  3. CPU/内存  : ctypes 直读 GetSystemTimes / GlobalMemoryStatusEx
                 (拿不到 CPU 基线时才退回 PowerShell WMI, 仅首轮)

用法 (Windows):
  双击「启动我的显卡仪表盘V1.3.bat」, 然后浏览器打开 http://127.0.0.1:8091
  关闭监控窗口即停止. 监控本身不启动 / 不关闭任何 llama-server.

端口说明:
  端口 / 卡号 / 模型名全部自动发现, 这里不用填任何东西.
  8091 = V1.3 面板自己用 (V1.2 占着 8090, 两版可以同时开, 互不干扰).
  换端口: set MONITOR_PORT=8093 再启动.

GPU 与模型的对应关系 (Windows WDDM 下 nvidia-smi 查进程归属不可靠):
  你这套工作台是用 CUDA_VISIBLE_DEVICES 做「进程级」绑卡的: 5090 的 bat 里写
  CUDA_VISIBLE_DEVICES=0, 5091 的 bat 里写 CUDA_VISIBLE_DEVICES=1, 而两个进程的
  命令行里都还留着 --main-gpu 0 —— 只看命令行就会把 5091 也算成 GPU0 (V1.2 的错).
  所以 V1.3 的归属顺序是:
    1) 读 llama-server 进程自己的环境变量 CUDA_VISIBLE_DEVICES (最准, 真正的绑卡)
    2) --tensor-split / -ts (值 >0 的位置才是真用的卡)
    3) --main-gpu / -mg
    4) nvidia-smi 的进程显存占用 (哪个卡占用大就是哪个卡)
    5) 都拿不到才标「未绑定/推断」, 绝不硬塞给 GPU0
  本地卡号 → 物理卡号按 CUDA_VISIBLE_DEVICES 的顺序换算 (CUDA_VISIBLE_DEVICES=1
  时进程内的 GPU0 就是物理 GPU1).

Token 口径 (V1.3 重写, 请先看懂再用数字):
  * 真相来源只有一个: llama-server 的 /metrics 计数器 (只增不减, 服务重启才归零):
      llamacpp:tokens_predicted_total        已生成 token
      llamacpp:prompt_tokens_total           实际计算过的 prompt token (不含命中缓存)
      llamacpp:prompt_tokens_cached_total    命中 KV 缓存的 prompt token
      /slots 的 id_task                      请求编号, 每来一次请求 +1 → API 调用次数
  * 采样线程每秒读一次这些计数器, 只在后端一处做增量记账, 写进 stats_v13.json:
      今日输出 / 今日输入 / 今日缓存命中 / 今日请求次数, 以及峰谷拆分、峰值速度;
      生成 token 与 prompt token 各自按端口分别累加, 不存在重复计入的路径.
  * 服务重启 (计数器归零) 不会把当天的量抹掉: 实例一变就只把新实例已产生的部分补进当天;
    面板重启也不会重复累加: 账本里记着「已经消费到哪个计数器值」, 接着往下算.
  * 浏览器只负责显示, 不再自己记账 (V1.2 就是前端又按累计值累加一遍才滚出 600 亿).
  * 实时速度: 后端固定 1 秒采样 + 3 秒滑动窗口, 用 tokens_predicted_total 的增量算 tok/s;
    停手 3 秒内自然回落到 0, 空闲时显示 0 是正常的, 不是断线.
    「Profill 速度」用 prompt_tokens_total 的增量算(预填充速度), 不是历史平均值.
  * 缓存命中率 = 命中缓存的 prompt / (命中 + 实际计算), 按「当日累计」口径, 不做单轮外推.
  * 若某个服务启动时没加 --metrics: 只能显示 /slots 的瞬时速度, 当日总量会标注
    「无 --metrics 无法精确统计」, 不会用估算值冒充真实数字.
"""
import collections
import ctypes
import csv
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ============================ 只改这里 ============================
MONITOR_HOST = "127.0.0.1"
# 面板端口: 可用环境变量 MONITOR_PORT 覆盖 (启动脚本支持: 启动我的显卡仪表盘.bat 8100)
MONITOR_PORT = int(os.environ.get("MONITOR_PORT", "8091"))

# V1.3 起速度只由后台采样线程 (固定 1 秒) 计算, 浏览器轮询不再参与速度计算,
# 所以不再需要「最小采样间隔」这种防抖参数. 保留常量仅为兼容旧引用.
MIN_SAMPLE_SECONDS = 0.3

# 默认 fallback 服务列表 (当 nvidia-smi --query-compute-apps 返回空时使用)
DEFAULT_SERVERS = [
    {"port": 5090, "gpu": 0, "label": "GPU0 · LLM服务",
     "model": "本地LLM服务", "quant": "--", "ctx": 8192},
    {"port": 5091, "gpu": 1, "label": "GPU1 · LLM服务",
     "model": "本地LLM服务", "quant": "--", "ctx": 8192},
]


# ================================================================

def _is_packed():
    """是不是打包后的进程 (PyInstaller 用 sys.frozen, Nuitka 往模块里塞 __compiled__)."""
    return bool(getattr(sys, "frozen", False)) or "__compiled__" in globals()


def _exe_dir():
    """EXE 所在目录 (便携软件惯例: 数据跟着 EXE 走)。"""
    argv0 = os.path.abspath(sys.argv[0] or "")
    if argv0 and os.path.isfile(argv0):
        d = os.path.dirname(argv0)
        if d:
            return d
    return os.path.dirname(os.path.abspath(sys.executable))


def _res_dir():
    """静态资源目录: 源码运行时是脚本目录; 打包运行时是 EXE 内部解包出来的目录."""
    if _is_packed():
        mei = getattr(sys, "_MEIPASS", None)
        if mei:
            return mei
        here = globals().get("__file__")
        if here:
            return os.path.dirname(os.path.abspath(here))
        return _exe_dir()
    return os.path.dirname(os.path.abspath(__file__))

BASE_DIR = _res_dir()
# 允许面板目录下直接放静态资源 (logo / 图标), 只放行图片类型, 且禁止路径穿越
STATIC_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
}
NVIDIA_FIELDS = (
    "index,name,temperature.gpu,fan.speed,power.draw,power.limit,"
    "utilization.gpu,utilization.memory,memory.used,memory.total,"
    "clocks.sm,clocks.mem,pstate"
)

# 端口 → 显卡约定: 这套工作台一个 llama-server 绑一张卡, 5090=GPU0, 5091=GPU1 ...
# 只在「进程环境变量读不到」时作为最后回退, 比把两张卡都算成 GPU0 靠谱。
PORT_TO_GPU = {5090: 0, 5091: 1, 5092: 2, 5093: 3, 5094: 4,
               5095: 5, 5096: 6, 5097: 7, 5098: 8, 5099: 9}

# ---- 每个服务的增量计算状态 (只存在内存里, 面板重启清零) ----
_state_lock = threading.Lock()
_state = {}  # port -> {last_time, last_slots, acc_prompt, acc_pred, first_seen}
_speed_state_lock = threading.Lock()
_speed_state = {}
# ---- 实时速度滑动窗口 ----
# /api/status 与 /api/speed 是两个独立轮询端, 如果各自用自己的 "上一轮基线" 算增量,
# 两边的采样会互相打断: 一端刚把计数吃掉, 另一端算出来就是 0, UI 上表现为速度忽有忽无.
# 所以两边统一写进同一份 (时间, 累计token) 序列, 用 2.5 秒窗口算速率 —— 谁采样都一样准.
_speed_series_lock = threading.Lock()
_speed_series = {}          # key -> deque[(monotonic_time, cumulative_tokens)]
_SPEED_WINDOW_SECONDS = 2.5  # 窗口越长越平滑, 越长反应越慢; 2.5s 兼顾两者
_speed_servers_lock = threading.Lock()
_speed_servers_cache = {"time": 0.0, "data": None}

# ================== V1.3 统计引擎 ==================
# 唯一的真相来源: llama-server 自己的 /metrics 计数器与 /slots 的实时计数
#   llamacpp:prompt_tokens_total         实际参与计算的 prompt token (不含命中缓存的部分)
#   llamacpp:prompt_tokens_cached_total  命中 KV 缓存的 prompt token
#   llamacpp:tokens_predicted_total      已生成的 token  (注意: 这个分支是「请求结束时」才结算)
#   llamacpp:prompt_seconds_total        prompt 处理耗时, 用来算真实的预填充速度
#   /slots 的 next_token[0].n_decoded    当前这个请求已经生成多少 token (实时, 逐 token 增长)
#
# V1.2 为什么不准 (现已全部作废):
#   1) 后端已经把「当日累计」直接返回给前端, 前端又按这个累计值做一遍增量累加;
#   2) 两个服务都被归属到 GPU0 时, 前端 per-GPU 记账遇到 "当前值 < 上一轮值" 就把
#      *当前值整份* 加进去, 每秒一轮 → 单日能滚出 600 亿 token 这种天文数字;
#   3) 两个服务都用 CUDA_VISIBLE_DEVICES 绑卡, 命令行里的 --main-gpu 都是 0,
#      只看命令行就把 5091 也算到 GPU0, GPU1 卡片长期显示「未绑定」;
#   4) 实时速度只看 /metrics 的 tokens_predicted_total, 而它是请求结束才跳一次,
#      于是速度要么是 0, 要么是几千的假尖峰.
# V1.3 的做法:
#   * 采样线程每 1 秒读一次服务端计数器, 只在后端一处记账, 落盘 stats_v13.json;
#   * 实时速度用 /slots 的 n_decoded 增量算 (真正的逐 token 速度);
#   * 请求次数用「任务切换次数」算 (这个分支的 id_task 不是请求数, 一次请求能跳几百);
#   * 浏览器只读 /api/stats 显示, 不再自己累加, 也不再写 localStorage.

# ---- 数据目录: 统一收进 <程序目录>\data\ ----
# 以前 stats_v13.json / v12_history.json 直接散在 V1.3 根目录, 夹在 index.html、
# logo.png、一堆 .bat 中间, 很容易看漏, 备份时也容易漏拷。
# 现在全部归位到 data\\ 子目录, 并保留自动迁移: 根目录若还留着老账本, 启动时自己搬进来。
DATA_DIR_NAME = "data"
DATA_FILES = ("stats_v13.json", "v12_history.json")

# import 阶段还没有 tlog (它定义在后面), 迁移情况先记在这里, 起来后统一打印
_MIGRATE_NOTES = []


def _program_dir():
    """程序的"主目录" —— data\\ 就建在这下面。

    * 源码运行: 脚本所在目录;
    * EXE 运行: 一般就是 EXE 所在目录 (便携软件惯例: 数据跟着 EXE 走);
      但如果 EXE 躺在 dist\\ 里、上一级才是真正的项目目录 (有源码/老账本/老历史),
      就用上一级 —— 这样双击 dist\\GPU显卡仪表盘V1.3.exe 和跑源码读的是同一份账本。
    """
    if not _is_packed():
        return os.path.dirname(os.path.abspath(__file__))
    exe_dir = _exe_dir()
    parent = os.path.dirname(exe_dir)
    # 1) EXE 自己旁边已经有 data 账本 → 就地用 (整个文件夹被拷走时不会认错)
    if os.path.exists(os.path.join(exe_dir, DATA_DIR_NAME, "stats_v13.json")):
        return exe_dir
    # 2) 上一级看着像项目目录 → 用上一级 (兼容 EXE 放在 dist\\ 的布局)
    if parent and os.path.abspath(parent) != os.path.abspath(exe_dir):
        marks = list(DATA_FILES) + ["llm_monitor.py", "index.html", "main_v13.py"]
        if any(os.path.exists(os.path.join(parent, m)) for m in marks):
            return parent
        if os.path.exists(os.path.join(parent, DATA_DIR_NAME, "stats_v13.json")):
            return parent
    return exe_dir


def _move_into(src, dst, note_what):
    """把老文件搬进 data\\. 目标已存在就什么都不做 (绝不覆盖已有账本)。"""
    try:
        if not os.path.isfile(src) or os.path.abspath(src) == os.path.abspath(dst):
            return False
        if os.path.exists(dst):
            _MIGRATE_NOTES.append(
                "%s: data\\ 里已有同名文件, 根目录那份原样保留 (%s)" % (note_what, os.path.basename(src)))
            return False
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.move(src, dst)
        except OSError:
            shutil.copy2(src, dst)          # 跨盘 / 被占用时退化成拷贝
            try:
                os.remove(src)
            except OSError:
                pass
        _MIGRATE_NOTES.append("%s: 已自动搬进 data\\ (%s)" % (note_what, os.path.basename(src)))
        return True
    except Exception as exc:
        _MIGRATE_NOTES.append("%s: 自动迁移失败 (%s), 老文件保持原位" % (note_what, exc))
        return False


def _migrate_into_data(data_dir, root):
    """把历史遗留位置里的账本/历史搬进 data\\ (只在目标不存在时搬, 幂等)。"""
    # 老位置 1: 程序主目录根下 (V1.3 早期布局)
    for name in DATA_FILES:
        _move_into(os.path.join(root, name), os.path.join(data_dir, name), "迁移 " + name)
    # 老位置 2: EXE 同级 (EXE 被单独放在别处时)
    exe_dir = _exe_dir() if _is_packed() else None
    if exe_dir and os.path.abspath(exe_dir) != os.path.abspath(root):
        for name in DATA_FILES:
            _move_into(os.path.join(exe_dir, name), os.path.join(data_dir, name), "迁移 " + name)
    # 老位置 3: 打包进 EXE 的种子历史 (临时解包目录) —— 只能拷, 不能删
    if _is_packed():
        seed_dir = _res_dir()
        if os.path.abspath(seed_dir) != os.path.abspath(root) and os.path.isdir(seed_dir):
            for name in DATA_FILES:
                src = os.path.join(seed_dir, name)
                dst = os.path.join(data_dir, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    try:
                        os.makedirs(data_dir, exist_ok=True)
                        shutil.copy2(src, dst)
                        if name != "stats_v13.json":      # 账本种子不用播, 只有历史需要落地
                            _MIGRATE_NOTES.append("%s: 已从程序内置种子释放到 data\\" % name)
                    except Exception as exc:
                        _MIGRATE_NOTES.append("%s: 释放内置种子失败 (%s)" % (name, exc))


def _get_data_dir():
    """获取可写的配置/数据目录 —— 统一是 <程序目录>\\data\\。

    优先级:
      1. 环境变量 GPU_PANEL_DATA (调试/临时换个地方时用);
      2. <程序目录>\\data\\, 并把根目录遗留的老账本自动搬进来。
    """
    env_dir = os.environ.get("GPU_PANEL_DATA")
    if env_dir:
        try:
            os.makedirs(env_dir, exist_ok=True)
            return env_dir
        except OSError:
            pass
    root = _program_dir()
    data_dir = os.path.join(root, DATA_DIR_NAME)
    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError as exc:
        _MIGRATE_NOTES.append("建 data\\ 失败 (%s), 退回程序目录" % exc)
        return root
    _migrate_into_data(data_dir, root)
    return data_dir


_PROGRAM_DIR = _program_dir()
_DATA_DIR = _get_data_dir()
STATS_FILE = os.path.join(_DATA_DIR, "stats_v13.json")

_BJ_OFFSET = 8 * 3600          # 北京时间 = UTC+8, 不依赖系统时区设置
_MAX_HISTORY_DAYS = 400        # 账本保留天数 (前端最多展示 52 周)
_MAX_DELTA = 3000000.0         # 单次采样允许的最大增量, 超过即视为异常跳变
_MAX_FIRST_ADD = 5000000000.0  # 首次观测补记整份计数器时的上限
_PEAK_START_HOUR, _PEAK_END_HOUR = 9, 23   # 高峰时段 (与 DeepSeek 计价口径一致)


def _bj_key(ts=None):
    """北京时间日期键 YYYY-MM-DD."""
    t = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%d", time.gmtime(t + _BJ_OFFSET))


def _bj_hour(ts=None):
    """北京时间小时 (0-23)."""
    t = time.time() if ts is None else ts
    return time.gmtime(t + _BJ_OFFSET).tm_hour


def _bj_iso(ts=None):
    """北京时间 ISO 字符串 (带 +08:00)."""
    t = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t + _BJ_OFFSET)) + "+08:00"


def _is_peak_now():
    return _PEAK_START_HOUR <= _bj_hour() < _PEAK_END_HOUR


def _new_row():
    """一条统计行: 当日累计 + 峰谷拆分 + 峰值速度/活跃秒数."""
    return {
        "pred": 0.0,            # 生成的 token
        "prompt": 0.0,          # 实际计算的 prompt token (不含缓存命中)
        "cached": 0.0,          # 命中缓存的 prompt token
        "req": 0.0,             # API 请求次数 (任务切换计数)
        "peak_pred": 0.0,       # 高峰时段生成
        "peak_prompt": 0.0,     # 高峰时段 prompt
        "offpeak_pred": 0.0,    # 低谷时段生成
        "offpeak_prompt": 0.0,  # 低谷时段 prompt
        "max_tps": 0.0,         # 当日峰值速度
        "active_sec": 0,        # 当日真正在出 token 的秒数
    }


def _peak_ratio_since(started_iso, now=None):
    """估算「实例启动到现在」这段时间里, 有多大比例落在高峰时段。

    只用于首次补记 (服务在面板启动前已经跑了一段) 的峰谷分摊:
    token 总量是服务端计数器给的精确值, 唯一不确定的是其中多少发生在高峰时段,
    按时间比例摊分, 比整份塞进当前时段要准得多。
    """
    try:
        start = time.mktime(time.strptime(str(started_iso)[:19], "%Y-%m-%dT%H:%M:%S")) - _BJ_OFFSET
    except Exception:
        return 0.5
    end = time.time() if now is None else now
    span = end - start
    if span <= 0:
        return 0.5
    peak = 0.0
    cur = start
    step = 900.0                       # 15 分钟一片, 够细也够快
    while cur < end:
        seg = min(step, end - cur)
        if _PEAK_START_HOUR <= _bj_hour(cur + seg / 2) < _PEAK_END_HOUR:
            peak += seg
        cur += seg
    return max(0.0, min(1.0, peak / span))


def _row_add_split(row, add, ratio):
    """按 peak 比例把一个分量拆进峰谷两个桶 (用于首次补记)."""
    ratio = 0.5 if ratio is None else max(0.0, min(1.0, float(ratio)))
    pred = float(add.get("pred") or 0.0)
    prompt = float(add.get("prompt") or 0.0)
    row["pred"] += pred
    row["prompt"] += prompt
    row["cached"] += float(add.get("cached") or 0.0)
    row["peak_pred"] += pred * ratio
    row["peak_prompt"] += prompt * ratio
    row["offpeak_pred"] += pred * (1.0 - ratio)
    row["offpeak_prompt"] += prompt * (1.0 - ratio)


def _row_add(row, add, peak):
    """把一次增量并入统计行, 同时按峰谷分桶."""
    pred = float(add.get("pred") or 0.0)
    prompt = float(add.get("prompt") or 0.0)
    row["pred"] += pred
    row["prompt"] += prompt
    row["cached"] += float(add.get("cached") or 0.0)
    row["req"] += float(add.get("req") or 0.0)
    if peak:
        row["peak_pred"] += pred
        row["peak_prompt"] += prompt
    else:
        row["offpeak_pred"] += pred
        row["offpeak_prompt"] += prompt


class StatsEngine(object):
    """服务端每日账本: 按端口 + 按显卡记账, 落盘 stats_v13.json。

    services 节点记录「每个端口当前是哪一个 llama-server 实例 + 已经消费到哪个计数器值」,
    所以面板重启、服务重启都不会把当天的量弄丢, 也不会把同一段量加两遍。
    """

    VERSION = 3

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.days = {}          # "YYYY-MM-DD" -> {"ports": {}, "gpus": {}, "gpu_names": {}, "samples": n}
        self.services = {}      # "5090" -> {"inst": "pid|start", "base": {...}, "gpus": [...], "since": iso}
        self.inflight = {}      # "5090" -> {"pred": 当前请求已生成, "gpus": [...]}  (只影响显示, 不写盘)
        self.migrated = {}      # 历史迁移标记: {"v12": {...}} —— 导入过就不再重复
        self.gpu_hw = {}        # 最近一次成功读到的显卡 (index->name/mem_total), 供 NVML 罢工时占位
        self.dirty = False
        self.last_save = 0.0
        self.load()

    # ---------------- 持久化 ----------------
    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = None
        if isinstance(raw, dict):
            days = raw.get("days")
            if isinstance(days, dict):
                self.days = days
            services = raw.get("services")
            if isinstance(services, dict):
                self.services = services
            migrated = raw.get("migrated")
            if isinstance(migrated, dict):
                self.migrated = migrated
            gpu_hw = raw.get("gpu_hw")
            if isinstance(gpu_hw, dict):
                self.gpu_hw = gpu_hw
        # 只保留最近 _MAX_HISTORY_DAYS 天
        if len(self.days) > _MAX_HISTORY_DAYS:
            for key in sorted(self.days)[:-_MAX_HISTORY_DAYS]:
                self.days.pop(key, None)

    def save(self, force=False):
        """节流写盘: 至少间隔 10 秒, 退出时 force=True 立即落盘."""
        now = time.monotonic()
        with self.lock:
            if not self.dirty and not force:
                return
            if not force and now - self.last_save < 10.0:
                return
            payload = {
                "version": self.VERSION,
                "saved": _bj_iso(),
                "services": self.services,
                "days": self.days,
                "migrated": self.migrated,
                "gpu_hw": self.gpu_hw,
            }
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, self.path)
                self.dirty = False
                self.last_save = now
            except Exception as exc:
                tlog("[统计] 账本写盘失败: %s" % exc, "33")

    # ---------------- 账本节点 ----------------
    def _day(self, date_key):
        day = self.days.get(date_key)
        if not isinstance(day, dict):
            day = {"ports": {}, "gpus": {}, "gpu_names": {}, "samples": 0}
            self.days[date_key] = day
        for key in ("ports", "gpus", "gpu_names"):
            if not isinstance(day.get(key), dict):
                day[key] = {}
        if not isinstance(day.get("samples"), int):
            day["samples"] = 0
        return day

    # ---------------- 记账 ----------------
    def observe(self, port, gpus, counters, gpu_names=None, inst=None,
                started_today=None, req_events=0, started=None):
        """把某个服务「自上次观测以来」的增量并入今日账本。

        counters 是服务端绝对计数 {pred, prompt, cached}, 取不到的字段填 None。
        req_events 是本轮新到的请求数 (由采样线程按任务切换数出来)。
        inst 是实例标识 (pid|启动时间): 变了就说明服务重启, 计数从 0 重新开始。
        started_today: 该实例是不是今天启动的 (True/False/None=未知)。
        """
        date_key = _bj_key()
        peak = _is_peak_now()
        with self.lock:
            day = self._day(date_key)
            if gpu_names:
                for gi, name in gpu_names.items():
                    if name:
                        day["gpu_names"][str(gi)] = name

            svc = self.services.get(str(port))
            is_new = svc is None or (inst is not None and svc.get("inst") != inst)
            add = {}
            if is_new:
                # 首次见到这个实例: 计数器是从实例启动那一刻开始算的。
                # 如果实例就是今天启动的, 这些量全部属于今天, 整份补记;
                # 如果实例是昨天/更早启动的, 今天之前的那一段无法拆开,
                # 就只从当前值往后累加 (宁可少记, 也绝不虚增)。
                keep_full = started_today is not False
                if keep_full:
                    for key in ("pred", "prompt", "cached"):
                        val = counters.get(key)
                        if val is None:
                            continue
                        val = float(val)
                        if val < 0:
                            continue
                        if val > _MAX_FIRST_ADD:
                            tlog("[统计] 端口 %s 首次补记量异常 (%.0f), 只从当前值往后算"
                                 % (port, val), "33")
                            continue
                        if val:
                            add[key] = val
                self.services[str(port)] = {
                    "inst": inst,
                    "base": {},
                    "gpus": [int(g) for g in (gpus or [])],
                    "since": _bj_iso(),
                    "note": ("实例今日启动, 首次观测补记全量" if keep_full
                             else "实例跨天运行, 只统计自观测起的增量"),
                }
                svc = self.services[str(port)]
                if add:
                    tlog("[统计] 端口 %s 首次观测 (%s), 补记 生成 %.0f / 输入 %.0f"
                         % (port, svc["note"], add.get("pred", 0), add.get("prompt", 0)), "36")
            else:
                base = svc.get("base") or {}
                for key in ("pred", "prompt", "cached"):
                    cur = counters.get(key)
                    prev = base.get(key)
                    if cur is None or prev is None:
                        continue
                    delta = float(cur) - float(prev)
                    if delta <= 0:
                        continue
                    if delta > _MAX_DELTA:
                        tlog("[统计] 端口 %s %s 单步增量异常 (%.0f), 已忽略这次跳变"
                             % (port, key, delta), "33")
                        continue
                    add[key] = add.get(key, 0.0) + delta

            if req_events:
                add["req"] = add.get("req", 0.0) + float(req_events)

            # 基线始终跟上最新值 (包括取不到的分量保持原样)
            base = svc.setdefault("base", {})
            for key in ("pred", "prompt", "cached"):
                val = counters.get(key)
                if val is not None:
                    base[key] = float(val)
            svc["gpus"] = [int(g) for g in (gpus or [])]

            if not add:
                return None

            # 首次补记的那一段跨越了面板没在看的时段, 峰谷按时间比例摊;
            # 之后每秒的增量都是「刚刚发生」的, 直接按当前时段记。
            ratio = _peak_ratio_since(started) if (is_new and add) else None
            row = day["ports"].setdefault(str(port), _new_row())
            if ratio is None:
                _row_add(row, add, peak)
            else:
                _row_add_split(row, add, ratio)

            gpu_list = [int(g) for g in (gpus or [])]
            if gpu_list:
                share = 1.0 / len(gpu_list)   # 多卡张量并行时按卡数均分
                gpu_add = {k: v * share for k, v in add.items()}
                for gi in gpu_list:
                    grow = day["gpus"].setdefault(str(gi), _new_row())
                    if ratio is None:
                        _row_add(grow, gpu_add, peak)
                    else:
                        _row_add_split(grow, gpu_add, ratio)
            self.dirty = True
            self.save()
            return add

    def sample(self, port, gpus, tps=0.0, generating=False, dt=1.0):
        """记一次采样: 峰值速度 / 真正出 token 的秒数 (dt 是本次采样间隔)."""
        date_key = _bj_key()
        tps = float(tps or 0.0)
        dt = float(dt or 1.0)
        if dt <= 0 or dt > 30:
            dt = 1.0
        with self.lock:
            day = self._day(date_key)
            row = day["ports"].setdefault(str(port), _new_row())
            if tps > row["max_tps"]:
                row["max_tps"] = tps
            if generating:
                row["active_sec"] = round(float(row.get("active_sec") or 0) + dt, 2)
            gpu_list = [int(g) for g in (gpus or [])]
            if gpu_list:
                share = tps / len(gpu_list)
                for gi in gpu_list:
                    grow = day["gpus"].setdefault(str(gi), _new_row())
                    if share > grow["max_tps"]:
                        grow["max_tps"] = share
                    if generating:
                        grow["active_sec"] = round(float(grow.get("active_sec") or 0) + dt, 2)
            day["samples"] = int(day.get("samples", 0)) + 1
            self.dirty = True
            self.save()

    def set_inflight(self, port, gpus, pred):
        """当前请求已经生成、但还没被 /metrics 结算的 token 数 (只用于显示)."""
        with self.lock:
            self.inflight[str(port)] = {"pred": max(0.0, float(pred or 0.0)),
                                        "gpus": [int(g) for g in (gpus or [])]}

    # ---------------- 查询 ----------------
    def _inflight_total(self):
        with self.lock:
            return sum(float(v.get("pred") or 0.0) for v in self.inflight.values())

    def port_today(self, port, date_key=None):
        date_key = date_key or _bj_key()
        with self.lock:
            row = (self.days.get(date_key) or {}).get("ports", {}).get(str(port))
            out = dict(row) if isinstance(row, dict) else _new_row()
            if date_key == _bj_key():
                extra = (self.inflight.get(str(port)) or {}).get("pred") or 0.0
                out["pred"] = float(out.get("pred") or 0.0) + float(extra)
            return out

    def gpu_today(self, date_key=None):
        date_key = date_key or _bj_key()
        with self.lock:
            gpus = (self.days.get(date_key) or {}).get("gpus", {}) or {}
            out = {str(k): dict(v) for k, v in gpus.items() if isinstance(v, dict)}
            if date_key == _bj_key():
                for item in self.inflight.values():
                    gpu_list = item.get("gpus") or []
                    if not gpu_list:
                        continue
                    share = float(item.get("pred") or 0.0) / len(gpu_list)
                    for gi in gpu_list:
                        row = out.setdefault(str(gi), _new_row())
                        row["pred"] = float(row.get("pred") or 0.0) + share
            return out

    def today_totals(self, date_key=None):
        date_key = date_key or _bj_key()
        with self.lock:
            day = self.days.get(date_key) or {}
            total = _new_row()
            for row in (day.get("ports") or {}).values():
                if not isinstance(row, dict):
                    continue
                for key in total:
                    if key == "max_tps":
                        continue
                    total[key] += float(row.get(key) or 0.0)
                # 峰值速度取各服务的最大值, 不能相加
                total["max_tps"] = max(total["max_tps"], float(row.get("max_tps") or 0.0))
            names = dict(day.get("gpu_names") or {})
            if date_key == _bj_key():
                total["pred"] += self._inflight_total()
        total["req"] = int(round(total["req"]))
        total["date"] = date_key
        total["gpu_names"] = names
        return total

    def service_state(self, port):
        with self.lock:
            svc = self.services.get(str(port))
            if not isinstance(svc, dict):
                return {}
            return {"inst": svc.get("inst"), "since": svc.get("since"),
                    "note": svc.get("note"), "gpus": list(svc.get("gpus") or [])}

    # ------------- 给前端的「每日账本」视图 -------------
    def legacy_day(self, date_key, day, live=True):
        """把内部账本翻译成前端原本就在用的字段名 (前端只负责显示, 不再二次累加)."""
        ports = day.get("ports") or {}
        total = _new_row()
        port_totals = {}
        is_today = live and date_key == _bj_key()
        for pkey, row in ports.items():
            if not isinstance(row, dict):
                continue
            for key in total:
                if key == "max_tps":
                    continue
                total[key] += float(row.get(key) or 0.0)
            # 峰值速度取各服务的最大值, 不能相加 (相加会得出 391 这种不存在的速度)
            total["max_tps"] = max(total["max_tps"], float(row.get("max_tps") or 0.0))
            extra = 0.0
            if is_today:
                extra = float((self.inflight.get(str(pkey)) or {}).get("pred") or 0.0)
            port_totals["p" + str(pkey)] = {
                "pred": round(float(row.get("pred") or 0.0) + extra, 1),
                "prompt": round(float(row.get("prompt") or 0.0), 1),
                "cached": round(float(row.get("cached") or 0.0), 1),
                "req": int(round(float(row.get("req") or 0.0))),
            }
        if is_today:
            total["pred"] += self._inflight_total()
        gpu_totals = {}
        for gkey, row in (day.get("gpus") or {}).items():
            if not isinstance(row, dict):
                continue
            gpu_totals["g" + str(gkey)] = {
                "pred": round(float(row.get("pred") or 0.0), 1),
                "prompt": round(float(row.get("prompt") or 0.0), 1),
                "cached": round(float(row.get("cached") or 0.0), 1),
                "peak_pred": round(float(row.get("peak_pred") or 0.0), 1),
                "peak_prompt": round(float(row.get("peak_prompt") or 0.0), 1),
                "offpeak_pred": round(float(row.get("offpeak_pred") or 0.0), 1),
                "offpeak_prompt": round(float(row.get("offpeak_prompt") or 0.0), 1),
                "api_reqs": int(round(float(row.get("req") or 0.0))),
                "max_tps": round(float(row.get("max_tps") or 0.0), 1),
                "active_sec": int(row.get("active_sec") or 0),
            }
        if is_today:
            for item in self.inflight.values():
                gpu_list = item.get("gpus") or []
                if not gpu_list:
                    continue
                share = float(item.get("pred") or 0.0) / len(gpu_list)
                for gi in gpu_list:
                    gkey = "g" + str(gi)
                    row = gpu_totals.setdefault(gkey, {
                        "pred": 0.0, "prompt": 0.0, "cached": 0.0,
                        "peak_pred": 0.0, "peak_prompt": 0.0,
                        "offpeak_pred": 0.0, "offpeak_prompt": 0.0,
                        "api_reqs": 0, "max_tps": 0.0, "active_sec": 0,
                    })
                    row["pred"] = round(float(row["pred"]) + share, 1)
        return {
            "total_toks": round(total["pred"], 1),
            "total_prompt": round(total["prompt"], 1),
            "total_cached": round(total["cached"], 1),
            "peak_toks": round(total["peak_pred"], 1),
            "peak_prompt": round(total["peak_prompt"], 1),
            "offpeak_toks": round(total["offpeak_pred"], 1),
            "offpeak_prompt": round(total["offpeak_prompt"], 1),
            "api_reqs": int(round(total["req"])),
            "max_tps": round(total["max_tps"], 1),
            "samples": int(day.get("samples") or 0),
            "gpuTotals": gpu_totals,
            "gpuNames": {("g" + str(k)): v for k, v in (day.get("gpu_names") or {}).items()},
            "portTotals": port_totals,
        }

    def api_payload(self):
        today = _bj_key()
        with self.lock:
            keys = sorted(set(list(self.days.keys()) + [today]))[-_MAX_HISTORY_DAYS:]
            days = {}
            for key in keys:
                day = self.days.get(key) or {"ports": {}, "gpus": {}, "gpu_names": {}, "samples": 0}
                days[key] = self.legacy_day(key, day)
            services = {k: {"inst": v.get("inst"), "since": v.get("since"),
                            "note": v.get("note"), "gpus": v.get("gpus")}
                        for k, v in self.services.items()}
        return {
            "version": self.VERSION,
            "today": today,
            "server_time": _bj_iso(),
            "days": days,
            "services": services,
        }


engine = StatsEngine(STATS_FILE)

# 一次性把 V1.2 的历史 (46 天) 并进来: 只信端口级数字, 前端脏账一律不用
try:
    import v12_migrate
    MIGRATION_V12 = v12_migrate.import_once(engine, sys.modules[__name__])
except Exception as _exc:          # 迁移失败不影响面板启动
    MIGRATION_V12 = {"status": "error", "reason": str(_exc)}


# ================== 实时速度采样 ==================
# 速度只由后端「固定 0.5 秒采样」算出来, 不挂在浏览器轮询上:
# 浏览器两个轮询端 (/api/status 与 /api/speed) 会互相打断对方的基线。
#
# 用哪路数据:
#   * 生成速度: /slots 里每个 slot 的 n_decoded (逐 token 增长, 最真实)。
#     这个分支的 /metrics:tokens_predicted_total 是「请求结束」才跳一次,
#     拿它算速度只会得到 0 和几千的假尖峰。
#   * 预填充速度: 有 --metrics 用 prompt_tokens/prompt_seconds 增量;
#     没 --metrics 就用「开始处理 → 出第一个 token」的实测耗时算。
#
# 为什么不再一闪一闪:
#   速度取「最近 2 秒累计生成量 ÷ 实际时长」, 不是单次采样的差。
#   换任务、请求结束都不会把累计值打回 0, 所以不会 0 / N / 0 地跳;
#   采样偶尔卡顿 1-2 秒也不清零 (超过 6 秒没采到才算失联)。
_live_lock = threading.Lock()
_live = {}          # port -> 采样状态 (见 _sample_one 末尾)
_sampler_stop = threading.Event()
_sampler_thread = None
_TICK = 0.05               # 采样线程心跳
_SAMPLE_INTERVAL = 0.5     # 有 --metrics: 服务端计数器兜底, 0.5 秒足够
_FAST_INTERVAL = 0.1       # 无 --metrics 且空闲: 0.1 秒 (兼顾 CPU)
_HOT_INTERVAL = 0.03       # 无 --metrics 且正在生成: 30Hz 采
_SPEED_SPAN = 2.0          # 生成速度窗口 (秒)
_PREFILL_FRESH = 600.0     # 预填充速度最多展示最近 10 分钟的结果
_HIST_LEN = 64
_no_metrics_warned = set()


def _inst_of(srv):
    return "%s|%s" % (srv.get("pid") or "?", srv.get("started") or "?")


def _slot_view(slot):
    """把不同 llama.cpp 分支的 /slots 字段统一成一套."""
    nt = slot.get("next_token")
    n0 = {}
    if isinstance(nt, list):
        for item in nt:
            if isinstance(item, dict):
                n0 = item
                break
    elif isinstance(nt, dict):
        n0 = nt
    dec = _num(n0.get("n_decoded"))
    if dec is None:
        dec = _num(slot.get("n_decoded"))
    processing = bool(slot.get("is_processing")) or slot.get("state") == "processing"
    return {
        "task": _num(slot.get("id_task")),
        "processing": processing,
        "dec": float(dec) if dec is not None else 0.0,
        "prompt_proc": float(_num(slot.get("n_prompt_tokens_processed")) or 0.0),
        "prompt_cached": float(_num(slot.get("n_prompt_tokens_cache")) or 0.0),
    }


def _rate_in_window(hist, now, span=_SPEED_SPAN):
    """滑动窗口速率: 最近 span 秒的累计增量 / 实际时长 (样本不足返回 None)."""
    if len(hist) < 2:
        return None
    t1, c1 = hist[-1]
    base = None
    for t, c in hist:
        if t1 - t <= span:
            base = (t, c)
            break
    if base is None:
        base = hist[0]
    dt = t1 - base[0]
    if dt <= 0.05:
        return None
    return max(0.0, (c1 - base[1]) / dt)


def live_snapshot(port):
    """取某端口当前的实时速度.

    采样偶尔卡顿 1-2 秒时不把数字打回 0 —— 只有超过 6 秒没采到才算失联.
    """
    with _live_lock:
        item = dict(_live.get(port) or {})
    if not item:
        return {"tps": 0.0, "prompt_tps": 0.0, "stage": "unknown", "age": None,
                "has_metrics": False, "busy": False}
    age = time.time() - (item.get("ts") or 0)
    pre_age = time.time() - (item.get("prefill_ts") or 0)
    tps = float(item.get("tps") or 0.0)
    stage = item.get("stage") or "idle"
    if age > 6.0:
        tps, stage = 0.0, "stale"
    return {
        "tps": round(max(0.0, tps), 2),
        "prompt_tps": (round(max(0.0, float(item.get("prompt_tps") or 0.0)), 1)
                       if pre_age <= _PREFILL_FRESH else 0.0),
        "stage": stage,
        "age": round(age, 1),
        "has_metrics": bool(item.get("has_metrics")),
        "busy": bool(item.get("busy")),
    }


_GPU_NAMES_CACHE = {"time": 0.0, "data": {}}


def _gpu_names():
    """显卡名缓存 30 秒: 采样线程每秒跑一轮, 不能每秒都去 spawn 一次 nvidia-smi."""
    now = time.monotonic()
    if now - _GPU_NAMES_CACHE["time"] >= 30.0:
        try:
            gpus, _err = query_gpus()
            _GPU_NAMES_CACHE["data"] = {g.get("index"): g.get("name") for g in (gpus or [])}
            _GPU_NAMES_CACHE["time"] = now
        except Exception:
            pass
    return dict(_GPU_NAMES_CACHE["data"])


def _sample_one(srv):
    """采一个服务: 读 /metrics + /slots → 记账 + 算实时速度。每 0.5 秒一轮。"""
    port = srv["port"]
    base_url = "http://127.0.0.1:%d" % port
    now = time.monotonic()
    inst = _inst_of(srv)

    _, metrics_text = fetch_text(base_url + "/metrics", timeout=0.8)
    metrics = parse_metrics(metrics_text) if metrics_text else {}
    has_metrics = bool(metrics)

    pred_total = metric_get(metrics, "llamacpp:tokens_predicted_total",
                            "llamacpp:tokens_predicted")
    prompt_total = metric_get(metrics, "llamacpp:prompt_tokens_total",
                              "llamacpp:prompt_tokens_processed_total")
    cached_total = metric_get(metrics, "llamacpp:prompt_tokens_cached_total",
                              "llamacpp:tokens_cached_total")
    prompt_seconds = metric_get(metrics, "llamacpp:prompt_seconds_total")

    if not has_metrics and port not in _no_metrics_warned:
        _no_metrics_warned.add(port)
        tlog("[统计] 端口 %s 没开 --metrics: 当日总量改按 /slots 累积 "
             "(每个请求末尾最多漏 %.1f 秒生成量), 想更精确就给 llama-server 加 --metrics"
             % (port, _SAMPLE_INTERVAL), "33")

    _, slots_raw = fetch_json(base_url + "/slots", timeout=0.8)
    slots = slots_from_payload(slots_raw)

    with _live_lock:
        prev = dict(_live.get(port) or {})
    prev_state = prev.get("slot_state") or {}
    prev_ts = prev.get("sample_ts")
    dt = (now - prev_ts) if prev_ts else None
    if dt is not None and dt <= 0.02:
        dt = None

    # ---- 累计量: 只增不减, 换任务/重启才会重置 ----
    if prev:
        cum = dict(prev.get("cum") or {"pred": 0.0, "prompt": 0.0, "cached": 0.0})
        dec_hist = prev.get("dec_hist") or collections.deque(maxlen=_HIST_LEN)
    else:
        cum = {"pred": 0.0, "prompt": 0.0, "cached": 0.0}
        dec_hist = collections.deque(maxlen=_HIST_LEN)
        # 面板刚起来: 先把「上一次已知的预填充速度」接上, 别让那一格空着
        try:
            seed_svc = (engine.services or {}).get(str(port)) or {}
            seeded = float(seed_svc.get("prompt_tps") or 0.0)
            if seeded <= 0 and has_metrics and prompt_total and prompt_seconds:
                if float(prompt_seconds) > 0:
                    seeded = float(prompt_total) / float(prompt_seconds)
            if seeded > 0:
                prev["prompt_tps"] = seeded
                prev["prefill_ts"] = time.time()
        except Exception:
            pass
        if not has_metrics:
            # 面板重启: 接着账本里上次的基线累加, 不从头再来
            try:
                svc = (engine.services or {}).get(str(port)) or {}
                if svc.get("inst") == inst:
                    b = svc.get("base") or {}
                    for key in cum:
                        cum[key] = float(b.get(key) or 0.0)
            except Exception:
                pass
    if prev and prev.get("cum_inst") and prev.get("cum_inst") != inst:
        # 服务重启了: 服务端计数从 0 开始, 我们的累计也跟着归零
        cum = {"pred": 0.0, "prompt": 0.0, "cached": 0.0}
        dec_hist = collections.deque(maxlen=_HIST_LEN)

    views = {}
    state = {}
    busy = False
    req_events = 0
    inflight = 0.0
    add = {"pred": 0.0, "prompt": 0.0, "cached": 0.0}

    for slot in slots:
        sid = slot.get("id")
        if sid is None:
            continue
        try:
            sid = int(sid)
        except (TypeError, ValueError):
            continue
        v = _slot_view(slot)
        views[sid] = v
        state[sid] = (v["task"], v["dec"], v["prompt_proc"], v["prompt_cached"])
        if v["processing"]:
            busy = True
            inflight += v["dec"]
        old = prev_state.get(sid)
        if old is None:
            # 第一次看到这个 slot: 已经产出的部分整份补进来, 之后只算增量
            add["pred"] += v["dec"]
            add["prompt"] += v["prompt_proc"]
            add["cached"] += v["prompt_cached"]
            if v["processing"]:
                req_events += 1
            continue
        old = list(old) + [0.0, 0.0, 0.0]
        old_task = old[0]
        old_dec = float(old[1] or 0.0)
        old_pp = float(old[2] or 0.0)
        old_pc = float(old[3] or 0.0)
        if v["task"] is not None and old_task is not None and v["task"] != old_task:
            # 换了任务 = 新请求 (旧请求的尾巴在上一次采样里已经算过)
            add["pred"] += v["dec"]
            add["prompt"] += v["prompt_proc"]
            add["cached"] += v["prompt_cached"]
            req_events += 1
        else:
            if v["dec"] > old_dec:
                add["pred"] += v["dec"] - old_dec
            if v["prompt_proc"] > old_pp:
                add["prompt"] += v["prompt_proc"] - old_pp
            if v["prompt_cached"] > old_pc:
                add["cached"] += v["prompt_cached"] - old_pc

    cum = {
        "pred": float(cum.get("pred") or 0.0) + add["pred"],
        "prompt": float(cum.get("prompt") or 0.0) + add["prompt"],
        "cached": float(cum.get("cached") or 0.0) + add["cached"],
    }
    dec_hist.append((now, cum["pred"]))
    while len(dec_hist) > 2 and now - dec_hist[0][0] > _SPEED_SPAN * 2:
        dec_hist.popleft()
    rate = _rate_in_window(dec_hist, now)
    last_tps = float(prev.get("tps") or 0.0)
    if rate is None:
        tps = last_tps if busy else 0.0
    else:
        tps = rate

    # ---- 预填充速度 ----
    prompt_tps = float(prev.get("prompt_tps") or 0.0)
    prefill_ts = float(prev.get("prefill_ts") or 0.0)
    pre_start = dict(prev.get("pre_start") or {})
    pre_hist = dict(prev.get("pre_hist") or {})
    if has_metrics:
        prev_pt = prev.get("prompt_total")
        prev_ps = prev.get("prompt_seconds")
        if (prompt_total is not None and prev_pt is not None
                and prompt_seconds is not None and prev_ps is not None):
            dp = float(prompt_total) - float(prev_pt)
            ds = float(prompt_seconds) - float(prev_ps)
            if dp > 0 and ds > 0.001:
                prompt_tps = dp / ds
                prefill_ts = time.time()
    else:
        # 没开 --metrics 的服务 (本机 5090 就是), 预填充速度只能靠 /slots:
        # 预填充期间 n_prompt_tokens_processed 每 0.5 秒都在涨, 直接按「增量 / 耗时」
        # 实时算 —— 不用等第一个 token 出现, 也不会被首个 token 的等待时间拖低。
        for sid, v in views.items():
            if not v["processing"] or v["dec"] > 0.0:
                pre_hist.pop(sid, None)
                pre_start.pop(sid, None)
                continue
            dq = pre_hist.get(sid)
            if dq is None:
                dq = pre_hist[sid] = collections.deque(maxlen=12)
            if dq and v["prompt_proc"] < dq[-1][1]:
                dq.clear()        # 换任务 / 计数回退
            dq.append((now, float(v["prompt_proc"])))
            while len(dq) > 2 and now - dq[0][0] > 3.0:
                dq.popleft()
            if len(dq) >= 2:
                t0, c0 = dq[0]
                t1, c1 = dq[-1]
                span = t1 - t0
                if span >= 0.3 and c1 > c0:
                    prompt_tps = (c1 - c0) / span
                    prefill_ts = time.time()

    if tps > 0.5:
        stage = "decode"
    elif busy:
        stage = "prefill"
    else:
        stage = "idle"

    gpu_ids = server_gpus(srv)
    if has_metrics:
        counters = {"pred": pred_total, "prompt": prompt_total, "cached": cached_total}
    else:
        # 没有 --metrics: 用 /slots 累积出来的「伪计数器」照常记账
        counters = {"pred": cum["pred"], "prompt": cum["prompt"], "cached": cum["cached"]}
    try:
        engine.observe(port, gpu_ids, counters,
                       gpu_names=_gpu_names(),
                       inst=inst,
                       started_today=_started_today(srv.get("started")),
                       req_events=req_events,
                       started=srv.get("started") or "")
    except Exception as exc:
        tlog("[统计] 端口 %s 记账失败: %s" % (port, exc), "31")
    try:
        engine.sample(port, gpu_ids, tps=tps, generating=tps > 0.5,
                      dt=(dt or _SAMPLE_INTERVAL))
        engine.set_inflight(port, gpu_ids, inflight)
        if prompt_tps > 0:
            # 记住最近一次预填充速度, 面板重启后还能接上
            svc = engine.services.get(str(port))
            if isinstance(svc, dict):
                svc["prompt_tps"] = round(float(prompt_tps), 1)
    except Exception as exc:
        tlog("[统计] 端口 %s 采样写入失败: %s" % (port, exc), "31")

    with _live_lock:
        _live[port] = {
            "tps": round(max(0.0, tps), 2),
            "prompt_tps": round(max(0.0, prompt_tps), 1),
            "stage": stage, "ts": time.time(), "prefill_ts": prefill_ts,
            "slot_state": state, "sample_ts": now,
            "prompt_total": prompt_total, "prompt_seconds": prompt_seconds,
            "alive": True, "has_metrics": has_metrics, "busy": busy,
            "cum": cum, "cum_inst": inst,
            "dec_hist": dec_hist, "pre_start": pre_start, "pre_hist": pre_hist,
        }


def _started_today(started):
    """服务实例是不是今天(北京时间)启动的; 拿不到启动时间返回 None."""
    if not started:
        return None
    text = str(started).strip()
    if len(text) >= 10 and text[4] == "-":
        return text[:10] == _bj_key()
    return None


def _sampler_loop():
    """后台采样线程, 与浏览器是否打开无关。

    为什么不是一律 0.5 秒:
      * 有 --metrics 的服务, 累计值由服务端计数器给, 采样慢一点也不会漏;
      * 没 --metrics 的服务只能靠 /slots 的 n_decoded 增量估算, 而任务一结束
        这个数就清零 —— 采样间隔越粗, 短请求漏得越多 (实测 0.5s 采 15 token
        的请求会漏掉 3 个)。所以这类端口用 0.1 秒密集采样。
    """
    last_list = 0.0
    servers = []
    next_due = {}          # port -> 下次允许采样的时刻
    while not _sampler_stop.is_set():
        tick = time.monotonic()
        if tick - last_list >= 15.0:
            last_list = tick
            try:
                servers, _src = _get_servers()
            except Exception:
                servers = []
        for srv in list(servers):
            port = srv.get("port")
            if tick < next_due.get(port, 0.0):
                continue
            try:
                _sample_one(srv)
            except Exception as exc:
                tlog("[采样] 端口 %s 异常: %s" % (port, exc), "33")
            with _live_lock:
                info = dict(_live.get(port) or {})
            if info.get("has_metrics"):
                # 服务端计数器兜底, 不必密
                gap = _SAMPLE_INTERVAL
            elif info.get("stage") in ("decode", "prefill"):
                # 无计数器 + 正在出 token: 这是唯一能抓到 n_decoded 的窗口, 顶格采
                gap = _HOT_INTERVAL
            else:
                gap = _FAST_INTERVAL
            next_due[port] = tick + gap
        # 已经不在列表里的服务: 速度归零
        live_ports = [s["port"] for s in servers]
        with _live_lock:
            for port in list(_live.keys()):
                if port not in live_ports:
                    _live[port].update(tps=0.0, prompt_tps=0.0, stage="offline", alive=False)
        for port in list(next_due.keys()):
            if port not in live_ports:
                next_due.pop(port, None)
        used = time.monotonic() - tick
        _sampler_stop.wait(max(0.03, _TICK - used))


def start_sampler():
    global _sampler_thread
    if _sampler_thread and _sampler_thread.is_alive():
        return _sampler_thread
    _sampler_stop.clear()
    _sampler_thread = threading.Thread(target=_sampler_loop, name="stats-sampler", daemon=True)
    _sampler_thread.start()
    tlog("统计采样线程已启动 · 有 --metrics 的 0.5s/轮, 无 --metrics 的 0.1s/轮", "36")
    return _sampler_thread
    _sampler_stop.clear()
    _sampler_thread = threading.Thread(target=_sampler_loop, name="stats-sampler", daemon=True)
    _sampler_thread.start()
    tlog("统计采样线程已启动 · 每 %.0f 秒读一次 llama-server /metrics + /slots" % _SAMPLE_INTERVAL, "36")
    return _sampler_thread


def flush_stats():
    """退出前把账本落盘."""
    try:
        engine.save(force=True)
    except Exception:
        pass


# ---- 兼容旧调用的占位 (V1.2 的 token_persist 已废弃, 不再读写) ----
_persist_data = {}


def _save_persist(_data=None):
    flush_stats()

_gpu_cache = {"time": 0.0, "data": None}
_sys_cache = {"time": 0.0, "data": None}  # CPU/内存缓存
# CPU% 需要一个时间基线: 保存上一轮 GetSystemTimes 的三个累计值
_cpu_prev = None
_cpu_prev_lock = threading.Lock()

# 本机探测必须绕过系统代理: 机器上开了 v2ray/clash (127.0.0.1:10808) 时,
# urllib 默认会把 http://127.0.0.1:8083 也交给代理, 端口没起就会每个请求
# 卡满超时, 一次轮询要 9 秒, 面板看起来像卡死.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# ============================ 终端滚动日志 ============================
# 终端是常驻窗口: 启动信息只打印一次, 之后的变化 (服务上线/下线/状态切换/心跳)
# 全部以带时间戳的滚动日志形式输出, 保证终端与面板 UI 同步.
_print_lock = threading.Lock()

def tlog(msg, color=""):
    """线程安全的终端日志: [HH:MM:SS] + 可选 ANSI 颜色. 打印失败(管道关闭等)不崩."""
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    if color and os.name == "nt":
        line = "\x1b[%sm%s\x1b[0m" % (color, line)
    with _print_lock:
        try:
            print(line, flush=True)
        except Exception:
            # 控制台代码页装不下的字符 (GBK 控制台里的部分符号) 会让 print 直接抛错,
            # 旧实现 except 一吞, 整行日志就凭空消失了. 这里退化成可编码的近似文本再打一次.
            try:
                enc = getattr(sys.stdout, "encoding", None) or "utf-8"
                print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
            except Exception:
                pass

_STATUS_ZH = {"online": "服务中", "loading": "加载中", "offline": "离线", "error": "错误"}

_srv_watch = {"prev": None, "src": None, "lock": threading.Lock()}

def watch_server_changes(servers, source="discover"):
    """
    与上一轮的服务列表对比, 端口出现/消失/状态变化时各打一行日志.
    source: discover=动态发现 / fallback=没探到进程, 正在显示默认端口.
    """
    cur = {s["port"]: (s.get("label") or "?", s.get("model") or "?", s.get("status"))
           for s in servers}
    with _srv_watch["lock"]:
        prev, prev_src = _srv_watch["prev"], _srv_watch["src"]
        _srv_watch["prev"], _srv_watch["src"] = cur, source
    if prev is None:
        if source == "fallback" and cur:
            tlog("未检测到 llama-server 进程 → 暂用默认端口: %s (服务启动后自动恢复)"
                 % ", ".join(str(p) for p in sorted(cur)), "33")
        elif cur:
            tlog("当前监控 %d 个服务: %s (动态发现, 之后变化会自动记录)"
                 % (len(cur), ", ".join("端口%d %s" % (p, v[0]) for p, v in sorted(cur.items()))),
                 "36")
        return
    if prev_src != source:
        if source == "fallback":
            tlog("未检测到 llama-server 进程 → 暂用默认端口: %s"
                 % ", ".join(str(p) for p in sorted(cur)), "33")
        elif cur:
            tlog("动态发现恢复: %s"
                 % ", ".join("端口%d %s" % (p, v[0]) for p, v in sorted(cur.items())), "36")
    for port in sorted(cur):
        label, model, st = cur[port]
        if port in prev:
            if prev[port][2] != st:
                tlog("端口 %d 状态变化: %s → %s"
                     % (port, _STATUS_ZH.get(prev[port][2], prev[port][2]),
                        _STATUS_ZH.get(st, st)), "33")
        else:
            tlog("服务上线: 端口 %d · %s · %s" % (port, label, model), "32")
    for port in sorted(prev):
        if port not in cur:
            tlog("服务下线: 端口 %d · %s · %s" % (port, prev[port][0], prev[port][1]), "31")

_heartbeat_last = [0.0]

def maybe_heartbeat(gpus, servers):
    """每 60 秒打一行汇总, 让常驻终端保持滚动, 也方便确认进程还活着."""
    now = time.monotonic()
    if now - _heartbeat_last[0] < 60:
        return
    _heartbeat_last[0] = now
    online = sum(1 for s in servers if s.get("status") == "online")
    max_t = max([g.get("temp_c") or 0 for g in gpus], default=0)
    pwr = sum(g.get("power_w") or 0 for g in gpus)
    tlog("心跳: %d 张卡 · 服务在线 %d/%d · 合计功耗 %.0fW · 最高温 %.0f°C"
         % (len(gpus), online, len(servers), pwr, max_t), "90")


# ============================ 终端轻量心跳 ============================
# 终端是安静保活窗口，不负责实时刷新（面板已负责）。
# 每 30 秒打印一行轻量心跳，服务上下线由面板轮询自动驱动日志。
# 这样终端几乎零开销，不糊满窗口。
_term_hb_counter = [0]


def terminal_heartbeat():
    """
    轻量级终端心跳：主循环每隔一段时间调用一次。
    每 30 次调用打印一行摘要：温度 / 功耗 / 服务数 / CPU / 内存。
    不判断变化、不刷屏，面板负责实时展示。
    """
    _term_hb_counter[0] += 1
    counter = _term_hb_counter[0]

    # 每 30 次调用打印一行（对应约 30 秒，主循环 sleep 1s）
    if counter % 30 != 0:
        return

    try:
        data = build_status()
    except Exception:
        return

    gpus = data.get("gpus") or []
    servers = data.get("servers") or []
    cpu_pct = data.get("cpu_pct")
    mem_used = data.get("mem_used_gb")
    mem_total = data.get("mem_total_gb")

    online = sum(1 for s in servers if s.get("status") == "online")
    max_temp = max([g.get("temp_c") or 0 for g in gpus], default=None)
    sum_power = sum(g.get("power_w") or 0 for g in gpus)

    parts = ["%s" % time.strftime("%H:%M:%S")]
    if max_temp is not None:
        parts.append("%.0f°C" % max_temp)
    else:
        parts.append("--°C")
    if sum_power > 0:
        parts.append("%.0fW" % sum_power)
    else:
        parts.append("--W")
    if servers:
        parts.append("服务 %d/%d" % (online, len(servers)))
    else:
        parts.append("无服务")
    if cpu_pct is not None and cpu_pct > 0:
        parts.append("CPU%.0f%%" % cpu_pct)
    if mem_used and mem_total and mem_total > 0:
        parts.append("RAM%.0f/%.0fG" % (mem_used, mem_total))

    tlog("  ".join(parts), "90")


def _smi_stdout(exe, args):
    """跑一次 nvidia-smi, 成功返回 stdout, 失败/超时返回空串, 绝不抛异常."""
    try:
        r = subprocess.run([exe] + args, capture_output=True, text=True,
                           timeout=5, errors="replace")
    except Exception:
        return ""
    return r.stdout if r.returncode == 0 else ""


def _csv_rows(text):
    """把 nvidia-smi 的 csv,noheader 输出切成 [[列, ...], ...]."""
    rows = []
    for row in csv.reader(io.StringIO(text)):
        cells = [c.strip() for c in row]
        if cells and any(cells):
            rows.append(cells)
    return rows


def _gpu_label(gpu_ids, gpu_names):
    """
    生成 "GPU0 · 卡名" 形式的标签; 一个进程吃多卡时写 "GPU0+GPU1 · 卡名 ×2".
    前端拿 '·' 后面的部分当卡片别名, 所以这里保持同一种格式.
    """
    tag = "+".join("GPU%d" % g for g in gpu_ids)
    names = []
    for g in gpu_ids:
        nm = gpu_names.get(g)
        if nm and nm not in names:
            names.append(nm)
    if not names:
        return tag
    if len(gpu_ids) == 1:
        return "%s · %s" % (tag, names[0])
    suffix = ("%s ×%d" % (names[0], len(gpu_ids))) if len(names) == 1 else " + ".join(names)
    return "%s · %s" % (tag, suffix)


# 量化标识: Q4_K_M / Q8_0 / IQ4_XS / BF16 / F16 ...
_QUANT_RE = re.compile(r"(IQ\d+[A-Z0-9_]*|[QF]\d+[A-Z0-9_]*|BF16|FP16)", re.IGNORECASE)


def _model_display_name(model_path):
    """把模型路径转成展示名: 取文件名并去掉 .gguf 后缀, 拿不到返回 None."""
    if not model_path:
        return None
    base = os.path.basename(str(model_path).replace("\\", "/"))
    if base.lower().endswith(".gguf"):
        base = base[:-5]
    return base or None


def _quant_from_name(name):
    """从模型名里抽量化标识 (量化通常写在文件名最后), 抽不到返回 None, 不编数字."""
    if not name:
        return None
    found = _QUANT_RE.findall(str(name))
    return found[-1].upper() if found else None


def query_pid_gpu_map():
    """
    建立「进程 PID -> 它占用的 GPU 索引列表」映射 (nvidia-smi 口径).

    注意: Windows WDDM 下 nvidia-smi 会把一个进程同时列在多张卡上
    (实测两个 llama-server 都被列到 GPU0+GPU1), 所以这只是兜底方案,
    优先用 query_llama_cli_services() 读 llama-server 自己的启动参数.

    依次尝试:
      1) compute-apps 的 gpu_uuid -> query-gpu 的 index
      2) compute-apps 的 gpu_index (个别驱动版本直接给序号)
      3) nvidia-smi pmon
    一个进程占多卡时会返回多个索引 (已升序去重).

    返回: (dict[int, list[int]], 命中的方法名或 None)
    """
    exe = find_nvidia_smi()
    if not exe:
        return {}, None

    # --- uuid -> index (query-gpu) ---
    uuid_to_index = {}
    for cols in _csv_rows(_smi_stdout(
            exe, ["--query-gpu=index,uuid", "--format=csv,noheader,nounits"])):
        if len(cols) < 2:
            continue
        idx = _num(cols[0])
        uuid = cols[1]
        if idx is None or not uuid or uuid.upper().startswith("N/A"):
            continue
        uuid_to_index[uuid] = int(idx)

    def _from_compute_apps(fields, by_uuid):
        found = {}
        for cols in _csv_rows(_smi_stdout(
                exe, ["--query-compute-apps=" + fields,
                      "--format=csv,noheader,nounits"])):
            if len(cols) < 2:
                continue
            pid = _num(cols[0])
            if pid is None:
                continue
            if by_uuid:
                gpu = uuid_to_index.get(cols[1])
            else:
                gpu = _num(cols[1])
                gpu = int(gpu) if gpu is not None else None
            if gpu is None:
                continue
            found.setdefault(int(pid), set()).add(gpu)
        return {p: sorted(g) for p, g in found.items()}

    pid_to_gpus = _from_compute_apps("pid,gpu_uuid", True)
    if pid_to_gpus:
        return pid_to_gpus, "compute-apps/gpu_uuid"
    pid_to_gpus = _from_compute_apps("pid,gpu_index", False)
    if pid_to_gpus:
        return pid_to_gpus, "compute-apps/gpu_index"

    # --- 兜底: pmon 每行是 "GPU索引 PID 类型 ..." ---
    found = {}
    for line in _smi_stdout(exe, ["pmon", "-c", "1"]).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        gpu, pid = _num(parts[0]), _num(parts[1])
        if gpu is None or pid is None:
            continue
        found.setdefault(int(pid), set()).add(int(gpu))
    if found:
        return {p: sorted(g) for p, g in found.items()}, "pmon"
    return {}, None


# llama-server 进程列表每隔 10 秒才查一次: 查一次要起一个 PowerShell,
# 每轮轮询都查会把 /api/status 拖慢, 而服务列表本身几乎不变.
_CLI_CACHE_TTL = 10.0
_CLI_CACHE = {"time": 0.0, "data": None}
_CLI_WARN = {"time": 0.0}


def _cli_warn(msg):
    """服务发现的告警每 60 秒最多打一行（这个函数 2 秒重试一次，不节流会刷屏）。"""
    now = time.monotonic()
    if now - _CLI_WARN["time"] >= 60:
        _CLI_WARN["time"] = now
        tlog(msg, "33")


def _cli_value(cmd, *flags):
    """从命令行里取 --flag value / --flag=value 的值 (值可带引号), 取不到返回 None."""
    for flag in flags:
        m = re.search(r"(?:^|\s)" + re.escape(flag) + r"(?:[=\s]+)(\"[^\"]*\"|\S+)", cmd)
        if m:
            return m.group(1).strip('"')
    return None


# ---- 进程环境变量读取 (ctypes 直读 PEB, 只读, 不改别人进程) ----
# 为什么要读它: 这套工作台是用 CUDA_VISIBLE_DEVICES 做「进程级」绑卡的
# (5090 的 bat 里是 0, 5091 的 bat 里是 1), 两个进程的命令行里却都写着 --main-gpu 0,
# 只看命令行就会把 5091 也算到 GPU0 上 —— 这正是 V1.2 上 GPU1 卡片显示「未绑定」的根因。
_env_cache_lock = threading.Lock()
_env_cache = {}   # pid -> (monotonic_time, dict)


def _read_process_env(pid):
    """读另一个进程的环境变量 (Windows: 从 PEB 里的 RTL_USER_PROCESS_PARAMETERS 拿).

    读不到 (权限不足 / 进程已退出 / 非 Windows) 返回 None, 不影响其它流程.
    结果缓存 30 秒, 避免每次服务发现都去读一遍内存.
    """
    if os.name != "nt" or not pid:
        return None
    with _env_cache_lock:
        hit = _env_cache.get(pid)
        if hit and time.monotonic() - hit[0] < 30.0:
            return hit[1]
    env = None
    try:
        import ctypes

        ntdll = ctypes.WinDLL("ntdll")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _PBI(ctypes.Structure):
            _fields_ = [("Reserved1", ctypes.c_void_p),
                        ("PebBaseAddress", ctypes.c_void_p),
                        ("Reserved2", ctypes.c_void_p * 2),
                        ("UniqueProcessId", ctypes.c_void_p),
                        ("Reserved3", ctypes.c_void_p)]

        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_VM_READ = 0x0010
        handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
        if handle:
            try:
                pbi = _PBI()
                status = ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi),
                                                         ctypes.sizeof(pbi), None)
                if status == 0 and pbi.PebBaseAddress:
                    def _read(addr, size):
                        buf = ctypes.create_string_buffer(size)
                        got = ctypes.c_size_t()
                        k32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf, size,
                                              ctypes.byref(got))
                        return buf.raw[:got.value]

                    ptr = _read(pbi.PebBaseAddress + 0x20, 8)      # PEB->ProcessParameters
                    if len(ptr) >= 8:
                        params = int.from_bytes(ptr, "little")
                        raw_ptr = _read(params + 0x80, 8)          # ->Environment
                        if len(raw_ptr) >= 8:
                            env_ptr = int.from_bytes(raw_ptr, "little")
                            raw = b""
                            for off in range(0, 0x40000, 0x1000):  # 分块读, 避免跨页整次失败
                                chunk = _read(env_ptr + off, 0x1000)
                                if not chunk:
                                    break
                                raw += chunk
                                if "\x00\x00" in raw.decode("utf-16-le", "replace"):
                                    break
                            text = raw.decode("utf-16-le", "replace")
                            cut = text.find("\x00\x00")
                            if cut >= 0:
                                text = text[:cut]
                            parsed = {}
                            for item in text.split("\x00"):
                                if "=" in item:
                                    key, _, val = item.partition("=")
                                    parsed[key.upper()] = val
                            env = parsed or None
            finally:
                k32.CloseHandle(handle)
    except Exception:
        env = None
    with _env_cache_lock:
        _env_cache[pid] = (time.monotonic(), env)
    return env


def _parse_visible_devices(value):
    """把 CUDA_VISIBLE_DEVICES 拆成物理卡号列表; 空值返回 None, UUID 形式的位置记 None."""
    if value is None:
        return None
    text = str(value).strip()
    if text == "":
        return []
    out = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            out.append(None)   # GPU UUID / MIG 形式, 本机用不到, 不猜
    return out or None


def _resolve_service_gpus(cmd, pid=None, port=None):
    """定出服务真正跑在哪几张卡上. 返回 (卡号列表, 依据).

    顺序: CUDA_VISIBLE_DEVICES (进程级绑卡, 最准) → tensor-split → main-gpu
          → 端口约定 (这套工作台 5090=GPU0 / 5091=GPU1, 一端口一卡).
    本地卡号一律按 CUDA_VISIBLE_DEVICES 的顺序换算回物理卡号.
    全都拿不到才返回 ([], "unknown") —— 宁可显示「未绑定」, 也不硬塞给 GPU0.
    """
    visible = None
    if pid:
        env = _read_process_env(pid)
        if env:
            visible = _parse_visible_devices(env.get("CUDA_VISIBLE_DEVICES"))

    def to_physical(local_index):
        if not visible:            # 没设或设为空 = 进程能看到全部卡, 本地号即物理号
            return local_index
        if 0 <= local_index < len(visible):
            return visible[local_index]
        return None

    split = _cli_value(cmd, "--tensor-split", "-ts")
    if split:
        locals_ = [i for i, part in enumerate(split.split(",")) if (_num(part) or 0) > 0]
        phys = [p for p in (to_physical(i) for i in locals_) if p is not None]
        if phys:
            return phys, "tensor-split"

    main_gpu = _num(_cli_value(cmd, "--main-gpu", "-mg"))
    if visible is not None:
        if len(visible) == 1 and visible[0] is not None:
            # 只放出一张卡: 不管命令行写 main-gpu 几, 实际就只有这一张
            return [visible[0]], "CUDA_VISIBLE_DEVICES"
        if main_gpu is not None:
            phys = to_physical(int(main_gpu))
            if phys is not None:
                return [phys], "CUDA_VISIBLE_DEVICES+main-gpu"
        if visible and visible[0] is not None:
            return [visible[0]], "CUDA_VISIBLE_DEVICES"

    if main_gpu is not None:
        return [int(main_gpu)], "main-gpu"

    # 最后一道防线: 本工作台的端口与卡一一对应 (5090→GPU0, 5091→GPU1, ...).
    # 进程环境读不到 (权限/重启/换启动方式) 时按这个约定归属,
    # 总比把两个服务都塞进 GPU0 或全部显示「未绑定」强.
    if port is not None and PORT_TO_GPU.get(int(port)) is not None:
        return [PORT_TO_GPU[int(port)]], "port-mapping"
    return [], "unknown"


def query_llama_cli_services():
    """
    读 llama-server 自己的启动参数 + 进程环境变量, 得到「端口 / 卡号 / 模型」的权威对应关系.

    Windows WDDM 下 nvidia-smi 的进程归属不可靠, 而下面这些是确定的:
      --port 5090                          -> 服务端口
      CUDA_VISIBLE_DEVICES=1               -> 进程只能看到物理 GPU1 (真正的绑卡手段)
      --tensor-split 1,0                   -> 只有第 0 张(可见)卡 (值 >0 的位才是真用的卡)
      --main-gpu 1                         -> 没写 tensor-split 时按主卡算
    返回 [{"port","gpus","model_path","alias","pid","started","gpu_source"}, ...]; 拿不到返回 [].
    """
    now = time.monotonic()
    if _CLI_CACHE["data"] is not None and now - _CLI_CACHE["time"] < _CLI_CACHE_TTL:
        return _CLI_CACHE["data"]

    # 关键: 必须把 PowerShell 的输出编码强制成 UTF-8。
    # 默认走 OEM 代码页 (GBK), 而 GBK 里有些汉字的第二字节正好是 0x5C (反斜杠),
    # 一旦按错编码解码, Windows 路径里的 "\\" 就会被吃掉 —— JSON 变成 Invalid \escape,
    # 整个服务发现直接失效, 面板只能退回「WDDM 多卡归属」的兜底(两个服务都算 GPU0+GPU1)。
    script = ("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_Process -Filter \"name='llama-server.exe'\" "
              "| ForEach-Object { $c=$_.CreationDate; "
              "[PSCustomObject]@{ ProcessId=$_.ProcessId; CommandLine=$_.CommandLine; "
              "Started=$(if ($c) { $c.ToString('yyyy-MM-ddTHH:mm:ss') } else { '' }) } } "
              "| ConvertTo-Json -Compress")
    raw = ""
    cli_err = None
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=12,
        )
        if r.returncode == 0:
            raw = r.stdout.strip()
        else:
            cli_err = "powershell 返回码 %d" % r.returncode
    except Exception as exc:
        raw = ""
        cli_err = "%s: %s" % (type(exc).__name__, exc)

    services = []
    if raw:
        try:
            data = json.loads(raw)
        except ValueError as exc:
            data = None
            _cli_warn("[服务发现] 启动参数 JSON 解析失败 (%s), 原始输出开头: %r" % (exc, raw[:160]))
        if isinstance(data, dict):
            data = [data]
        for item in (data or []):
            if not isinstance(item, dict):
                continue
            cmd = item.get("CommandLine") or ""
            if "llama-server" not in cmd:
                continue
            port = _num(_cli_value(cmd, "--port"))
            # 没写 --port 时 llama-server 用默认 8080
            port = int(port) if port else 8080
            pid = item.get("ProcessId")
            gpus, gpu_source = _resolve_service_gpus(cmd, pid, port)

            services.append({
                "port": port,
                "gpus": gpus,
                "gpu_source": gpu_source,
                "pid": pid,
                "started": item.get("Started") or "",
                "model_path": _cli_value(cmd, "--model", "-m"),
                "alias": _cli_value(cmd, "--alias"),
            })

    # 取不到的时候别把空结果缓存 10 秒: 服务刚重启/机器正忙时 PowerShell 会超时,
    # 空结果长时间留存会让面板一直显示 "GPU0 Service" 这种兜底名字和错误的卡归属.
    _CLI_CACHE.update(time=now, data=services)
    if not services:
        _CLI_CACHE["time"] = time.monotonic() - _CLI_CACHE_TTL + 2.0  # 2 秒后再试
        if cli_err or not raw:
            _cli_warn("[服务发现] 读不到 llama-server 启动参数 (%s), 退回 nvidia-smi 归属 —— "
                      "WDDM 下可能把单卡服务列成多卡" % (cli_err or "无输出"))
    return services


def discover_gpu_services():
    """
    动态发现正在服务的 llama-server, 并给出「端口 / 卡号 / 模型」的对应关系。

    探测顺序:
      1. 首选: 读 llama-server 进程自己的 --port / --tensor-split 参数
         (Windows WDDM 下 nvidia-smi 的进程归属不可靠, 会把一个进程同时
          列在多张卡上, 只有它自己的启动参数是可信的)
      2. 兜底: nvidia-smi 的 PID->GPU 映射 与 netstat 的监听端口 取交集
         (适合进程名不是 llama-server.exe 的情况)

    返回: (SERVERS列表, 动态发现标记bool)
    """
    # ---- 1. 首选: 直接读 llama-server 自己的启动参数与进程环境 ----
    cli_services = query_llama_cli_services()
    if cli_services:
        gpus, _ = query_gpus()
        gpu_names = {g.get("index"): g.get("name") for g in gpus}
        servers = []
        for svc in cli_services:
            gpu_ids = svc["gpus"]
            model_name = (svc.get("alias")
                          or _model_display_name(svc.get("model_path"))
                          or ("GPU%d Service" % gpu_ids[0] if gpu_ids else "未绑定服务"))
            servers.append({
                "port": svc["port"],
                "gpu": gpu_ids[0] if gpu_ids else None,
                "gpus": gpu_ids,
                "gpu_source": svc.get("gpu_source") or "unknown",
                "pid": svc.get("pid"),
                "started": svc.get("started") or "",
                "label": (_gpu_label(gpu_ids, gpu_names) if gpu_ids
                          else "%s · 未绑定显卡" % _model_display_name(svc.get("model_path"))),
                "model": model_name,
                "quant": _quant_from_name(model_name) or "dynamic",
                "ctx": 0,
            })
        # 按卡号排, 保证卡片顺序稳定 (顺序与端口大小无关)
        servers.sort(key=lambda s: ((s["gpus"][0] if s["gpus"] else 99), s["port"]))
        return servers, True

    # ---- 2. 兜底: nvidia-smi 的 PID->GPU 映射 ----
    pid_to_gpus, _map_method = query_pid_gpu_map()
    if not pid_to_gpus:
        return [], False
    
    # ---- 3. 获取所有 LISTENING 端口的 PID 映射 ----
    port_to_pid = {}
    try:
        r = subprocess.run(
            ["netstat", "-ano"], capture_output=True, text=True, timeout=5, errors="replace",
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                line = line.strip()
                if "LISTENING" not in line:
                    continue
                parts = line.split()
                if len(parts) < 5:
                    continue
                local_addr = parts[1]
                pid_str = parts[4]
                # 解析端口 (IPv4 / IPv6 格式)
                if ":" in local_addr:
                    port_part = local_addr.rsplit(":", 1)[1]
                else:
                    port_part = local_addr.split(":")[-1]
                try:
                    port = int(port_part)
                    pid = int(pid_str)
                    if port > 0 and port < 65536:
                        port_to_pid[port] = pid
                except ValueError:
                    pass
    except Exception:
        pass
    
    if not port_to_pid:
        return [], False
    
    # ---- 4. 取交集: GPU 进程监听的端口, GPU 归属直接来自 PID 映射 ----
    gpus, _ = query_gpus()
    gpu_names = {g.get("index"): g.get("name") for g in gpus}

    raw_pairs = [(port, list(pid_to_gpus[pid]))
                 for port, pid in sorted(port_to_pid.items()) if pid in pid_to_gpus]

    # WDDM 下 nvidia-smi 常把一个进程同时列在多张卡上 (实测两个 llama-server 都被列成
    # GPU0+GPU1)。若每个服务拿到的卡组完全相同、且服务数不少于卡数, 这就是假象:
    # 按端口顺序一对一分配, 比把每个服务的 token 平摊到两张卡上更贴近实际
    # (平摊会让「日历每卡数字」和「GPU 卡片数字」双双失真)。
    if len(raw_pairs) >= 2:
        gpu_sets = {tuple(g) for _, g in raw_pairs}
        if len(gpu_sets) == 1 and len(next(iter(gpu_sets))) > 1 \
                and len(raw_pairs) >= len(next(iter(gpu_sets))):
            used, resolved = set(), []
            for port, gl in raw_pairs:
                pick = next((g for g in sorted(gl) if g not in used), sorted(gl)[0])
                used.add(pick)
                resolved.append((port, [pick]))
            tlog("nvidia-smi 把多个服务都列在同一组显卡上 (WDDM 常见), 已按端口顺序一对一归属: "
                 + ", ".join("%d->GPU%d" % (p, g[0]) for p, g in resolved), "33")
            raw_pairs = resolved

    if len(raw_pairs) == 1 and len(raw_pairs[0][1]) > 1:
        tlog("[服务发现] 只发现 1 个服务, 却被 nvidia-smi 同时列在多张卡上 —— "
             "无法判定单卡归属, 暂按多卡平分 (端口 %d)" % raw_pairs[0][0], "33")

    servers = []
    for port, gpu_ids in raw_pairs:
        port_pid = port_to_pid.get(port)
        servers.append({
            "port": port,
            "gpu": gpu_ids[0],
            "gpus": gpu_ids,
            "gpu_source": "nvidia-smi",
            "pid": port_pid,
            "started": "",
            "label": _gpu_label(gpu_ids, gpu_names),
            "model": "GPU%d Service" % gpu_ids[0],
            "quant": "dynamic",
            "ctx": 0,
        })
    
    if not servers:
        return [], False
    
    # ---- 5. 排序: 先按最小 GPU 索引, 再按端口, 多卡机器上卡片顺序才稳定 ----
    servers.sort(key=lambda s: (s["gpus"][0], s["port"]))
    
    # ---- 6. 验证: 对每个端口发 /health ----
    valid_servers = []
    for srv in servers:
        try:
            status, data = fetch_json("http://127.0.0.1:%d/health" % srv["port"], timeout=0.5)
            if status == 200 and data:
                valid_servers.append(srv)
        except Exception:
            pass
    
    if valid_servers:
        return valid_servers, True
    return [], False


# ================================================================

# 动态发现 GPU 服务端口 (每轮轮询重新发现, 不再硬编码)
_SERVERS_CACHE = {"time": 0.0, "data": None}
_SERVERS_TTL = 3.0


def _get_servers():
    """获取当前 GPU 服务端口列表. 返回 (列表, 来源): discover=动态发现 / fallback=默认端口.

    3 秒缓存: 状态轮询和统计采样线程都会调这里, 没必要每次都去问系统一次。
    """
    now = time.monotonic()
    cached = _SERVERS_CACHE["data"]
    if cached is not None and now - _SERVERS_CACHE["time"] < _SERVERS_TTL:
        return [dict(s) for s in cached[0]], cached[1]
    servers, _ = discover_gpu_services()
    if servers:
        out = (servers, "discover")
    elif DEFAULT_SERVERS:
        out = (list(DEFAULT_SERVERS), "fallback")
    else:
        out = ([], "discover")
    _SERVERS_CACHE.update(time=now, data=out)
    return [dict(s) for s in out[0]], out[1]


def server_gpus(srv):
    """一个服务占用的 GPU 列表. 支持单卡 "gpu": n 和多卡 "gpus": [n, ...]."""
    gpus = srv.get("gpus")
    if gpus:
        return [int(g) for g in gpus]
    if "gpu" in srv:
        return [int(srv["gpu"])]
    return []


def _num(value):
    """把 nvidia-smi / slot 里的 'N/A' '[Not Supported]' 等转成 None, 其余转 float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    s = str(value).strip()
    if s in ("", "N/A", "[N/A]", "[Not Supported]", "Not Supported"):
        return None
    try:
        f = float(s)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except ValueError:
        return None


def _first(d, keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def slot_predicted_tokens(slot):
    """
    取单个 slot 的「已生成 token 数」(单调递增, 任务结束时归零).

    不同 llama.cpp 分支放的位置不一样, 必须都兼容:
      * 本项目实测的 Qwen3.6 分支 (llama-server 5090/5091):
            {"id":0, "is_processing":true, "next_token":[{"n_decoded":106,...}]}
        注意: 顶层没有 n_decoded, 只有 next_token[0] 里有 —— 旧代码只看顶层,
        所以永远取到 None, 瞬时速度恒为 0, 这就是「速度不显示」的根因.
      * 主分支/其它分支: 顶层 n_decoded / tokens_predicted / n_predicted
    取不到返回 None, 由调用方决定退回 /metrics 口径.
    === Fix 3: 增加 is_processing 校验，防止取到空闲 slot 的残留值 ===
    """
    if not isinstance(slot, dict):
        return None
    # is_processing 校验: 只取正在处理的 slot 的值
    is_proc = slot.get("is_processing")
    state = slot.get("state")
    if is_proc is False and state != "processing":
        return None
    nxt = slot.get("next_token")
    value = None
    if isinstance(nxt, list):
        for item in nxt:
            if isinstance(item, dict):
                value = _num(item.get("n_decoded"))
                if value is not None:
                    break
    elif isinstance(nxt, dict):
        value = _num(nxt.get("n_decoded"))
    if value is None:
        value = _num(_first(slot, ["tokens_predicted", "n_predicted", "n_decoded"]))
    return value


def slots_from_payload(payload):
    """把 /slots 的返回统一成 slot 列表: 兼容 数组 / {"slots":[...]} / 单个 slot 对象."""
    if isinstance(payload, list):
        return [s for s in payload if isinstance(s, dict)]
    if isinstance(payload, dict):
        inner = payload.get("slots")
        if isinstance(inner, list):
            return [s for s in inner if isinstance(s, dict)]
        # 个别分支在 -np 1 时直接返回一个 slot 对象, 没有 slots 键
        if "id" in payload or "n_ctx" in payload or "next_token" in payload:
            return [payload]
    return []


def speed_from_series(key, count, now):
    """
    把本轮 (时间, 累计token) 追加到滑动窗口, 返回窗口内的 tok/s.
    - 窗口内不足 2 个样本 (刚启动 / 刚换任务) → 返回 None, 上层显示 0.0
    - 计数回退 (服务重启 / 任务结束归零) → 清空窗口重新开始, 不给出负数或虚高值

    两个轮询端 (/api/status 与 /api/speed) 共用同一个 key, 因此拿到的是同一个速率.
    """
    if count is None:
        return None
    with _speed_series_lock:
        dq = _speed_series.get(key)
        if dq is None:
            dq = _speed_series[key] = collections.deque(maxlen=64)
        dq.append((now, float(count)))
        # 丢掉窗口外的老样本 (至少保留 2 个, 否则永远算不出速率)
        while len(dq) > 2 and now - dq[0][0] > _SPEED_WINDOW_SECONDS:
            dq.popleft()
        if len(dq) < 2:
            return None
        t0, c0 = dq[0]
        t1, c1 = dq[-1]
        if t1 <= t0:
            return None
        if c1 < c0:
            # 计数回退: 重新建立基线, 本轮不给速度 (下一次采样即可恢复)
            dq.clear()
            dq.append((t1, c1))
            return None
        return (c1 - c0) / (t1 - t0)


def find_nvidia_smi():
    path = shutil.which("nvidia-smi")
    if path:
        return path
    # Windows 默认安装位置 (PATH 里没有时用它)
    cand = r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"
    if os.path.exists(cand):
        return cand
    return None


_GPU_LAST_GOOD = {"list": [], "time": 0.0}


# ==================== 直接调用 nvml.dll（首选数据源） ====================
# 为什么不直接跑 nvidia-smi: 本机实测 nvidia-smi.exe 自己会报
#   "Failed to initialize NVML: Unknown Error"
# 但底层 nvml.dll 完全正常 (nvmlInit_v2 返回 0、能枚举到 2 张卡)。
# 也就是说坏的是那个命令行工具, 不是驱动。绕过它直接用库:
#   * 读数完整 (温度/功耗/风扇/频率/显存/利用率/pstate 全部 rc=0)
#   * 快得多 (ctypes 调用 ~1ms, 起 nvidia-smi 进程要 100~300ms)
_nvml_lock = threading.Lock()
_NVML_STATE = {"lib": None, "tried_at": 0.0}


class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong),
                ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint),
                ("memory", ctypes.c_uint)]


def _nvml_lib():
    """拿到已初始化的 nvml 库; 初始化失败返回 None, 30 秒后才重试."""
    now = time.time()
    with _nvml_lock:
        if _NVML_STATE.get("lib") is not None:
            return _NVML_STATE["lib"]
        if now - (_NVML_STATE.get("tried_at") or 0.0) < 30.0:
            return None
        _NVML_STATE["tried_at"] = now
        lib = None
        try:
            cand = ctypes.WinDLL("nvml.dll")
            if cand.nvmlInit_v2() == 0:
                lib = cand
        except Exception:
            lib = None
        _NVML_STATE["lib"] = lib
        return lib


def _nvml_u32(fn, handle, *extra):
    """调一个「输出到 unsigned int」的 NVML 接口, 成功返回值, 失败 None."""
    try:
        out = ctypes.c_uint(0)
        rc = fn(handle, *extra, ctypes.byref(out))
        if rc == 0:
            return float(out.value)
    except Exception:
        pass
    return None


def _nvml_query_gpus():
    """用 nvml.dll 读全部显卡读数; 拿不到返回 None (交给 nvidia-smi / WMI 兜底)."""
    lib = _nvml_lib()
    if lib is None:
        return None
    try:
        count = ctypes.c_uint(0)
        if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0:
            return None
        out = []
        for i in range(int(count.value)):
            handle = ctypes.c_void_p()
            if lib.nvmlDeviceGetHandleByIndex_v2(ctypes.c_uint(i), ctypes.byref(handle)) != 0:
                continue
            name_buf = ctypes.create_string_buffer(96)
            name = "NVIDIA GPU %d" % i
            try:
                if lib.nvmlDeviceGetName(handle, name_buf, 96) == 0:
                    name = name_buf.value.decode("utf-8", "replace")
            except Exception:
                pass

            temp_c = _nvml_u32(lib.nvmlDeviceGetTemperature, handle, ctypes.c_uint(0))
            power_mw = _nvml_u32(lib.nvmlDeviceGetPowerUsage, handle)
            limit_mw = _nvml_u32(lib.nvmlDeviceGetEnforcedPowerLimit, handle)
            if limit_mw is None:
                limit_mw = _nvml_u32(lib.nvmlDeviceGetPowerManagementLimit, handle)
            fan_pct = _nvml_u32(lib.nvmlDeviceGetFanSpeed, handle)
            clk_sm = _nvml_u32(lib.nvmlDeviceGetClockInfo, handle, ctypes.c_uint(1))
            clk_mem = _nvml_u32(lib.nvmlDeviceGetClockInfo, handle, ctypes.c_uint(2))
            pstate = _nvml_u32(lib.nvmlDeviceGetPerformanceState, handle)

            mem_used = mem_total = None
            try:
                mi = _NvmlMemory()
                if lib.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mi)) == 0:
                    mem_used = mi.used / (1024.0 * 1024.0)
                    mem_total = mi.total / (1024.0 * 1024.0)
            except Exception:
                pass

            util_gpu = util_mem = None
            try:
                ut = _NvmlUtil()
                if lib.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(ut)) == 0:
                    util_gpu = float(ut.gpu)
                    util_mem = float(ut.memory)
            except Exception:
                pass

            power_w = round(power_mw / 1000.0, 1) if power_mw is not None else None
            limit_w = round(limit_mw / 1000.0, 1) if limit_mw is not None else None
            out.append({
                "index": i,
                "name": name,
                "temp_c": temp_c,
                "fan_pct": fan_pct,
                "power_w": power_w,
                "power_limit_w": limit_w,
                "power_pct": (round(power_w / limit_w * 100, 1)
                              if power_w is not None and limit_w else None),
                "util_gpu_pct": util_gpu,
                "util_mem_pct": util_mem,
                "mem_used_mib": round(mem_used, 1) if mem_used is not None else None,
                "mem_total_mib": round(mem_total, 1) if mem_total is not None else None,
                "mem_pct": (round(mem_used / mem_total * 100, 1)
                            if mem_used is not None and mem_total else None),
                "clock_sm_mhz": clk_sm,
                "clock_mem_mhz": clk_mem,
                "pstate": ("P%d" % int(pstate)) if pstate is not None else "",
            })
        return out or None
    except Exception:
        return None



# NVML 罢工时用 Windows 自己的 GPU 性能计数器补显存 (WDDM 级, 不经过 nvidia-smi)
# 关键点: GPUProcessMemory 的实例名带 pid + luid, 能把「哪个 llama-server 在哪张卡」
# 对上; GPUAdapterMemory 的 luid 给出整卡显存占用。两者都只走 WMI, NVML 挂了也能用。
_WMI_MEM_CACHE = {"time": 0.0, "data": None}


def _wmi_gpu_mem():
    """返回 (adapter: {luid: bytes}, proc: {pid: luid})；失败返回 ({}, {})。缓存 5 秒。"""
    now = time.time()
    if _WMI_MEM_CACHE["data"] is not None and now - _WMI_MEM_CACHE["time"] < 5.0:
        return _WMI_MEM_CACHE["data"]
    empty = ({}, {})
    if os.name != "nt":
        _WMI_MEM_CACHE.update(time=now, data=empty)
        return empty
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "$a = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "[pscustomobject]@{ k = $_.Name; v = [double]$_.DedicatedUsage } }; "
        "$p = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "[pscustomobject]@{ k = $_.Name; v = [double]$_.DedicatedUsage } }; "
        "@{ adapter = @($a); proc = @($p) } | ConvertTo-Json -Compress -Depth 4"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, text=True, timeout=8, errors="replace",
        )
        if r.returncode != 0 or not r.stdout.strip():
            raise RuntimeError(r.stderr.strip()[:120] or "no output")
        raw = json.loads(r.stdout)
    except Exception:
        _WMI_MEM_CACHE.update(time=now, data=empty)
        return empty

    def _rows(obj):
        if obj is None:
            return []
        if isinstance(obj, dict):
            return [obj]
        return [x for x in obj if isinstance(x, dict)]

    adapter = {}
    for row in _rows(raw.get("adapter")):
        k, v = row.get("k"), row.get("v")
        if isinstance(k, str) and isinstance(v, (int, float)):
            adapter[k] = float(v)
    # 注意: 同一个进程在 WMI 里可能有多条记录 (WDDM 会把跨适配器的用量分开报),
    # 必须「每 pid 只保留显存最大的那条」—— 否则一条 0 字节的记录会把 25GB 的主记录覆盖掉,
    # 结果两张卡显示成同一个数。
    proc_best = {}      # pid -> (bytes, luid)
    for row in _rows(raw.get("proc")):
        name, v = row.get("k"), row.get("v")
        if not isinstance(name, str) or not isinstance(v, (int, float)) or v <= 0:
            continue
        # 实例名实测形如: pid_44648_luid_0x00000000_0x00014F86_phys_0
        # (有的分支后面还会多挂 _0_0, 所以不锚定结尾, 只精确取 luid 这一段)
        mm = re.search(r"pid_(\d+)_(luid_0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+_phys_\d+)", name)
        if not mm:
            mm = re.match(r"pid_(\d+)_(luid_.*)$", name)
        if not mm:
            continue
        pid = int(mm.group(1))
        luid = mm.group(2)
        if float(v) > proc_best.get(pid, (0.0, None))[0]:
            proc_best[pid] = (float(v), luid)
    proc = {pid: luid for pid, (_bytes, luid) in proc_best.items()}
    out = (adapter, proc)
    _WMI_MEM_CACHE.update(time=now, data=out)
    return out


def _mem_by_gpu_from_wmi():
    """{gpu_index: used MiB} —— 通过 llama-server 的 pid 找到它所在卡的 luid。

    只做只读查询; 拿不到就返回空 dict, 调用方保持 -- 不编数。
    """
    adapter, proc = _wmi_gpu_mem()
    if not adapter or not proc:
        return {}
    # 端口的 pid -> GPU 索引
    pid_to_gpu = {}
    try:
        for srv in (query_llama_cli_services() or []):
            pid = srv.get("pid")
            gpus = server_gpus(srv)
            if pid and gpus:
                pid_to_gpu[int(pid)] = int(gpus[0])
    except Exception:
        pid_to_gpu = {}
    if not pid_to_gpu:
        # 退回: 找占用最大的两个进程 (35B 模型吃 25GB+, 别的进程只有几百 MB)
        big = sorted(proc.items(), key=lambda kv: adapter.get(kv[1], 0.0), reverse=True)[:2]
        pids = [p for p, _ in big]
        for i, pid in enumerate(pids):
            pid_to_gpu[pid] = i
    out = {}
    for pid, gi in pid_to_gpu.items():
        luid = proc.get(pid)
        if not luid:
            continue
        total = adapter.get(luid)
        if total is None:
            # WMI 的 luid 写法可能多一段后缀, 做个前缀匹配
            for k, v in adapter.items():
                if k.startswith(luid) or luid.startswith(k):
                    total = v
                    break
        if total and total > 0:
            out[gi] = round(total / (1024.0 * 1024.0), 1)
    return out





def _remember_gpus(gpus):
    """记住最近一次成功读到的显卡 (名字/型号/总显存), 用于 NVML 罢工时占位."""
    if not gpus:
        return
    slim = []
    for g in gpus:
        slim.append({
            "index": g.get("index"),
            "name": g.get("name"),
            "mem_total_mib": g.get("mem_total_mib"),
        })
    _GPU_LAST_GOOD["list"] = slim
    _GPU_LAST_GOOD["time"] = time.time()
    try:
        engine.gpu_hw = {str(x["index"]): x for x in slim if x.get("index") is not None}
    except Exception:
        pass


def _stale_gpus():
    """nvidia-smi 读不到时, 用记住的显卡信息生成『占位卡』.

    目的: 版面还是原来那两张卡 (V1.2 的设计一张都不少),
    只是硬件读数显示 --, 当天 token 仍按卡统计 —— 不会因为驱动抽风就少一块.
    """
    hw = {str(x.get("index")): x for x in _GPU_LAST_GOOD["list"] if x.get("index") is not None}
    if not hw:
        try:
            hw = dict(getattr(engine, "gpu_hw", None) or {})
        except Exception:
            hw = {}
    if not hw:
        names = {}
        try:
            for day in (engine.days or {}).values():
                names.update(day.get("gpu_names") or {})
        except Exception:
            names = {}
        for key, name in names.items():
            idx = str(key)[1:] if str(key).startswith("g") else str(key)
            if idx.isdigit():
                hw[idx] = {"index": int(idx), "name": name, "mem_total_mib": None}
    if not hw:
        try:
            for srv in (engine.services or {}).values():
                for gi in (srv.get("gpus") or []):
                    hw[str(gi)] = {"index": int(gi), "name": "NVIDIA GPU %d" % int(gi),
                                   "mem_total_mib": None}
        except Exception:
            pass
    # NVML 读不到温度/功耗, 但显存可以从 Windows 的 GPU 性能计数器拿到
    try:
        wmi_mem = _mem_by_gpu_from_wmi()
    except Exception:
        wmi_mem = {}
    out = []
    for idx in sorted(hw, key=lambda x: int(x)):
        item = hw[idx]
        used = wmi_mem.get(int(idx))
        total = item.get("mem_total_mib")
        pct = None
        if used is not None and total:
            pct = round(used / total * 100, 1)
        out.append({
            "index": int(idx),
            "name": item.get("name") or ("NVIDIA GPU %s" % idx),
            "temp_c": None, "fan_pct": None, "power_w": None, "power_limit_w": None,
            "power_pct": None, "util_gpu_pct": None, "util_mem_pct": None,
            "mem_used_mib": used, "mem_total_mib": total,
            "mem_pct": pct, "clock_sm_mhz": None, "clock_mem_mhz": None,
            "pstate": "", "stale": True,
        })
    return out


def query_gpus():
    """返回 (gpus列表, 错误信息或None). 失败时不抛异常, 让前端显示离线横幅.

    三级数据源, 命中即停:
      1) nvml.dll 直调  —— 最准最快, nvidia-smi 坏了也不受影响 (本机就是这种情况)
      2) nvidia-smi 命令行 —— 备选
      3) WMI GPU 性能计数器 —— 只补显存, 温度/功耗显示 --
    """
    now = time.monotonic()
    if _gpu_cache["data"] is not None and now - _gpu_cache["time"] < 0.8:
        return _gpu_cache["data"]
    direct = _nvml_query_gpus()
    if direct:
        _remember_gpus(direct)
        out = (direct, None)
        _gpu_cache.update(time=now, data=out)
        return out
    exe = find_nvidia_smi()
    if not exe:
        out = (_stale_gpus(), "nvidia-smi 未找到: 请确认 NVIDIA 驱动已安装, 或把 "
               r"C:\Program Files\NVIDIA Corporation\NVSMI 加进 PATH")
        _gpu_cache.update(time=now, data=out)
        return out
    try:
        r = subprocess.run(
            [exe, "--query-gpu=" + NVIDIA_FIELDS, "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, errors="replace",
        )
    except Exception as e:  # 超时 / 权限等, 一律当作本轮取不到, 不崩
        out = (_stale_gpus(), "nvidia-smi 调用失败: %s" % e)
        _gpu_cache.update(time=now, data=out)
        return out
    if r.returncode != 0:
        out = (_stale_gpus(), "nvidia-smi 返回错误: %s"
               % (r.stderr.strip()[:200] or r.stdout.strip()[:200]))
        _gpu_cache.update(time=now, data=out)
        return out
    gpus = []
    for row in csv.reader(io.StringIO(r.stdout)):
        if len(row) < 13:
            continue
        (idx, name, temp, fan, pwr, pwr_lim, util, mem_util,
         mem_used, mem_total, clk_sm, clk_mem, pstate) = [c.strip() for c in row[:13]]
        mem_used_f = _num(mem_used)
        mem_total_f = _num(mem_total)
        pwr_f = _num(pwr)
        pwr_lim_f = _num(pwr_lim)
        gpus.append({
            "index": int(_num(idx) or 0),
            "name": name,
            "temp_c": _num(temp),
            "fan_pct": _num(fan),
            "power_w": pwr_f,
            "power_limit_w": pwr_lim_f,
            "power_pct": (round(pwr_f / pwr_lim_f * 100, 1)
                          if pwr_f is not None and pwr_lim_f else None),
            "util_gpu_pct": _num(util),
            "util_mem_pct": _num(mem_util),
            "mem_used_mib": mem_used_f,
            "mem_total_mib": mem_total_f,
            "mem_pct": (round(mem_used_f / mem_total_f * 100, 1)
                        if mem_used_f is not None and mem_total_f else None),
            "clock_sm_mhz": _num(clk_sm),
            "clock_mem_mhz": _num(clk_mem),
            "pstate": pstate,
        })
    _remember_gpus(gpus)
    out = (gpus, None)
    _gpu_cache.update(time=now, data=out)
    return out


def _win32_cpu_mem_fast():
    """
    用 ctypes 直接读内核计数器 (GetSystemTimes / GlobalMemoryStatusEx).
    单次耗时 < 1ms, 不再每轮 spawn 一个 powershell.exe (约 300~600ms, 还会占一个核),
    这是之前 CPU 卡片偶尔显示 "--" 的根因: WMI 偶发超时被 5 秒 timeout 掐掉.
    CPU% 需要两次采样求差, 第一次没有基线时 cpu_pct 返回 None, 由调用方退回 WMI.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD),
                        ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        k32 = ctypes.windll.kernel32
        idle, kern, user = FILETIME(), FILETIME(), FILETIME()
        if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
            return None
        _to_int = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        cur = (_to_int(idle), _to_int(kern), _to_int(user))

        global _cpu_prev
        cpu_pct = None
        with _cpu_prev_lock:
            prev = _cpu_prev
            now_m = time.monotonic()
            # 采样窗口太短 (多个标签页/速度轮询并发打接口) 时, 求差会得到 0% 这种假值:
            # 沿用上一轮结果, 并且不推进基线, 让下一次采样覆盖完整窗口.
            if prev and now_m - prev["t"] < 1.0:
                cpu_pct = prev["pct"]
            else:
                if prev:
                    d_idle = cur[0] - prev["idle"]
                    d_kern = cur[1] - prev["kern"]
                    d_user = cur[2] - prev["user"]
                    d_total = d_kern + d_user      # kernel 时间已包含 idle 时间
                    if d_total > 0:
                        busy = d_total - d_idle
                        cpu_pct = round(max(0.0, min(100.0, busy / d_total * 100.0)), 1)
                _cpu_prev = {"t": now_m, "idle": cur[0], "kern": cur[1],
                             "user": cur[2], "pct": cpu_pct}

        mem_used_gb = None
        mem_total_gb = None
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if k32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            mem_total_gb = round(ms.ullTotalPhys / 1024.0 ** 3, 1)
            mem_used_gb = round((ms.ullTotalPhys - ms.ullAvailPhys) / 1024.0 ** 3, 1)

        return {"cpu_pct": cpu_pct,
                "mem_used_gb": mem_used_gb,
                "mem_total_gb": mem_total_gb}
    except Exception:
        return None


def query_system_stats():
    """
    获取系统 CPU 占用率和内存使用情况。
    优先 ctypes 直读 (快, 稳), 只有拿不到 CPU 基线时才退回 PowerShell WMI。
    返回 {"cpu_pct": float, "mem_used_gb": float, "mem_total_gb": float}。
    """
    now = time.monotonic()
    # 0.5 秒: 面板可选 1 秒轮询, 缓存必须明显短于最小轮询间隔, 否则每轮拿到的还是旧值
    if _sys_cache["data"] is not None and now - _sys_cache["time"] < 0.5:
        return _sys_cache["data"]

    result = {"cpu_pct": None, "mem_used_gb": None, "mem_total_gb": None}

    # ---- 快路径: ctypes 直读内核计数器 ----
    fast = _win32_cpu_mem_fast()
    if fast and fast.get("cpu_pct") is not None:
        _sys_cache.update(time=now, data=fast)
        return fast
    if fast:
        result.update({k: v for k, v in fast.items() if v is not None})

    # ---- 慢路径: 只有 CPU 基线缺失 (首轮) 或 ctypes 失败时才走 WMI ----
    try:
        stats_script = (
            "$cpu = (Get-WmiObject Win32_Processor | Measure-Object "
            "-Property LoadPercentage -Average).Average; "
            "$os = Get-WmiObject Win32_OperatingSystem; "
            "[PSCustomObject]@{CpuPct=$cpu; "
            "TotalVisibleMemorySize=$os.TotalVisibleMemorySize; "
            "FreePhysicalMemory=$os.FreePhysicalMemory} | ConvertTo-Json -Compress"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", stats_script],
            capture_output=True, text=True, timeout=5, errors="replace",
        )
        if r.returncode == 0 and r.stdout.strip():
            try:
                data = json.loads(r.stdout.strip())
                if isinstance(data, dict):
                    load = data.get("CpuPct")
                    if load is not None:
                        result["cpu_pct"] = float(load)
                    total_kb = data.get("TotalVisibleMemorySize")
                    free_kb = data.get("FreePhysicalMemory")
                    if total_kb is not None and free_kb is not None:
                        total_kb = float(total_kb)
                        free_kb = float(free_kb)
                        result["mem_total_gb"] = round(total_kb / 1024 / 1024, 1)
                        used_kb = total_kb - free_kb
                        result["mem_used_gb"] = round(used_kb / 1024 / 1024, 1)
            except (json.JSONDecodeError, ValueError, KeyError, TypeError):
                pass

    except Exception:
        pass

    _sys_cache.update(time=now, data=result)
    return result


def fetch_json(url, timeout=1.5):
    """返回 (http状态码或None, 解析后的JSON或None)."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, None
    except Exception:
        return None, None


def fetch_text(url, timeout=1.5):
    try:
        with _LOCAL_OPENER.open(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return None, ""


def parse_metrics(text):
    """解析 llama.cpp /metrics 的 Prometheus 文本, 只取我们要的几个量."""
    out = {}
    for line in text.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        name, _, val = line.partition(" ")
        try:
            out[name.strip()] = float(val.strip())
        except ValueError:
            pass
    return out


def _norm_metric(name):
    """指标名归一化: 去掉 llamacpp:/llama_ 前缀, 冒号和下划线统一, 便于跨版本比较."""
    n = name.strip().lower()
    n = n.replace("_", ":").replace(".", ":")
    parts = [p for p in n.split(":") if p]
    for prefix in ("llamacpp", "llama", "cpp"):
        if parts and parts[0] == prefix:
            parts = parts[1:]
    return ":".join(parts)


def metric_get(metrics, *names):
    """
    按候选名取指标值, 兼容不同 llama.cpp 版本的命名差异:
      llamacpp:tokens_predicted_total / llamacpp_tokens_predicted_total /
      llamacpp:tokens_predicted / llamacpp_tokens_predicted_total ...
    先精确匹配, 再按归一化后的完整名字匹配, 都取不到返回 None.
    """
    if not metrics:
        return None
    for n in names:
        if n in metrics:
            return metrics[n]
    wanted = {_norm_metric(n) for n in names}
    for k, v in metrics.items():
        if _norm_metric(k) in wanted:
            return v
    return None


def query_server(srv):
    """读一个服务的实时状态 (只读, 不再记账)。

    记账全部由后台采样线程负责, 所以浏览器开几个标签、轮询多快,
    当天的数字都只会被累加一次。这里拿到的当日累计一律来自账本。
    """
    port = srv["port"]
    base = "http://127.0.0.1:%d" % port
    now = time.monotonic()
    gpu_ids = server_gpus(srv)
    today = engine.port_today(port)
    live = live_snapshot(port)
    date_key = _bj_key()

    # --- 健康状态 ---
    h_status, h_data = fetch_json(base + "/health", timeout=0.4)
    if h_status == 200:
        status = "online"
    elif h_status == 503:
        status = "loading"
    elif h_status is None:
        status = "offline"
    else:
        status = "error"

    def _base_payload():
        return {
            "port": port,
            "label": srv["label"],
            "model": srv["model"],
            "quant": srv["quant"],
            "ctx": srv["ctx"],
            "gpu": gpu_ids[0] if gpu_ids else None,
            "gpus": gpu_ids,
            "multi_gpu": len(gpu_ids) > 1,
            "gpu_source": srv.get("gpu_source") or ("config" if srv.get("pid") is None else "unknown"),
            "pid": srv.get("pid"),
            "status": status,
            "model_path": None,
            "total_slots": None,
            "processing_slots": 0,
            "slots": [],
            "instant_tps": 0.0,
            "prompt_tps": 0.0,
            "stage": live.get("stage"),
            "max_tps": round(float(today.get("max_tps") or 0.0), 1),
            "avg_pred_tps": None,
            "avg_prompt_tps": None,
            "prompt_seconds_total": None,
            "prompt_tokens_total": round(float(today.get("prompt") or 0.0), 1),
            "tokens_predicted_total": round(float(today.get("pred") or 0.0), 1),
            "prompt_tokens_cached_total": round(float(today.get("cached") or 0.0), 1),
            "cache_hit_pct": _cache_hit_pct(today),
            "cache_hit_current_pct": None,
            "cache_tokens_current": 0,
            "cache_source": "当日累计: 命中 / (命中 + 实际计算)",
            "current_prompt_tokens": 0,
            "current_tokens_predicted": 0,
            "totals_source": "当日累计 · llama-server /metrics 精确计数器",
            "has_metrics": False,
            "per_gpu_tps": [0.0],
            "per_gpu_tok": {
                "pred": round(float(today.get("pred") or 0.0), 1),
                "prompt": round(float(today.get("prompt") or 0.0), 1),
                "api_reqs": int(round(float(today.get("req") or 0.0))),
            },
            "per_gpu_today": _per_gpu_today(gpu_ids),
            "requests_processing": None,
            "requests_deferred": None,
            "api_requests": int(round(float(today.get("req") or 0.0))),
            "daily": {
                "date": date_key,
                "pred": round(float(today.get("pred") or 0.0), 1),
                "prompt": round(float(today.get("prompt") or 0.0), 1),
                "cached": round(float(today.get("cached") or 0.0), 1),
                "req": int(round(float(today.get("req") or 0.0))),
                "max_tps": round(float(today.get("max_tps") or 0.0), 1),
            },
            "account": engine.service_state(port),
        }

    if status == "offline":
        # 端口没起来: 后面的 /props /slots /metrics 必然是超时, 直接跳过,
        # 保证一次轮询不会被离线服务拖慢. 当天的数字仍然照常显示。
        return _base_payload()

    # Read independent endpoints in parallel so the one-second token-rate refresh
    # is not delayed by sequential local HTTP round trips.
    fetched = {}

    def _fetch_endpoint(key, fetcher, path, timeout):
        fetched[key] = fetcher(base + path, timeout=timeout)

    endpoint_threads = [
        threading.Thread(target=_fetch_endpoint, args=("props", fetch_json, "/props", 1.0), daemon=True),
        threading.Thread(target=_fetch_endpoint, args=("slots", fetch_json, "/slots", 1.5), daemon=True),
        threading.Thread(target=_fetch_endpoint, args=("metrics", fetch_text, "/metrics", 1.0), daemon=True),
    ]
    for thread in endpoint_threads:
        thread.start()
    for thread in endpoint_threads:
        thread.join()

    # --- /props: 模型路径 / 总槽位数 (拿不到也不影响主面板) ---
    _, props = fetched["props"]
    model_path = None
    total_slots = None
    if isinstance(props, dict):
        model_path = props.get("model_path") or props.get("model")
        total_slots = props.get("total_slots")

    # 卡片上显示真实模型名: 启动参数/占位名拿不到时, 用 /props 的模型文件名兜底
    model_name = srv["model"]
    if not model_name or model_name.endswith("Service"):
        model_name = _model_display_name(model_path) or model_name
    quant_name = _quant_from_name(model_name) or srv["quant"]

    # --- /slots: 每个任务的实时 token 与请求编号 ---
    _, slots_raw = fetched["slots"]
    slots_list = slots_from_payload(slots_raw)

    slots = []
    for s in slots_list:
        if not isinstance(s, dict):
            continue
        prompt = _num(_first(s, ["prompt_tokens", "n_prompt_tokens", "n_prompt"]))
        pred = slot_predicted_tokens(s)
        state = s.get("state")
        if state is None:
            state = "processing" if s.get("is_processing") else "idle"
        slots.append({
            "id": s.get("id"),
            "state": state,
            "prompt_tokens": prompt,
            "tokens_predicted": pred,
            "cache_tokens": _num(_first(s, ["cache_tokens", "n_prompt_tokens_cache",
                                             "cached_tokens", "cache_n"])),
            "tps_reported": _num(_first(s, ["tps", "tokens_per_second"])),
            "n_ctx": _num(s.get("n_ctx")),
            "id_task": _num(s.get("id_task")),
        })

    processing = [s for s in slots if s["state"] == "processing"]
    if total_slots is None:
        total_slots = len(slots) if slots else None

    # --- /metrics: 只用来读缓存命中/平均速度等辅助信息, 累计量以账本为准 ---
    _, metrics_text = fetched["metrics"]
    metrics = parse_metrics(metrics_text) if metrics_text else {}
    has_metrics = bool(metrics)
    m_cached = metric_get(metrics, "llamacpp:prompt_tokens_cached_total",
                          "llamacpp:tokens_cached_total")
    m_avg_pred_tps = metric_get(metrics, "llamacpp:predicted_tokens_seconds")
    m_avg_prompt_tps = metric_get(metrics, "llamacpp:prompt_tokens_seconds")
    m_pred_seconds = metric_get(metrics, "llamacpp:tokens_predicted_seconds_total")
    m_prompt_seconds = metric_get(metrics, "llamacpp:prompt_seconds_total")
    m_req_processing = metric_get(metrics, "llamacpp:requests_processing")
    m_req_deferred = metric_get(metrics, "llamacpp:requests_deferred")
    m_total_pred = metric_get(metrics, "llamacpp:tokens_predicted_total",
                              "llamacpp:tokens_predicted")
    m_total_prompt = metric_get(metrics, "llamacpp:prompt_tokens_total",
                                "llamacpp:prompt_tokens_processed_total")

    # 平均吞吐: gauge 空闲时是 0, 用 counter 相除兜底 (自该实例启动以来的平均)
    avg_pred_tps = m_avg_pred_tps
    avg_prompt_tps = m_avg_prompt_tps
    if (avg_pred_tps is None or avg_pred_tps <= 0) and m_total_pred and m_pred_seconds:
        avg_pred_tps = m_total_pred / m_pred_seconds
    if (avg_prompt_tps is None or avg_prompt_tps <= 0) and m_total_prompt and m_prompt_seconds:
        avg_prompt_tps = m_total_prompt / m_prompt_seconds

    current_pred = sum(s["tokens_predicted"] for s in slots
                       if s["tokens_predicted"] is not None)
    current_prompt = sum(s["prompt_tokens"] for s in slots
                         if s["prompt_tokens"] is not None)
    cache_current = sum(s["cache_tokens"] for s in slots
                        if s["cache_tokens"] is not None)
    cache_hit_current = (round(cache_current / current_prompt * 100, 1)
                         if current_prompt else None)

    instant_tps = float(live.get("tps") or 0.0) if status == "online" else 0.0
    prompt_tps = float(live.get("prompt_tps") or 0.0) if status == "online" else 0.0

    payload = _base_payload()
    payload.update({
        "model": model_name,
        "quant": quant_name,
        "status": status,
        "model_path": (os.path.basename(model_path) if model_path else None),
        "total_slots": total_slots,
        "processing_slots": len(processing),
        "slots": slots,
        "instant_tps": round(instant_tps, 1),
        "prompt_tps": round(prompt_tps, 1),
        "stage": live.get("stage"),
        "max_tps": round(float(today.get("max_tps") or 0.0), 1),
        "avg_pred_tps": (round(avg_pred_tps, 1) if avg_pred_tps else None),
        "avg_prompt_tps": (round(avg_prompt_tps, 1) if avg_prompt_tps else None),
        "prompt_seconds_total": m_prompt_seconds,
        "cache_hit_pct": _cache_hit_pct(today),
        "cache_hit_current_pct": cache_hit_current,
        "cache_tokens_current": cache_current,
        "current_prompt_tokens": current_prompt,
        "current_tokens_predicted": current_pred,
        "has_metrics": has_metrics,
        "per_gpu_tps": [round(instant_tps / max(1, len(gpu_ids)), 1)] * max(1, len(gpu_ids)),
        "requests_processing": m_req_processing,
        "requests_deferred": m_req_deferred,
    })
    if not has_metrics:
        payload["totals_source"] = ("无 --metrics: 当日总量按 /slots 累积"
                                    " (每个请求末尾最多漏 0.5 秒), 加 --metrics 可完全精确")
        payload["cache_source"] = "无 --metrics: 仅当前任务命中率"
    return payload


def _cache_hit_pct(row):
    """当日缓存命中率 = 命中缓存 / (命中缓存 + 实际计算), 分母为 0 返回 None."""
    try:
        cached = float(row.get("cached") or 0.0)
        worked = float(row.get("prompt") or 0.0)
    except (TypeError, ValueError):
        return None
    denom = cached + worked
    if denom <= 0:
        return None
    return round(cached / denom * 100, 1)


def _per_gpu_today(gpu_ids):
    """该服务今天在各张卡上的量 (多卡按卡数均分, 与账本口径一致)."""
    out = {}
    if not gpu_ids:
        return out
    snapshot = engine.gpu_today()
    share = 1.0 / len(gpu_ids)
    for gi in gpu_ids:
        row = snapshot.get(str(gi)) or {}
        out[str(gi)] = {
            "pred": round(float(row.get("pred") or 0.0) * share, 1),
            "prompt": round(float(row.get("prompt") or 0.0) * share, 1),
        }
    return out

def query_token_speed_server(srv):
    """1 秒级速度端点 (/api/speed)。

    直接返回后台采样线程算好的值 —— 速度只由采样线程用 /metrics 计数器算,
    浏览器两个轮询端不会互相把对方的基线吃掉, 也不会因为 /slots 没有计数器就恒为 0。
    """
    port = srv["port"]
    gpu_ids = server_gpus(srv)
    health_status, _ = fetch_json("http://127.0.0.1:%d/health" % port, timeout=0.4)
    if health_status == 200:
        status = "online"
    elif health_status == 503:
        status = "loading"
    elif health_status is None:
        status = "offline"
    else:
        status = "error"

    live = live_snapshot(port) if status == "online" else {"tps": 0.0, "prompt_tps": 0.0, "stage": status}
    tps = max(0.0, float(live.get("tps") or 0.0))
    per = [round(tps / max(1, len(gpu_ids)), 1)] * max(1, len(gpu_ids))
    return {
        "port": port,
        "gpus": gpu_ids,
        "status": status,
        "instant_tps": round(tps, 1),
        "prompt_tps": round(max(0.0, float(live.get("prompt_tps") or 0.0)), 1),
        "stage": live.get("stage"),
        "per_gpu_tps": per,
    }


def build_token_speed():
    now = time.monotonic()
    with _speed_servers_lock:
        if (_speed_servers_cache["data"] is None
                or now - _speed_servers_cache["time"] >= 15.0):
            servers_list, _ = _get_servers()
            _speed_servers_cache.update(time=now, data=servers_list)
        else:
            servers_list = _speed_servers_cache["data"]
    results = [None] * len(servers_list)

    def _probe(index, srv):
        results[index] = query_token_speed_server(srv)

    threads = [
        threading.Thread(target=_probe, args=(i, srv), daemon=True)
        for i, srv in enumerate(servers_list)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {"servers": [server for server in results if server]}


def build_status():
    gpus, gpu_error = query_gpus()

    # 实时发现 GPU 服务端口 (每轮重新探测, 不硬编码)
    servers_list, srv_source = _get_servers()

    # 并发探测各服务: 任何一个服务慢/离线都不会拖住其它服务
    results = [None] * len(servers_list)

    def _probe(i, srv):
        try:
            results[i] = query_server(srv)
        except Exception as e:  # 单个服务异常不能拖垮整轮
            results[i] = None
            print("query_server(%s) 异常: %s" % (srv.get("port"), e), flush=True)

    threads = [threading.Thread(target=_probe, args=(i, s), daemon=True)
               for i, s in enumerate(servers_list)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    servers = [s for s in results if s]

    # 终端滚动日志: 服务列表/状态与上一轮不一致时打印, 保持终端与 UI 同步
    watch_server_changes(servers, srv_source)
    maybe_heartbeat(gpus, servers)

    errors = []
    if gpu_error:
        errors.append(gpu_error)
    for s in servers:
        if s["status"] == "offline":
            errors.append("%s (端口 %d) 未连接: 请确认该 llama-server 窗口还在运行" % (s["label"], s["port"]))
        elif s["status"] == "loading":
            errors.append("%s (端口 %d) 正在加载模型, 请稍等" % (s["label"], s["port"]))
    
    # 获取系统 CPU/内存数据
    sys_stats = query_system_stats()

    # 当日账本: 顶部“合计”与日历卡片都用后端算好的值, 前端不再自己算
    totals = engine.today_totals()
    return {
        "time": time.strftime("%H:%M:%S"),
        "gpus": gpus,
        "gpu_count": len(gpus),
        "servers": servers,
        "errors": errors,
        "cpu_pct": sys_stats["cpu_pct"],
        "mem_used_gb": sys_stats["mem_used_gb"],
        "mem_total_gb": sys_stats["mem_total_gb"],
        "daily": {
            "date": totals["date"],
            "pred": round(totals["pred"], 1),
            "prompt": round(totals["prompt"], 1),
            "cached": round(totals["cached"], 1),
            "req": int(totals["req"]),
            "max_tps": round(totals["max_tps"], 1),
            "peak_pred": round(totals["peak_pred"], 1),
            "peak_prompt": round(totals["peak_prompt"], 1),
            "offpeak_pred": round(totals["offpeak_pred"], 1),
            "offpeak_prompt": round(totals["offpeak_prompt"], 1),
            "source": "llama-server /metrics 计数器 · 服务端每秒采样",
        },
        "gpu_daily": engine.gpu_today(),
    }


def _get_daily_stats():
    """今日统计 (兼容旧接口 /api/daily_stats).

    返回北京时间当日、按端口拆分的累计值, 数据直接来自 stats_v13.json 账本。
    新前端用 /api/stats (带历史), 这个接口保留给外部脚本。
    """
    payload = engine.api_payload()
    today = payload["today"]
    day = payload["days"].get(today) or {}
    return {
        "date": today,
        "portTotals": day.get("portTotals") or {},
        "totals": {
            "pred": day.get("total_toks", 0),
            "prompt": day.get("total_prompt", 0),
            "cached": day.get("total_cached", 0),
            "req": day.get("api_reqs", 0),
            "max_tps": day.get("max_tps", 0),
        },
        "source": "llama-server /metrics 计数器 · 服务端每秒采样",
    }


# 客户端断开类异常: 刷新页面 / 关标签页 / 轮询中途断开都会触发, 属正常现象.
# Windows 下 WinError 10054 (远程主机强迫关闭) 就是 ConnectionResetError.
_CONN_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)


class QuietHTTPServer(ThreadingHTTPServer):
    """
    连接类异常不再打整段 Traceback 刷终端 (ThreadingHTTPServer 默认行为),
    只打一行灰色日志; 其它未知异常仍走默认输出, 方便排查.
    """
    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, _CONN_ERRORS):
            tlog("客户端连接断开 (正常现象, 如刷新页面/关闭标签页) · %s:%s"
                 % (client_address[0], client_address[1]), "90")
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 安静一点, 不刷屏
        pass

    def _send_json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except _CONN_ERRORS:
            pass  # 客户端已断开连接, 忽略

    def _send_file(self, path, ctype, no_cache=False):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(404, "not found")
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            # favicon 必须禁用缓存，否则 Edge/Chrome 会永远显示旧图标
            if no_cache:
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
            self.end_headers()
            self.wfile.write(body)
        except _CONN_ERRORS:
            pass  # 客户端已断开连接, 忽略

    def do_GET(self):
        try:
            path = urllib.parse.unquote(self.path.split("?", 1)[0])
            if path in ("/", "/index.html"):
                self._send_file(os.path.join(BASE_DIR, "index.html"), "text/html; charset=utf-8")
                return
            if path == "/api/status":
                self._send_json(build_status())
                return
            if path == "/api/speed":
                self._send_json(build_token_speed())
                return
            if path == "/api/daily_stats":
                self._send_json(_get_daily_stats())
                return
            if path == "/api/stats":
                # V1.3 主口径: 服务端每日账本 (含历史), 前端只负责显示
                self._send_json(engine.api_payload())
                return
            # 静态资源: 只允许面板目录下的图片, 禁止 ../ 穿越
            ext = os.path.splitext(path)[1].lower()
            if ext in STATIC_TYPES and ".." not in path:
                fp = os.path.join(BASE_DIR, path.lstrip("/").replace("/", os.sep))
                if os.path.isfile(fp):
                    # favicon 必须禁用缓存
                    no_cache = ext in (".ico", ".svg")
                    self._send_file(fp, STATIC_TYPES[ext], no_cache=no_cache)
                    return
            self.send_error(404, "not found")
        except _CONN_ERRORS:
            pass  # 客户端已断开连接, 忽略

    def do_DELETE(self):
        try:
            self.send_error(404, "not found")
        except _CONN_ERRORS:
            pass  # 客户端已断开连接, 忽略


def describe_gpus(gpus):
    """把本次实际检测到的显卡整理成一句话, 只描述事实, 不假设型号/卡数."""
    if not gpus:
        return None
    counts = {}
    for g in gpus:
        name = g.get("name") or "Unknown GPU"
        counts[name] = counts.get(name, 0) + 1
    parts = ["%s ×%d" % (n, c) if c > 1 else n for n, c in counts.items()]
    vram_gb = sum((g.get("mem_total_mib") or 0) for g in gpus) / 1024.0
    if vram_gb <= 0:
        # 硬件读数暂时拿不到 (NVML 罢工) 时不硬编一个 "0 GB"
        return "检测到 %d 张显卡: %s" % (len(gpus), " + ".join(parts))
    return "检测到 %d 张显卡: %s (合计约 %.0f GB 显存)" % (len(gpus), " + ".join(parts), vram_gb)


def _assert_port_free(port):
    """绑端口前先探一下有没有人在监听。

    Windows 下 HTTPServer 默认带的 SO_REUSEADDR 允许两个进程绑同一个端口,
    谁收到连接是随机的 —— 也就是「面板数字忽大忽小、刷新几次换了个世界」的成因。
    主动 connect 一次把这种情况挡在前面 (TIME_WAIT 的残留连接不会接受新连接, 不受影响)。
    """
    if not port:
        return
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        busy = s.connect_ex((MONITOR_HOST, port)) == 0
    finally:
        s.close()
    if busy:
        raise OSError("端口 %d 已有服务在监听（面板可能已经在运行）" % port)


def _report_migrate_notes():
    """回报 data 文件夹的位置, 以及「把老账本搬进 data」的迁移结果。"""
    notes = list(_MIGRATE_NOTES)
    del _MIGRATE_NOTES[:]
    tlog("[数据] 数据目录: %s (账本 %s)"
         % (_DATA_DIR, "已存在" if os.path.exists(STATS_FILE) else "首次生成"), "36")
    for note in notes:
        tlog("[数据] " + note, "36")


def _report_migration():
    """把 V1.2 历史导入结果说清楚: 导了多少天、跳过了哪些天、为什么。"""
    res = MIGRATION_V12 or {}
    status = res.get("status")
    if status == "ok":
        if res.get("days"):
            tlog("[历史] 已导入 V1.2 账本 %d 天 (来源 %s)"
                 % (res.get("days"), os.path.basename(res.get("source") or "")), "36")
        else:
            tlog("[历史] V1.2 历史已在账本里, 本次无需重复导入", "36")
        if res.get("today_added"):
            tlog("[历史] 今日补记 V1.2 在面板启动前产生的 %s token" % f"{res['today_added']:,.0f}", "36")
        if res.get("skipped"):
            tlog("[历史] 跳过 %d 天异常记录 (数值明显不可信): %s"
                 % (len(res["skipped"]), ", ".join(res["skipped"][:8])), "33")
    elif status == "error":
        tlog("[历史] V1.2 历史导入失败: %s (面板照常运行)" % res.get("reason"), "31")
    elif status == "skipped" and res.get("reason") == "没有找到 v12_history.json":
        tlog("[历史] 未找到 v12_history.json, 本次不做历史迁移", "33")


RECONCILE_V12 = {"status": "skipped", "reason": "尚未执行"}


def _report_reconcile():
    """今天 V1.3 自己可能漏了一段 (面板没开的时候), 用 V1.2 的端口级当日累计补齐."""
    global RECONCILE_V12
    try:
        import v12_migrate
        RECONCILE_V12 = v12_migrate.reconcile_today(engine, sys.modules[__name__], log=tlog)
    except Exception as exc:
        RECONCILE_V12 = {"status": "error", "reason": str(exc)}
        tlog("[对账] 与 V1.2 对账失败: %s (不影响面板)" % exc, "33")
        return
    res = RECONCILE_V12 or {}
    if res.get("status") == "ok" and res.get("raised"):
        tlog("[对账] 已按 V1.2 当日记录补齐今日累计 (来源 %s)"
             % os.path.basename(res.get("path") or ""), "36")


def start_server(port=None, host=None):
    """
    启动内嵌 HTTP 服务 (供 EXE 启动器调用)。
    port=None 用 MONITOR_PORT 固定端口 —— 必须固定: 浏览器 localStorage 按「协议+主机+端口」
    隔离, 端口一变, 之前累计的每日 Token 日历就整份读不出来了。
    port=0 则随机分配 (仅调试用)。
    返回 (server, port, thread), 调用方负责 shutdown + join; 端口被占用时抛 OSError。
    """
    target = MONITOR_PORT if port is None else port
    _assert_port_free(target)
    server = QuietHTTPServer((host or MONITOR_HOST, target), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _report_migrate_notes()
    _report_migration()
    _report_reconcile()
    # 统计采样与 HTTP 服务同时起: 关掉浏览器也照常记账、算速度
    start_sampler()
    tlog(f"内嵌服务已启动 · http://{host or MONITOR_HOST}:{port}", "36")
    return server, port, thread


def main():
    if os.name == "nt":
        os.system("")  # 激活 Windows 终端的 ANSI 颜色支持 (Win10+, 无害于旧终端)
    try:
        _assert_port_free(MONITOR_PORT)
        server = QuietHTTPServer((MONITOR_HOST, MONITOR_PORT), Handler)
    except OSError as e:
        print("  [错误] 端口 %d 被占用 (%s)" % (MONITOR_PORT, e), flush=True)
        print("  面板可能已经在运行: 直接访问 http://%s:%d 即可; 要重开请先关掉原来那个窗口"
              % (MONITOR_HOST, MONITOR_PORT), flush=True)
        return
    print("  BLLH 显卡监控 · 服务已启动", flush=True)
    print("  浏览器打开: http://%s:%d" % (MONITOR_HOST, MONITOR_PORT), flush=True)
    print("", flush=True)
    gpus, gpu_error = query_gpus()
    line = describe_gpus(gpus)
    if line:
        print("  " + line, flush=True)
    else:
        print("  [警告] 未检测到 NVIDIA 显卡: %s" % (gpu_error or "nvidia-smi 无返回"), flush=True)
    # 启动时逐条列出当前 llama-server 服务; 之后的上下线变化由滚动日志实时打印
    servers, srv_source = _get_servers()
    if servers:
        src_txt = "动态发现" if srv_source == "discover" else "默认配置"
        for s in servers:
            print("  监控服务: 端口 %d · %s · %s (%s)"
                  % (s["port"], s.get("label") or "?", s.get("model") or "?", src_txt), flush=True)
    else:
        print("  暂未发现 llama-server 服务 (启动后自动发现, 变化会实时打印)", flush=True)
    print("  停止方式: 关闭本窗口 / Ctrl+C / 双击「停止我的显卡仪表盘.bat」", flush=True)
    print("  之后终端为滚动日志: 每 30 秒轻量心跳 · 服务上/下线 · 状态变化", flush=True)
    print("", flush=True)
    start_sampler()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
