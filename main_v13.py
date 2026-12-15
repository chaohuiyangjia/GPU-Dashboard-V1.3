#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GPU 显卡仪表盘 V1.3 · 单文件 EXE 入口（终端形态）
=====================================================================
设计目标（按使用者要求）：

  1. 双击 EXE 就是打开一个终端窗口，终端本身即程序 —— 滚动日志直接在窗口里刷，
     关掉窗口 = 退出程序、端口立刻释放，不需要再去双击什么“停止.bat”。
  2. 整个项目（页面 + 图标 + 后端）全部塞进这一个 EXE（PyInstaller onefile），
     运行时不依赖外面的 index.html / .py。
  3. 不反复加载、不反复重启：固定端口 8091 + 命名互斥体做单实例判断。
     已经在跑的时候再双击，只打印一行“已在运行”就退出 ——
     不会起第二份服务、不会再多开一个浏览器标签。
  4. 浏览器只在“第一个实例真正启动成功”时自动打开一次。

为什么端口要固定：
  V1.3 起每日统计存在后端账本 stats_v13.json（不依赖浏览器），但端口仍固定 8091：
  一是方便收藏同一个地址，二是避免和 V1.2 的 8090 撞车，两版可以同时开着对比。

命令行（可选，普通使用不需要）：
  GPU显卡仪表盘V1.3.exe                 正常启动
  GPU显卡仪表盘V1.3.exe --no-browser    只起服务，不开浏览器（开机自启用）
  GPU显卡仪表盘V1.3.exe --open          面板已在跑时，只把页面打开一次
  set MONITOR_PORT=8093                 换端口（V1.3 默认 8091）
