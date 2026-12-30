# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""调用 Windows 原生「选择文件夹」对话框。

浏览器出于安全限制拿不到本地真实路径，所以选择动作必须由服务端完成：
这里用 COM 的 IFileDialog（FOS_PICKFOLDERS），也就是资源管理器里那个新版
文件夹选择框，不是 tkinter 的老式树形框。

拿不到原生对话框时（非 Windows、COM 不可用、环境无桌面）退回 tkinter，
再不行由调用方退回页面内目录浏览器。
"""
from __future__ import annotations

import ctypes
import os
import queue
import threading
import time
from ctypes import wintypes
from typing import Any

CLSCTX_INPROC_SERVER = 0x1
_PICK_DEBUG = bool(os.environ.get("MANGA_TRANS_DEBUG_PICKER"))
COINIT_APARTMENTTHREADED = 0x2
FOS_PICKFOLDERS = 0x00000020
FOS_FORCEFILESYSTEM = 0x00000040
FOS_PATHMUSTEXIST = 0x00000800
SIGDN_FILESYSPATH = 0x80058000
ERROR_CANCELLED = 0x800704C7


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(text: str) -> GUID:
    ole32 = ctypes.WinDLL("ole32")
    g = GUID()
    ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    return g


class _Vtbl:
    """极简 COM 调用工具：按虚表下标取函数并给出签名。"""

    def __init__(self, ptr: int):
        self.ptr = ptr
        addr = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        self.vtbl = ctypes.cast(addr, ctypes.POINTER(ctypes.c_void_p))

    def call(self, index: int, restype, *argtypes):
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        fn = proto(self.vtbl[index])
        return lambda *args: fn(self.ptr, *args)


def _foreground_hwnd() -> int:
    try:
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _find_thread_dialog(tid: int) -> int:
    """在本线程（对话框所属线程）创建的窗口里找类名 #32770 的那个。"""
    u = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, buf, 256)
        if buf.value == "#32770":
            found.append(hwnd)
        return True

    u.EnumThreadWindows(tid, cb, 0)
    return found[0] if found else 0


def _bring_to_front(hwnd: int) -> bool:
    """把窗口顶到前台。

    Windows 的前台锁会拒绝「非前台进程」的抢焦点请求，所以先 AttachThreadInput
    挂到当前前台线程的输入队列上，再 SetForegroundWindow——这是标准绕法。
    """
    u = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    ok = False
    attached = False
    fg_tid = 0
    try:
        fg = u.GetForegroundWindow()
        if fg:
            fg_tid = u.GetWindowThreadProcessId(fg, None)
        cur = k32.GetCurrentThreadId()
        if fg_tid and fg_tid != cur:
            attached = bool(u.AttachThreadInput(cur, fg_tid, True))

        u.ShowWindow(hwnd, 5)            # SW_SHOW
        u.BringWindowToTop(hwnd)
        ok = bool(u.SetForegroundWindow(hwnd))
        # 一直保持置顶到对话框关闭：即使抢焦点失败，也不会被浏览器窗口盖住。
        # 注意 HWND_TOPMOST(-1) 必须用 c_void_p 传，直接给 Python int 在 64 位下会被
        # 当成 32 位的 0xFFFFFFFF，句柄无效 → SetWindowPos 静默失败。
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u.SetWindowPos.restype = wintypes.BOOL
        u.SetWindowPos(hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0001 | 0x0002)
        # 任务栏闪一下，万一是被全屏程序挡着也有提示
        try:
            class _FlashInfo(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("hwnd", wintypes.HWND),
                    ("dwFlags", wintypes.DWORD),
                    ("uCount", wintypes.UINT),
                    ("dwTimeout", wintypes.DWORD),
                ]

            info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 0x00000002 | 0x00000004, 3, 0)
            u.FlashWindowEx(ctypes.byref(info))
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if attached:
            try:
                u.AttachThreadInput(k32.GetCurrentThreadId(), fg_tid, False)
            except Exception:
                pass
    return ok


def _watch_dialog(tid: int, stop: threading.Event) -> None:
    """对话框一创建就把它顶到前台；之后 1.5 秒内再补几次，防止被别的窗口抢走。"""
    deadline = time.time() + 8.0
    hwnd = 0
    while time.time() < deadline and not stop.is_set():
        hwnd = _find_thread_dialog(tid)
        if hwnd:
            break
        time.sleep(0.06)
    if _PICK_DEBUG:
        print("[picker] watcher 找到对话框:", hwnd, flush=True)
    if not hwnd:
        return
    for _ in range(4):
        if stop.is_set():
            return
        ok = _bring_to_front(hwnd)
        if _PICK_DEBUG:
            ex = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
            print(f"[picker] 置前 ok={ok} exstyle=0x{ex & 0xFFFFFFFF:X}", flush=True)
        time.sleep(0.25)


