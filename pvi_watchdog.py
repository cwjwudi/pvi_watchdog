#!/usr/bin/env python3
"""B&R PVI 6 Watchdog: auto-restart Pvi6Man/Pvi6Mon on LOCKED state or trial uptime limit."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading
import time


# Windows API constants
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
FILETIME_EPOCH_DIFF_100NS = 116444736000000000  # 1601-01-01 to 1970-01-01

# B&R PVI API constants (from BR.AN.PviServices / PviCom)
SET_PVICALLBACK = 0xFFFFFFFF
POBJ_ACC_LN_LICENCE_INFO = 200  # AccessTypes.License

# BR.AN.PviServices.RuntimeStates bitmask
STATE_UNDEFINED = 0x00
STATE_TRIAL = 0x01
STATE_RUNTIME = 0x02
STATE_LOCKED = 0x04

DEFAULT_PVI_BIN = Path(r"C:\Program Files (x86)\BRAutomation\PVI6\Bin")


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32FirstW.restype = wintypes.BOOL
_kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32NextW.restype = wintypes.BOOL
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
    ctypes.POINTER(FILETIME),
]
_kernel32.GetProcessTimes.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL


@dataclass
class ProcessInfo:
    pid: int
    name: str
    start_time: datetime | None

    @property
    def uptime_seconds(self) -> float | None:
        if self.start_time is None:
            return None
        delta = datetime.now(timezone.utc) - self.start_time
        return max(0.0, delta.total_seconds())


@dataclass
class LicenseStatus:
    ok: bool
    state_byte: int = 0
    error_step: str = ""
    error_code: int = 0

    @property
    def is_trial(self) -> bool:
        return self.ok and bool(self.state_byte & STATE_TRIAL)

    @property
    def is_runtime(self) -> bool:
        return self.ok and bool(self.state_byte & STATE_RUNTIME)

    @property
    def is_locked(self) -> bool:
        return self.ok and bool(self.state_byte & STATE_LOCKED)

    @property
    def label(self) -> str:
        if not self.ok:
            return f"QUERY_ERROR({self.error_step}={self.error_code})"
        parts: list[str] = []
        if self.state_byte & STATE_LOCKED:
            parts.append("LOCKED")
        if self.state_byte & STATE_RUNTIME:
            parts.append("RUNTIME")
        if self.state_byte & STATE_TRIAL:
            parts.append("TRIAL")
        if not parts:
            parts.append(f"UNDEFINED(0x{self.state_byte:02X})")
        return "+".join(parts)


@dataclass
class WatchdogSnapshot:
    man_pid: int | None = None
    mon_pid: int | None = None
    man_start_time: datetime | None = None
    fallback_start_mono: float | None = None
    status: LicenseStatus | None = None
    state_label: str = "INITIALIZING"
    last_poll_time: datetime | None = None
    last_restart_time: datetime | None = None
    restart_count: int = 0
    is_restarting: bool = False

    def current_uptime_seconds(self) -> float | None:
        if self.man_pid is None:
            return None
        if self.man_start_time is not None:
            delta = datetime.now(timezone.utc) - self.man_start_time
            return max(0.0, delta.total_seconds())
        if self.fallback_start_mono is not None:
            return max(0.0, time.monotonic() - self.fallback_start_mono)
        return None

    def remaining_trial_restart_seconds(self, max_minutes: float) -> float | None:
        if max_minutes <= 0 or self.status is None or not self.status.is_trial:
            return None
        if self.status.is_runtime or self.status.is_locked:
            return None
        uptime = self.current_uptime_seconds()
        if uptime is None:
            return None
        return max(0.0, max_minutes * 60.0 - uptime)

    def state_category(self) -> str:
        """Normalized state key for UI/tray coloring."""
        if self.is_restarting:
            return "restarting"
        if self.man_pid is None:
            return "stopped"
        if self.status is None:
            return "unknown"
        if not self.status.ok:
            return "error"
        if self.status.is_locked:
            return "locked"
        if self.status.is_runtime:
            return "runtime"
        if self.status.is_trial:
            return "trial"
        return "undefined"


def _filetime_to_utc_datetime(ft: FILETIME) -> datetime:
    ticks_100ns = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    unix_seconds = (ticks_100ns - FILETIME_EPOCH_DIFF_100NS) / 10_000_000
    return datetime.fromtimestamp(unix_seconds, tz=timezone.utc)


def _get_process_start_time(pid: int) -> datetime | None:
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = FILETIME()
        exit_t = FILETIME()
        kernel_t = FILETIME()
        user_t = FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        return _filetime_to_utc_datetime(creation)
    finally:
        _kernel32.CloseHandle(handle)


def find_processes(exe_name: str) -> list[ProcessInfo]:
    """Find running processes by executable name (case-insensitive) via Win32 Toolhelp."""
    target = exe_name.lower()
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE:
        raise OSError(f"CreateToolhelp32Snapshot failed: {ctypes.get_last_error()}")

    results: list[ProcessInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.lower() == target:
                    pid = int(entry.th32ProcessID)
                    results.append(
                        ProcessInfo(
                            pid=pid,
                            name=entry.szExeFile,
                            start_time=_get_process_start_time(pid),
                        )
                    )
                if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        _kernel32.CloseHandle(snapshot)

    results.sort(key=lambda p: p.start_time or datetime.max.replace(tzinfo=timezone.utc))
    return results


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "--:--:--"
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def resolve_pvi_com_dll(pvi_bin: Path) -> Path:
    """Resolve Pvi6Com64.dll (64-bit Python) or Pvi6Com.dll (32-bit Python)."""
    is_64bit = struct.calcsize("P") * 8 == 64
    candidates: list[Path] = []
    if is_64bit:
        candidates.append(pvi_bin / "Pvi6Com64.dll")
    else:
        candidates.append(pvi_bin / "Pvi6Com.dll")
        candidates.append(pvi_bin.parent / "PVI" / "Tools" / "PVIRTBin" / "Pvi6Com.dll")

    for path in candidates:
        if path.is_file():
            return path

    arch = "64-bit" if is_64bit else "32-bit"
    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"未找到适配当前 {arch} Python 的 PVI 通信库，已查找: {searched}"
    )


class PviLicenseClient:
    """Thin ctypes wrapper around Pvi6Com64.dll / Pvi6Com.dll for license state queries."""

    _CALLBACK_TYPE = ctypes.WINFUNCTYPE(
        None,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    )

    def __init__(self, dll_path: Path, timeout_sec: int = 5) -> None:
        self.dll_path = dll_path
        self.timeout_sec = timeout_sec
        self._lock = threading.Lock()
        self._dll = ctypes.WinDLL(str(dll_path))
        self._dummy_cb = self._CALLBACK_TYPE(lambda w, l, d, n, i: None)

        self._dll.PviInitialize.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.c_void_p,
        ]
        self._dll.PviInitialize.restype = ctypes.c_int32

        self._dll.PviDeinitialize.argtypes = []
        self._dll.PviDeinitialize.restype = ctypes.c_int32

        self._dll.PviLink.argtypes = [
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_char_p,
            ctypes.c_uint32,
            self._CALLBACK_TYPE,
            ctypes.c_uint32,
            ctypes.c_char_p,
        ]
        self._dll.PviLink.restype = ctypes.c_int32

        self._dll.PviUnlink.argtypes = [ctypes.c_uint32]
        self._dll.PviUnlink.restype = ctypes.c_int32

        self._dll.PviRead.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.c_int32,
        ]
        self._dll.PviRead.restype = ctypes.c_int32

    def query_status(self) -> LicenseStatus:
        """Query @Pvi license state without keeping a persistent connection open."""
        with self._lock:
            rc_init = self._dll.PviInitialize(self.timeout_sec, 0, b"AS=0", None)
            if rc_init != 0:
                return LicenseStatus(ok=False, error_step="PviInitialize", error_code=rc_init)

            link_id = ctypes.c_uint32(0)
            linked = False
            try:
                rc_link = self._dll.PviLink(
                    ctypes.byref(link_id),
                    b"@Pvi",
                    SET_PVICALLBACK,
                    self._dummy_cb,
                    0,
                    b"EV=e",
                )
                if rc_link != 0:
                    return LicenseStatus(ok=False, error_step="PviLink", error_code=rc_link)
                linked = True

                buf = (ctypes.c_ubyte * 256)()
                rc_read = self._dll.PviRead(
                    link_id.value,
                    POBJ_ACC_LN_LICENCE_INFO,
                    None,
                    0,
                    buf,
                    ctypes.sizeof(buf),
                )
                if rc_read != 0:
                    return LicenseStatus(ok=False, error_step="PviRead", error_code=rc_read)

                return LicenseStatus(ok=True, state_byte=int(buf[0]))
            finally:
                if linked:
                    self._dll.PviUnlink(link_id.value)
                self._dll.PviDeinitialize()


def _taskkill(exe_name: str, force: bool, logger: logging.Logger) -> None:
    cmd = ["taskkill", "/IM", exe_name]
    if force:
        cmd.append("/F")
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode == 0:
        mode = "强制" if force else "温和"
        logger.debug("taskkill (%s) %s 成功", mode, exe_name)
    else:
        output = (result.stderr or result.stdout or "").strip()
        logger.debug("taskkill %s 返回 %d: %s", exe_name, result.returncode, output)


def _wait_for_exit(exe_names: list[str], timeout_sec: float) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if all(not find_processes(name) for name in exe_names):
            return True
        time.sleep(0.25)
    return all(not find_processes(name) for name in exe_names)


def _wait_for_start(exe_name: str, timeout_sec: float) -> ProcessInfo | None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        procs = find_processes(exe_name)
        if procs:
            return procs[0]
        time.sleep(0.25)
    procs = find_processes(exe_name)
    return procs[0] if procs else None


def _launch_detached(exe_path: Path, cwd: Path, logger: logging.Logger) -> ProcessInfo | None:
    """Launch executable detached from this console/job object via explorer.exe, with Popen fallback."""
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    explorer = windir / "explorer.exe"

    if explorer.is_file():
        subprocess.Popen(
            [str(explorer), str(exe_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        proc_info = _wait_for_start(exe_path.name, timeout_sec=5.0)
        if proc_info is not None:
            return proc_info
        logger.debug("通过 explorer.exe 启动 %s 未在超时内检测到进程，回退至直接启动", exe_path.name)

    creation_flags = (
        subprocess.CREATE_NEW_PROCESS_GROUP
        | subprocess.DETACHED_PROCESS
        | subprocess.CREATE_NO_WINDOW
    )
    # Pvi6Mon has a tray UI, so do not pass CREATE_NO_WINDOW to GUI apps.
    if exe_path.name.lower().endswith("mon.exe"):
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS

    subprocess.Popen(
        [str(exe_path)],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
        close_fds=True,
    )
    return _wait_for_start(exe_path.name, timeout_sec=5.0)


def restart_pvi(
    pvi_bin: Path,
    client: PviLicenseClient,
    start_monitor: bool,
    dry_run: bool,
    logger: logging.Logger,
    reason: str,
) -> bool:
    """Stop Pvi6Mon/Pvi6Man cleanly (with force fallback) and restart them."""
    man_exe = pvi_bin / "Pvi6Man.exe"
    mon_exe = pvi_bin / "Pvi6Mon.exe"

    if not man_exe.is_file():
        logger.error("未找到 Pvi6Man.exe: %s", man_exe)
        return False

    logger.warning("触发 PVI 重启 | 原因: %s", reason)
    if dry_run:
        logger.info("[DRY-RUN] 演练模式：跳过实际结束/启动 Pvi6Man.exe 与 Pvi6Mon.exe")
        return True

    targets = ["Pvi6Mon.exe", "Pvi6Man.exe"]

    # 1) Try graceful close first so system tray icon is cleaned up properly
    for name in targets:
        if find_processes(name):
            _taskkill(name, force=False, logger=logger)

    if not _wait_for_exit(targets, timeout_sec=3.0):
        # 2) Force kill any remaining PVI processes
        for name in targets:
            if find_processes(name):
                _taskkill(name, force=True, logger=logger)
        if not _wait_for_exit(targets, timeout_sec=5.0):
            still_alive = [n for n in targets if find_processes(n)]
            logger.error(
                "无法结束进程 %s（可能是权限不足，请尝试以管理员身份运行本脚本）",
                ", ".join(still_alive),
            )
            return False

    time.sleep(1.0)

    # 3) Start Pvi6Man.exe first
    man_info = _launch_detached(man_exe, cwd=pvi_bin, logger=logger)
    if man_info is None:
        logger.error("启动 Pvi6Man.exe 失败")
        return False
    logger.info("已启动 Pvi6Man.exe (PID=%d)", man_info.pid)
    time.sleep(1.5)

    # 4) Start Pvi6Mon.exe if enabled
    if start_monitor:
        if mon_exe.is_file():
            mon_info = _launch_detached(mon_exe, cwd=pvi_bin, logger=logger)
            if mon_info is not None:
                logger.info("已启动 Pvi6Mon.exe (PID=%d)", mon_info.pid)
            else:
                logger.warning("已尝试启动 Pvi6Mon.exe，但未检测到其运行")
            time.sleep(1.0)
        else:
            logger.warning("未找到 Pvi6Mon.exe，已跳过启动: %s", mon_exe)

    # 5) Verify startup and post-restart license state
    running_man = find_processes("Pvi6Man.exe")
    if not running_man:
        logger.error("重启后未检测到 Pvi6Man.exe 运行")
        return False

    status = client.query_status()
    logger.info(
        "PVI 重启完成 | Pvi6Man PID=%d | 当前状态=%s",
        running_man[0].pid,
        status.label,
    )
    return True


class WatchdogController:
    """Thread-safe PVI watchdog engine shared by GUI and CLI modes."""

    def __init__(
        self,
        args: argparse.Namespace,
        client: PviLicenseClient,
        logger: logging.Logger,
    ) -> None:
        self.args = args
        self.client = client
        self.logger = logger

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._state_lock = threading.Lock()
        self._manual_restart_reason: str | None = None
        self._thread: threading.Thread | None = None

        self._snapshot = WatchdogSnapshot()
        self._last_restart_mono = -1e9
        self._last_heartbeat_mono = -1e9
        self._last_state_label: str | None = None
        self._consecutive_query_failures = 0
        self._fallback_start_mono: float | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def get_snapshot(self) -> WatchdogSnapshot:
        with self._state_lock:
            snap = self._snapshot
            return WatchdogSnapshot(
                man_pid=snap.man_pid,
                mon_pid=snap.mon_pid,
                man_start_time=snap.man_start_time,
                fallback_start_mono=snap.fallback_start_mono,
                status=snap.status,
                state_label=snap.state_label,
                last_poll_time=snap.last_poll_time,
                last_restart_time=snap.last_restart_time,
                restart_count=snap.restart_count,
                is_restarting=snap.is_restarting,
            )

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="pvi-watchdog-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def request_poll(self) -> None:
        """Wake up the worker thread to refresh status immediately."""
        self._wake_event.set()

    def request_restart(self, reason: str = "手动触发重启") -> None:
        """Schedule an immediate PVI restart on the worker thread."""
        with self._state_lock:
            self._manual_restart_reason = reason
        self._wake_event.set()

    def _log_startup_banner(self) -> None:
        max_uptime_sec = self.args.max_minutes * 60.0 if self.args.max_minutes > 0 else None
        start_monitor = not self.args.no_monitor
        self.logger.info("============================================================")
        self.logger.info("PVI 6 自动监控守护已启动")
        self.logger.info("PVI 目录:     %s", self.args.pvi_bin)
        self.logger.info("轮询间隔:     %.1f 秒", self.args.interval)
        self.logger.info(
            "定时阈值:     %s",
            f"{self.args.max_minutes:g} 分钟 (仅 Trial 模式生效)" if max_uptime_sec else "已禁用 (仅检测 LOCKED)",
        )
        self.logger.info("启动 Monitor: %s", "是" if start_monitor else "否")
        self.logger.info("未运行自启:   %s", "否" if self.args.no_auto_start else "是")
        if self.args.dry_run:
            self.logger.info("运行模式:     DRY-RUN (演练模式，不实际重启)")
        self.logger.info("============================================================")

    def _execute_restart(self, reason: str) -> None:
        with self._state_lock:
            self._snapshot.is_restarting = True
            self._snapshot.state_label = "RESTARTING"

        try:
            ok = restart_pvi(
                pvi_bin=self.args.pvi_bin,
                client=self.client,
                start_monitor=not self.args.no_monitor,
                dry_run=self.args.dry_run,
                logger=self.logger,
                reason=reason,
            )
            now_mono = time.monotonic()
            self._last_restart_mono = now_mono
            self._last_heartbeat_mono = now_mono
            self._consecutive_query_failures = 0
            self._last_state_label = None
            if ok:
                with self._state_lock:
                    self._snapshot.restart_count += 1
                    self._snapshot.last_restart_time = datetime.now()
        finally:
            with self._state_lock:
                self._snapshot.is_restarting = False

        # Immediately refresh process/status info after restart
        self._poll_once(allow_auto_restart=False)

    def _poll_once(self, allow_auto_restart: bool = True) -> None:
        now_mono = time.monotonic()
        now_local = datetime.now()
        max_uptime_sec = self.args.max_minutes * 60.0 if self.args.max_minutes > 0 else None
        heartbeat_sec = max(10.0, self.args.heartbeat_minutes * 60.0)

        man_procs = find_processes("Pvi6Man.exe")
        mon_procs = find_processes("Pvi6Mon.exe")
        mon_pid = mon_procs[0].pid if mon_procs else None

        if not man_procs:
            self._consecutive_query_failures = 0
            self._fallback_start_mono = None
            with self._state_lock:
                self._snapshot.man_pid = None
                self._snapshot.mon_pid = mon_pid
                self._snapshot.man_start_time = None
                self._snapshot.fallback_start_mono = None
                self._snapshot.status = None
                self._snapshot.state_label = "NOT_RUNNING"
                self._snapshot.last_poll_time = now_local

            if self._last_state_label != "NOT_RUNNING":
                self.logger.warning("检测到 Pvi6Man.exe 未运行")
                self._last_state_label = "NOT_RUNNING"

            if (
                allow_auto_restart
                and not self.args.no_auto_start
                and (now_mono - self._last_restart_mono) >= self.args.cooldown
            ):
                self._execute_restart("Pvi6Man.exe 未运行，自动拉起")
            return

        man = man_procs[0]
        uptime = man.uptime_seconds
        if uptime is None:
            if self._fallback_start_mono is None:
                self._fallback_start_mono = now_mono
            uptime = now_mono - self._fallback_start_mono
        else:
            self._fallback_start_mono = None

        status = self.client.query_status()
        with self._state_lock:
            self._snapshot.man_pid = man.pid
            self._snapshot.mon_pid = mon_pid
            self._snapshot.man_start_time = man.start_time
            self._snapshot.fallback_start_mono = self._fallback_start_mono
            self._snapshot.status = status
            self._snapshot.state_label = status.label
            self._snapshot.last_poll_time = now_local

        restart_reason: str | None = None

        if not status.ok:
            self._consecutive_query_failures += 1
            self.logger.warning(
                "查询 PVI 状态失败 (%d/%d): %s (PID=%d, 已运行=%s)",
                self._consecutive_query_failures,
                self.args.max_query_failures,
                status.label,
                man.pid,
                format_duration(uptime),
            )
            if (
                self.args.max_query_failures > 0
                and self._consecutive_query_failures >= self.args.max_query_failures
            ):
                restart_reason = (
                    f"API 连续查询失败 {self._consecutive_query_failures} 次 ({status.label})"
                )
        else:
            self._consecutive_query_failures = 0
            if status.label != self._last_state_label:
                self.logger.info(
                    "PVI 状态更新 | PID=%d | 状态=%s | 已运行=%s",
                    man.pid,
                    status.label,
                    format_duration(uptime),
                )
                self._last_state_label = status.label
                self._last_heartbeat_mono = now_mono
            elif (now_mono - self._last_heartbeat_mono) >= heartbeat_sec:
                self.logger.info(
                    "运行心跳 | PID=%d | 状态=%s | 已运行=%s",
                    man.pid,
                    status.label,
                    format_duration(uptime),
                )
                self._last_heartbeat_mono = now_mono

            if status.is_locked:
                restart_reason = f"检测到 PVI 进入 LOCKED 状态 (已运行 {format_duration(uptime)})"
            elif status.is_runtime:
                # Licensed Runtime mode: never trigger time-based restart
                pass
            elif status.is_trial and max_uptime_sec is not None and uptime >= max_uptime_sec:
                restart_reason = (
                    f"Trial 模式连续运行已达 {format_duration(uptime)} "
                    f"(阈值 {self.args.max_minutes:g} 分钟)"
                )

        if allow_auto_restart and restart_reason:
            elapsed_since_restart = now_mono - self._last_restart_mono
            if elapsed_since_restart < self.args.cooldown:
                self.logger.warning(
                    "触发重启条件（%s），但处于冷却期（剩余 %.0f 秒）",
                    restart_reason,
                    self.args.cooldown - elapsed_since_restart,
                )
            else:
                self._execute_restart(restart_reason)

    def _run_loop(self) -> None:
        self._log_startup_banner()
        while not self._stop_event.is_set():
            manual_reason: str | None = None
            with self._state_lock:
                if self._manual_restart_reason is not None:
                    manual_reason = self._manual_restart_reason
                    self._manual_restart_reason = None

            try:
                if manual_reason is not None:
                    self._execute_restart(manual_reason)
                else:
                    self._poll_once(allow_auto_restart=True)
            except Exception:
                self.logger.exception("监控轮询发生未预期异常")

            self._wake_event.clear()
            self._wake_event.wait(timeout=max(1.0, self.args.interval))

        self.logger.info("PVI 6 自动监控守护已退出")


class _LiveLineConsoleHandler(logging.StreamHandler):
    """Console handler that cleanly clears a live in-place status line before logging."""

    def __init__(self, stream: object, lock: threading.Lock) -> None:
        super().__init__(stream)
        self._live_lock = lock
        self._last_status_len = 0

    def draw_status(self, text: str) -> None:
        with self._live_lock:
            pad = max(0, self._last_status_len - len(text))
            self.stream.write("\r" + text + (" " * pad))
            self.stream.flush()
            self._last_status_len = len(text)

    def clear_status(self) -> None:
        with self._live_lock:
            if self._last_status_len > 0:
                self.stream.write("\r" + (" " * self._last_status_len) + "\r")
                self.stream.flush()
                self._last_status_len = 0

    def emit(self, record: logging.LogRecord) -> None:
        with self._live_lock:
            if self._last_status_len > 0:
                self.stream.write("\r" + (" " * self._last_status_len) + "\r")
                self._last_status_len = 0
            super().emit(record)


def setup_logging(
    log_dir: Path,
    verbose: bool,
    enable_console: bool = True,
) -> tuple[logging.Logger, _LiveLineConsoleHandler | None]:
    logger = logging.getLogger("pvi_watchdog")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler: _LiveLineConsoleHandler | None = None
    if enable_console and sys.stdout is not None:
        console_handler = _LiveLineConsoleHandler(sys.stdout, threading.Lock())
        console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        console_handler.setFormatter(fmt)
        logger.addHandler(console_handler)

    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "pvi_watchdog.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    return logger, console_handler


def print_status_once(pvi_bin: Path, client: PviLicenseClient, logger: logging.Logger) -> int:
    man_procs = find_processes("Pvi6Man.exe")
    mon_procs = find_processes("Pvi6Mon.exe")

    logger.info("PVI 目录: %s", pvi_bin)
    logger.info("通信库:   %s", client.dll_path)

    if man_procs:
        p = man_procs[0]
        start_local = (
            p.start_time.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            if p.start_time
            else "未知"
        )
        logger.info(
            "Pvi6Man:  运行中 (PID=%d, 启动时间=%s, 已运行=%s)",
            p.pid,
            start_local,
            format_duration(p.uptime_seconds),
        )
    else:
        logger.info("Pvi6Man:  未运行")

    if mon_procs:
        logger.info("Pvi6Mon:  运行中 (PID=%d)", mon_procs[0].pid)
    else:
        logger.info("Pvi6Mon:  未运行")

    if man_procs:
        status = client.query_status()
        logger.info("授权状态: %s (state_byte=0x%02X)", status.label, status.state_byte)
        return 0 if status.ok else 2
    return 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="B&R PVI 6 自动监控与重启脚本（结合定时阈值 + LOCKED 状态检测 + 托盘窗口）"
    )
    parser.add_argument(
        "--pvi-bin",
        type=Path,
        default=Path(os.environ.get("PVI_BIN", str(DEFAULT_PVI_BIN))),
        help=f"PVI6 Bin 目录路径 (默认: {DEFAULT_PVI_BIN})",
    )
    parser.add_argument(
        "--max-minutes",
        type=float,
        default=115.0,
        help="Trial 模式下最长连续运行分钟数，超过后主动重启；设为 0 则仅按 LOCKED 检测 (默认: 115)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="状态轮询间隔秒数 (默认: 10)",
    )
    parser.add_argument(
        "--heartbeat-minutes",
        type=float,
        default=10.0,
        help="正常运行时的心跳日志输出间隔分钟数 (默认: 10)",
    )
    parser.add_argument(
        "--max-query-failures",
        type=int,
        default=3,
        help="Pvi6Man 运行中但 API 连续查询失败多少次后重启；设为 0 禁用 (默认: 3)",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=30.0,
        help="两次重启之间的最小冷却秒数，防止异常循环重启 (默认: 30)",
    )
    parser.add_argument(
        "--no-monitor",
        action="store_true",
        help="重启时仅启动 Pvi6Man.exe，不启动 Pvi6Mon.exe",
    )
    parser.add_argument(
        "--no-auto-start",
        action="store_true",
        help="检测到 Pvi6Man.exe 未运行时不自动拉起",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "logs",
        help="日志输出目录 (默认: 脚本同目录 logs/)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--gui",
        action="store_true",
        help="以带系统托盘的图形窗口模式运行（默认模式）",
    )
    mode_group.add_argument(
        "--cli",
        action="store_true",
        help="以纯命令行模式运行（底部每秒实时刷新状态行）",
    )
    parser.add_argument(
        "--start-minimized",
        action="store_true",
        help="GUI 模式下启动后直接最小化到系统托盘",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="仅查询一次当前 PVI 进程与授权状态并退出",
    )
    parser.add_argument(
        "--restart-now",
        action="store_true",
        help="立即执行一次 PVI 重启并退出",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：正常检测并记录日志，但不实际结束/启动进程",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出更详细的调试日志",
    )
    return parser.parse_args()


def run_cli_watchdog(
    args: argparse.Namespace,
    client: PviLicenseClient,
    logger: logging.Logger,
    console_handler: _LiveLineConsoleHandler | None,
) -> int:
    stop_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("收到退出信号 (%d)，正在停止监控...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    controller = WatchdogController(args, client, logger)
    controller.start()

    is_tty = bool(console_handler is not None and sys.stdout is not None and sys.stdout.isatty())
    try:
        while not stop_event.is_set():
            if is_tty and console_handler is not None:
                snap = controller.get_snapshot()
                now_str = datetime.now().strftime("%H:%M:%S")
                uptime_str = format_duration(snap.current_uptime_seconds())
                remain = snap.remaining_trial_restart_seconds(args.max_minutes)
                remain_str = format_duration(remain) if remain is not None else "--:--:--"
                poll_str = (
                    snap.last_poll_time.strftime("%H:%M:%S")
                    if snap.last_poll_time is not None
                    else "--:--:--"
                )
                pid_str = str(snap.man_pid) if snap.man_pid is not None else "-"
                line = (
                    f"[{now_str}] 状态={snap.state_label} | PID={pid_str} | "
                    f"已运行={uptime_str} | 距定时重启={remain_str} | 上次检测={poll_str}  (Ctrl+C退出)"
                )
                console_handler.draw_status(line)
            stop_event.wait(timeout=1.0)
    finally:
        if is_tty and console_handler is not None:
            console_handler.clear_status()
        controller.stop()

    return 0


def main() -> int:
    args = parse_args()
    use_gui = (not args.cli) and (not args.status) and (not args.restart_now)
    logger, console_handler = setup_logging(
        args.log_dir,
        verbose=args.verbose,
        enable_console=not use_gui,
    )

    try:
        dll_path = resolve_pvi_com_dll(args.pvi_bin)
        client = PviLicenseClient(dll_path)
    except Exception as exc:
        logger.error("初始化 PVI 通信库失败: %s", exc)
        if use_gui:
            try:
                import tkinter as tk
                from tkinter import messagebox

                root = tk.Tk()
                root.withdraw()
                messagebox.showerror("PVI 6 Watchdog 初始化失败", str(exc))
                root.destroy()
            except Exception:
                pass
        return 1

    if args.status:
        return print_status_once(args.pvi_bin, client, logger)

    if args.restart_now:
        ok = restart_pvi(
            pvi_bin=args.pvi_bin,
            client=client,
            start_monitor=not args.no_monitor,
            dry_run=args.dry_run,
            logger=logger,
            reason="手动触发 --restart-now",
        )
        return 0 if ok else 1

    if use_gui:
        from pvi_tray_gui import run_gui_watchdog

        return run_gui_watchdog(args, client, logger)

    return run_cli_watchdog(args, client, logger, console_handler)


if __name__ == "__main__":
    sys.exit(main())
