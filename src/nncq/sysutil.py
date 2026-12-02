"""OS-specific bits (Windows + Linux): user idle time, GPU free memory, detached processes, process lifetimes."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"


def idle_seconds() -> float | None:
    """Seconds since the last keyboard/mouse input; None when unknown (then 'idle' mode never waits)."""
    if WINDOWS:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(li)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return None
        return ((ctypes.windll.kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000.0
    if shutil.which("xprintidle") and os.environ.get("DISPLAY"):
        try:
            return int(subprocess.check_output(["xprintidle"], timeout=5)) / 1000.0
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


def gpu_free_mb() -> int | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.check_output([exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                                      timeout=10, stdin=subprocess.DEVNULL)
        return int(out.decode().split()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def gpu_info() -> dict | None:
    """name, mem_used/mem_total (MB), util (%) of GPU 0 via nvidia-smi."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.check_output([exe, "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                                       "--format=csv,noheader,nounits"], timeout=10, stdin=subprocess.DEVNULL)
        name, used, total, util = [x.strip() for x in out.decode().splitlines()[0].split(",")]
        return {"name": name, "mem_used": int(used), "mem_total": int(total), "util": int(util)}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def append_fd(path: Path) -> int:
    """A write-only descriptor whose every write lands at the end of the file, atomically, so several processes can
    share one log (the server, its relays, a background server) without overwriting each other's lines. POSIX:
    O_APPEND. Windows: a handle with FILE_APPEND_DATA access only (the C runtime's O_APPEND seeks, then writes:
    two processes interleave and lose lines)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    h = k32.CreateFileW(str(path), 0x0004 | 0x00100000, 0x7, None, 4, 0x80, None)  # APPEND_DATA|SYNCHRONIZE,
    if h in (None, wintypes.HANDLE(-1).value):                                       # share all, OPEN_ALWAYS
        return os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_BINARY)
    return msvcrt.open_osfhandle(h, os.O_WRONLY | os.O_BINARY)


def spawn(cmd: list[str], log: Path, detach: bool) -> subprocess.Popen:
    """Start a background process with output appended to log. detach: survives this process."""
    log.parent.mkdir(parents=True, exist_ok=True)
    out = os.fdopen(append_fd(log), "wb")
    kw: dict = {"stdout": out, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if WINDOWS:
        # never DETACHED_PROCESS: a venv's python.exe is a launcher that starts the real interpreter, a console
        # program, and with no console to inherit Windows opens it a new, visible, empty one (closing it kills the
        # server). CREATE_NO_WINDOW gives it a console without a window. A new process group keeps Ctrl+C in the
        # starting window from reaching it; detach also leaves any job that closes with that window.
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW | (subprocess.CREATE_NEW_PROCESS_GROUP if detach else 0)
    elif detach:
        kw["start_new_session"] = True
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    try:
        if WINDOWS and detach:
            try:
                return subprocess.Popen(cmd, env=env, **{**kw, "creationflags": kw["creationflags"] | BREAKAWAY})
            except OSError:             # an outer job that forbids breakaway
                pass
        return subprocess.Popen(cmd, env=env, **kw)
    finally:
        out.close()


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return bool(ok) and code.value == 259                        # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def kill(pid: int, hard: bool = False) -> None:
    """The process and (Windows: its tree; POSIX: its group, when it leads one). hard: SIGKILL on POSIX."""
    if WINDOWS:
        subprocess.call(["taskkill", "/PID", str(pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        sig = signal.SIGKILL if hard else signal.SIGTERM
        try:
            os.killpg(pid, sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                pass


def proc_start(pid: int) -> str:
    """When a process started, as an opaque token ('' when unknown or gone): tells a live process from a later one
    that reused its pid."""
    if pid <= 0:
        return ""
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        h = k32.OpenProcess(0x1000, False, pid)                     # QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            t = [ctypes.c_ulonglong() for _ in range(4)]
            ok = k32.GetProcessTimes(wintypes.HANDLE(h), *[ctypes.byref(x) for x in t])
            return str(t[0].value) if ok and pid_alive(pid) else ""
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    try:                                                            # Linux: field 22, clock ticks since boot
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[19].decode()
    except (OSError, IndexError):
        pass
    try:                                                            # macOS / BSD
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


_job = None


def own_children() -> str:
    """Child processes die with this one, however it ends (a hard kill included). Windows: a job object that kills
    its processes when its last handle closes, which is this process's exit (children started later join it; a
    child created with CREATE_BREAKAWAY_FROM_JOB leaves it). POSIX: nncq children watch their parent themselves
    (exit_with_parent). Returns what was set up, for the log."""
    global _job
    if not WINDOWS:
        return "children exit with their parent (they watch it)"
    if _job is not None:
        return "job object (kill on close)"
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return f"no job object (error {ctypes.get_last_error()})"
    info = Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000 | 0x800   # KILL_ON_JOB_CLOSE | BREAKAWAY_OK
    if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) or \
            not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        err = ctypes.get_last_error()
        k32.CloseHandle(job)
        return f"no job object (error {err})"
    _job = job                      # never closed: the handle goes with the process, and the job's processes with it
    return "job object (kill on close)"


BREAKAWAY = 0x01000000              # CREATE_BREAKAWAY_FROM_JOB: a child that outlives this process (Windows)


def launch(cmd: list[str], shell: bool = False) -> subprocess.Popen:
    """Start an application for the user (an editor, Explorer, a file's default app): never in the server's job, so
    it stays open when the server ends. Windows: falls back to an ordinary child where an outer job forbids it."""
    from nncq import config
    kw: dict = {"shell": shell, "stdin": subprocess.DEVNULL, "env": config.user_env()}
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    try:
        return subprocess.Popen(cmd, creationflags=BREAKAWAY, **kw)
    except OSError:
        return subprocess.Popen(cmd, **kw)


def exit_with_parent(parent: int = 0) -> None:
    """In a child process: exit as soon as its parent is gone (POSIX: re-parented; Windows: no longer running), even
    when the parent was killed hard and had no chance to stop it. Pass the parent's pid: one read here could already
    be the re-parented one when the parent died while this process was starting."""
    import threading
    import time
    parent = parent or os.getppid()

    def watch():
        while True:
            time.sleep(1)
            if (not pid_alive(parent)) if WINDOWS else os.getppid() != parent:
                os._exit(0)
    threading.Thread(target=watch, daemon=True, name="parent-watch").start()


def processes() -> list[tuple[int, int, str]]:
    """Every process this user can see: (pid, parent pid, executable path; '' when it can't be read)."""
    out = []
    if WINDOWS:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_wchar * 260)]
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)]
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)                  # TH32CS_SNAPPROCESS
        if not snap or snap == wintypes.HANDLE(-1).value:
            return out
        try:
            e = Entry()
            e.dwSize = ctypes.sizeof(Entry)
            ok = k32.Process32FirstW(wintypes.HANDLE(snap), ctypes.byref(e))
            while ok:
                exe = ""
                h = k32.OpenProcess(0x1000, False, e.th32ProcessID)
                if h:
                    buf = ctypes.create_unicode_buffer(32768)
                    n = wintypes.DWORD(len(buf))
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                        exe = buf.value
                    k32.CloseHandle(wintypes.HANDLE(h))
                out.append((int(e.th32ProcessID), int(e.th32ParentProcessID), exe))
                ok = k32.Process32NextW(wintypes.HANDLE(snap), ctypes.byref(e))
        finally:
            k32.CloseHandle(wintypes.HANDLE(snap))
        return out
    for d in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", "rb") as f:
                ppid = int(f.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        try:
            exe = os.readlink(f"/proc/{d}/exe")
        except OSError:
            exe = ""
        out.append((int(d), ppid, exe))
    return out


def ancestors(ps: list[tuple[int, int, str]] | None = None) -> set[int]:
    """This process and the chain of processes above it (on Windows: the console-script and venv launchers)."""
    parent = {p: pp for p, pp, _ in (ps if ps is not None else processes())}
    seen, p = set(), os.getpid()
    while p and p not in seen:
        seen.add(p)
        p = parent.get(p, 0)
    return seen
