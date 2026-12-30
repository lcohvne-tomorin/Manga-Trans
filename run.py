# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""浏览器模式入口：起服务并自动打开默认浏览器。

默认启动方式已经换成 desktop.py（内置 WebView2 窗口）；
这里由 `python desktop.py --browser` 或 start-browser.bat 调用。
"""
from __future__ import annotations

import socket
import threading
import time
import webbrowser
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

PORT = 7863


def _pick_port(preferred: int) -> int:
    for p in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return preferred


def main() -> None:
    import uvicorn

    port = _pick_port(PORT)
    url = f"http://127.0.0.1:{port}/"

    def open_later() -> None:
        time.sleep(1.6)
        webbrowser.open(url)

    threading.Thread(target=open_later, daemon=True).start()
    print(f"\n  Manga-Trans 已启动：{url}\n  关掉这个窗口即停止服务。\n", flush=True)
    uvicorn.run("manga_trans.web.app:app", host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
