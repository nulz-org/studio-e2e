/*
 * win32_launcher.c - Native Win32 launcher for lab/mock_cli_agent.
 *
 * Replaces .cmd wrappers so CreateProcessW preserves the exact raw command
 * line (including newlines and shell metacharacters) without routing through
 * cmd.exe. Reads a sibling UTF-8 .launch file containing:
 *   line 1: python executable path
 *   line 2: mock_cli.py script path
 *
 * Best-effort attaches the spawned child process to an anonymous Win32 Job
 * Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so descendants
 * are terminated if this launcher exits or is killed.
 */

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif

#include <windows.h>
#include <stdlib.h>
#include <wchar.h>

#define MAX_LAUNCHER_CHARS 32768u
#define MAX_CONFIG_BYTES 131072u
#define MAX_TAIL_CHARS 1048576u

static void write_err(const char *msg) {
    HANDLE h_err = GetStdHandle(STD_ERROR_HANDLE);
    DWORD len = 0u;
    DWORD written = 0u;
    if (h_err == NULL || h_err == INVALID_HANDLE_VALUE || msg == NULL) {
        return;
    }
    while (msg[len] != '\0') {
        len++;
    }
    if (len > 0u) {
        (void)WriteFile(h_err, msg, len, &written, NULL);
    }
}

static void write_err_code(const char *prefix, DWORD code) {
    char buf[160];
    char digits[16];
    DWORD pos = 0u;
    DWORD i = 0u;
    DWORD n = 0u;
    while (prefix[i] != '\0' && pos < (DWORD)(sizeof(buf) - 24u)) {
        buf[pos++] = prefix[i++];
    }
    if (code == 0u) {
        digits[n++] = '0';
    } else {
        while (code > 0u && n < (DWORD)sizeof(digits)) {
            digits[n++] = (char)('0' + (code % 10u));
            code /= 10u;
        }
    }
    while (n > 0u && pos < (DWORD)(sizeof(buf) - 2u)) {
        buf[pos++] = digits[--n];
    }
    buf[pos++] = '\n';
    buf[pos] = '\0';
    write_err(buf);
}

static wchar_t *get_self_path(DWORD *out_len) {
    DWORD cap = 512u;
    wchar_t *buf = NULL;
    for (;;) {
        DWORD copied;
        DWORD err;
        wchar_t *next = (wchar_t *)realloc(buf, (size_t)cap * sizeof(wchar_t));
        if (next == NULL) {
            free(buf);
            write_err("win32_launcher: out of memory resolving module path\n");
            return NULL;
        }
        buf = next;
        SetLastError(ERROR_SUCCESS);
        copied = GetModuleFileNameW(NULL, buf, cap);
        err = GetLastError();
        if (copied == 0u) {
            free(buf);
            write_err_code("win32_launcher: GetModuleFileNameW failed, error=", err);
            return NULL;
        }
        if (copied < cap && (copied < cap - 1u || cap == MAX_LAUNCHER_CHARS) &&
            err != ERROR_INSUFFICIENT_BUFFER) {
            buf[copied] = L'\0';
            if (out_len != NULL) {
                *out_len = copied;
            }
            return buf;
        }
        if (cap >= MAX_LAUNCHER_CHARS) {
            free(buf);
            write_err("win32_launcher: module path exceeds 32768 chars\n");
            return NULL;
        }
        cap = (cap > MAX_LAUNCHER_CHARS / 2u) ? MAX_LAUNCHER_CHARS : (cap * 2u);
    }
}

static wchar_t *derive_launch_path(const wchar_t *exe_path, DWORD exe_len) {
    static const wchar_t ext[] = L".launch";
    const DWORD ext_len = 7u;
    DWORD last_sep = exe_len;
    DWORD last_dot = exe_len;
    DWORD i;
    DWORD base_len;
    wchar_t *out;

    for (i = 0u; i < exe_len; i++) {
        if (exe_path[i] == L'\\' || exe_path[i] == L'/') {
            last_sep = i;
            last_dot = exe_len;
        } else if (exe_path[i] == L'.') {
            last_dot = i;
        }
    }
    if (last_dot < exe_len &&
        ((last_sep == exe_len && last_dot > 0u) ||
         (last_sep < exe_len && last_dot > last_sep + 1u))) {
        base_len = last_dot;
    } else {
        base_len = exe_len;
    }
    out = (wchar_t *)malloc(((size_t)base_len + (size_t)ext_len + 1u) * sizeof(wchar_t));
    if (out == NULL) {
        write_err("win32_launcher: out of memory building .launch path\n");
        return NULL;
    }
    if (base_len > 0u) {
        wmemcpy(out, exe_path, (size_t)base_len);
    }
    wmemcpy(out + base_len, ext, (size_t)ext_len + 1u);
    return out;
}

