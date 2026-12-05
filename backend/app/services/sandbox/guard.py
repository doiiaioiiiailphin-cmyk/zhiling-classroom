from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import sys
import time

MAX_OUTPUT_CHARS = 16_384


@dataclass(frozen=True)
class SubprocessExecResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    cancelled: bool = False


def truncate_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 80
    omitted = len(text) - head - max(0, tail)
    return f"{text[:head]}\n\n... [已截断 {omitted} 字符] ...\n\n{text[-max(0, tail):]}"


def build_scrubbed_env(sandbox_root: Path, python_exe: Path) -> dict[str, str]:
    """Minimal environment stripped of host secrets, API keys, and ZHILING_* env vars."""
    work_dir = (sandbox_root / "work").resolve()
    tmp_dir = (sandbox_root / ".tmp").resolve()
    mpl_dir = (tmp_dir / "mpl").resolve()
    for p in (work_dir, tmp_dir, mpl_dir):
        p.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "MPLBACKEND": "Agg",
        "MPLCONFIGDIR": str(mpl_dir),
        "HOME": str(work_dir),
        "TMP": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "TMPDIR": str(tmp_dir),
        "PATH": str(python_exe.parent),
    }
    if sys.platform == "win32":
        win_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        env["SystemRoot"] = win_root
        env["WINDIR"] = win_root
        env["USERPROFILE"] = str(work_dir)
        # Preserve minimal System32 in PATH for MSVC runtime / Win32 DLL loading by wheels
        env["PATH"] = f"{python_exe.parent};{win_root}\\System32"
        if os.environ.get("SystemDrive"):
            env["SystemDrive"] = os.environ["SystemDrive"]
    elif sys.platform == "darwin":
        env["LANG"] = "en_US.UTF-8"
        env["LC_ALL"] = "en_US.UTF-8"
        env["PATH"] = f"{python_exe.parent}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
    else:
        env["LANG"] = "C.UTF-8"
        env["LC_ALL"] = "C.UTF-8"
        env["PATH"] = f"{python_exe.parent}:/usr/bin:/bin"
    return env


