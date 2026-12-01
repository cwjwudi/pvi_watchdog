#!/usr/bin/env python3
"""Tkinter GUI + native Win32 system tray icon for B&R PVI 6 Watchdog (pure stdlib)."""

from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
from datetime import datetime
import logging
import queue
import struct
import threading
import tkinter as tk
from tkinter import scrolledtext, ttk
from typing import Callable
import zlib

from pvi_watchdog import (
    PviLicenseClient,
    WatchdogController,
    WatchdogSnapshot,
    format_duration,
)


# Win32 constants
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

MENU_ID_RESTORE = 1001
MENU_ID_REFRESH = 1002
MENU_ID_RESTART = 1003
MENU_ID_EXIT = 1004

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    if struct.calcsize("P") == 4:
        _pack_ = 1
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ole32 = ctypes.WinDLL("ole32", use_last_error=True)

_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wintypes.ATOM
_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
_user32.DefWindowProcW.restype = LRESULT
_user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.GetMessageW.restype = wintypes.BOOL
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = LRESULT
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
_user32.PostMessageW.restype = wintypes.BOOL
_user32.PostQuitMessage.argtypes = [ctypes.c_int]
_user32.PostQuitMessage.restype = None
_user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterWindowMessageW.restype = wintypes.UINT

_user32.CreatePopupMenu.argtypes = []
_user32.CreatePopupMenu.restype = wintypes.HMENU
_user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
_user32.AppendMenuW.restype = wintypes.BOOL
_user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
_user32.SetMenuDefaultItem.restype = wintypes.BOOL
_user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.LPVOID,
]
_user32.TrackPopupMenu.restype = wintypes.BOOL
_user32.DestroyMenu.argtypes = [wintypes.HMENU]
_user32.DestroyMenu.restype = wintypes.BOOL
_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.GetParent.argtypes = [wintypes.HWND]
_user32.GetParent.restype = wintypes.HWND

_user32.CreateIconFromResourceEx.argtypes = [
    ctypes.c_char_p,
    wintypes.DWORD,
    wintypes.BOOL,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_user32.CreateIconFromResourceEx.restype = wintypes.HICON
_user32.DestroyIcon.argtypes = [wintypes.HICON]
_user32.DestroyIcon.restype = wintypes.BOOL

_shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_shell32.Shell_NotifyIconW.restype = wintypes.BOOL


# State color theme: category -> (badge_bg, badge_fg, icon_rgb, display_text)
STATE_STYLES: dict[str, tuple[str, str, tuple[int, int, int], str]] = {
    "trial": ("#2563EB", "#FFFFFF", (37, 99, 235), "TRIAL (未注册试用中)"),
    "runtime": ("#16A34A", "#FFFFFF", (22, 163, 74), "RUNTIME (已授权)"),
    "locked": ("#DC2626", "#FFFFFF", (220, 38, 38), "LOCKED (已锁定)"),
    "stopped": ("#DC2626", "#FFFFFF", (220, 38, 38), "未运行 (Pvi6Man 已停止)"),
    "error": ("#DC2626", "#FFFFFF", (220, 38, 38), "查询异常"),
    "restarting": ("#D97706", "#FFFFFF", (217, 119, 6), "正在重启 PVI..."),
    "undefined": ("#475569", "#FFFFFF", (71, 85, 105), "IDLE / UNDEFINED (等待连接)"),
    "unknown": ("#64748B", "#FFFFFF", (100, 116, 139), "检测中..."),
}


def make_badge_png(rgb: tuple[int, int, int], size: int = 32) -> bytes:
    """Generate a crisp anti-aliased circular badge PNG in memory using pure stdlib."""
    r, g, b = rgb
    cx = cy = (size - 1) / 2.0
    outer_r = size * 0.45
    ring_r = size * 0.24
    ring_half_w = max(1.3, size * 0.055)
    rows: list[bytes] = []

    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            dx = x - cx
            dy = y - cy
            d = (dx * dx + dy * dy) ** 0.5
            if d > outer_r + 1.0:
                row.extend((0, 0, 0, 0))
            else:
                alpha = 255 if d <= outer_r else int(max(0.0, 1.0 - (d - outer_r)) * 255)
                # Subtle white ring with a tiny gap at top-right (refresh/watchdog feel)
                ring_dist = abs(d - ring_r)
                in_gap = (dx > 0 and dy < 0 and abs(dx - (-dy)) < size * 0.12)
                if ring_dist <= ring_half_w and not in_gap:
                    row.extend((255, 255, 255, alpha))
                else:
                    row.extend((r, g, b, alpha))
        rows.append(bytes(row))

    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )


