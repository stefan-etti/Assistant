#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#define BUILDING_SYS_CORE

#include <windows.h>
#include <reason.h>
#include <string.h>
#include "sys_core.h"

#ifdef _MSC_VER
#pragma comment(lib, "advapi32.lib")
#endif

static BOOL enable_shutdown_privilege(void) {
    HANDLE hToken = NULL;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, &hToken)) {
        return FALSE;
    }

    TOKEN_PRIVILEGES tkp;
    ZeroMemory(&tkp, sizeof(tkp));
    if (!LookupPrivilegeValueW(NULL, SE_SHUTDOWN_NAME, &tkp.Privileges[0].Luid)) {
        CloseHandle(hToken);
        return FALSE;
    }

    tkp.PrivilegeCount = 1;
    tkp.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED;

    SetLastError(ERROR_SUCCESS);
    BOOL adjusted = AdjustTokenPrivileges(hToken, FALSE, &tkp, 0, NULL, NULL);
    DWORD err = GetLastError();
    CloseHandle(hToken);

    return (adjusted && err == ERROR_SUCCESS);
}

SYS_API int get_ram_status(RamStatus *out_status) {
    if (out_status == NULL) {
        return -1;
    }

    MEMORYSTATUSEX mem_info;
    ZeroMemory(&mem_info, sizeof(mem_info));
    mem_info.dwLength = sizeof(MEMORYSTATUSEX);

    if (!GlobalMemoryStatusEx(&mem_info)) {
        return -1;
    }

    const uint64_t bytes_per_mb = 1024ULL * 1024ULL;
    out_status->total_mb = (uint64_t)(mem_info.ullTotalPhys / bytes_per_mb);
    out_status->avail_mb = (uint64_t)(mem_info.ullAvailPhys / bytes_per_mb);
    out_status->used_mb = (out_status->total_mb >= out_status->avail_mb)
                              ? (out_status->total_mb - out_status->avail_mb)
                              : 0ULL;
    out_status->memory_load_percent = (uint32_t)mem_info.dwMemoryLoad;
    return 0;
}

SYS_API uint32_t launch_low_priority_process(const wchar_t *command_line) {
    if (command_line == NULL || command_line[0] == L'\0') {
        return 0;
    }

    /* CreateProcessW poate modifica buffer-ul lpCommandLine in-place */
    size_t len = wcslen(command_line);
    wchar_t *cmd_buf = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, (len + 1) * sizeof(wchar_t));
    if (cmd_buf == NULL) {
        return 0;
    }
    memcpy(cmd_buf, command_line, (len + 1) * sizeof(wchar_t));

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));

    DWORD creation_flags = BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW;

    BOOL created = CreateProcessW(
        NULL,
        cmd_buf,
        NULL,
        NULL,
        FALSE,
        creation_flags,
        NULL,
        NULL,
        &si,
        &pi
    );

    HeapFree(GetProcessHeap(), 0, cmd_buf);

    if (!created) {
        return 0;
    }

    uint32_t pid = (uint32_t)pi.dwProcessId;
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return pid;
}

SYS_API int is_pid_running(uint32_t pid) {
    if (pid == 0) {
        return -1;
    }

    HANDLE hProcess = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, (DWORD)pid);
    if (hProcess != NULL) {
        DWORD wait_state = WaitForSingleObject(hProcess, 0);
        CloseHandle(hProcess);
        return (wait_state == WAIT_TIMEOUT) ? 1 : 0;
    }

    if (GetLastError() == ERROR_ACCESS_DENIED) {
        hProcess = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, (DWORD)pid);
        if (hProcess == NULL) {
            return (GetLastError() == ERROR_ACCESS_DENIED) ? 1 : 0;
        }
        DWORD exit_code = 0;
        BOOL ok = GetExitCodeProcess(hProcess, &exit_code);
        CloseHandle(hProcess);
        return (ok && exit_code == STILL_ACTIVE) ? 1 : 0;
    }

    return 0;
}

SYS_API int schedule_shutdown(uint32_t delay_seconds) {
    if (!enable_shutdown_privilege()) {
        DWORD err = GetLastError();
        return (err != 0) ? (int)err : -1;
    }

    BOOL ok = InitiateSystemShutdownExW(
        NULL,
        L"Shutdown programat de Assistant.",
        (DWORD)delay_seconds,
        FALSE,
        FALSE,
        SHTDN_REASON_MAJOR_OTHER | SHTDN_REASON_MINOR_OTHER | SHTDN_REASON_FLAG_PLANNED
    );

    if (!ok) {
        DWORD err = GetLastError();
        return (err != 0) ? (int)err : -1;
    }

    return 0;
}

SYS_API int cancel_shutdown(void) {
    if (!enable_shutdown_privilege()) {
        DWORD err = GetLastError();
        return (err != 0) ? (int)err : -1;
    }

    if (!AbortSystemShutdownW(NULL)) {
        DWORD err = GetLastError();
        return (err != 0) ? (int)err : -1;
    }

    return 0;
}
