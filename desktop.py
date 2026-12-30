# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""桌面入口：把 Web 界面装进内置的 WebView2 窗口，不再打开浏览器标签页。

双击 start.bat 执行的就是这个。想退回浏览器模式：`python desktop.py --browser`

设计要点：
- 服务跑在后台线程里，窗口是唯一的前台界面；关窗口 = 退程序。
- 优先复用已经在跑的实例（同一端口已有服务时不再起第二个）。
- 没装 WebView2 运行时 / 没装 pywebview 时自动降级成浏览器模式，不让用户卡死。
- pythonw 下没有 stdout，日志统一写 data/desktop.log。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

try:
    from manga_trans import __version__ as APP_VERSION
except Exception:          # 依赖还没装好时也要能弹窗报错，不能在这里崩
    APP_VERSION = ""

DEFAULT_PORT = 7863
LOG_PATH = ROOT / "data" / "desktop.log"
WEBVIEW2_DOWNLOAD = "https://developer.microsoft.com/microsoft-edge/webview2/"

MB_OK = 0x00
MB_OKCANCEL = 0x01
MB_YESNO = 0x04
MB_ICONERROR = 0x10
MB_ICONWARNING = 0x30
MB_DEFBUTTON2 = 0x100
IDOK, IDCANCEL, IDYES = 1, 2, 6


def _set_app_user_model_id() -> None:
    """让任务栏把窗口归到「Manga-Trans」而不是「Python」，图标也就不会被换回 python 的。"""
    import ctypes

    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MangaTrans.Desktop.1")
    except Exception:
        pass


def enable_dpi_awareness() -> None:
    """必须在 import webview 之前调用。

    否则进程是 DPI  unaware，125% 缩放下整个窗口被系统位图拉伸，中文会发虚。
    只用 System Aware（不是 PerMonitorV2）：.NET Framework 的 WinForms 对后者支持不完整。
    """
    import ctypes

    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(-2)  # SYSTEM_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # SYSTEM_DPI_AWARE
    except Exception:
        pass

# ------------------------------------------------------------------ 基础工具

def log(msg: str) -> None:
    """pythonw 下 sys.stdout 是 None，所以只往文件写；有控制台时顺手打一份。"""
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def msgbox(text: str, title: str = "Manga-Trans", flags: int = MB_ICONERROR) -> int:
    try:
        import ctypes

        return int(ctypes.windll.user32.MessageBoxW(None, text, title, flags))
    except Exception:
        return 0


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def pick_port(preferred: int, span: int = 20) -> int:
    for p in range(preferred, preferred + span):
        if not port_open(p):
            return p
    return preferred


def health(port: int, timeout: float = 0.8) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def job_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/job", timeout=1.2) as r:
            return bool(json.loads(r.read().decode("utf-8")).get("running"))
    except Exception:
        return False


# ------------------------------------------------------------------ 环境探测

def webview2_version() -> str | None:
    """读注册表判断 WebView2 Evergreen 运行时是否装了（不依赖 reg.exe）。"""
    try:
        import winreg
    except Exception:
        return None

    guid = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    paths = [
        rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}",
        rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}",
    ]
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for path in paths:
            for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
                try:
                    with winreg.OpenKey(root, path, 0, winreg.KEY_READ | view) as k:
                        ver, _ = winreg.QueryValueEx(k, "pv")
                        if ver and str(ver) != "0.0.0.0":
                            return str(ver)
                except OSError:
                    continue
    return None


# ------------------------------------------------------------------ 服务