static int read_launch_config(
    const wchar_t *launch_path,
    wchar_t **out_buf,
    wchar_t **out_python,
    wchar_t **out_script
) {
    HANDLE h_file;
    char *raw;
    DWORD total = 0u;
    DWORD i;
    int wlen;
    wchar_t *wbuf;
    wchar_t *p;
    wchar_t *line1;
    wchar_t *line1_end;
    wchar_t *line2;
    wchar_t *line2_end;

    h_file = CreateFileW(
        launch_path,
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        NULL
    );
    if (h_file == INVALID_HANDLE_VALUE) {
        write_err_code("win32_launcher: failed to open .launch file, error=", GetLastError());
        return 0;
    }
    raw = (char *)malloc((size_t)MAX_CONFIG_BYTES + 1u);
    if (raw == NULL) {
        CloseHandle(h_file);
        write_err("win32_launcher: out of memory reading .launch file\n");
        return 0;
    }
    for (;;) {
        DWORD remaining = (MAX_CONFIG_BYTES + 1u) - total;
        DWORD bytes_read = 0u;
        if (!ReadFile(h_file, raw + total, remaining, &bytes_read, NULL)) {
            DWORD err = GetLastError();
            CloseHandle(h_file);
            free(raw);
            write_err_code("win32_launcher: failed to read .launch file, error=", err);
            return 0;
        }
        if (bytes_read == 0u) {
            break;
        }
        total += bytes_read;
        if (total > MAX_CONFIG_BYTES) {
            CloseHandle(h_file);
            free(raw);
            write_err("win32_launcher: .launch file exceeds 131072 bytes\n");
            return 0;
        }
    }
    CloseHandle(h_file);

    if (total == 0u) {
        free(raw);
        write_err("win32_launcher: .launch file is empty\n");
        return 0;
    }
    for (i = 0u; i < total; i++) {
        if (raw[i] == '\0') {
            free(raw);
            write_err("win32_launcher: .launch file contains NUL byte\n");
            return 0;
        }
    }

    wlen = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, raw, (int)total, NULL, 0);
    if (wlen <= 0) {
        DWORD err = GetLastError();
        free(raw);
        write_err_code("win32_launcher: invalid UTF-8 in .launch file, error=", err);
        return 0;
    }
    wbuf = (wchar_t *)malloc(((size_t)wlen + 1u) * sizeof(wchar_t));
    if (wbuf == NULL) {
        free(raw);
        write_err("win32_launcher: out of memory decoding .launch file\n");
        return 0;
    }
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, raw, (int)total, wbuf, wlen) <= 0) {
        DWORD err = GetLastError();
        free(raw);
        free(wbuf);
        write_err_code("win32_launcher: UTF-8 decode failed, error=", err);
        return 0;
    }
    free(raw);
    wbuf[wlen] = L'\0';

    line1 = wbuf;
    p = wbuf;
    while (*p != L'\0' && *p != L'\n') {
        p++;
    }
    if (*p != L'\n') {
        free(wbuf);
        write_err("win32_launcher: .launch file must contain python and script lines\n");
        return 0;
    }
    line1_end = p;
    while (line1_end > line1 && line1_end[-1] == L'\r') {
        line1_end--;
    }
    *line1_end = L'\0';

    line2 = p + 1;
    p = line2;
    while (*p != L'\0' && *p != L'\n') {
        p++;
    }
    line2_end = p;
    while (line2_end > line2 && line2_end[-1] == L'\r') {
        line2_end--;
    }
    *line2_end = L'\0';

    if (line1[0] == L'\0' || line2[0] == L'\0') {
        free(wbuf);
        write_err("win32_launcher: .launch file contains an empty line\n");
        return 0;
    }

    *out_buf = wbuf;
    *out_python = line1;
    *out_script = line2;
    return 1;
}

static const wchar_t *skip_argv0(const wchar_t *raw) {
    const wchar_t *p = raw;
    while (*p == L' ' || *p == L'\t') {
        p++;
    }
    if (*p == L'"') {
        p++;
        while (*p != L'\0' && *p != L'"') {
            p++;
        }
        if (*p == L'"') {
            p++;
        }
    } else {
        while (*p != L'\0' && *p != L' ' && *p != L'\t') {
            p++;
        }
    }
    return p;
}

static wchar_t *build_child_cmdline(
    const wchar_t *python_exe,
    const wchar_t *script_path,
    const wchar_t *tail
) {
    size_t py_len = wcslen(python_exe);
    size_t sc_len = wcslen(script_path);
    size_t tail_len = wcslen(tail);
    int needs_space = (tail[0] != L'\0' && tail[0] != L' ' && tail[0] != L'\t') ? 1 : 0;
    size_t total;
    wchar_t *cmd;
    wchar_t *dst;

    if (py_len > (size_t)MAX_LAUNCHER_CHARS || sc_len > (size_t)MAX_LAUNCHER_CHARS ||
        tail_len > (size_t)MAX_TAIL_CHARS) {
        write_err("win32_launcher: command line exceeds size limit\n");
        return NULL;
    }
    total = 1u + py_len + 3u + sc_len + 1u + (size_t)needs_space + tail_len + 1u;
    cmd = (wchar_t *)malloc(total * sizeof(wchar_t));
    if (cmd == NULL) {
        write_err("win32_launcher: out of memory building child command line\n");
        return NULL;
    }
    dst = cmd;
    *dst++ = L'"';
    wmemcpy(dst, python_exe, py_len);
    dst += py_len;
    *dst++ = L'"';
    *dst++ = L' ';
    *dst++ = L'"';
    wmemcpy(dst, script_path, sc_len);
    dst += sc_len;
    *dst++ = L'"';
    if (needs_space) {
        *dst++ = L' ';
    }
    if (tail_len > 0u) {
        wmemcpy(dst, tail, tail_len);
        dst += tail_len;
    }
    *dst = L'\0';
    return cmd;
}