"""
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser

APP_TITLE = "GPU显卡仪表盘 V1.3 · BLLH"
MUTEX_NAME = "BLLH_GPU_Panel_V13_SingleInstance"
ERROR_ALREADY_EXISTS = 183
DEFAULT_PORT = 8091

_kernel32 = None
_mutex_handle = None
_ctrl_handler_ref = None


# ====================================================================
# 0. 终端外观：标题 / 代码页 / ANSI 颜色 / 关窗落盘
# ====================================================================
def _setup_console():
    """把控制台调成能正常显示中文和 ANSI 颜色的状态。"""
    global _kernel32
    if os.name == "nt":
        try:
            _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            _kernel32.SetConsoleTitleW(APP_TITLE)
            # 输出代码页切成 UTF-8：GBK 控制台装不下的字符（· ／ ✓ 等）会把整行日志吞掉
            _kernel32.SetConsoleOutputCP(65001)
            # 关掉“快速编辑模式”：否则在窗口里点一下鼠标就进入选区，所有写日志的线程被挂住
            h_in = _kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_uint()
            if _kernel32.GetConsoleMode(h_in, ctypes.byref(mode)):
                ENABLE_QUICK_EDIT = 0x0040
                ENABLE_EXTENDED_FLAGS = 0x0080
                _kernel32.SetConsoleMode(h_in, (mode.value & ~ENABLE_QUICK_EDIT) | ENABLE_EXTENDED_FLAGS)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if os.name == "nt":
        try:
            os.system("")  # 激活 VT 转义序列（Win10+），ANSI 颜色才生效
        except Exception:
            pass


def _install_flush_on_close(mon):
    """点窗口右上角 × 时，先把当日累计写进 stats_v13.json，再让进程退出。

    原本写盘是 15 秒节流，关窗直接被杀进程会丢掉最后一小段统计。
    """
    global _ctrl_handler_ref
    if os.name != "nt":
        return
    try:
        HandlerRoutine = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _on_ctrl(ctrl_type):
            try:
                mon.flush_stats()
            except Exception:
                pass
            return False  # 交回默认处理：进程照常结束

        _ctrl_handler_ref = HandlerRoutine(_on_ctrl)  # 必须长期持有，否则回调被回收
        _kernel32.SetConsoleCtrlHandler(_ctrl_handler_ref, True)
    except Exception:
        pass


# ====================================================================
# 1. 单实例 + 端口占用探测
# ====================================================================
def _acquire_mutex():
    """拿到命名互斥体返回 True（本进程是第一个实例）。"""
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        _mutex_handle = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not _mutex_handle:
            return True
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            _kernel32.CloseHandle(_mutex_handle)
            _mutex_handle = None
            return False
        return True
    except Exception:
        return True


def _probe_panel(port, timeout=0.8):
    """面板是不是已经在跑：访问 /api/status，能解析出 gpus/servers 才算“是我们的”。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕过系统代理
    try:
        with opener.open("http://127.0.0.1:%d/api/status" % port, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and ("gpus" in data) and ("servers" in data):
            return data
    except Exception:
        return None
    return None


def _wait_panel(port, seconds):
    """等另一份实例把服务拉起来（双击了两下的场景）。"""
    deadline = time.time() + seconds
    while time.time() < deadline:
        data = _probe_panel(port)
        if data is not None:
            return data
        time.sleep(0.25)
    return None


def _port_in_use(port):
    """端口上是否已经有人 listen（不区分是谁）。

    Windows 下 SO_REUSEADDR 允许两个进程绑同一个端口，谁收到连接是随机的 ——
    这正是旧版“面板忽好忽坏 / 反复重启”的典型成因，所以绑之前先用 TCP 连一下确认。
    TIME_WAIT 的残留连接不接受新连接，不影响这个判断。
    """
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


# ====================================================================
# 2. 打印
# ====================================================================
C_CYAN = "\x1b[96m"
C_GREEN = "\x1b[92m"
C_AMBER = "\x1b[93m"
C_YELLOW = "\x1b[33m"
C_GREY = "\x1b[90m"
C_RESET = "\x1b[0m"


def _say(text="", color=""):
    if color:
        print(color + text + C_RESET, flush=True)
    else:
        print(text, flush=True)


# --------------------------------------------------------------------
# 启动横幅：小镰刀 ASCII 大字
#   荧光绿边框 + 亮绿字，展示"SMALL SICKLE"和"BLLH1788" ASCII 艺术字。
#   宽度为 77 列（边框内），改图案只改 _BANNER_ART，边框自动对齐。
# --------------------------------------------------------------------
_BANNER_INNER = 77      # 边框内的字符宽度（'=' 的个数）
_BANNER_COLS = _BANNER_INNER + 4   # 整行占的列数：2 空格 + | + inner + |
_BANNER_ART = [
    '               ███████       ██    ██      ██        ██       ███████████    ',
    '              █              ██    ██        ██    ██               ██       ',
    '              █              ████████          ████                 ██       ',
    '              █              ██    ██           ██              █   ██       ',
    '               ███████       ██    ██           ██               ████        ',
    '',
    '',
    '',
    '               █████  █      █      █   █    █    █████    ███    ███        ',
    '               █   █  █      █      █   █   ██        █   █   █  █   █       ',
    '               █████  █      █      █████    █       █     ███    ███        ',
    '               █   █  █      █      █   █    █      █     █   █  █   █       ',
    '               █████  █████  █████  █   █  █████    █      ███    ███        ',
]
_BANNER_TAG = ''


def _console_cols(default=120):
    """当前控制台宽度（列）。输出被重定向到文件时退回 default，不影响真实窗口。"""
    try:
        return shutil.get_terminal_size((default, 30)).columns
    except Exception:
        return default


def _banner_art():
    """调用 PowerShell banner.ps1 脚本打印 ASCII 大字横幅（与源码版一致）。"""
    try:
        res_dir = (getattr(sys, "_MEIPASS", None)
                   or globals().get("__file__")
                   or os.path.dirname(os.path.abspath(__file__)))
        res_dir = os.path.dirname(res_dir) if not os.path.isdir(res_dir) else res_dir
        ps1 = os.path.join(res_dir, "banner.ps1")
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1],
            capture_output=False,
            timeout=10,
        )
    except Exception:
        # fallback: 打印简易横幅
        _say("   BLLH · GPU 显卡仪表盘 V1.3" + C_GREY + " | 本地 AI 工作台 2.0" + C_RESET, C_GREEN)


