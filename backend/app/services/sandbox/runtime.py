from __future__ import annotations

from collections.abc import AsyncIterator
import asyncio
from dataclasses import dataclass, field
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from uuid import uuid4

import httpx

from ...errors import AppError
from ...repository import Repository
from ...schemas import ChatArtifactItem, QaSandboxRuntimeStatus, QaSandboxSettings
from .guard import (
    SubprocessExecResult,
    build_runner_bootstrap_source,
    build_scrubbed_env,
    run_guarded_subprocess,
    truncate_text,
)
from .safe_shell import execute_builtin_command, parse_safe_argv
from .workspace import SandboxWorkspace

logger = logging.getLogger(__name__)

DOCUMENT_CORE_PACKAGES = ("python-pptx", "python-docx", "openpyxl", "pypdf", "fpdf2", "matplotlib", "Pillow", "pandas", "lxml")
IMPORT_CHECK_NAMES = {
    "python-pptx": "pptx",
    "python-docx": "docx",
    "openpyxl": "openpyxl",
    "pypdf": "pypdf",
    "fpdf2": "fpdf",
    "matplotlib": "matplotlib",
    "Pillow": "PIL",
    "pandas": "pandas",
    "lxml": "lxml",
}
PYPI_MIRRORS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://pypi.org/simple",
)


@dataclass(frozen=True)
class ToolExecResult:
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    new_artifacts: list[ChatArtifactItem] = field(default_factory=list)


def _candidate_bin_dirs() -> tuple[Path, ...]:
    home = Path.home()
    if sys.platform == "darwin":
        return (
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            home / ".local" / "bin",
            home / ".cargo" / "bin",
            Path("/Applications/Docker.app/Contents/Resources/bin"),
            Path("/Applications/LibreOffice.app/Contents/MacOS"),
            Path("/Library/Frameworks/Python.framework/Versions/Current/bin"),
            Path("/usr/bin"),
        )
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local"))
        return (
            home / ".local" / "bin",
            home / ".cargo" / "bin",
            local_app / "Programs" / "uv",
            local_app / "Programs" / "Python" / "Python312",
            Path(r"C:\Program Files\LibreOffice\program"),
            Path(r"C:\Program Files\Docker\Docker\resources\bin"),
        )
    return (
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        Path("/usr/local/bin"),
        Path("/usr/bin"),
    )


def _find_executable(names: tuple[str, ...], extra_dirs: tuple[Path, ...] = ()) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    exts = (".exe", ".cmd", "") if sys.platform == "win32" else ("",)
    for directory in (*extra_dirs, *_candidate_bin_dirs()):
        if not directory.is_dir():
            continue
        for name in names:
            for ext in exts:
                if ext and name.lower().endswith(ext):
                    continue
                cand = directory / f"{name}{ext}"
                if cand.is_file() and (sys.platform == "win32" or os.access(cand, os.X_OK)):
                    return str(cand)
    return None