int main(void) {
    DWORD self_len = 0u;
    wchar_t *self_path = NULL;
    wchar_t *launch_path = NULL;
    wchar_t *config_buf = NULL;
    wchar_t *python_exe = NULL;
    wchar_t *script_path = NULL;
    wchar_t *new_cmdline = NULL;
    const wchar_t *raw_cmdline;
    const wchar_t *tail;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    HANDLE h_job = NULL;
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli;
    DWORD creation_flags = 0u;
    DWORD exit_code = 127u;

    self_path = get_self_path(&self_len);
    if (self_path == NULL) {
        return 127;
    }
    launch_path = derive_launch_path(self_path, self_len);
    if (launch_path == NULL) {
        free(self_path);
        return 127;
    }
    if (!read_launch_config(launch_path, &config_buf, &python_exe, &script_path)) {
        free(launch_path);
        free(self_path);
        return 127;
    }
    raw_cmdline = GetCommandLineW();
    if (raw_cmdline == NULL) {
        write_err("win32_launcher: GetCommandLineW returned NULL\n");
        free(config_buf);
        free(launch_path);
        free(self_path);
        return 127;
    }
    tail = skip_argv0(raw_cmdline);
    new_cmdline = build_child_cmdline(python_exe, script_path, tail);
    if (new_cmdline == NULL) {
        free(config_buf);
        free(launch_path);
        free(self_path);
        return 127;
    }

    h_job = CreateJobObjectW(NULL, NULL);
    if (h_job != NULL) {
        ZeroMemory(&jeli, sizeof(jeli));
        jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!SetInformationJobObject(
                h_job,
                JobObjectExtendedLimitInformation,
                &jeli,
                (DWORD)sizeof(jeli))) {
            CloseHandle(h_job);
            h_job = NULL;
        }
    }
    creation_flags = (h_job != NULL) ? (DWORD)CREATE_SUSPENDED : 0u;

    ZeroMemory(&si, sizeof(si));
    si.cb = (DWORD)sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    if (!CreateProcessW(
            python_exe,
            new_cmdline,
            NULL,
            NULL,
            TRUE,
            creation_flags,
            NULL,
            NULL,
            &si,
            &pi)) {
        DWORD err = GetLastError();
        if (h_job != NULL) {
            CloseHandle(h_job);
            h_job = NULL;
        }
        write_err_code("win32_launcher: CreateProcessW failed, error=", err);
        free(new_cmdline);
        free(config_buf);
        free(launch_path);
        free(self_path);
        return 127;
    }

    if (h_job != NULL) {
        /* Best-effort: restricted nested-job environments may reject assignment. */
        if (!AssignProcessToJobObject(h_job, pi.hProcess)) {
            CloseHandle(h_job);
            h_job = NULL;
        }
    }
    if (creation_flags == (DWORD)CREATE_SUSPENDED) {
        if (ResumeThread(pi.hThread) == (DWORD)-1) {
            DWORD err = GetLastError();
            (void)TerminateProcess(pi.hProcess, 127u);
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
            if (h_job != NULL) {
                CloseHandle(h_job);
            }
            free(new_cmdline);
            free(config_buf);
            free(launch_path);
            free(self_path);
            write_err_code("win32_launcher: ResumeThread failed, error=", err);
            return 127;
        }
    }

    CloseHandle(pi.hThread);
    if (WaitForSingleObject(pi.hProcess, INFINITE) != WAIT_OBJECT_0) {
        DWORD err = GetLastError();
        write_err_code("win32_launcher: WaitForSingleObject failed, error=", err);
        CloseHandle(pi.hProcess);
        if (h_job != NULL) {
            CloseHandle(h_job);
        }
        free(new_cmdline);
        free(config_buf);
        free(launch_path);
        free(self_path);
        return 127;
    }
    if (!GetExitCodeProcess(pi.hProcess, &exit_code)) {
        DWORD err = GetLastError();
        write_err_code("win32_launcher: GetExitCodeProcess failed, error=", err);
        exit_code = 127u;
    }

    CloseHandle(pi.hProcess);
    if (h_job != NULL) {
        CloseHandle(h_job);
    }
    free(new_cmdline);
    free(config_buf);
    free(launch_path);
    free(self_path);
    return (int)exit_code;
}