def _create_hicon_from_png(png_bytes: bytes, size: int = 32) -> wintypes.HICON:
    return _user32.CreateIconFromResourceEx(
        png_bytes,
        len(png_bytes),
        True,
        0x00030000,
        size,
        size,
        0,
    )


class Win32TrayIcon:
    """Native Windows system tray icon running its own hidden Win32 message loop."""

    def __init__(
        self,
        on_restore: Callable[[], None],
        on_refresh: Callable[[], None],
        on_restart: Callable[[], None],
        on_exit: Callable[[], None],
        initial_tooltip: str = "PVI 6 Auto Watchdog",
    ) -> None:
        self._on_restore = on_restore
        self._on_refresh = on_refresh
        self._on_restart = on_restart
        self._on_exit = on_exit

        self._lock = threading.Lock()
        self._ready_event = threading.Event()
        self._hwnd: wintypes.HWND | None = None
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._class_name = f"Pvi6WatchdogTrayClass_{id(self)}"
        self._taskbar_created_msg = _user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc = WNDPROC(self._window_proc)
        self._icons: dict[str, wintypes.HICON] = {}
        self._current_category = "unknown"
        self._current_tooltip = initial_tooltip[:127]
        self._icon_added = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run_message_loop,
            name="pvi-tray-win32",
            daemon=True,
        )
        self._thread.start()
        self._ready_event.wait(timeout=5.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def _build_icons(self) -> None:
        for cat, (_bg, _fg, rgb, _text) in STATE_STYLES.items():
            png = make_badge_png(rgb, size=32)
            hicon = _create_hicon_from_png(png, size=32)
            if hicon:
                self._icons[cat] = hicon

    def _destroy_icons(self) -> None:
        for hicon in self._icons.values():
            if hicon:
                _user32.DestroyIcon(hicon)
        self._icons.clear()

    def _make_nid(self, flags: int) -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._icons.get(self._current_category) or next(iter(self._icons.values()), None)
        nid.szTip = self._current_tooltip[:127]
        return nid

    def _add_tray_icon(self) -> None:
        with self._lock:
            if not self._hwnd:
                return
            nid = self._make_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
            if _shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                self._icon_added = True

    def _remove_tray_icon(self) -> None:
        with self._lock:
            if self._hwnd and self._icon_added:
                nid = self._make_nid(0)
                _shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                self._icon_added = False

    def update(self, category: str, tooltip: str) -> None:
        tip = tooltip[:127]
        with self._lock:
            if not self._hwnd or not self._icon_added:
                self._current_category = category
                self._current_tooltip = tip
                return
            if category == self._current_category and tip == self._current_tooltip:
                return
            self._current_category = category
            self._current_tooltip = tip
            nid = self._make_nid(NIF_ICON | NIF_TIP)
            _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def show_balloon(self, title: str, message: str) -> None:
        with self._lock:
            if not self._hwnd or not self._icon_added:
                return
            nid = self._make_nid(NIF_INFO)
            nid.szInfoTitle = title[:63]
            nid.szInfo = message[:255]
            nid.dwInfoFlags = NIIF_INFO
            nid.uTimeoutOrVersion = 3000
            _shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _show_context_menu(self, hwnd: wintypes.HWND) -> None:
        menu = _user32.CreatePopupMenu()
        if not menu:
            return
        try:
            _user32.AppendMenuW(menu, MF_STRING, MENU_ID_RESTORE, "打开监控窗口")
            _user32.SetMenuDefaultItem(menu, MENU_ID_RESTORE, False)
            _user32.AppendMenuW(menu, MF_STRING, MENU_ID_REFRESH, "立即刷新状态")
            _user32.AppendMenuW(menu, MF_STRING, MENU_ID_RESTART, "立即重启 PVI")
            _user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            _user32.AppendMenuW(menu, MF_STRING, MENU_ID_EXIT, "退出监控")

            pt = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(pt))
            _user32.SetForegroundWindow(hwnd)
            cmd = _user32.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            _user32.PostMessageW(hwnd, WM_NULL, 0, 0)

            if cmd == MENU_ID_RESTORE:
                self._on_restore()
            elif cmd == MENU_ID_REFRESH:
                self._on_refresh()
            elif cmd == MENU_ID_RESTART:
                self._on_restart()
            elif cmd == MENU_ID_EXIT:
                self._on_exit()
        finally:
            _user32.DestroyMenu(menu)

    def _window_proc(
        self,
        hwnd: wintypes.HWND,
        msg: int,
        wparam: int,
        lparam: int,
    ) -> int:
        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            if event == WM_LBUTTONDBLCLK:
                self._on_restore()
                return 0
            if event == WM_RBUTTONUP:
                self._show_context_menu(hwnd)
                return 0
        elif msg == self._taskbar_created_msg and self._taskbar_created_msg != 0:
            self._add_tray_icon()
            return 0
        elif msg == WM_CLOSE:
            self._remove_tray_icon()
            _user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            _user32.PostQuitMessage(0)
            return 0

        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def ensure_added(self) -> bool:
        if self._icon_added:
            return True
        self._add_tray_icon()
        return self._icon_added

    def _run_message_loop(self) -> None:
        co_ok = _ole32.CoInitializeEx(None, 0x2) in (0, 1)  # COINIT_APARTMENTTHREADED
        try:
            self._build_icons()

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = self._hinstance
            wc.lpszClassName = self._class_name

            atom = _user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                self._ready_event.set()
                self._destroy_icons()
                return

            hwnd = _user32.CreateWindowExW(
                0,
                self._class_name,
                "PVI6WatchdogTrayWindow",
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                self._hinstance,
                None,
            )
            self._hwnd = hwnd
            if not hwnd:
                _user32.UnregisterClassW(self._class_name, self._hinstance)
                self._ready_event.set()
                self._destroy_icons()
                return

            self._add_tray_icon()
            self._ready_event.set()

            msg = wintypes.MSG()
            while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))

            self._remove_tray_icon()
            self._hwnd = None
            _user32.UnregisterClassW(self._class_name, self._hinstance)
            self._destroy_icons()
        finally:
            if co_ok:
                _ole32.CoUninitialize()