def start_server(port: int):
    """在后台线程起 uvicorn，返回 (server, thread)。"""
    import uvicorn

    from manga_trans.web.app import app as fastapi_app

    config = uvicorn.Config(fastapi_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    return server, thread


def wait_ready(port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if health(port):
            return True
        time.sleep(0.25)
    return False


# ------------------------------------------------------------------ 窗口

SPLASH_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Manga-Trans</title>
<style>
  html,body{height:100%;margin:0}
  body{display:grid;place-items:center;background:#0b0d12;color:#e6e9f0;
       font:14px/1.6 "Microsoft YaHei UI","Segoe UI",sans-serif;user-select:none}
  .wrap{display:flex;flex-direction:column;align-items:center;gap:18px}
  .logo{width:58px;height:58px;border-radius:16px;display:grid;place-items:center;
        background:linear-gradient(135deg,#5b8cff,#7c6cf6);box-shadow:0 6px 24px rgba(91,140,255,.35)}
  .name{font-weight:700;font-size:17px;letter-spacing:.2px}
  .tip{color:#8b93a7;font-size:12.5px}
  .bar{width:190px;height:3px;border-radius:2px;background:#1e2434;overflow:hidden;position:relative}
  .bar::after{content:"";position:absolute;inset:0;width:38%;border-radius:2px;
              background:linear-gradient(90deg,transparent,#5b8cff,transparent);
              animation:slide 1.15s ease-in-out infinite}
  @keyframes slide{0%{transform:translateX(-100%)}100%{transform:translateX(320%)}}
</style></head>
<body><div class="wrap">
  <div class="logo"><svg width="26" height="26" viewBox="0 0 24 24" fill="none"
    stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
    <path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H19a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H9l-5 3V5.5z"/>
    <path d="M9 8h6M9 12h4"/></svg></div>
  <div class="name">Manga-Trans</div>
  <div class="bar"></div>
  <div class="tip">正在启动本地服务…</div>
</div></body></html>"""

ERROR_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>启动失败</title>
<style>
  html,body{height:100%;margin:0}
  body{display:grid;place-items:center;background:#0b0d12;color:#e6e9f0;
       font:14px/1.7 "Microsoft YaHei UI","Segoe UI",sans-serif}
  .box{max-width:520px;padding:26px 28px;border:1px solid #2a3040;border-radius:14px;background:#111521}
  h1{font-size:16px;margin:0 0 10px}
  p{margin:0 0 8px;color:#aab2c5;font-size:13px}
  code{color:#7fa5ff;font-size:12.5px;word-break:break-all}
</style></head>
<body><div class="box">
  <h1>本地服务没起来</h1>
  <p>可能是端口被占用，或者依赖没装全。</p>
  <p>详细错误写在：<br><code>data\\desktop.log</code></p>
  <p>关掉这个窗口重试，或者运行 <code>start-browser.bat</code> 用浏览器打开。</p>
</div></body></html>"""


# ------------------------------------------------------------------ 窗口尺寸

def _work_area() -> tuple[int, int, int, int]:
    """可用桌面区域（不含任务栏），单位与窗口尺寸同一坐标系。"""
    import ctypes

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    r = RECT()
    if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
        return r.left, r.top, r.right - r.left, r.bottom - r.top
    return 0, 0, 1920, 1080


def _dpi_scale() -> float:
    """进程不是 DPI 感知时，系统已经把坐标虚拟化过，不能再除一次。"""
    import ctypes

    try:
        aware = ctypes.c_int()
        ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(aware))
        if aware.value == 0:  # PROCESS_DPI_UNAWARE
            return 1.0
        return max(1.0, ctypes.windll.user32.GetDpiForSystem() / 96.0)
    except Exception:
        return 1.0


def window_geometry() -> tuple[int, int, int, int]:
    """按屏幕可用区域算一个"放得下"的初始尺寸——1080p 开 125% 缩放时，
    写死的 1480x920 会被 WinForms 放大到 1850x1150，比屏幕还高。"""
    _, _, wa_w, wa_h = _work_area()
    scale = _dpi_scale()
    logical_w, logical_h = wa_w / scale, wa_h / scale
    width = int(min(1480, max(960, logical_w - 140)))
    height = int(min(920, max(640, logical_h - 140)))
    return width, height, int((logical_w - width) / 2), int((logical_h - height) / 2)


def make_closing_guard(port: int):
    """返回 False 会取消关窗（pywebview 语义：任一 False 即取消）。"""

    def on_closing():
        if job_running(port):
            ans = msgbox(
                "还有任务在跑，现在退出会中断它：已完成的页会保留，"
                "正在翻译的那一批会丢掉。\n\n仍要退出吗？",
                "任务正在运行",
                MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2,
            )
            if ans != IDYES:
                log("用户取消退出（任务运行中）")
                return False
        return True

    return on_closing


def _boot_into_window(window, port: int, reuse: bool, state: dict) -> None:
    """窗口先显示启动画面，服务就绪后再导航到真正的界面。"""
    url = f"http://127.0.0.1:{port}/"
    try:
        if not reuse:
            server, thread = start_server(port)
            state["server"], state["thread"] = server, thread
            log(f"服务启动中：127.0.0.1:{port}")
        if not wait_ready(port):
            state["ok"] = False
            log("服务启动超时")
            window.load_html(ERROR_HTML)
            return
        log(f"服务已就绪，载入界面：{url}")
        window.load_url(url)
    except Exception:
        state["ok"] = False
        log("启动过程异常\n" + traceback.format_exc())
        try:
            window.load_html(ERROR_HTML)
        except Exception:
            pass


def open_window(port: int, reuse: bool, state: dict) -> None:
    """阻塞：直到窗口被关闭。"""
    import webview

    from manga_trans import __version__

    title = f"Manga-Trans v{__version__}"
    width, height, x, y = window_geometry()
    log(f"窗口尺寸 {width}x{height} @({x},{y})")
    window = webview.create_window(
        title,
        html=SPLASH_HTML,
        width=width,
        height=height,
        x=x,
        y=y,
        min_size=(960, 620),
        background_color="#0b0d12",
        text_select=True,
    )
    window.events.closing += make_closing_guard(port)
    log(f"创建窗口：{title}")
    threading.Thread(
        target=_boot_into_window, args=(window, port, reuse, state), daemon=True
    ).start()
    icon = ROOT / "icon.ico"
    # private_mode=False 才能保留主题/最近目录/自动渲染开关这些 localStorage 设置
    webview.start(
        debug=False,
        private_mode=False,
        icon=str(icon) if icon.is_file() else None,
    )
    log("窗口已关闭")


# ------------------------------------------------------------------ 降级

def run_in_browser(reason: str) -> None:
    log(f"降级到浏览器模式：{reason}")
    try:
        import run as browser_runner

        browser_runner.main()
    except Exception:
        log("浏览器模式也失败了\n" + traceback.format_exc())
        msgbox("启动失败，详情见 data/desktop.log", "Manga-Trans")


# ------------------------------------------------------------------ 主流程

def preload_winforms(attempts: int = 3) -> bool:
    """在起服务之前，先把 pywebview 的 WinForms 后端导入好。

    pywebview 的 WinForms 后端在 **import 时**就做 `clr.AddReference('System.Windows.Forms')`。
    这一步偶尔会失败（data/desktop.log 里那种「未能加载文件或程序集 System.Windows.Forms…
    系统找不到指定的文件」，实测同一台机器三次启动失败两次），而失败点落在
    `webview.start()` 里，窗口建到一半崩掉、服务线程却已经跑起来——进程退不出、端口被占，
    就成了「没有窗口的孤儿」。
    提前导入 + 失败重试，把这种抖动挡在「服务都还没起」的阶段：重试都失败就走浏览器模式。
    """
    for i in range(attempts):
        try:
            import webview.platforms.winforms  # noqa: F401
            if i:
                log(f"WinForms 后端第 {i + 1} 次导入成功")
            return True
        except Exception:
            log(f"WinForms 后端导入失败（第 {i + 1}/{attempts} 次）\n" + traceback.format_exc())
            time.sleep(0.6)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Manga-Trans 桌面启动器")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--browser", action="store_true", help="不用内置窗口，改用默认浏览器")
    args = parser.parse_args()

    enable_dpi_awareness()
    _set_app_user_model_id()

    if args.browser:
        run_in_browser("显式指定 --browser")
        return 0

    # 1) 组件检查
    try:
        import webview  # noqa: F401
    except Exception:
        log("导入 pywebview 失败\n" + traceback.format_exc())
        msgbox("没装桌面组件 pywebview，改用浏览器打开。\n\n想用桌面窗口，先跑一次 setup.bat。",
               "缺少桌面组件", MB_OK | MB_ICONWARNING)
        run_in_browser("pywebview 不可用")
        return 0

    # 1.5) 先把 WinForms 后端装好（必须在起服务之前，见函数注释）
    if not preload_winforms():
        msgbox("桌面窗口组件（.NET WinForms）这次没能加载，已改用浏览器打开。\n\n"
               "重开一次通常就正常；反复出现就把 data/desktop.log 发我。",
               "窗口组件加载失败", MB_OK | MB_ICONWARNING)
        run_in_browser("WinForms 后端加载失败")
        return 0

    ver = webview2_version()
    if not ver:
        log("未检测到 WebView2 运行时")
        ans = msgbox(
            "没检测到 Microsoft Edge WebView2 运行时，内置窗口用不了。\n\n"
            "点「确定」打开官方下载页（装完重开本程序就正常了）；\n点「取消」先用浏览器打开。",
            "缺少 WebView2 运行时",
            MB_OKCANCEL | MB_ICONWARNING,
        )
        if ans == IDOK:
            import webbrowser

            webbrowser.open(WEBVIEW2_DOWNLOAD)
            return 0
        run_in_browser("WebView2 运行时缺失")
        return 0
    log(f"WebView2 运行时 {ver}")

    # 2) 端口：已有实例就复用，否则挑一个空闲的
    port = args.port
    probe = health(port)
    reuse = bool(probe)
    if reuse and APP_VERSION and probe.get("version") and probe["version"] != APP_VERSION:
        # 只看「端口上有没有服务」会踩坑：升级后没关旧窗口就双击 start.bat，
        # 新窗口连到的是旧代码起的服务，用户以为升级了，跑的其实还是旧版。
        log(f"端口 {port} 上是旧版本 {probe['version']}（当前 {APP_VERSION}），不复用，另起一个")
        reuse = False
    if reuse:
        log(f"复用已在运行的实例：127.0.0.1:{port}")
    else:
        port = pick_port(args.port)
        log(f"将启动新服务：127.0.0.1:{port}")

    # 3) 窗口（内部负责启动服务并导航）
    state = {"ok": True, "server": None, "thread": None}
    try:
        open_window(port, reuse, state)
    except Exception:
        log("窗口启动失败\n" + traceback.format_exc())
        # 这里必须收干净：以前窗口失败时服务线程还在跑，进程退不出去（非 daemon 线程），
        # 结果留下一个「没有窗口、却占着 7863 端口」的 pythonw，下次启动还会连到它。
        server, thread = state.get("server"), state.get("thread")
        if server is not None:
            server.should_exit = True
            if thread is not None:
                thread.join(30)
        msgbox("窗口没能打开，改用浏览器打开。详情见 data/desktop.log",
               "Manga-Trans", MB_OK | MB_ICONWARNING)
        if reuse:
            # 复用的那个服务是别的进程在跑，直接把浏览器指过去，不用再起一个
            import webbrowser

            webbrowser.open(f"http://127.0.0.1:{port}/")
        else:
            run_in_browser("窗口启动失败")
        return 0

    # 4) 收尾：让 uvicorn 自己退出，别硬杀进程
    server, thread = state["server"], state["thread"]
    if server is not None:
        server.should_exit = True
        if thread is not None:
            thread.join(30)
    log("已退出")
    return 0 if state["ok"] else 1


if __name__ == "__main__":
    # pythonw 下 stdout/stderr 都是 None，logging 会炸；统一丢到空设备
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        log("未捕获异常\n" + traceback.format_exc())
        msgbox("启动时出错了，详情见 data/desktop.log", "Manga-Trans", MB_OK | MB_ICONERROR)
        sys.exit(1)