def _set_initial_folder(dlg: _Vtbl, path: str) -> None:
    """把对话框的起始位置设到指定目录；失败就算了，不影响主流程。

    走 ILCreateFromPathW -> SHCreateItemFromIDList 这条路，
    比 SHCreateItemFromParsingName 稳妥（后者在 shell32 里是无后缀导出，参数易错）。
    """
    try:
        shell32 = ctypes.WinDLL("shell32")
        ole32 = ctypes.WinDLL("ole32")

        path = os.path.normpath(path)  # 统一成反斜杠，避免 ILCreateFromPathW 挑食
        create_pidl = shell32.ILCreateFromPathW
        create_pidl.restype = ctypes.c_void_p
        create_pidl.argtypes = [ctypes.c_wchar_p]
        pidl = create_pidl(path)
        if not pidl:
            return
        try:
            make_item = shell32.SHCreateItemFromIDList
            make_item.restype = ctypes.c_long
            iid_type = ctypes.POINTER(GUID)
            make_item.argtypes = [ctypes.c_void_p, iid_type, ctypes.POINTER(ctypes.c_void_p)]

            iid_item = _guid("{43826D1E-E718-42EE-BC55-A1E261C37BFE}")  # IShellItem
            psi = ctypes.c_void_p()
            if make_item(pidl, ctypes.byref(iid_item), ctypes.byref(psi)) != 0 or not psi.value:
                return
            try:
                # SetDefaultFolder(11) + SetFolder(12) 都设一遍：
                # 前者管「没有历史记录时用哪个」，后者管「这次从哪打开」，
                # 只设后者会被资源管理器的上次位置盖掉。
                dlg.call(11, ctypes.c_long, ctypes.c_void_p)(psi.value)
                dlg.call(12, ctypes.c_long, ctypes.c_void_p)(psi.value)
            finally:
                _Vtbl(psi.value).call(2, ctypes.c_ulong)()               # Release
        finally:
            ole32.CoTaskMemFree(ctypes.c_void_p(pidl))
    except Exception:
        pass


def _show_dialog(title: str, initial: str) -> str | None:
    ole32 = ctypes.WinDLL("ole32")

    ole32.CoInitializeEx.restype = ctypes.c_long
    hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    co_inited = hr in (0, 1)  # S_OK / S_FALSE；RPC_E_CHANGED_MODE 时不可配对 CoUninitialize
    try:
        pfd = ctypes.c_void_p()
        clsid = _guid("{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}")  # FileOpenDialog
        iid = _guid("{42F85136-DB7E-439C-85F1-E4075D135FC8}")    # IFileDialog
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER, ctypes.byref(iid), ctypes.byref(pfd)
        )
        if hr != 0 or not pfd:
            raise OSError(f"CoCreateInstance 失败 hr=0x{hr & 0xFFFFFFFF:08X}")

        dlg = _Vtbl(pfd.value)
        try:
            get_opts = dlg.call(10, ctypes.c_long, ctypes.POINTER(wintypes.DWORD))
            opts = wintypes.DWORD()
            if get_opts(ctypes.byref(opts)) == 0:
                opts.value |= FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST
                dlg.call(9, ctypes.c_long, wintypes.DWORD)(opts.value)

            set_title = dlg.call(17, ctypes.c_long, ctypes.c_wchar_p)
            set_title(title or "选择文件夹")

            # 打开时定位到上次用过的目录
            if initial and os.path.isdir(initial):
                _set_initial_folder(dlg, initial)

            # owner 只能用本进程的窗口：跨进程传浏览器 HWND 会让 Show 直接返回 E_FAIL
            k32 = ctypes.windll.kernel32
            tid = k32.GetCurrentThreadId()
            stop = threading.Event()
            watcher = threading.Thread(target=_watch_dialog, args=(tid, stop), daemon=True)
            watcher.start()

            show = dlg.call(3, ctypes.c_long, wintypes.HWND)
            try:
                hr = show(None)
            finally:
                stop.set()
            if hr == ERROR_CANCELLED - 0x100000000 or (hr & 0xFFFFFFFF) == ERROR_CANCELLED:
                return None
            if hr != 0:
                raise OSError(f"对话框返回 hr=0x{hr & 0xFFFFFFFF:08X}")

            get_result = dlg.call(20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
            psi = ctypes.c_void_p()
            if get_result(ctypes.byref(psi)) != 0 or not psi:
                return None

            item = _Vtbl(psi.value)
            try:
                get_name = item.call(
                    5, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_wchar_p)
                )
                name = ctypes.c_wchar_p()
                hr = get_name(SIGDN_FILESYSPATH, ctypes.byref(name))
                if hr != 0 or not name.value:
                    return None
                path = str(name.value)
                ole32.CoTaskMemFree(ctypes.cast(name, ctypes.c_void_p))
                return path
            finally:
                item.call(2, ctypes.c_ulong)()  # Release
        finally:
            dlg.call(2, ctypes.c_ulong)()      # Release
    finally:
        if co_inited:
            ole32.CoUninitialize()


def _tk_fallback(title: str, initial: str) -> str | None:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        path = filedialog.askdirectory(
            title=title or "选择文件夹",
            initialdir=initial or os.path.expanduser("~"),
            mustexist=True,
        )
        return path or None
    finally:
        root.destroy()


def pick_folder(title: str = "选择文件夹", initial: str = "") -> str | None:
    """弹原生目录选择框。取消返回 None。必须在独立线程里跑（COM 需要 STA + 消息循环）。"""
    if os.name != "nt":
        return _tk_fallback(title, initial)

    box: queue.Queue[Any] = queue.Queue()

    def worker() -> None:
        try:
            box.put(_show_dialog(title, initial))
        except Exception as e:  # noqa: BLE001
            try:
                box.put(_tk_fallback(title, initial))
            except Exception:
                box.put(e)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    result = box.get()
    if isinstance(result, Exception):
        raise result
    return result