def _find_system_python() -> str | None:
    candidates: list[str] = []
    extra_dirs: list[Path] = []
    has_clt = True
    if sys.platform == "darwin":
        extra_dirs.extend([
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            Path("/Library/Frameworks/Python.framework/Versions/Current/bin"),
        ])
        py_fw = Path("/Library/Frameworks/Python.framework/Versions")
        if py_fw.is_dir():
            for ver_dir in sorted(py_fw.iterdir(), reverse=True):
                if (ver_dir / "bin").is_dir():
                    extra_dirs.append(ver_dir / "bin")
        try:
            has_clt = (
                Path("/Library/Developer/CommandLineTools/usr/bin/python3").is_file()
                or subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=2.0, check=False).returncode == 0
            )
        except Exception:
            has_clt = False
        if has_clt:
            extra_dirs.append(Path("/usr/bin"))
    elif sys.platform == "win32":
        local_py = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "Programs" / "Python"
        if local_py.is_dir():
            for ver_dir in sorted(local_py.iterdir(), reverse=True):
                extra_dirs.append(ver_dir)

    names = (
        ("python3.12", "python3.13", "python3.11", "python3", "python")
        if sys.platform != "win32"
        else ("python3.12", "python3.11", "python", "python3")
    )
    seen: set[str] = set()
    for name in names:
        found = shutil.which(name)
        if found and found not in seen:
            if sys.platform == "darwin" and found == "/usr/bin/python3" and not has_clt:
                continue
            seen.add(found)
            candidates.append(found)
    exts = (".exe", "") if sys.platform == "win32" else ("",)
    for directory in extra_dirs:
        if not directory.is_dir():
            continue
        for name in names:
            for ext in exts:
                if ext and name.lower().endswith(ext):
                    continue
                cand = directory / f"{name}{ext}"
                if cand.is_file():
                    s = str(cand)
                    if s not in seen:
                        seen.add(s)
                        candidates.append(s)

    frozen_exe = str(Path(sys.executable).resolve())
    for cand in candidates:
        try:
            if str(Path(cand).resolve()) == frozen_exe:
                continue
            proc = subprocess.run(
                [cand, "-c", "import sys, venv; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                parts = proc.stdout.strip().split(".")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    major, minor = int(parts[0]), int(parts[1])
                    if major == 3 and 10 <= minor <= 14:
                        return cand
        except Exception:
            continue
    return None


def _find_libreoffice() -> str | None:
    return _find_executable(("soffice", "libreoffice"))


def _dir_size_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total


class SandboxAddonManager:
    """Manages an isolated portable Python 3.12 document/chart venv via `uv` for packaged desktop apps."""

    def __init__(self, addon_dir: Path):
        self.dir = addon_dir.resolve()
        self.venv_dir = self.dir / "venv"
        self.manifest_path = self.dir / "manifest.json"
        self._lock = asyncio.Lock()

    def venv_python(self) -> Path:
        if sys.platform == "win32":
            return self.venv_dir / "Scripts" / "python.exe"
        return self.venv_dir / "bin" / "python"

    def installed(self) -> bool:
        py = self.venv_python()
        if not py.is_file():
            return False
        if self.manifest_path.is_file():
            return True
        site_packages = list(self.venv_dir.rglob("pptx/__init__.py"))
        return bool(site_packages)

    def installed_packages(self) -> list[str]:
        if not self.installed():
            return []
        try:
            if self.manifest_path.is_file():
                meta = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                pkgs = meta.get("packages")
                if isinstance(pkgs, list):
                    return [str(p) for p in pkgs]
        except Exception:
            pass
        return list(DOCUMENT_CORE_PACKAGES)

    def size_bytes(self) -> int:
        return _dir_size_bytes(self.dir) if self.installed() else 0

    def _find_uv(self) -> str | None:
        return _find_executable(("uv",), extra_dirs=(self.dir / "bin",))

    async def download_stream(self) -> AsyncIterator[dict]:
        async with self._lock:
            if self.installed():
                yield {
                    "type": "progress",
                    "stage": "ready",
                    "downloadedBytes": 100,
                    "totalBytes": 100,
                    "percent": 100,
                }
                yield {"type": "done", "data": True}
                return

            self.dir.mkdir(parents=True, exist_ok=True)
            uv_bin = self._find_uv()
            sys_python: str | None = None
            if not uv_bin:
                if not getattr(sys, "frozen", False):
                    sys_python = sys.executable
                else:
                    sys_python = await asyncio.to_thread(_find_system_python)
                if not sys_python:
                    raise AppError(
                        500,
                        "SANDBOX_UV_NOT_FOUND",
                        "未检测到 uv 或本机 Python (3.10~3.14)，请在「设置 → AI 进阶功能」中先安装 uv (https://docs.astral.sh/uv/) 或启用 Docker 沙盒模式",
                    )

            yield {
                "type": "progress",
                "stage": "connecting",
                "downloadedBytes": 5,
                "totalBytes": 100,
                "percent": 5,
            }

            if uv_bin:
                cmd_venv = [uv_bin, "venv", "--python", "3.12", str(self.venv_dir), "--allow-existing"]
            else:
                cmd_venv = [sys_python, "-m", "venv", str(self.venv_dir)]

            proc = await asyncio.create_subprocess_exec(
                *cmd_venv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err_b = await proc.communicate()
            if proc.returncode != 0:
                if uv_bin:
                    # Retry without pinning 3.12 if system Python differs
                    proc2 = await asyncio.create_subprocess_exec(
                        uv_bin, "venv", str(self.venv_dir), "--allow-existing",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    _, err_b2 = await proc2.communicate()
                    if proc2.returncode != 0:
                        raise AppError(500, "SANDBOX_VENV_FAILED", f"创建沙盒 Python 环境失败：{err_b2.decode('utf-8', 'replace')[:200]}")
                else:
                    raise AppError(500, "SANDBOX_VENV_FAILED", f"创建沙盒 Python 环境失败：{err_b.decode('utf-8', 'replace')[:200]}")

            yield {
                "type": "progress",
                "stage": "downloading",
                "downloadedBytes": 35,
                "totalBytes": 100,
                "percent": 35,
            }

            py_target = self.venv_python()
            installed_ok = False
            last_err = ""
            for idx, mirror in enumerate(PYPI_MIRRORS):
                if uv_bin:
                    install_cmd = [
                        uv_bin, "pip", "install",
                        "--python", str(py_target),
                        "--index-url", mirror,
                        *DOCUMENT_CORE_PACKAGES,
                    ]
                else:
                    install_cmd = [
                        str(py_target), "-m", "pip", "install",
                        "--no-input",
                        "-i", mirror,
                        *DOCUMENT_CORE_PACKAGES,
                    ]
                proc_i = await asyncio.create_subprocess_exec(
                    *install_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, i_err = await proc_i.communicate()
                if proc_i.returncode == 0:
                    installed_ok = True
                    break
                last_err = i_err.decode("utf-8", "replace")[:240]
                yield {
                    "type": "progress",
                    "stage": "downloading",
                    "downloadedBytes": min(85, 45 + idx * 15),
                    "totalBytes": 100,
                    "percent": min(85, 45 + idx * 15),
                }

            if not installed_ok:
                raise AppError(502, "SANDBOX_PIP_FAILED", f"安装沙盒文档与绘图库失败：{last_err}")

            yield {
                "type": "progress",
                "stage": "verifying",
                "downloadedBytes": 92,
                "totalBytes": 100,
                "percent": 92,
            }

            verify = await asyncio.create_subprocess_exec(
                str(py_target),
                "-c",
                "import pptx, docx, openpyxl, pypdf, matplotlib, PIL, pandas, lxml; print('OK')",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            v_out, v_err = await verify.communicate()
            if verify.returncode != 0 or b"OK" not in v_out:
                raise AppError(500, "SANDBOX_VERIFY_FAILED", f"沙盒组件校验失败：{v_err.decode('utf-8', 'replace')[:200]}")

            self.manifest_path.write_text(
                json.dumps({"packages": list(DOCUMENT_CORE_PACKAGES)}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            yield {
                "type": "progress",
                "stage": "ready",
                "downloadedBytes": 100,
                "totalBytes": 100,
                "percent": 100,
            }
            yield {"type": "done", "data": True}


class LocalSandboxRuntime:
    """OS-hardened local Python & jailed command execution engine."""

    def __init__(self, addon: SandboxAddonManager, *, data_root: Path | None = None):
        self.addon = addon
        self.data_root = data_root.resolve() if data_root else None

    def resolve_python(self) -> Path | None:
        if self.addon.installed():
            return self.addon.venv_python()
        if not getattr(sys, "frozen", False):
            return Path(sys.executable).resolve()
        # In frozen build without managed addon, check if system python3/python exists? Prefer requiring managed addon for guaranteed packages
        return None

    def available_packages(self, python_exe: Path | None) -> list[str]:
        if python_exe is None:
            return []
        if self.addon.installed() and python_exe == self.addon.venv_python():
            return self.addon.installed_packages()
        found: list[str] = []
        if python_exe == Path(sys.executable).resolve():
            for pkg, mod in IMPORT_CHECK_NAMES.items():
                if importlib.util.find_spec(mod) is not None:
                    found.append(pkg)
            return found
        return []

    async def run_python(
        self,
        workspace: SandboxWorkspace,
        code: str,
        *,
        timeout_sec: int = 30,
        allow_network: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> SubprocessExecResult:
        python_exe = self.resolve_python()
        if python_exe is None:
            raise AppError(
                503,
                "SANDBOX_RUNTIME_NOT_INSTALLED",
                "本地沙盒 Python 运行时尚未安装，请前往「设置 → AI 进阶功能」一键下载套件",
            )
        workspace.ensure_quota()

        run_id = uuid4().hex[:10]
        runner_path = workspace.tmp_dir / f"_runner_{run_id}.py"
        script_path = workspace.tmp_dir / f"_script_{run_id}.py"
        blocked_roots = (self.data_root,) if self.data_root else ()
        bootstrap = build_runner_bootstrap_source(
            sandbox_root=workspace.root,
            allow_network=allow_network,
            blocked_data_roots=blocked_roots,
        )
        await asyncio.to_thread(runner_path.write_text, bootstrap, "utf-8")
        await asyncio.to_thread(script_path.write_text, code, "utf-8")
        try:
            env = build_scrubbed_env(workspace.root, python_exe)
            return await run_guarded_subprocess(
                [str(python_exe), "-I", "-B", str(runner_path), str(script_path)],
                cwd=workspace.root,
                env=env,
                timeout_sec=timeout_sec,
                cancel_event=cancel_event,
            )
        finally:
            runner_path.unlink(missing_ok=True)
            script_path.unlink(missing_ok=True)

    async def run_command(
        self,
        workspace: SandboxWorkspace,
        command_line: str,
        *,
        timeout_sec: int = 30,
        allow_network: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> SubprocessExecResult:
        started = time.perf_counter()
        argv, parse_err = parse_safe_argv(command_line)
        if parse_err or not argv:
            return SubprocessExecResult(
                exit_code=126,
                stdout="",
                stderr=parse_err or "无效指令",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        cmd = Path(argv[0]).name.lower()
        args = argv[1:]

        # 1. Pure-Python jailed filesystem & archive utilities
        builtin_res = await asyncio.to_thread(execute_builtin_command, workspace, argv)
        if builtin_res.handled:
            return SubprocessExecResult(
                exit_code=builtin_res.exit_code,
                stdout=builtin_res.stdout,
                stderr=builtin_res.stderr,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

        # 2. Controlled python / python3 execution routed through audit-hooked runner
        if cmd in ("python", "python3"):
            if not args:
                return SubprocessExecResult(2, "", "python: 请传入脚本路径或 -c \"...\"", 1)
            if args[0] == "-c":
                if len(args) < 2:
                    return SubprocessExecResult(2, "", "python -c: 缺少代码参数", 1)
                return await self.run_python(
                    workspace, args[1],
                    timeout_sec=timeout_sec, allow_network=allow_network, cancel_event=cancel_event,
                )
            script_target = workspace.resolve_path(args[0], write=False)
            if not script_target.is_file():
                return SubprocessExecResult(2, "", f"python: 未找到脚本 {args[0]}", 1)
            python_exe = self.resolve_python()
            if python_exe is None:
                raise AppError(503, "SANDBOX_RUNTIME_NOT_INSTALLED", "沙盒 Python 运行时未就绪")
            run_id = uuid4().hex[:10]
            runner_path = workspace.tmp_dir / f"_runner_{run_id}.py"
            blocked_roots = (self.data_root,) if self.data_root else ()
            bootstrap = build_runner_bootstrap_source(
                sandbox_root=workspace.root,
                allow_network=allow_network,
                blocked_data_roots=blocked_roots,
            )
            await asyncio.to_thread(runner_path.write_text, bootstrap, "utf-8")
            try:
                env = build_scrubbed_env(workspace.root, python_exe)
                return await run_guarded_subprocess(
                    [str(python_exe), "-I", "-B", str(runner_path), str(script_target), *args[1:]],
                    cwd=workspace.root,
                    env=env,
                    timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                )
            finally:
                runner_path.unlink(missing_ok=True)

        # 3. Optional LibreOffice headless conversion for PPTX/DOCX -> PDF/PNG inspection
        if cmd in ("soffice", "libreoffice"):
            lo_bin = _find_libreoffice()
            if not lo_bin:
                return SubprocessExecResult(127, "", "系统未安装 LibreOffice (soffice)，无法进行离线渲染", 1)
            # Only permit: soffice --headless --convert-to <fmt> --outdir <dir> <input_file>
            convert_fmt = "pdf"
            out_dir = "outputs"
            src_arg = None
            idx = 0
            while idx < len(args):
                if args[idx] == "--headless":
                    idx += 1
                elif args[idx] == "--convert-to" and idx + 1 < len(args):
                    convert_fmt = args[idx + 1].lower()
                    idx += 2
                elif args[idx] == "--outdir" and idx + 1 < len(args):
                    out_dir = args[idx + 1]
                    idx += 2
                elif not args[idx].startswith("-"):
                    src_arg = args[idx]
                    idx += 1
                else:
                    return SubprocessExecResult(126, "", f"soffice: 不允许的参数 {args[idx]}", 1)
            if convert_fmt not in ("pdf", "png") or not src_arg:
                return SubprocessExecResult(126, "", "soffice: 仅支持 --headless --convert-to pdf|png --outdir <dir> <file>", 1)
            src_path = workspace.resolve_path(src_arg, write=False)
            out_path = workspace.resolve_path(out_dir, write=True)
            out_path.mkdir(parents=True, exist_ok=True)
            env = build_scrubbed_env(workspace.root, Path(lo_bin))
            return await run_guarded_subprocess(
                [lo_bin, "--headless", f"-env:UserInstallation=file://{workspace.tmp_dir.as_posix()}/lo", "--convert-to", convert_fmt, "--outdir", str(out_path), str(src_path)],
                cwd=workspace.root,
                env=env,
                timeout_sec=max(timeout_sec, 45),
                cancel_event=cancel_event,
            )

        # 4. Optional pdftoppm for PDF -> PNG page previews
        if cmd == "pdftoppm":
            ppm_bin = _find_executable(("pdftoppm",))
            if not ppm_bin:
                return SubprocessExecResult(127, "", "系统未安装 pdftoppm", 1)
            positional = [a for a in args if not a.startswith("-")]
            if len(positional) != 2:
                return SubprocessExecResult(126, "", "pdftoppm: 用法 pdftoppm -png <input.pdf> <output_prefix>", 1)
            in_pdf = workspace.resolve_path(positional[0], write=False)
            out_prefix = workspace.resolve_path(positional[1], write=True)
            out_prefix.parent.mkdir(parents=True, exist_ok=True)
            env = build_scrubbed_env(workspace.root, Path(ppm_bin))
            return await run_guarded_subprocess(
                [ppm_bin, "-png", "-r", "144", str(in_pdf), str(out_prefix)],
                cwd=workspace.root,
                env=env,
                timeout_sec=timeout_sec,
                cancel_event=cancel_event,
            )

        return SubprocessExecResult(
            exit_code=126,
            stdout="",
            stderr=f"安全策略拒绝执行指令 `{cmd}`。本地沙盒允许：ls, find, cat, head, tail, grep, wc, stat, mkdir, cp, mv, rm, zip, unzip, python；复杂生成与编辑任务请直接使用 run_python。",
            duration_ms=int((time.perf_counter() - started) * 1000),
        )


class DockerSandboxRuntime:
    """Optional container-isolated sandbox backend (inspired by llm-sandbox)."""

    def __init__(self):
        self._cached_available: bool | None = None
        self._cached_at = 0.0

    def _find_docker(self) -> str | None:
        return _find_executable(("docker",))

    def is_available(self) -> bool:
        now_t = time.monotonic()
        if self._cached_available is not None and now_t - self._cached_at < 30.0:
            return self._cached_available
        docker_bin = self._find_docker()
        if not docker_bin:
            self._cached_available = False
            self._cached_at = now_t
            return False
        try:
            res = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            self._cached_available = res.returncode == 0
        except Exception:
            self._cached_available = False
        self._cached_at = now_t
        return bool(self._cached_available)

    async def _run_in_container(
        self,
        workspace: SandboxWorkspace,
        inner_cmd: list[str],
        *,
        image: str,
        timeout_sec: int,
        allow_network: bool,
        cancel_event: asyncio.Event | None,
    ) -> SubprocessExecResult:
        docker_bin = self._find_docker()
        if not docker_bin:
            raise AppError(503, "DOCKER_UNAVAILABLE", "未检测到 Docker，请切换到本地沙盒模式或启动 Docker Desktop")
        cname = f"zhiling-sb-{uuid4().hex[:10]}"
        argv = [
            docker_bin, "run", "--rm", "--name", cname,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=64",
            "--memory=1g",
            "--cpus=1.0",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=128m",
            "-e", "HOME=/workspace/work",
            "-e", "MPLBACKEND=Agg",
            "-e", "PYTHONUTF8=1",
            "-v", f"{workspace.inputs_dir.resolve()}:/workspace/inputs:ro",
            "-v", f"{workspace.work_dir.resolve()}:/workspace/work:rw",
            "-v", f"{workspace.outputs_dir.resolve()}:/workspace/outputs:rw",
            "-w", "/workspace",
        ]
        if not allow_network:
            argv.append("--network=none")
        argv.append(image or "python:3.12-slim")
        argv.extend(inner_cmd)

        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        timed_out = False
        cancelled = False

        async def _force_rm():
            try:
                p = await asyncio.create_subprocess_exec(
                    docker_bin, "rm", "-f", cname,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(p.wait(), timeout=4.0)
            except Exception:
                pass
            try:
                proc.kill()
            except ProcessLookupError:
                pass

        comm = asyncio.create_task(proc.communicate())
        deadline = time.monotonic() + max(1, int(timeout_sec))
        while not comm.done():
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                await _force_rm()
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                await _force_rm()
                break
            try:
                await asyncio.wait_for(asyncio.shield(comm), timeout=min(rem, 0.25))
            except TimeoutError:
                continue

        try:
            stdout_b, stderr_b = await asyncio.wait_for(comm, timeout=4.0)
        except TimeoutError:
            await _force_rm()
            comm.cancel()
            stdout_b, stderr_b = b"", b""

        return SubprocessExecResult(
            exit_code=proc.returncode if proc.returncode is not None else (124 if timed_out else 130),
            stdout=truncate_text(stdout_b.decode("utf-8", errors="replace").strip()),
            stderr=truncate_text(stderr_b.decode("utf-8", errors="replace").strip()),
            duration_ms=int((time.perf_counter() - started) * 1000),
            timed_out=timed_out,
            cancelled=cancelled,
        )

    async def run_python(
        self,
        workspace: SandboxWorkspace,
        code: str,
        *,
        image: str,
        timeout_sec: int = 30,
        allow_network: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> SubprocessExecResult:
        script_name = f"_script_{uuid4().hex[:10]}.py"
        script_path = workspace.work_dir / script_name
        await asyncio.to_thread(script_path.write_text, code, "utf-8")
        try:
            return await self._run_in_container(
                workspace,
                ["python", "-I", f"/workspace/work/{script_name}"],
                image=image,
                timeout_sec=timeout_sec,
                allow_network=allow_network,
                cancel_event=cancel_event,
            )
        finally:
            script_path.unlink(missing_ok=True)

    async def run_command(
        self,
        workspace: SandboxWorkspace,
        command_line: str,
        *,
        image: str,
        timeout_sec: int = 30,
        allow_network: bool = False,
        cancel_event: asyncio.Event | None = None,
    ) -> SubprocessExecResult:
        return await self._run_in_container(
            workspace,
            ["sh", "-lc", command_line],
            image=image,
            timeout_sec=timeout_sec,
            allow_network=allow_network,
            cancel_event=cancel_event,
        )


class SandboxManager:
    """Facade owning session workspaces, pluggable execution runtimes, and artifact retrieval."""

    def __init__(self, sandbox_root: Path, addon_dir: Path, *, data_root: Path | None = None):
        self.sandbox_root = sandbox_root.resolve()
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        self.addon = SandboxAddonManager(addon_dir)
        self.local = LocalSandboxRuntime(self.addon, data_root=data_root)
        self.docker = DockerSandboxRuntime()

    def workspace(self, session_id: str) -> SandboxWorkspace:
        return SandboxWorkspace(self.sandbox_root, session_id)

    def _select_backend(self, settings: QaSandboxSettings) -> str:
        mode = settings.runtime_mode
        if mode == "docker":
            return "docker" if self.docker.is_available() else "unavailable"
        if mode == "local":
            return "local" if self.local.resolve_python() is not None else "unavailable"
        # mode == "auto"
        if self.local.resolve_python() is not None:
            return "local"
        if self.docker.is_available():
            return "docker"
        return "unavailable"

    def status(self, settings: QaSandboxSettings | None = None) -> QaSandboxRuntimeStatus:
        sb_cfg = settings or QaSandboxSettings()
        active = self._select_backend(sb_cfg)
        py_exe = self.local.resolve_python()
        pkgs = self.local.available_packages(py_exe)
        py_ver = ""
        if py_exe is not None:
            if py_exe == Path(sys.executable).resolve():
                py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
            else:
                py_ver = "3.12 (sandbox venv)"
        return QaSandboxRuntimeStatus(
            ready=active != "unavailable",
            active_backend=active,  # type: ignore[arg-type]
            python_executable=str(py_exe) if py_exe else "",
            python_version=py_ver,
            installed_packages=pkgs,
            docker_available=self.docker.is_available(),
            managed_addon_installed=self.addon.installed(),
            managed_addon_size_bytes=self.addon.size_bytes(),
            libreoffice_available=_find_libreoffice() is not None,
        )

    async def execute_python(
        self,
        workspace: SandboxWorkspace,
        repo: Repository,
        code: str,
        *,
        settings: QaSandboxSettings,
        cancel_event: asyncio.Event | None = None,
        already_registered: set[str] | None = None,
    ) -> ToolExecResult:
        before = workspace.snapshot_outputs()
        backend = self._select_backend(settings)
        if backend == "docker":
            res = await self.docker.run_python(
                workspace,
                code,
                image=settings.docker_image,
                timeout_sec=settings.step_timeout_seconds,
                allow_network=settings.allow_network,
                cancel_event=cancel_event,
            )
        elif backend == "local":
            res = await self.local.run_python(
                workspace,
                code,
                timeout_sec=settings.step_timeout_seconds,
                allow_network=settings.allow_network,
                cancel_event=cancel_event,
            )
        else:
            raise AppError(
                503,
                "SANDBOX_RUNTIME_NOT_INSTALLED",
                "当前沙盒运行环境尚未就绪，请前往「设置 → AI 进阶功能」安装套件或开启 Docker",
            )

        changed = workspace.diff_outputs(before)
        new_artifacts: list[ChatArtifactItem] = []
        for rel in changed:
            if already_registered is not None and rel in already_registered:
                continue
            try:
                art = await workspace.register_output_artifact(repo, rel)
                new_artifacts.append(art)
                if already_registered is not None:
                    already_registered.add(rel)
            except AppError as exc:
                logger.warning("Skipping auto-register for %s: %s", rel, exc.message)

        return ToolExecResult(
            ok=(res.exit_code == 0 and not res.timed_out and not res.cancelled),
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_ms=res.duration_ms,
            new_artifacts=new_artifacts,
        )

    async def execute_command(
        self,
        workspace: SandboxWorkspace,
        repo: Repository,
        command_line: str,
        *,
        settings: QaSandboxSettings,
        cancel_event: asyncio.Event | None = None,
        already_registered: set[str] | None = None,
    ) -> ToolExecResult:
        before = workspace.snapshot_outputs()
        backend = self._select_backend(settings)
        if backend == "docker":
            res = await self.docker.run_command(
                workspace,
                command_line,
                image=settings.docker_image,
                timeout_sec=settings.step_timeout_seconds,
                allow_network=settings.allow_network,
                cancel_event=cancel_event,
            )
        elif backend == "local":
            res = await self.local.run_command(
                workspace,
                command_line,
                timeout_sec=settings.step_timeout_seconds,
                allow_network=settings.allow_network,
                cancel_event=cancel_event,
            )
        else:
            raise AppError(
                503,
                "SANDBOX_RUNTIME_NOT_INSTALLED",
                "当前沙盒运行环境尚未就绪，请前往「设置 → AI 进阶功能」安装套件或开启 Docker",
            )

        changed = workspace.diff_outputs(before)
        new_artifacts: list[ChatArtifactItem] = []
        for rel in changed:
            if already_registered is not None and rel in already_registered:
                continue
            try:
                art = await workspace.register_output_artifact(repo, rel)
                new_artifacts.append(art)
                if already_registered is not None:
                    already_registered.add(rel)
            except AppError:
                pass

        return ToolExecResult(
            ok=(res.exit_code == 0 and not res.timed_out and not res.cancelled),
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_ms=res.duration_ms,
            new_artifacts=new_artifacts,
        )

    async def read_artifact(
        self, session_id: str, artifact_id: str, repo: Repository,
    ) -> tuple[ChatArtifactItem, bytes]:
        meta, rel_path = await repo.get_qa_artifact_row(session_id, artifact_id)
        ws = self.workspace(session_id)
        data = await ws.read_artifact_bytes(rel_path)
        return meta, data

    async def cleanup_session(self, session_id: str):
        await SandboxWorkspace.cleanup_session_root(self.sandbox_root, session_id)