def _banner(port, data_dir):
    cols = _console_cols()
    _say()
    if cols >= _BANNER_COLS:
        _banner_art()
    else:
        # 控制台太窄时不硬贴大字（会折行糊成一片），退回一行紧凑横幅
        _say("  " + "=" * 66, C_CYAN)
        _say("   BLLH · GPU 显卡仪表盘 V1.3    " + C_GREY + "本地 AI 工作台 2.0" + C_RESET, C_GREEN)
        _say("  " + "=" * 66, C_CYAN)
    _say()
    _say("   面板地址 : " + C_AMBER + "http://127.0.0.1:%d" % port + C_RESET)
    _say("   数据文件 : " + data_dir + os.sep + "stats_v13.json")
    _say("   运行日志 : 就是本窗口            " + C_GREY + "（关闭窗口 = 退出程序）" + C_RESET)
    if cols < _BANNER_COLS:
        _say("   " + C_GREY + "（窗口只有 %d 列，横幅需要 %d 列；拉宽窗口后重新启动就能看到大字）"
             % (cols, _BANNER_COLS) + C_RESET)
    _say()


def _stdin_is_console():
    """真·判断标准输入是不是控制台窗口（sys.stdin.isatty() 在 Git Bash 重定向下会骗人）。"""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        handle = k.GetStdHandle(-10)          # STD_INPUT_HANDLE
        mode = ctypes.c_uint()
        return bool(k.GetConsoleMode(handle, ctypes.byref(mode)))
    except Exception:
        return False


def _wait_key_or_exit(seconds=4.0):
    """双击启动时把窗口留住（等按键），非交互环境（脚本/自动化）才自动关闭。

    之前是「4 秒自动关闭」，用户双击第二下时会看到窗口一闪就没，误以为是闪退。
    """
    if _stdin_is_console():
        _say()
        _say("   " + C_GREY + "按任意键关闭本窗口（面板本身会继续运行，不受影响）" + C_RESET)
        try:
            import msvcrt
            deadline = time.time() + 600.0
            while time.time() < deadline:
                if msvcrt.kbhit():
                    msvcrt.getwch()
                    return
                time.sleep(0.1)
        except Exception:
            pass
        return
    _say()
    _say("   " + C_GREY + "本窗口 %d 秒后自动关闭……" % int(seconds) + C_RESET)
    time.sleep(seconds)


# ---- 打开默认浏览器 ----
# 本机 http 关联是「chrome.exe --single-argument %1」, webbrowser.open 走 os.startfile:
# ShellExecute 只负责"把请求交出去", 它会返回 True, 但 URL 被塞进已经在跑的 Chrome 实例;
# 那个窗口如果最小化 / 在别的虚拟桌面, 用户就什么都看不到(实测: 返回 True, 进程 0 新增)。
# 所以这里显式读注册表拿到浏览器 exe, 用 Chromium 系的 --new-window / Firefox 的 -new-window
# 强制开一个可见新窗口; 全部失败才算失败, 由调用方明确提示 + 把地址放进剪贴板。
_CHROMIUM_HINTS = ("chrome", "msedge", "brave", "vivaldi", "chromium",
                   "opera", "thorium", "yandex")


def _browser_cmd_from_cmdline(cmd):
    """从注册表命令里（形如 chrome.exe --single-argument %1）抠出 exe 路径。"""
    cmd = (cmd or "").strip()
    if not cmd:
        return None
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        return cmd[1:end] if end > 1 else None
    low = cmd.lower()
    cut = len(cmd)
    for mark in (" -", " /"):
        i = low.find(mark)
        if i > 0:
            cut = min(cut, i)
    return cmd[:cut].strip() or None


def _default_browser_exe():
    """读注册表拿默认浏览器 exe 路径; 读不到返回 None。"""
    try:
        import winreg
    except Exception:
        return None
    subs = []
    try:
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as k:
            progid = winreg.QueryValueEx(k, "ProgId")[0]
        if progid:
            subs.append(progid + r"\shell\open\command")
    except Exception:
        pass
    subs.append(r"http\shell\open\command")
    for sub in subs:
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, sub) as k:
                return _browser_cmd_from_cmdline(winreg.QueryValueEx(k, "")[0])
        except Exception:
            continue
    return None