def build_runner_bootstrap_source(
    *,
    sandbox_root: Path,
    allow_network: bool,
    blocked_data_roots: tuple[Path, ...] = (),
) -> str:
    """Generate a Python runner script installing audit hooks & CJK font defaults before running user code."""
    allowed_read_dirs: list[str] = []
    if sys.platform == "win32":
        win_root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        allowed_read_dirs.extend([
            str((win_root / "Fonts").resolve()),
            str((win_root / "System32").resolve()),
            str((win_root / "Globalization").resolve()),
        ])
    elif sys.platform == "darwin":
        allowed_read_dirs.extend([
            "/System/Library/Fonts",
            "/Library/Fonts",
            "/System/Library",
            "/opt/homebrew/opt",
            "/opt/homebrew/Cellar",
            "/opt/homebrew/Frameworks",
            "/usr/local/opt",
            "/usr/local/Cellar",
            "/Library/Frameworks/Python.framework",
            "/Applications/Xcode.app/Contents/Developer/Library/Frameworks",
            "/usr/lib",
            "/usr/share",
        ])
    else:
        allowed_read_dirs.extend([
            "/usr/share/fonts",
            "/usr/local/share/fonts",
            "/etc/fonts",
            "/usr/lib",
            "/lib",
        ])

    sensitive_paths = [str(p.resolve()) for p in blocked_data_roots]
    config_json = (
        "{\n"
        f'  "sandbox_root": {str(sandbox_root.resolve())!r},\n'
        f'  "allow_network": {bool(allow_network)!r},\n'
        f'  "allowed_read_dirs": {allowed_read_dirs!r},\n'
        f'  "sensitive_paths": {sensitive_paths!r}\n'
        "}"
    )

    return f'''import os
import pathlib
import runpy
import sys

_CFG = {config_json}
_SANDBOX_ROOT = pathlib.Path(_CFG["sandbox_root"]).resolve()
_INPUTS_DIR = (_SANDBOX_ROOT / "inputs").resolve()
_ARTIFACTS_DIR = (_SANDBOX_ROOT / "artifacts").resolve()
_TMP_DIR = (_SANDBOX_ROOT / ".tmp").resolve()
_ALLOW_NETWORK = bool(_CFG["allow_network"])
_SENSITIVE_NAMES = frozenset({{
    "classroom.sqlite3", "classroom.sqlite3-wal", "classroom.sqlite3-shm",
    "settings.key", ".env", ".env.local", "id_rsa", "id_ed25519", "cnb_credentials.json",
}})

_SENSITIVE_PREFIXES = []
for _sp in _CFG["sensitive_paths"]:
    try:
        _SENSITIVE_PREFIXES.append(pathlib.Path(_sp).resolve())
    except Exception:
        pass

_RUNTIME_PREFIXES = []
for _candidate in (
    getattr(sys, "prefix", None),
    getattr(sys, "base_prefix", None),
    getattr(sys, "exec_prefix", None),
    getattr(sys, "base_exec_prefix", None),
    *sys.path,
    *_CFG["allowed_read_dirs"],
):
    if _candidate and isinstance(_candidate, str):
        try:
            _p = pathlib.Path(_candidate).resolve()
            if str(_p) not in ("/", "\\\\") and _p not in _SENSITIVE_PREFIXES:
                _RUNTIME_PREFIXES.append(_p)
        except Exception:
            pass

def _within(base, target):
    return target == base or base in target.parents

def _resolve_arg(raw):
    if isinstance(raw, bytes):
        raw = os.fsdecode(raw)
    if not isinstance(raw, str) or not raw:
        return None
    if os.name == "nt" and raw.lower() in ("nul", "con", "prn", "aux"):
        return None
    if os.name != "nt" and raw in ("/dev/null", "/dev/urandom", "/dev/zero"):
        return None
    try:
        p = pathlib.Path(raw)
        if not p.is_absolute():
            p = _SANDBOX_ROOT / p
        return p.resolve()
    except Exception:
        return None

def _is_write_open(mode, flags):
    if isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+")):
        return True
    if isinstance(flags, int):
        write_mask = getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2) | getattr(os, "O_CREAT", 0) | getattr(os, "O_TRUNC", 0) | getattr(os, "O_APPEND", 0)
        if flags & write_mask:
            return True
    return False

def _check_write_target(raw):
    target = _resolve_arg(raw)
    if target is None:
        return
    if not _within(_SANDBOX_ROOT, target):
        raise PermissionError(f"Sandbox blocks write outside workspace: {{target}}")
    if _within(_INPUTS_DIR, target) or _within(_ARTIFACTS_DIR, target):
        raise PermissionError(f"Sandbox blocks write to read-only directory: {{target}}")

def _check_read_target(raw):
    target = _resolve_arg(raw)
    if target is None:
        return
    if target.name.lower() in _SENSITIVE_NAMES:
        raise PermissionError(f"Sandbox blocks access to protected file: {{target.name}}")
    if _within(_SANDBOX_ROOT, target):
        return
    for prefix in _RUNTIME_PREFIXES:
        if _within(prefix, target):
            return
    for sp in _SENSITIVE_PREFIXES:
        if _within(sp, target):
            raise PermissionError("Sandbox blocks access to host application data")
    raise PermissionError(f"Sandbox blocks read outside workspace/runtime: {{target}}")

def _configure_cjk_matplotlib():
    try:
        import matplotlib as mpl
        mpl.use("Agg", force=True)
        mpl.rcParams["font.sans-serif"] = [
            "Microsoft YaHei", "SimHei", "PingFang SC", "Hiragino Sans GB",
            "Noto Sans CJK SC", "WenQuanYi Micro Hei", "Arial Unicode MS", "DejaVu Sans",
        ]
        mpl.rcParams["axes.unicode_minus"] = False
    except Exception:
        pass

_configure_cjk_matplotlib()

_NET_BLOCKED_EVENTS = frozenset({{
    "socket.connect", "socket.bind", "socket.listen", "socket.sendto",
    "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
    "urllib.Request", "http.client.connect",
}})
_PROC_BLOCKED_EVENTS = frozenset({{
    "subprocess.Popen", "os.system", "os.posix_spawn", "os.spawn", "os.exec",
    "winreg.SetValue", "winreg.CreateKey", "winreg.DeleteKey", "winreg.SaveKey",
}})
_WRITE_PATH_EVENTS = frozenset({{
    "os.remove", "os.unlink", "os.rmdir", "os.mkdir", "os.makedirs", "shutil.rmtree", "os.chmod",
}})

def _audit_hook(event, args):
    if not _ALLOW_NETWORK and event in _NET_BLOCKED_EVENTS:
        raise PermissionError(f"Sandbox network access is disabled ({{event}})")
    if event in _PROC_BLOCKED_EVENTS:
        raise PermissionError(f"Sandbox subprocess/registry mutation is disabled ({{event}})")
    if event == "winreg.OpenKey":
        subkey = str(args[1] if len(args) > 1 else "")
        allowed_subkeys = (
            "software\\\\microsoft\\\\windows nt\\\\currentversion\\\\fonts",
            "software\\\\wow6432node\\\\microsoft\\\\windows nt\\\\currentversion\\\\fonts",
        )
        if not any(subkey.lower().startswith(k) for k in allowed_subkeys):
            raise PermissionError("Sandbox blocks host registry access")
        return
    if event == "open" and args:
        path_arg = args[0]
        if not isinstance(path_arg, (str, bytes)):
            return
        mode = args[1] if len(args) > 1 else None
        flags = args[2] if len(args) > 2 else 0
        if _is_write_open(mode, flags):
            _check_write_target(path_arg)
        else:
            _check_read_target(path_arg)
        return
    if event in _WRITE_PATH_EVENTS and args:
        _check_write_target(args[0])
        return
    if event in ("os.rename", "os.replace") and len(args) >= 2:
        _check_write_target(args[0])
        _check_write_target(args[1])
        return
    if event in ("os.symlink", "os.link"):
        raise PermissionError("Sandbox blocks creating filesystem links")

sys.addaudithook(_audit_hook)

_target = sys.argv[1]
sys.argv = [_target, *sys.argv[2:]]
runpy.run_path(_target, run_name="__main__")
'''


