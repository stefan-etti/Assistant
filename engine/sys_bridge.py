"""Bridge to bin/sys_core.dll + native Win32 APIs (force_foreground_window, full SendInput, focus_browser)."""

from __future__ import annotations

import csv
import ctypes
import glob
import json
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

# Constante Win32 API - Procese & Memorie
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_NO_WINDOW = 0x08000000
PROCESS_TERMINATE = 0x00000001
PROCESS_QUERY_LIMITED_INFORMATION = 0x00001000
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
WAIT_TIMEOUT = 0x00000102
STILL_ACTIVE = 259
ERROR_SUCCESS = 0
ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
WM_CLOSE = 0x0010

# Constante Fereastra (user32.dll)
SW_SHOWNORMAL = 1
SW_SHOW = 5
SW_RESTORE = 9
SM_CXSCREEN = 0
SM_CYSCREEN = 1
ASFW_ANY = 0xFFFFFFFF

# Constante Shutdown & Privilegii
TOKEN_ADJUST_PRIVILEGES = 0x0020
TOKEN_QUERY = 0x0008
SE_PRIVILEGE_ENABLED = 0x00000002
SE_SHUTDOWN_NAME = "SeShutdownPrivilege"

SHTDN_REASON_MAJOR_OTHER = 0x00000000
SHTDN_REASON_MINOR_OTHER = 0x00000000
SHTDN_REASON_FLAG_PLANNED = 0x80000000

# Constante SendInput & Virtual Keys
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MAPVK_VK_TO_VSC = 0
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3

# Constante SHFileOperationW (Recycle Bin)
FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400

_VK_NAME_MAP: dict[str, int] = {
    "CTRL": 0x11,
    "CONTROL": 0x11,
    "SHIFT": 0x10,
    "ALT": 0x12,
    "MENU": 0x12,
    "WIN": 0x5B,
    "LWIN": 0x5B,
    "RWIN": 0x5C,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "BACKSPACE": 0x08,
    "INSERT": 0x2D,
    "INS": 0x2D,
    "DELETE": 0x2E,
    "DEL": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PGUP": 0x21,
    "PRIOR": 0x21,
    "PGDN": 0x22,
    "NEXT": 0x22,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}

# Taste care necesita flag-ul KEYEVENTF_EXTENDEDKEY in SendInput
_EXTENDED_VKS = {
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
    0xA3,  # VK_RCONTROL
    0xA5,  # VK_RMENU
    0x2D,  # VK_INSERT
    0x2E,  # VK_DELETE
    0x24,  # VK_HOME
    0x23,  # VK_END
    0x21,  # VK_PRIOR (Page Up)
    0x22,  # VK_NEXT (Page Down)
    0x25,  # VK_LEFT
    0x26,  # VK_UP
    0x27,  # VK_RIGHT
    0x28,  # VK_DOWN
    VK_VOLUME_MUTE,
    VK_VOLUME_DOWN,
    VK_VOLUME_UP,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PREV_TRACK,
    VK_MEDIA_STOP,
    VK_MEDIA_PLAY_PAUSE,
}

_URI_TO_EXE_HINTS: dict[str, list[str]] = {
    "spotify:": ["Spotify.exe"],
    "discord:": ["Discord.exe"],
    "whatsapp:": ["WhatsApp.exe"],
    "msteams:": ["ms-teams.exe", "Teams.exe"],
    "onenote:": ["ONENOTE.EXE"],
    "ms-settings:": ["SystemSettings.exe"],
    "ms-screenclip:": ["SnippingTool.exe"],
    "ms-gamebar:": ["GameBar.exe"],
    "microsoft-edge:": ["msedge.exe"],
}

_BROWSER_EXE_PRIORITY: dict[str, list[str]] = {
    "chrome": ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"],
    "google": ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"],
    "browser": ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"],
    "edge": ["msedge.exe", "chrome.exe"],
    "brave": ["brave.exe", "chrome.exe"],
    "firefox": ["firefox.exe", "chrome.exe"],
    "opera": ["opera.exe", "chrome.exe"],
}


def resolve_vk_code(key_name: str) -> int:
    clean = key_name.strip().upper()
    if clean in _VK_NAME_MAP:
        return _VK_NAME_MAP[clean]
    if len(clean) == 1 and clean.isalnum():
        return ord(clean)
    raise ValueError(f"Tasta necunoscuta pentru SendInput: {key_name!r}")


class _CRamStatus(ctypes.Structure):
    _fields_ = [
        ("total_mb", ctypes.c_uint64),
        ("avail_mb", ctypes.c_uint64),
        ("used_mb", ctypes.c_uint64),
        ("memory_load_percent", ctypes.c_uint32),
    ]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _LUID(ctypes.Structure):
    _fields_ = [
        ("LowPart", wintypes.DWORD),
        ("HighPart", wintypes.LONG),
    ]


class _LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Luid", _LUID),
        ("Attributes", wintypes.DWORD),
    ]


class _TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [
        ("PrivilegeCount", wintypes.DWORD),
        ("Privileges", _LUID_AND_ATTRIBUTES * 1),
    ]


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


class _SHFILEOPSTRUCTW(ctypes.Structure):
    if ctypes.sizeof(ctypes.c_void_p) == 4:
        _pack_ = 1
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


@dataclass(frozen=True)
class RamInfo:
    total_mb: int
    avail_mb: int
    used_mb: int
    memory_load_percent: int