def _open_browser(url):
    """用系统默认浏览器打开页面; 真的发出启动请求返回 True。"""
    exe = _default_browser_exe()
    if exe and os.path.isfile(exe):
        name = os.path.basename(exe).lower()
        if any(h in name for h in _CHROMIUM_HINTS):
            args = [exe, "--new-window", url]
        elif "firefox" in name:
            args = [exe, "-new-window", url]
        else:
            args = [exe, url]
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             close_fds=True)
            return True
        except Exception:
            pass
    try:
        if webbrowser.open(url, new=2):
            return True
    except Exception:
        pass
    try:
        os.startfile(url)          # 有的机器只认 shell 关联
        return True
    except Exception:
        return False


def _copy_to_clipboard(text):
    """把地址放进剪贴板, 打不开浏览器时能直接 Ctrl+V。"""
    try:
        p = subprocess.Popen(["clip"], stdin=subprocess.PIPE, shell=True)
        p.communicate(text.encode("utf-16-le"))
        return p.returncode == 0
    except Exception:
        return False


def _focus_window_with_title(hint):
    """把标题里含 hint 的可见窗口切到前台（最小化的先还原）。成功返回 True。

    这样重复双击时不会再堆一堆新窗口：面板页已经开着就直接给你切回来。
    """
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return False
    hits = []
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if hint in buf.value:
                hits.append(int(hwnd))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(CB(_cb), 0)
    except Exception:
        return False
    if not hits:
        return False
    hwnd = hits[0]
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)          # 9 = SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def _open_or_explain(url):
    """打开页面; 没开成就把地址醒目地打出来并复制到剪贴板。返回是否成功。

    顺序很重要: **先打开新页面, 再考虑切旧窗口**。
    之前是先切旧窗口 —— 但 Chrome 会把后台标签页的定时器节流到「1 分钟 1 次」,
    那个旧 tab 里的数字早就不刷新了, 用户看到的自然是「没统计到」。
    现在每次双击都会真正加载一次页面, 拿到的一定是后端当前的数据。
    """
    if _open_browser(url):
        _say("   已为你打开浏览器页面 : " + url, C_GREEN)
        return True
    # 浏览器实在叫不动, 才退而求其次: 把已有的 V1.3 窗口切到前台
    # (只认 V1.3 的标题, 别把 V1.2(8090) 那个错数字的旧页面切上来)
    hints = ["GPU显卡监控版 v1.3"]
    try:
        port = url.rsplit(":", 1)[-1].split("/")[0]
        if port.isdigit():
            hints.append("127.0.0.1:" + port)
    except Exception:
        pass
    for hint in hints:
        if _focus_window_with_title(hint):
            _say("   已把面板窗口切到前台 : " + url, C_GREEN)
            _say("   " + C_GREY + "（如果页面数字不更新，按 F5 刷新一下即可）" + C_RESET)
            return True
    _copy_to_clipboard(url)
    _say("   " + C_AMBER + "没能在浏览器里自动打开，请手动访问下面的地址：" + C_RESET)
    _say("   " + C_YELLOW + url + C_RESET)
    _say("   " + C_GREY + "（地址已复制到剪贴板，直接在浏览器按 Ctrl+V 粘贴即可）" + C_RESET)
    return False


def _already_running(port, open_once, no_browser=False):
    url = "http://127.0.0.1:%d" % port
    _say()
    if _console_cols() >= _BANNER_COLS:
        _banner_art()          # 双击第二下时也保持同一套门面
        _say()
    _say("  " + "-" * 66, C_AMBER)
    _say("   面板已经在运行 —— 这是正常的，不是闪退。", C_AMBER)
    _say("   直接访问 : " + url)
    _say("   " + C_GREY + "（本次不再重复启动；要彻底退出请在原来的终端窗口按 Ctrl+C，"
         "或用「停止我的显卡仪表盘V1.3.bat」）" + C_RESET)
    _say("  " + "-" * 66, C_AMBER)
    if not no_browser:
        _open_or_explain(url)
    _wait_key_or_exit(4.0)