class _TkQueueLogHandler(logging.Handler):
    """Push formatted log lines into a thread-safe queue consumed by Tkinter."""

    def __init__(self, log_queue: queue.Queue[tuple[int, str]]) -> None:
        super().__init__()
        self._queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._queue.put_nowait((record.levelno, msg))
        except Exception:
            pass


class WatchdogApp:
    """Tkinter dashboard with live 1-second refresh and minimize-to-system-tray."""

    MAX_LOG_LINES = 500

    def __init__(
        self,
        args: argparse.Namespace,
        client: PviLicenseClient,
        logger: logging.Logger,
    ) -> None:
        self.args = args
        self.logger = logger
        self.controller = WatchdogController(args, client, logger)

        self._log_queue: queue.Queue[tuple[int, str]] = queue.Queue()
        self._log_handler = _TkQueueLogHandler(self._log_queue)
        self._log_handler.setLevel(logging.DEBUG if args.verbose else logging.INFO)
        self._log_handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s [%(levelname)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        self.logger.addHandler(self._log_handler)

        self._is_hidden = False
        self._suppress_unmap = False
        self._balloon_shown = False
        self._exiting = False
        self._last_icon_category = ""

        self._enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.title("PVI 6 Auto Watchdog")
        self.root.geometry("760x500")
        self.root.minsize(640, 420)

        self._tk_icons: dict[str, tk.PhotoImage] = {}
        self._build_tk_icons()
        self._apply_window_icon("unknown")

        self._close_to_tray_var = tk.BooleanVar(value=False)

        self._build_ui()
        self._bind_window_events()

        self.tray = Win32TrayIcon(
            on_restore=lambda: self._schedule_ui(self.restore_from_tray),
            on_refresh=lambda: self._schedule_ui(self._on_refresh_click),
            on_restart=lambda: self._schedule_ui(self._on_restart_click),
            on_exit=lambda: self._schedule_ui(self.quit_app),
        )
        self.tray.start()

    @staticmethod
    def _enable_dpi_awareness() -> None:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                _user32.SetProcessDPIAware()
            except Exception:
                pass

    def _build_tk_icons(self) -> None:
        for cat, (_bg, _fg, rgb, _text) in STATE_STYLES.items():
            b64 = base64.b64encode(make_badge_png(rgb, size=32)).decode("ascii")
            self._tk_icons[cat] = tk.PhotoImage(data=b64)

    def _apply_window_icon(self, category: str) -> None:
        if category == self._last_icon_category:
            return
        icon = self._tk_icons.get(category) or self._tk_icons.get("unknown")
        if icon is not None:
            self.root.iconphoto(True, icon)
            self._last_icon_category = category

    def _schedule_ui(self, fn: Callable[[], None]) -> None:
        if self._exiting:
            return
        try:
            self.root.after(0, fn)
        except tk.TclError:
            pass

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        base_font = ("Microsoft YaHei UI", 9)
        bold_font = ("Microsoft YaHei UI", 9, "bold")
        mono_font = ("Consolas", 10)
        self.root.option_add("*Font", base_font)

        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # Header + Status Badge
        header = ttk.Frame(container)
        header.pack(fill=tk.X, pady=(0, 10))

        title_col = ttk.Frame(header)
        title_col.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(
            title_col,
            text="B&R PVI 6 自动监控守护",
            font=("Microsoft YaHei UI", 12, "bold"),
        ).pack(anchor=tk.W)
        self._subtitle_var = tk.StringVar(
            value=(
                f"目录: {self.args.pvi_bin}  |  "
                f"轮询: {self.args.interval:g}s  |  "
                f"定时阈值: {self.args.max_minutes:g} 分钟"
                if self.args.max_minutes > 0
                else f"目录: {self.args.pvi_bin}  |  轮询: {self.args.interval:g}s  |  仅检测 LOCKED"
            )
        )
        ttk.Label(title_col, textvariable=self._subtitle_var, foreground="#475569").pack(anchor=tk.W)

        self._badge_label = tk.Label(
            header,
            text="检测中...",
            font=("Microsoft YaHei UI", 10, "bold"),
            bg="#64748B",
            fg="#FFFFFF",
            padx=12,
            pady=6,
        )
        self._badge_label.pack(side=tk.RIGHT, anchor=tk.CENTER)

        # Live Metrics Card
        metrics_frame = ttk.LabelFrame(container, text="实时状态（每秒自动刷新）", padding=10)
        metrics_frame.pack(fill=tk.X, pady=(0, 10))
        for col in (1, 3):
            metrics_frame.columnconfigure(col, weight=1)

        self._var_now = tk.StringVar(value="--:--:--")
        self._var_pids = tk.StringVar(value="Pvi6Man: -  |  Pvi6Mon: -")
        self._var_uptime = tk.StringVar(value="--:--:--")
        self._var_countdown = tk.StringVar(value="--:--:--")
        self._var_last_poll = tk.StringVar(value="--:--:--")
        self._var_restarts = tk.StringVar(value="0 次 (无)")

        fields = [
            (0, 0, "当前时间:", self._var_now),
            (0, 2, "进程 PID:", self._var_pids),
            (1, 0, "进程已运行:", self._var_uptime),
            (1, 2, "距定时重启:", self._var_countdown),
            (2, 0, "上次检测:", self._var_last_poll),
            (2, 2, "已重启统计:", self._var_restarts),
        ]
        for row, col, label_text, var in fields:
            ttk.Label(metrics_frame, text=label_text, foreground="#475569").grid(
                row=row, column=col, sticky=tk.W, padx=(0, 6), pady=3
            )
            ttk.Label(metrics_frame, textvariable=var, font=bold_font).grid(
                row=row, column=col + 1, sticky=tk.W, padx=(0, 16), pady=3
            )

        # Action Bar
        actions = ttk.Frame(container)
        actions.pack(fill=tk.X, pady=(0, 10))

        self._btn_refresh = ttk.Button(actions, text="立即刷新", command=self._on_refresh_click)
        self._btn_refresh.pack(side=tk.LEFT, padx=(0, 8))

        self._btn_restart = ttk.Button(actions, text="立即重启 PVI", command=self._on_restart_click)
        self._btn_restart.pack(side=tk.LEFT, padx=(0, 8))

        self._btn_tray = ttk.Button(actions, text="最小化到托盘", command=self.hide_to_tray)
        self._btn_tray.pack(side=tk.LEFT, padx=(0, 12))

        ttk.Checkbutton(
            actions,
            text="点关闭(X)时最小化到托盘",
            variable=self._close_to_tray_var,
        ).pack(side=tk.LEFT)

        ttk.Button(actions, text="退出监控", command=self.quit_app).pack(side=tk.RIGHT)

        # Live Log Box
        log_frame = ttk.LabelFrame(container, text="运行日志", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self._log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=mono_font,
            bg="#0F172A",
            fg="#E2E8F0",
            insertbackground="#E2E8F0",
            relief=tk.FLAT,
            padx=6,
            pady=6,
        )
        self._log_text.pack(fill=tk.BOTH, expand=True)
        self._log_text.tag_configure("INFO", foreground="#E2E8F0")
        self._log_text.tag_configure("DEBUG", foreground="#94A3B8")
        self._log_text.tag_configure("WARNING", foreground="#FBBF24")
        self._log_text.tag_configure("ERROR", foreground="#F87171")

        # Footer Tip
        ttk.Label(
            container,
            text="提示：点击窗口右上角「最小化(-)」或「最小化到托盘」按钮可隐藏至系统托盘，双击托盘图标重新打开。",
            foreground="#64748B",
        ).pack(anchor=tk.W, pady=(6, 0))

    def _bind_window_events(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.root.bind("<Unmap>", self._on_unmap)

    def _on_unmap(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._suppress_unmap or self._is_hidden or self._exiting:
            return
        try:
            if self.root.state() == "iconic":
                self.root.after(10, self.hide_to_tray)
        except tk.TclError:
            pass

    def _on_close_window(self) -> None:
        if self._close_to_tray_var.get():
            self.hide_to_tray()
        else:
            self.quit_app()

    def hide_to_tray(self) -> None:
        if self._is_hidden or self._exiting:
            return
        if not self.tray.ensure_added():
            self.logger.warning("当前桌面环境不可用系统托盘，保持普通最小化状态")
            return
        self._is_hidden = True
        self._suppress_unmap = True
        try:
            self.root.withdraw()
        finally:
            self._suppress_unmap = False

        if not self._balloon_shown:
            self._balloon_shown = True
            self.tray.show_balloon(
                "PVI 6 Auto Watchdog",
                "已最小化到系统托盘，双击托盘图标可重新打开窗口。",
            )

    def restore_from_tray(self) -> None:
        if self._exiting:
            return
        self._is_hidden = False
        self._suppress_unmap = True
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
            self.root.update_idletasks()
            # Ensure Windows foreground focus reliably
            try:
                hwnd = _user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
                _user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        finally:
            self.root.after(100, self._clear_suppress_unmap)

    def _clear_suppress_unmap(self) -> None:
        self._suppress_unmap = False

    def _on_refresh_click(self) -> None:
        self.controller.request_poll()

    def _on_restart_click(self) -> None:
        self.controller.request_restart("界面手动触发重启")

    def _drain_logs(self) -> None:
        batch: list[tuple[int, str]] = []
        while True:
            try:
                batch.append(self._log_queue.get_nowait())
            except queue.Empty:
                break

        if not batch:
            return

        self._log_text.configure(state=tk.NORMAL)
        for level, msg in batch:
            if level >= logging.ERROR:
                tag = "ERROR"
            elif level >= logging.WARNING:
                tag = "WARNING"
            elif level >= logging.INFO:
                tag = "INFO"
            else:
                tag = "DEBUG"
            self._log_text.insert(tk.END, msg + "\n", tag)

        # Trim old lines to bound memory
        line_count = int(self._log_text.index("end-1c").split(".")[0])
        if line_count > self.MAX_LOG_LINES:
            self._log_text.delete("1.0", f"{line_count - self.MAX_LOG_LINES}.0")

        self._log_text.see(tk.END)
        self._log_text.configure(state=tk.DISABLED)

    def _refresh_ui(self) -> None:
        if self._exiting:
            return

        self._drain_logs()
        snap: WatchdogSnapshot = self.controller.get_snapshot()
        cat = snap.state_category()
        bg, fg, _rgb, default_text = STATE_STYLES.get(cat, STATE_STYLES["unknown"])

        badge_text = default_text
        if cat == "error":
            badge_text = snap.state_label

        self._badge_label.configure(text=badge_text, bg=bg, fg=fg)
        self._apply_window_icon(cat)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._var_now.set(now_str)

        man_str = str(snap.man_pid) if snap.man_pid is not None else "未运行"
        mon_str = str(snap.mon_pid) if snap.mon_pid is not None else "未运行"
        self._var_pids.set(f"Pvi6Man: {man_str}  |  Pvi6Mon: {mon_str}")

        uptime_sec = snap.current_uptime_seconds()
        uptime_str = format_duration(uptime_sec)
        self._var_uptime.set(uptime_str)

        if cat == "runtime":
            countdown_str = "已授权 (不触发定时重启)"
        elif self.args.max_minutes <= 0:
            countdown_str = "已禁用 (仅检测 LOCKED)"
        elif cat == "trial":
            remain = snap.remaining_trial_restart_seconds(self.args.max_minutes)
            countdown_str = format_duration(remain)
        elif cat == "locked":
            countdown_str = "00:00:00 (即将重启)"
        else:
            countdown_str = "--:--:-- (非 Trial 模式)"
        self._var_countdown.set(countdown_str)

        if snap.last_poll_time is not None:
            self._var_last_poll.set(snap.last_poll_time.strftime("%Y-%m-%d %H:%M:%S"))
        else:
            self._var_last_poll.set("等待首次检测...")

        if snap.last_restart_time is not None:
            last_r = snap.last_restart_time.strftime("%H:%M:%S")
            self._var_restarts.set(f"{snap.restart_count} 次 (最近 {last_r})")
        else:
            self._var_restarts.set(f"{snap.restart_count} 次 (无)")

        restart_state = tk.DISABLED if snap.is_restarting else tk.NORMAL
        self._btn_restart.configure(state=restart_state)

        # Keep tray icon color and hover tooltip fresh every second
        tooltip = f"PVI 6 Watchdog | {snap.state_label} | 已运行 {uptime_str}"
        if cat == "trial" and self.args.max_minutes > 0:
            remain = snap.remaining_trial_restart_seconds(self.args.max_minutes)
            tooltip += f" | 剩 {format_duration(remain)}"
        self.tray.update(cat, tooltip)

        self.root.after(1000, self._refresh_ui)

    def quit_app(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        self.logger.removeHandler(self._log_handler)
        self.controller.stop(timeout=3.0)
        self.tray.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self) -> int:
        self.controller.start()
        if self.args.start_minimized:
            self.root.after(50, self.hide_to_tray)
        self.root.after(100, self._refresh_ui)
        try:
            self.root.mainloop()
        finally:
            if not self._exiting:
                self.quit_app()
        return 0


def run_gui_watchdog(
    args: argparse.Namespace,
    client: PviLicenseClient,
    logger: logging.Logger,
) -> int:
    app = WatchdogApp(args, client, logger)
    return app.run()