class _Win32DirectBackend:
    """Backend nativ direct prin ctypes.windll (kernel32, advapi32, user32, shell32, powrprof)."""

    def __init__(self) -> None:
        self.kernel32 = ctypes.windll.kernel32
        self.advapi32 = ctypes.windll.advapi32
        self.user32 = ctypes.windll.user32
        self.shell32 = ctypes.windll.shell32
        self.powrprof = ctypes.windll.powrprof
        self._configure_signatures()

    def _configure_signatures(self) -> None:
        k32 = self.kernel32
        adv = self.advapi32
        u32 = self.user32
        sh32 = self.shell32

        k32.GetLastError.argtypes = []
        k32.GetLastError.restype = wintypes.DWORD

        k32.SetLastError.argtypes = [wintypes.DWORD]
        k32.SetLastError.restype = None

        k32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
        k32.GlobalMemoryStatusEx.restype = wintypes.BOOL

        k32.CreateProcessW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        k32.CreateProcessW.restype = wintypes.BOOL

        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE

        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL

        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD

        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL

        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL

        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL

        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE

        k32.GetCurrentThreadId.argtypes = []
        k32.GetCurrentThreadId.restype = wintypes.DWORD

        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE

        k32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

        k32.SetProcessWorkingSetSize.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        k32.SetProcessWorkingSetSize.restype = wintypes.BOOL

        adv.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        adv.OpenProcessToken.restype = wintypes.BOOL

        adv.LookupPrivilegeValueW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.POINTER(_LUID),
        ]
        adv.LookupPrivilegeValueW.restype = wintypes.BOOL

        adv.AdjustTokenPrivileges.argtypes = [
            wintypes.HANDLE,
            wintypes.BOOL,
            ctypes.POINTER(_TOKEN_PRIVILEGES),
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        adv.AdjustTokenPrivileges.restype = wintypes.BOOL

        adv.InitiateSystemShutdownExW.argtypes = [
            wintypes.LPWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        adv.InitiateSystemShutdownExW.restype = wintypes.BOOL

        adv.AbortSystemShutdownW.argtypes = [wintypes.LPWSTR]
        adv.AbortSystemShutdownW.restype = wintypes.BOOL

        u32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
        u32.MapVirtualKeyW.restype = wintypes.UINT

        u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
        u32.SendInput.restype = wintypes.UINT

        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int

        u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u32.SetCursorPos.restype = wintypes.BOOL

        u32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
        u32.EnumWindows.restype = wintypes.BOOL

        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        u32.IsWindowVisible.restype = wintypes.BOOL

        u32.IsIconic.argtypes = [wintypes.HWND]
        u32.IsIconic.restype = wintypes.BOOL

        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL

        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND

        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL

        u32.BringWindowToTop.argtypes = [wintypes.HWND]
        u32.BringWindowToTop.restype = wintypes.BOOL

        u32.SetFocus.argtypes = [wintypes.HWND]
        u32.SetFocus.restype = wintypes.HWND

        u32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        u32.AllowSetForegroundWindow.restype = wintypes.BOOL

        u32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u32.AttachThreadInput.restype = wintypes.BOOL

        u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u32.GetWindowTextLengthW.restype = ctypes.c_int

        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int

        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD

        u32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u32.PostMessageW.restype = wintypes.BOOL

        u32.LockWorkStation.argtypes = []
        u32.LockWorkStation.restype = wintypes.BOOL

        sh32.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        sh32.ShellExecuteW.restype = wintypes.HINSTANCE

        sh32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        sh32.SHFileOperationW.restype = ctypes.c_int

        self.powrprof.SetSuspendState.argtypes = [
            wintypes.BOOLEAN,
            wintypes.BOOLEAN,
            wintypes.BOOLEAN,
        ]
        self.powrprof.SetSuspendState.restype = wintypes.BOOLEAN

    def _enable_shutdown_privilege(self) -> int:
        h_token = wintypes.HANDLE()
        if not self.advapi32.OpenProcessToken(
            self.kernel32.GetCurrentProcess(),
            TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY,
            ctypes.byref(h_token),
        ):
            err = int(self.kernel32.GetLastError())
            return err if err != 0 else -1

        try:
            luid = _LUID()
            if not self.advapi32.LookupPrivilegeValueW(None, SE_SHUTDOWN_NAME, ctypes.byref(luid)):
                err = int(self.kernel32.GetLastError())
                return err if err != 0 else -1

            tkp = _TOKEN_PRIVILEGES()
            tkp.PrivilegeCount = 1
            tkp.Privileges[0].Luid = luid
            tkp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED

            self.kernel32.SetLastError(ERROR_SUCCESS)
            adjusted = self.advapi32.AdjustTokenPrivileges(
                h_token, False, ctypes.byref(tkp), 0, None, None
            )
            err = int(self.kernel32.GetLastError())
            if not adjusted:
                return err if err != 0 else -1
            return err
        finally:
            self.kernel32.CloseHandle(h_token)

    def get_ram_status(self) -> RamInfo:
        mem = _MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not self.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            err = int(self.kernel32.GetLastError())
            raise OSError(err, f"GlobalMemoryStatusEx a esuat (Win32 cod {err})")

        bytes_per_mb = 1024 * 1024
        total_mb = int(mem.ullTotalPhys // bytes_per_mb)
        avail_mb = int(mem.ullAvailPhys // bytes_per_mb)
        used_mb = max(0, total_mb - avail_mb)
        return RamInfo(
            total_mb=total_mb,
            avail_mb=avail_mb,
            used_mb=used_mb,
            memory_load_percent=int(mem.dwMemoryLoad),
        )

    def launch_low_priority_process(self, command_line: str) -> int:
        cmd_buf = ctypes.create_unicode_buffer(command_line)
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        pi = _PROCESS_INFORMATION()

        flags = BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
        created = self.kernel32.CreateProcessW(
            None,
            cmd_buf,
            None,
            None,
            False,
            flags,
            None,
            None,
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not created:
            err = int(self.kernel32.GetLastError())
            raise OSError(err, f"CreateProcessW a esuat pentru {command_line!r} (Win32 cod {err})")

        pid = int(pi.dwProcessId)
        self.kernel32.CloseHandle(pi.hThread)
        self.kernel32.CloseHandle(pi.hProcess)
        return pid

    def is_pid_running(self, pid: int) -> bool:
        h_proc = self.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
        )
        if h_proc:
            try:
                wait_state = int(self.kernel32.WaitForSingleObject(h_proc, 0))
                return wait_state == WAIT_TIMEOUT
            finally:
                self.kernel32.CloseHandle(h_proc)

        if int(self.kernel32.GetLastError()) == ERROR_ACCESS_DENIED:
            h_proc = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h_proc:
                return int(self.kernel32.GetLastError()) == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD(0)
                ok = bool(self.kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code)))
                return ok and int(exit_code.value) == STILL_ACTIVE
            finally:
                self.kernel32.CloseHandle(h_proc)

        return False

    def find_pids_by_name(self, process_name: str) -> list[int]:
        clean = process_name.strip().lower()
        if not clean:
            return []
        exe_name = clean if clean.endswith(".exe") else f"{clean}.exe"
        targets = {clean, exe_name}

        h_snap = self.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if h_snap and h_snap != INVALID_HANDLE_VALUE:
            pids: list[int] = []
            try:
                entry = _PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                has_item = bool(self.kernel32.Process32FirstW(h_snap, ctypes.byref(entry)))
                while has_item:
                    if entry.szExeFile.lower() in targets and entry.th32ProcessID > 0:
                        pids.append(int(entry.th32ProcessID))
                    has_item = bool(self.kernel32.Process32NextW(h_snap, ctypes.byref(entry)))
                return pids
            finally:
                self.kernel32.CloseHandle(h_snap)

        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=3,
                check=False,
            )
            pids = []
            for row in csv.reader(proc.stdout.splitlines()):
                if len(row) >= 2 and row[0].strip().lower() in targets and row[1].strip().isdigit():
                    pids.append(int(row[1].strip()))
            return pids
        except Exception:
            return []

    def get_exe_name_by_pid(self, pid: int) -> str:
        if pid <= 0:
            return ""
        h_snap = self.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if h_snap and h_snap != INVALID_HANDLE_VALUE:
            try:
                entry = _PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                has_item = bool(self.kernel32.Process32FirstW(h_snap, ctypes.byref(entry)))
                while has_item:
                    if int(entry.th32ProcessID) == pid:
                        return str(entry.szExeFile)
                    has_item = bool(self.kernel32.Process32NextW(h_snap, ctypes.byref(entry)))
            finally:
                self.kernel32.CloseHandle(h_snap)
        return ""

    def list_visible_windows(self) -> list[tuple[int, int, str]]:
        """Returneaza lista (hwnd, pid, class_name) a tuturor ferestrelor top-level vizibile cu titlu."""
        results: list[tuple[int, int, str]] = []

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            if not self.user32.IsWindowVisible(hwnd):
                return True
            if int(self.user32.GetWindowTextLengthW(hwnd)) <= 0:
                return True
            win_pid = wintypes.DWORD(0)
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            cls_buf = ctypes.create_unicode_buffer(128)
            self.user32.GetClassNameW(hwnd, cls_buf, 128)
            results.append((int(hwnd), int(win_pid.value), cls_buf.value))
            return True

        cb_ref = _WNDENUMPROC(_enum_cb)
        self.user32.EnumWindows(cb_ref, 0)
        return results

    def find_main_window_for_processes(self, exe_names: list[str]) -> int | None:
        ordered_exes = [
            (n.strip().lower() if n.strip().lower().endswith(".exe") else f"{n.strip().lower()}.exe")
            for n in exe_names
            if n.strip()
        ]
        if not ordered_exes:
            return None
        target_set = set(ordered_exes)

        # 1. Daca fereastra deja in prim-plan apartine unuia dintre procese si e vizibila, o returnam
        fg_hwnd = self.user32.GetForegroundWindow()
        if fg_hwnd and self.user32.IsWindowVisible(fg_hwnd):
            fg_pid = wintypes.DWORD(0)
            self.user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))
            fg_exe = self.get_exe_name_by_pid(int(fg_pid.value)).lower()
            if fg_exe in target_set:
                return int(fg_hwnd)

        # 2. Respectam ordinea de prioritate a executabilelor (ex: chrome.exe inainte de msedge.exe)
        visible_wins = self.list_visible_windows()
        for exe in ordered_exes:
            pids_for_exe = set(self.find_pids_by_name(exe))
            if not pids_for_exe:
                continue
            # Preferam ferestrele principale Chromium ('Chrome_WidgetWin_1') sau fereastra standard
            preferred: int | None = None
            fallback: int | None = None
            for hwnd, wpid, cls_name in visible_wins:
                if wpid in pids_for_exe:
                    if cls_name in {"Chrome_WidgetWin_1", "CASCADIA_HOSTING_WINDOW_CLASS", "MozillaWindowClass"}:
                        preferred = hwnd
                        break
                    if fallback is None:
                        fallback = hwnd
            if preferred is not None:
                return preferred
            if fallback is not None:
                return fallback
        return None

    def force_foreground_window(self, hwnd: int) -> bool:
        """Aduce garantat fereastra hwnd in prim-plan peste orice fereastra activa (inclusiv din pythonw.exe)."""
        if not hwnd:
            return False

        self.user32.AllowSetForegroundWindow(ASFW_ANY)

        if self.user32.IsIconic(hwnd):
            self.user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            self.user32.ShowWindow(hwnd, SW_SHOW)

        fg_hwnd = self.user32.GetForegroundWindow()
        if fg_hwnd and int(fg_hwnd) == int(hwnd):
            self.user32.BringWindowToTop(hwnd)
            return True

        cur_tid = int(self.kernel32.GetCurrentThreadId())
        fg_pid = wintypes.DWORD(0)
        target_pid = wintypes.DWORD(0)
        fg_tid = int(self.user32.GetWindowThreadProcessId(fg_hwnd, ctypes.byref(fg_pid))) if fg_hwnd else 0
        target_tid = int(self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid)))

        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(self.user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid not in {cur_tid, fg_tid}:
                attached_target = bool(self.user32.AttachThreadInput(cur_tid, target_tid, True))

            self.user32.BringWindowToTop(hwnd)
            self.user32.SetForegroundWindow(hwnd)
            self.user32.SetFocus(hwnd)
        finally:
            if attached_target:
                self.user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                self.user32.AttachThreadInput(cur_tid, fg_tid, False)

        # Daca Windows Foreground Lock a blocat prima incercare, deblocam cu un impuls ALT si retrimitem
        now_fg = self.user32.GetForegroundWindow()
        if not now_fg or int(now_fg) != int(hwnd):
            try:
                self._send_single_key_event(0x12, key_up=False)  # VK_MENU (ALT)
                self._send_single_key_event(0x12, key_up=True)
                self.user32.BringWindowToTop(hwnd)
                self.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

        final_fg = self.user32.GetForegroundWindow()
        return bool(final_fg and int(final_fg) == int(hwnd))

    def focus_window(self, hwnd: int) -> bool:
        return self.force_foreground_window(hwnd)

    def focus_browser(self, browser_name: str = "chrome", settle_sec: float = 0.18) -> int | None:
        """Gaseste fereastra vizibila a browserului, ii da force_foreground_window si asteapta 0.18s."""
        key = browser_name.strip().lower().replace(".exe", "")
        exe_candidates = _BROWSER_EXE_PRIORITY.get(key, [f"{key}.exe", "chrome.exe", "msedge.exe"])
        hwnd = self.find_main_window_for_processes(exe_candidates)
        if hwnd is None:
            return None
        self.force_foreground_window(hwnd)
        if settle_sec > 0:
            time.sleep(settle_sec)
        return hwnd

    def wait_for_foreground_window(
        self,
        exe_names: list[str],
        timeout_sec: float = 2.5,
        pre_existing_hwnds: set[int] | None = None,
    ) -> bool:
        ordered_exes = [
            (n.strip().lower() if n.strip().lower().endswith(".exe") else f"{n.strip().lower()}.exe")
            for n in exe_names
            if n.strip()
        ]
        target_set = set(ordered_exes)
        deadline = time.monotonic() + max(0.1, float(timeout_sec))

        while time.monotonic() < deadline:
            # 1. Cautam mai intai o fereastra NOU aparuta dupa lansare
            if pre_existing_hwnds is not None:
                for hwnd, wpid, _cls in self.list_visible_windows():
                    if hwnd not in pre_existing_hwnds:
                        wexe = self.get_exe_name_by_pid(wpid).lower()
                        if not target_set or wexe in target_set:
                            self.force_foreground_window(hwnd)
                            time.sleep(0.10)
                            return True

            # 2. Altfel verificam fereastra procesului tinta (ex: Chrome sau Spotify deja deschis in fundal)
            if ordered_exes:
                cand_hwnd = self.find_main_window_for_processes(ordered_exes)
                if cand_hwnd:
                    if self.force_foreground_window(cand_hwnd):
                        time.sleep(0.10)
                        return True

            time.sleep(0.08)
        return False

    def close_pids_graceful_then_force(
        self,
        pids: list[int],
        timeout_sec: float = 3.0,
    ) -> tuple[int, int]:
        target_set = {int(p) for p in pids if int(p) > 0 and int(p) != os.getpid()}
        if not target_set:
            return 0, 0

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            win_pid = wintypes.DWORD(0)
            self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) in target_set:
                self.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return True

        cb_ref = _WNDENUMPROC(_enum_cb)
        self.user32.EnumWindows(cb_ref, 0)

        deadline = time.monotonic() + max(0.1, timeout_sec)
        remaining = [p for p in target_set if self.is_pid_running(p)]
        while remaining and time.monotonic() < deadline:
            time.sleep(0.15)
            remaining = [p for p in target_set if self.is_pid_running(p)]

        graceful_count = len(target_set) - len(remaining)
        forced_count = 0

        for pid in remaining:
            h_proc = self.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
            if h_proc:
                try:
                    if self.kernel32.TerminateProcess(h_proc, 1):
                        forced_count += 1
                finally:
                    self.kernel32.CloseHandle(h_proc)

        return graceful_count, forced_count

    # -------------------- Full SendInput cu MapVirtualKeyW (wScan) --------------------

    def _build_key_input(self, vk: int, key_up: bool = False) -> _INPUT:
        scan = int(self.user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC))
        flags = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
        if key_up:
            flags |= KEYEVENTF_KEYUP

        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.u.ki.wVk = vk
        inp.u.ki.wScan = scan
        inp.u.ki.dwFlags = flags
        inp.u.ki.time = 0
        inp.u.ki.dwExtraInfo = 0
        return inp

    def _send_single_key_event(self, vk: int, key_up: bool = False) -> None:
        inp = self._build_key_input(vk, key_up=key_up)
        arr = (_INPUT * 1)(inp)
        sent = int(self.user32.SendInput(1, arr, ctypes.sizeof(_INPUT)))
        if sent == 0:
            err = int(self.kernel32.GetLastError())
            raise OSError(err, f"SendInput a esuat pentru vk={vk:#x} (cod {err})")

    def send_hotkey_vks(self, vk_codes: list[int]) -> None:
        if not vk_codes:
            return
        if len(vk_codes) == 1:
            vk = vk_codes[0]
            arr = (_INPUT * 2)(
                self._build_key_input(vk, key_up=False),
                self._build_key_input(vk, key_up=True),
            )
            sent = int(self.user32.SendInput(2, arr, ctypes.sizeof(_INPUT)))
            if sent == 0:
                err = int(self.kernel32.GetLastError())
                raise OSError(err, f"SendInput (single key) a esuat (cod {err})")
            return

        modifiers = vk_codes[:-1]
        main_vk = vk_codes[-1]

        # 1. Apasam modificatorii (CTRL / SHIFT / ALT / WIN) cu scan code real
        mod_down = (_INPUT * len(modifiers))(
            *(self._build_key_input(m, key_up=False) for m in modifiers)
        )
        if int(self.user32.SendInput(len(modifiers), mod_down, ctypes.sizeof(_INPUT))) == 0:
            err = int(self.kernel32.GetLastError())
            raise OSError(err, f"SendInput (modifiers down) a esuat (cod {err})")

        time.sleep(0.02)

        # 2. Apasam si eliberam tasta principala (ex: TAB, W, T, 1..9, V)
        main_tap = (_INPUT * 2)(
            self._build_key_input(main_vk, key_up=False),
            self._build_key_input(main_vk, key_up=True),
        )
        self.user32.SendInput(2, main_tap, ctypes.sizeof(_INPUT))

        time.sleep(0.015)

        # 3. Eliberam modificatorii in ordine inversa
        mod_up = (_INPUT * len(modifiers))(
            *(self._build_key_input(m, key_up=True) for m in reversed(modifiers))
        )
        self.user32.SendInput(len(modifiers), mod_up, ctypes.sizeof(_INPUT))

    def tap_virtual_key(self, vk_code: int, repeats: int = 1) -> None:
        for idx in range(max(1, repeats)):
            self.send_hotkey_vks([vk_code])
            if idx + 1 < repeats:
                time.sleep(0.015)

    def click_screen_ratio(self, x_ratio: float, y_ratio: float) -> tuple[int, int]:
        width = max(1, int(self.user32.GetSystemMetrics(SM_CXSCREEN)))
        height = max(1, int(self.user32.GetSystemMetrics(SM_CYSCREEN)))
        px = max(0, min(width - 1, int(round(width * float(x_ratio)))))
        py = max(0, min(height - 1, int(round(height * float(y_ratio)))))

        self.user32.SetCursorPos(px, py)
        down = _INPUT()
        down.type = INPUT_MOUSE
        down.u.mi.dwFlags = MOUSEEVENTF_LEFTDOWN

        up = _INPUT()
        up.type = INPUT_MOUSE
        up.u.mi.dwFlags = MOUSEEVENTF_LEFTUP

        arr = (_INPUT * 2)(down, up)
        sent = int(self.user32.SendInput(2, arr, ctypes.sizeof(_INPUT)))
        if sent == 0:
            err = int(self.kernel32.GetLastError())
            raise OSError(err, f"SendInput (mouse click) a esuat (cod {err})")
        return px, py

    def recycle_file(self, file_path: Path) -> None:
        resolved = str(file_path.resolve())
        if not os.path.isfile(resolved):
            raise FileNotFoundError(f"Fisierul nu exista: {resolved}")

        double_null_buf = ctypes.create_unicode_buffer(resolved + "\0")
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.cast(double_null_buf, wintypes.LPCWSTR)
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
        op.fAnyOperationsAborted = False
        op.hNameMappings = None
        op.lpszProgressTitle = None

        rc = int(self.shell32.SHFileOperationW(ctypes.byref(op)))
        if rc != 0 or bool(op.fAnyOperationsAborted):
            raise OSError(rc, f"SHFileOperationW (Recycle Bin) a esuat pentru {resolved!r} (cod {rc})")

    def schedule_shutdown(self, delay_seconds: int, reboot: bool = False) -> int:
        priv_rc = self._enable_shutdown_privilege()
        if priv_rc == ERROR_SUCCESS:
            reason = SHTDN_REASON_MAJOR_OTHER | SHTDN_REASON_MINOR_OTHER | SHTDN_REASON_FLAG_PLANNED
            ok = self.advapi32.InitiateSystemShutdownExW(
                None,
                "Restart/Shutdown programat de Assistant.",
                delay_seconds,
                False,
                bool(reboot),
                reason,
            )
            if ok:
                return 0
            err = int(self.kernel32.GetLastError())
            return err if err != 0 else -1

        flag = "/r" if reboot else "/s"
        try:
            proc = subprocess.run(
                ["shutdown", flag, "/t", str(int(delay_seconds))],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
                check=False,
            )
            return int(proc.returncode) if proc.returncode != 0 else 0
        except Exception:
            return priv_rc

    def cancel_shutdown(self) -> int:
        priv_rc = self._enable_shutdown_privilege()
        if priv_rc == ERROR_SUCCESS:
            if self.advapi32.AbortSystemShutdownW(None):
                return 0
            err = int(self.kernel32.GetLastError())
            return err if err != 0 else -1

        try:
            proc = subprocess.run(
                ["shutdown", "/a"],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
                check=False,
            )
            return int(proc.returncode) if proc.returncode != 0 else 0
        except Exception:
            return priv_rc

    def sleep_system(self) -> bool:
        return bool(self.powrprof.SetSuspendState(False, False, False))

    def lock_workstation(self) -> bool:
        return bool(self.user32.LockWorkStation())

    # -------------------- Lansare Aplicatii & URL-uri cu Popup Garantat --------------------

    def _shell_execute_checked(
        self,
        file_or_uri: str,
        parameters: str | None = None,
        work_dir: str | None = None,
    ) -> int:
        res = self.shell32.ShellExecuteW(
            None,
            "open",
            file_or_uri,
            parameters,
            work_dir,
            SW_SHOWNORMAL,
        )
        return 0 if res is None else int(res)

    @staticmethod
    def _popen_gui_normal(args: list[str], cwd: str | None = None) -> None:
        """Lanseaza o aplicatie GUI normal (SW_SHOWNORMAL, FARA DETACHED_PROCESS si FARA CREATE_NO_WINDOW)."""
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWNORMAL
        subprocess.Popen(
            args,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            startupinfo=si,
            creationflags=0,
        )

    @staticmethod
    def _infer_expected_exes(expanded: str, explicit_exes: list[str] | None = None) -> list[str]:
        if explicit_exes:
            return list(explicit_exes)
        low = expanded.lower()
        if low.startswith(("http://", "https://")):
            return ["chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"]
        for uri_pref, exes in _URI_TO_EXE_HINTS.items():
            if low.startswith(uri_pref):
                return list(exes)
        if os.path.isdir(expanded) or low.startswith("shell:"):
            return [] if low.startswith("shell:appsfolder\\") else ["explorer.exe"]
        base = Path(expanded).name.lower()
        if base in {"wt.exe", "powershell.exe", "pwsh.exe"}:
            return ["WindowsTerminal.exe", "powershell.exe", "pwsh.exe", "OpenConsole.exe"]
        if base == "calc.exe":
            return ["CalculatorApp.exe", "calc.exe"]
        if base.endswith(".exe"):
            return [Path(expanded).name]
        return []

    def shell_open(
        self,
        target: str,
        parameters: str | None = None,
        expected_exes: list[str] | None = None,
        wait_focus: bool = True,
        max_wait_sec: float = 2.5,
    ) -> str:
        expanded = os.path.expandvars(target.strip())
        if not expanded:
            raise ValueError("Target-ul pentru lansare nu poate fi gol.")

        self.user32.AllowSetForegroundWindow(ASFW_ANY)
        pre_hwnds = {h for h, _pid, _cls in self.list_visible_windows()} if wait_focus else None
        inferred_exes = self._infer_expected_exes(expanded, explicit_exes=expected_exes)

        low = expanded.lower()
        is_apps_folder = low.startswith("shell:appsfolder\\") or low.startswith("shell:")
        is_uri = (
            "://" in low
            or (
                ":" in low
                and not (len(expanded) >= 3 and expanded[1:3] in (":\\", ":/"))
                and not is_apps_folder
            )
        )

        method_desc = ""

        if is_apps_folder:
            rc = self._shell_execute_checked("explorer.exe", parameters=expanded)
            if rc > 32:
                method_desc = f"ShellExecuteW(explorer.exe {expanded})"
            else:
                self._popen_gui_normal(["explorer.exe", expanded])
                method_desc = f"Popen(explorer.exe {expanded})"

        elif is_uri:
            errors: list[str] = []
            launched = False
            if not parameters:
                try:
                    os.startfile(expanded)  # type: ignore[attr-defined]
                    method_desc = f"os.startfile({expanded})"
                    launched = True
                except OSError as exc:
                    errors.append(f"startfile: {exc}")

            if not launched:
                rc = self._shell_execute_checked(expanded, parameters=parameters)
                if rc > 32:
                    method_desc = f"ShellExecuteW({expanded})"
                    launched = True
                else:
                    errors.append(f"ShellExecuteW rc={rc}")

            if not launched:
                try:
                    self._popen_gui_normal(["explorer.exe", expanded])
                    method_desc = f"explorer.exe({expanded}) [dupa: {'; '.join(errors)}]"
                except OSError as exc:
                    errors.append(f"explorer: {exc}")
                    raise OSError(f"Nu s-a putut deschide URI-ul {expanded!r}: {'; '.join(errors)}") from exc

        elif low.endswith((".lnk", ".url", ".appref-ms")):
            work_dir = str(Path(expanded).parent) if os.path.exists(expanded) else None
            launched = False
            if not parameters:
                try:
                    os.startfile(expanded)  # type: ignore[attr-defined]
                    method_desc = f"os.startfile({expanded})"
                    launched = True
                except OSError:
                    pass
            if not launched:
                rc = self._shell_execute_checked(expanded, parameters=parameters, work_dir=work_dir)
                if rc > 32:
                    method_desc = f"ShellExecuteW({expanded})"
                else:
                    raise OSError(rc, f"Nu s-a putut deschide scurtatura {expanded!r} (cod {rc})")

        elif os.path.isdir(expanded) and not parameters:
            try:
                os.startfile(expanded)  # type: ignore[attr-defined]
                method_desc = f"os.startfile({expanded})"
            except OSError:
                rc = self._shell_execute_checked("explorer.exe", parameters=expanded)
                if rc > 32:
                    method_desc = f"ShellExecuteW(explorer.exe {expanded})"
                else:
                    self._popen_gui_normal(["explorer.exe", expanded])
                    method_desc = f"Popen(explorer.exe {expanded})"

        else:
            exe_path: str | None = None
            if os.path.isfile(expanded):
                exe_path = expanded
            elif "\\" not in expanded and "/" not in expanded:
                exe_path = shutil.which(expanded)

            launched = False
            if exe_path is not None:
                work_dir = str(Path(exe_path).parent)
                rc = self._shell_execute_checked(exe_path, parameters=parameters, work_dir=work_dir)
                if rc > 32:
                    method_desc = f"ShellExecuteW({exe_path})"
                    launched = True
                else:
                    cmd_args = [exe_path] + (parameters.split() if parameters else [])
                    try:
                        self._popen_gui_normal(cmd_args, cwd=work_dir)
                        method_desc = f"Popen({exe_path})"
                        launched = True
                    except OSError:
                        pass

            if not launched and not parameters:
                try:
                    os.startfile(expanded)  # type: ignore[attr-defined]
                    method_desc = f"os.startfile({expanded})"
                    launched = True
                except OSError:
                    pass

            if not launched:
                work_dir = str(Path(expanded).parent) if os.path.exists(expanded) else None
                rc = self._shell_execute_checked(expanded, parameters=parameters, work_dir=work_dir)
                if rc > 32:
                    method_desc = f"ShellExecuteW({expanded})"
                else:
                    raise OSError(rc, f"Lansarea a esuat pentru {expanded!r} (ShellExecuteW cod {rc})")

        # Popup garantat in prim-plan: asteptam fereastra noua / activa (max 2.5s) si aplicam force_foreground_window
        if wait_focus and max_wait_sec > 0:
            self.wait_for_foreground_window(
                inferred_exes,
                timeout_sec=max_wait_sec,
                pre_existing_hwnds=pre_hwnds,
            )

        return method_desc

    def get_current_process_ram_mb(self) -> float:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        ok = self.kernel32.K32GetProcessMemoryInfo(
            self.kernel32.GetCurrentProcess(),
            ctypes.byref(pmc),
            pmc.cb,
        )
        if not ok:
            return 0.0
        return round(pmc.WorkingSetSize / (1024 * 1024), 2)

    def trim_working_set(self) -> None:
        max_size = ctypes.c_size_t(-1).value
        self.kernel32.SetProcessWorkingSetSize(
            self.kernel32.GetCurrentProcess(),
            max_size,
            max_size,
        )