def _legacy_panels(own_port):
    """找出「别的端口上还开着的旧版面板」, 返回 [(port, 版本描述), ...].

    为什么要查: V1.2 的统计是前端重复累加出来的 (单日几百亿 token),
    很容易和 V1.3 的页面搞混 —— 看到错数字却以为 V1.3 没修好.
    """
    found = []
    for port in range(8090, 8101):
        if port == own_port:
            continue
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.25)
            busy = sock.connect_ex(("127.0.0.1", port)) == 0
            sock.close()
        except Exception:
            continue
        if not busy:
            continue
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=0.8) as r:
                html = r.read(4096).decode("utf-8", "replace")
        except Exception:
            continue
        if "显卡监控版" not in html:
            continue
        low = html.lower()
        if "v1.3" in low:
            found.append((port, "V1.3"))
        elif "v1.2" in low:
            found.append((port, "V1.2"))
        else:
            found.append((port, "未知版本"))
    return found


def _warn_legacy_panels(own_port):
    legacy = [x for x in _legacy_panels(own_port) if x[1] != "V1.3"]
    if not legacy:
        return
    _say()
    for port, ver in legacy:
        if ver == "V1.2":
            _say("  [重要] %d 上还有一个【旧版 V1.2】面板在跑。" % port, C_AMBER)
            _say("         那个页面显示的是 V1.2 前端重复累加出来的错误数字（单日几百亿 token）。", C_AMBER)
        else:
            _say("  [注意] %d 上还有一个其它版本的显卡面板在跑。" % port, C_AMBER)
        _say("         本窗口才是 V1.3（数字来自 llama-server 计数器）：http://127.0.0.1:%d" % own_port)
    _say("         想彻底避免看错：双击「————切换到V1.3（关掉V1.2）.bat」。", C_GREY)
    _say()