def _create_win32_job(memory_limit_mb: int, max_processes: int):
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_PROCESS_MEMORY
        | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    )
    info.BasicLimitInformation.ActiveProcessLimit = max(1, int(max_processes))
    info.ProcessMemoryLimit = max(128, int(memory_limit_mb)) * 1024 * 1024

    ok = kernel32.SetInformationJobObject(
        job,
        JobObjectExtendedLimitInformation,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        kernel32.CloseHandle(job)
        return None
    return kernel32, job


def _assign_win32_job(job_tuple, pid: int) -> bool:
    if not job_tuple:
        return False
    import ctypes

    kernel32, job = job_tuple
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_TERMINATE = 0x0001
    handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return False
    try:
        return bool(kernel32.AssignProcessToJobObject(job, handle))
    finally:
        kernel32.CloseHandle(handle)


def _terminate_and_close_win32_job(job_tuple):
    if not job_tuple:
        return
    kernel32, job = job_tuple
    try:
        kernel32.TerminateJobObject(job, 1)
    except Exception:
        pass
    try:
        kernel32.CloseHandle(job)
    except Exception:
        pass


def _close_win32_job(job_tuple):
    if not job_tuple:
        return
    kernel32, job = job_tuple
    try:
        kernel32.CloseHandle(job)
    except Exception:
        pass


def _posix_preexec(timeout_sec: int, max_file_mb: int = 128):
    def _apply():
        try:
            import resource

            cpu_limit = max(5, int(timeout_sec) + 2)
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
            fsize = max_file_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        except Exception:
            pass

    return _apply


async def run_guarded_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int = 30,
    cancel_event: asyncio.Event | None = None,
    memory_limit_mb: int = 1024,
    max_processes: int = 16,
) -> SubprocessExecResult:
    """Spawn a subprocess without shell=True, enforcing OS job/group limits, timeouts, and cancellation."""
    started = time.perf_counter()
    kwargs: dict = {
        "cwd": str(cwd),
        "env": env,
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if sys.platform == "win32":
        import subprocess

        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
        kwargs["preexec_fn"] = _posix_preexec(timeout_sec)

    proc = await asyncio.create_subprocess_exec(*argv, **kwargs)
    job_tuple = _create_win32_job(memory_limit_mb, max_processes)
    if job_tuple:
        _assign_win32_job(job_tuple, proc.pid)

    timed_out = False
    cancelled = False

    def _kill_tree():
        if sys.platform == "win32":
            if job_tuple:
                _terminate_and_close_win32_job(job_tuple)
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    comm_task = asyncio.create_task(proc.communicate())
    try:
        deadline = time.monotonic() + max(1, int(timeout_sec))
        while not comm_task.done():
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _kill_tree()
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_tree()
                break
            wait_slice = min(remaining, 0.25)
            try:
                await asyncio.wait_for(asyncio.shield(comm_task), timeout=wait_slice)
            except TimeoutError:
                continue

        try:
            stdout_b, stderr_b = await asyncio.wait_for(comm_task, timeout=3.0)
        except TimeoutError:
            _kill_tree()
            comm_task.cancel()
            stdout_b, stderr_b = b"", b""
    finally:
        if job_tuple:
            _close_win32_job(job_tuple)

    duration_ms = int((time.perf_counter() - started) * 1000)
    stdout_text = truncate_text(stdout_b.decode("utf-8", errors="replace").strip())
    stderr_text = truncate_text(stderr_b.decode("utf-8", errors="replace").strip())
    if timed_out and "超时" not in stderr_text:
        stderr_text = (stderr_text + f"\n[沙盒保护：执行超过 {timeout_sec}s 已强制终止]").strip()
    if cancelled and "停止" not in stderr_text:
        stderr_text = (stderr_text + "\n[用户已手动停止任务]").strip()

    code = proc.returncode if proc.returncode is not None else (124 if timed_out else 130)
    return SubprocessExecResult(
        exit_code=code,
        stdout=stdout_text,
        stderr=stderr_text,
        duration_ms=duration_ms,
        timed_out=timed_out,
        cancelled=cancelled,
    )