class SysBridge:
    """Wrapper peste bin/sys_core.dll cu fallback automat la ctypes.windll."""

    def __init__(self, dll_path: Path | str | None = None) -> None:
        if dll_path is None:
            project_root = Path(__file__).resolve().parent.parent
            dll_path = project_root / "bin" / "sys_core.dll"
        else:
            dll_path = Path(dll_path).resolve()

        self.dll_path = dll_path
        self._lib: ctypes.WinDLL | None = None
        self._win32 = _Win32DirectBackend()
        self.backend_name = "ctypes.windll (kernel32 + advapi32 + user32 + shell32)"
        self.fallback_reason: str | None = None

        if self.dll_path.exists():
            try:
                self._lib = ctypes.WinDLL(str(self.dll_path))
                self._bind_dll_signatures()
                self.backend_name = f"sys_core.dll ({self.dll_path.name})"
            except OSError as exc:
                self._lib = None
                self.fallback_reason = str(exc)
        else:
            self.fallback_reason = f"Fisierul {self.dll_path} nu exista"

    def _bind_dll_signatures(self) -> None:
        assert self._lib is not None
        self._lib.get_ram_status.argtypes = [ctypes.POINTER(_CRamStatus)]
        self._lib.get_ram_status.restype = ctypes.c_int

        self._lib.launch_low_priority_process.argtypes = [ctypes.c_wchar_p]
        self._lib.launch_low_priority_process.restype = ctypes.c_uint32

        self._lib.is_pid_running.argtypes = [ctypes.c_uint32]
        self._lib.is_pid_running.restype = ctypes.c_int

        self._lib.schedule_shutdown.argtypes = [ctypes.c_uint32]
        self._lib.schedule_shutdown.restype = ctypes.c_int

        self._lib.cancel_shutdown.argtypes = []
        self._lib.cancel_shutdown.restype = ctypes.c_int

    def get_ram_status(self) -> RamInfo:
        if self._lib is not None:
            raw = _CRamStatus()
            rc = self._lib.get_ram_status(ctypes.byref(raw))
            if rc != 0:
                raise RuntimeError(f"get_ram_status (DLL) a esuat cu codul {rc}")
            return RamInfo(
                total_mb=int(raw.total_mb),
                avail_mb=int(raw.avail_mb),
                used_mb=int(raw.used_mb),
                memory_load_percent=int(raw.memory_load_percent),
            )
        return self._win32.get_ram_status()

    def get_ram_stats(self) -> RamInfo:
        return self.get_ram_status()

    def launch_low_priority_process(self, command_line: str) -> int:
        if not command_line or not command_line.strip():
            raise ValueError("command_line nu poate fi gol.")
        if self._lib is not None:
            pid = int(self._lib.launch_low_priority_process(command_line))
            if pid == 0:
                raise RuntimeError(f"Nu s-a putut lansa procesul pentru comanda: {command_line!r}")
            return pid
        return self._win32.launch_low_priority_process(command_line)

    def run_background_task(self, command_line: str) -> int:
        return self.launch_low_priority_process(command_line)

    def is_pid_running(self, pid: int) -> bool:
        if pid <= 0:
            raise ValueError(f"PID invalid: {pid}")
        if self._lib is not None:
            rc = int(self._lib.is_pid_running(ctypes.c_uint32(pid)))
            if rc < 0:
                raise ValueError(f"PID respins de nucleul C: {pid}")
            return rc == 1
        return self._win32.is_pid_running(pid)

    def find_pids_by_name(self, process_name: str) -> list[int]:
        return self._win32.find_pids_by_name(process_name)

    def get_exe_name_by_pid(self, pid: int) -> str:
        return self._win32.get_exe_name_by_pid(pid)

    def find_main_window_for_processes(self, exe_names: list[str]) -> int | None:
        return self._win32.find_main_window_for_processes(exe_names)

    def force_foreground_window(self, hwnd: int) -> bool:
        return self._win32.force_foreground_window(hwnd)

    def focus_browser(self, browser_name: str = "chrome", settle_sec: float = 0.18) -> int | None:
        return self._win32.focus_browser(browser_name=browser_name, settle_sec=settle_sec)

    def focus_process_window(self, exe_names: list[str]) -> int | None:
        hwnd = self._win32.find_main_window_for_processes(exe_names)
        if hwnd is not None:
            self._win32.force_foreground_window(hwnd)
        return hwnd

    def wait_for_foreground_window(self, exe_names: list[str], timeout_sec: float = 2.5) -> bool:
        return self._win32.wait_for_foreground_window(exe_names, timeout_sec=timeout_sec)

    def sleep_system(self) -> bool:
        return self._win32.sleep_system()

    def restart_system(self, delay_seconds: int = 5) -> None:
        rc = self._win32.schedule_shutdown(delay_seconds, reboot=True)
        if rc != 0:
            raise OSError(rc, f"restart_system a esuat (Win32 cod {rc})")

    def close_process(self, process_name: str, timeout_sec: float = 3.0) -> dict[str, int | bool | list[int]]:
        pids = self.find_pids_by_name(process_name)
        if not pids:
            return {"found": False, "graceful": 0, "forced": 0, "pids": []}
        graceful, forced = self._win32.close_pids_graceful_then_force(pids, timeout_sec=timeout_sec)
        return {"found": True, "graceful": graceful, "forced": forced, "pids": pids}

    def send_hotkey(self, keys: list[str]) -> None:
        vks = [resolve_vk_code(k) for k in keys]
        self._win32.send_hotkey_vks(vks)

    def press_key(self, key: str) -> None:
        self._win32.send_hotkey_vks([resolve_vk_code(key)])

    def click_ratio(self, x_ratio: float, y_ratio: float) -> tuple[int, int]:
        return self._win32.click_screen_ratio(x_ratio, y_ratio)

    def recycle_file(self, file_path: Path | str) -> None:
        self._win32.recycle_file(Path(file_path))

    def schedule_shutdown(self, delay_seconds: int) -> None:
        if delay_seconds < 0:
            raise ValueError("delay_seconds trebuie sa fie >= 0.")
        if self._lib is not None:
            rc = int(self._lib.schedule_shutdown(ctypes.c_uint32(delay_seconds)))
            if rc != 0:
                rc = self._win32.schedule_shutdown(delay_seconds, reboot=False)
        else:
            rc = self._win32.schedule_shutdown(delay_seconds, reboot=False)
        if rc != 0:
            raise OSError(rc, f"schedule_shutdown a esuat (Win32 cod {rc})")

    def cancel_shutdown(self) -> int:
        if self._lib is not None:
            rc = int(self._lib.cancel_shutdown())
            if rc == 0 or rc == 1116:
                return rc
        return self._win32.cancel_shutdown()

    def media_play_pause(self) -> None:
        self._win32.tap_virtual_key(VK_MEDIA_PLAY_PAUSE)

    def media_next_track(self) -> None:
        self._win32.tap_virtual_key(VK_MEDIA_NEXT_TRACK)

    def media_prev_track(self) -> None:
        self._win32.tap_virtual_key(VK_MEDIA_PREV_TRACK)

    def volume_mute(self) -> None:
        self._win32.tap_virtual_key(VK_VOLUME_MUTE)

    def volume_up(self, steps: int = 5) -> None:
        self._win32.tap_virtual_key(VK_VOLUME_UP, repeats=steps)

    def volume_down(self, steps: int = 5) -> None:
        self._win32.tap_virtual_key(VK_VOLUME_DOWN, repeats=steps)

    def lock_workstation(self) -> bool:
        return self._win32.lock_workstation()

    def open_target(
        self,
        target: str,
        parameters: str | None = None,
        expected_exes: list[str] | None = None,
        wait_focus: bool = True,
        max_wait_sec: float = 2.5,
    ) -> str:
        raw = target.strip()
        if "|" in raw and parameters is None:
            raw, parameters = [part.strip() for part in raw.split("|", 1)]
        expanded = os.path.expandvars(raw)
        return self._win32.shell_open(
            expanded,
            parameters=parameters,
            expected_exes=expected_exes,
            wait_focus=wait_focus,
            max_wait_sec=max_wait_sec,
        )

    @staticmethod
    def scan_start_menu_shortcuts() -> list[tuple[str, Path]]:
        roots: list[Path] = []
        appdata = os.environ.get("APPDATA")
        if appdata:
            roots.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        progdata = os.environ.get("ProgramData", r"C:\ProgramData")
        if progdata:
            roots.append(Path(progdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")

        ignore_words = ("uninstall", "dezinstalare", "readme", "help", "manual", "license")
        seen_paths: set[str] = set()
        shortcuts: list[tuple[str, Path]] = []

        for root in roots:
            try:
                if not os.path.isdir(root):
                    continue
            except OSError:
                continue

            for dirpath, _dirnames, filenames in os.walk(str(root), onerror=lambda _e: None):
                for fname in filenames:
                    low_name = fname.lower()
                    if not low_name.endswith((".lnk", ".appref-ms", ".url")):
                        continue
                    stem = os.path.splitext(fname)[0]
                    if any(bad in stem.lower() for bad in ignore_words):
                        continue
                    full_path = Path(dirpath) / fname
                    norm_key = str(full_path).lower()
                    if norm_key not in seen_paths:
                        seen_paths.add(norm_key)
                        shortcuts.append((stem, full_path))

        return shortcuts

    @staticmethod
    def scan_apps_folder() -> list[tuple[str, str]]:
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
                check=False,
            )
            raw_json = proc.stdout.strip()
            if not raw_json:
                return []
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                parsed = [parsed]
            results: list[tuple[str, str]] = []
            ignore_words = ("uninstall", "dezinstalare", "readme", "help", "manual")
            for item in parsed:
                name = str(item.get("Name") or "").strip()
                app_id = str(item.get("AppID") or "").strip()
                if not name or not app_id:
                    continue
                if any(bad in name.lower() for bad in ignore_words):
                    continue
                results.append((name, f"shell:AppsFolder\\{app_id}"))
            return results
        except Exception:
            return []

    @staticmethod
    def resolve_glob_executable(pattern: str) -> str | None:
        try:
            expanded = os.path.expandvars(pattern)
            matches = sorted(glob.glob(expanded), reverse=True)
            for candidate in matches:
                try:
                    if os.path.isfile(candidate):
                        return candidate
                except OSError:
                    continue
        except OSError:
            return None
        return None

    def get_process_ram_mb(self) -> float:
        return self._win32.get_current_process_ram_mb()

    def trim_working_set(self) -> None:
        self._win32.trim_working_set()