# ====================================================================
# 3. 主流程
# ====================================================================
def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    open_once = "--open" in argv
    no_browser = ("--no-browser" in argv) or os.environ.get("GPU_PANEL_NO_BROWSER") == "1"

    _setup_console()

    try:
        port = int(os.environ.get("MONITOR_PORT", str(DEFAULT_PORT)))
    except ValueError:
        port = DEFAULT_PORT

    # --- 上一个实例还在跑吗 ---
    first = _acquire_mutex()
    if not first:
        # 可能是“双击两下”，另一份正在启动中，给它一点时间
        if _wait_panel(port, 6.0) is not None:
            _already_running(port, open_once, no_browser)
            return 0
        # 互斥体还在但服务没起来：上一份正在退出，继续走正常启动流程

    if _probe_panel(port) is not None:
        _already_running(port, open_once, no_browser)
        return 0

    # --- 导入后端（frozen 状态下从 EXE 内部解包到 _MEIPASS）---
    sys.path.insert(0, os.path.dirname(os.path.abspath(
        sys.argv[0] if "__compiled__" in globals() and os.path.isfile(sys.argv[0]) else (
            sys.executable if getattr(sys, "frozen", False) else __file__))))
    try:
        import llm_monitor as mon
    except Exception as exc:
        _say()
        _say("  [启动失败] 后端模块加载失败：%s" % exc, C_AMBER)
        _say("  这通常是打包时漏了文件，请重新执行打包。")
        time.sleep(15)
        return 1

    data_dir = mon._DATA_DIR
    _banner(port, data_dir)

    # --- 端口被别人占着（不是我们的面板）就别硬绑 ---
    if _port_in_use(port):
        _say("  [启动失败] 端口 %d 已被其它程序占用（不是本面板）。" % port, C_AMBER)
        _say("  处理办法：")
        _say("    1) 用 netstat -ano | findstr :%d 查出是谁，关掉它；" % port)
        _say("    2) 或换端口启动：set MONITOR_PORT=8093 再双击本程序。")
        _say()
        _say("  本窗口 20 秒后自动关闭……", C_GREY)
        time.sleep(20)
        return 1

    # --- 起服务（固定端口）---
    try:
        server, real_port, thread = mon.start_server(port)
    except OSError as exc:
        # 端口被别的程序占着，或者刚双击了两下、另一份刚好抢先绑定
        if _wait_panel(port, 2.0) is not None:
            _already_running(port, open_once, no_browser)
            return 0
        _say("  [启动失败] 端口 %d 被占用：%s" % (port, exc), C_AMBER)
        _say("  处理办法：")
        _say("    1) 关掉占用该端口的程序（可能是旧的面板终端窗口还没关）；")
        _say("    2) 或者用别的端口启动：set MONITOR_PORT=8093 再双击本程序。")
        _say()
        _say("  本窗口 20 秒后自动关闭……", C_GREY)
        time.sleep(20)
        return 1

    _install_flush_on_close(mon)

    # --- 硬件/服务概览（与源码版启动信息一致）---
    try:
        gpus, gpu_error = mon.query_gpus()
        line = mon.describe_gpus(gpus)
        if line:
            _say("   " + line, C_GREEN)
            if gpu_error:
                _say("   [注意] 硬件读数暂不可用(%s), 卡片照常显示, 温度/显存先显示 --" % gpu_error[:90],
                     C_GREY)
        else:
            _say("   [警告] 未检测到 NVIDIA 显卡：%s" % (gpu_error or "nvidia-smi 无返回"), C_AMBER)
        servers, srv_source = mon._get_servers()
        if servers:
            src_txt = "动态发现" if srv_source == "discover" else "默认配置"
            for s in servers:
                _say("   监控服务：端口 %d · %s · %s (%s)"
                     % (s["port"], s.get("label") or "?", s.get("model") or "?", src_txt))
        else:
            _say("   暂未发现 llama-server 服务（启动后自动发现，上下线会实时打印）", C_GREY)
    except Exception as exc:
        _say("   [提示] 硬件概览读取失败（不影响面板）：%s" % exc, C_GREY)

    _say()
    _say("   " + C_GREY + "以下为滚动日志：每 30 秒轻量心跳 · 服务上/下线 · 状态变化" + C_RESET)
    _say("   " + C_GREY + "实时数据请看浏览器面板 · 退出：Ctrl+C 或直接关闭本窗口" + C_RESET)
    _say()

    _warn_legacy_panels(real_port)

    url = "http://127.0.0.1:%d" % real_port
    if no_browser:
        _say("   已按 --no-browser 跳过浏览器，请手动访问 " + url, C_GREY)
    else:
        _open_or_explain(url)

    try:
        # HTTP 线程已在 start_server() 中启动 (daemon=True)，
        # 主循环每 30 秒调用一次 terminal_heartbeat() 输出轻量心跳。
        # 实时数据由浏览器面板负责，终端保持安静保活。
        while True:
            mon.terminal_heartbeat()
            time.sleep(30.0)
    except KeyboardInterrupt:
        _say()
        _say("   收到 Ctrl+C，正在退出……", C_GREY)
    finally:
        try:
            mon.flush_stats()  # 退出前落盘，别丢最后一小段
        except Exception:
            pass
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        _say("   服务已停止，端口 %d 已释放。" % real_port, C_GREEN)
    return 0


if __name__ == "__main__":
    # 兜底：真出异常时也把报错留在窗口里，别让用户看到「一闪就没」
    try:
        code = main()
    except SystemExit:
        raise
    except BaseException as exc:
        import traceback
        try:
            _say()
            _say("   [启动失败] %s: %s" % (type(exc).__name__, exc), C_AMBER)
            _say("   完整堆栈：", C_GREY)
            for line in traceback.format_exc().splitlines()[-12:]:
                _say("   " + line, C_GREY)
            _say()
        except Exception:
            import traceback as _tb
            _tb.print_exc()
        _wait_key_or_exit(20.0)
        code = 1
    sys.exit(code)
