"""NVIDIA CUDA 12 / cuDNN 9 runtime discovery, verification, and on-demand PyPI wheel installer."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ctypes
import importlib.util
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import zipfile

import httpx

logger = logging.getLogger(__name__)

CUDA_ADDON_ID = "cuda-runtime"
CUDA_ADDON_DIRNAME = "cuda-runtime"
CUDA_REQUIRED_DLLS: tuple[str, ...] = (
    "cudart64_12.dll",
    "cublas64_12.dll",
    "cublasLt64_12.dll",
    "cufft64_11.dll",
    "cudnn64_9.dll",
    "cudnn_ops64_9.dll",
    "cudnn_cnn64_9.dll",
    "cudnn_graph64_9.dll",
)

# Official NVIDIA CUDA 12 / cuDNN 9 runtime wheel packages on PyPI (~1.2 GB extracted DLLs)
CUDA_WHEEL_PACKAGES: tuple[tuple[str, str], ...] = (
    ("nvidia-cuda-runtime-cu12", "CUDA 12 Runtime"),
    ("nvidia-cublas-cu12", "CUDA 12 cuBLAS"),
    ("nvidia-cufft-cu12", "CUDA 12 cuFFT"),
    ("nvidia-nvjitlink-cu12", "CUDA 12 nvJitLink"),
    ("nvidia-cudnn-cu12", "cuDNN 9 Runtime"),
)
CUDA_WHEEL_PYPI_BASES: tuple[str, ...] = (
    "https://pypi.tuna.tsinghua.edu.cn/pypi",
    "https://mirrors.aliyun.com/pypi/web/json",
    "https://pypi.org/pypi",
)

_REGISTERED_DLL_DIRS: set[str] = set()
_DLL_DIR_HANDLES: list[object] = []
_GPU_PROBE_CACHE: dict[str, object] | None = None
_ANY_GPU_PROBE_CACHE: dict[str, object] | None = None
_DIRECTML_AVAIL_CACHE: bool | None = None


def _discover_python_nvidia_dirs() -> list[Path]:
    """Discover `nvidia/*/bin` DLL folders in current sys.prefix and external system Python."""
    roots: list[Path] = [Path(sys.prefix)]
    if getattr(sys, "base_prefix", sys.prefix) != sys.prefix:
        roots.append(Path(sys.base_prefix))
    for exe_name in ("python.exe", "python"):
        found = shutil.which(exe_name)
        if found:
            try:
                p = Path(found).resolve().parent
                if p not in roots:
                    roots.append(p)
            except OSError:
                pass
    # Common Windows Python install locations fallback when launched as frozen app
    if sys.platform == "win32":
        for drive_root in (Path("C:/Python311"), Path("C:/Python312"), Path("D:/Python"), Path("E:/Python")):
            if drive_root.is_dir() and drive_root not in roots:
                roots.append(drive_root)
        local_programs = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python"
        if local_programs.is_dir():
            try:
                for sub in local_programs.iterdir():
                    if sub.is_dir() and sub not in roots:
                        roots.append(sub)
            except OSError:
                pass

    dirs: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        nvidia_dir = root / "Lib" / "site-packages" / "nvidia"
        if not nvidia_dir.is_dir():
            continue
        try:
            for pkg_dir in sorted(nvidia_dir.iterdir()):
                bin_dir = pkg_dir / "bin"
                if bin_dir.is_dir():
                    resolved = bin_dir.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        dirs.append(resolved)
        except OSError:
            pass
    return dirs


def candidate_cuda_dll_dirs(extra_roots: tuple[Path, ...] = ()) -> list[Path]:
    """Return ordered list of existing directories that may contain CUDA 12 / cuDNN 9 DLLs."""
    if sys.platform != "win32":
        return []
    candidates: list[Path] = []
    for base in extra_roots:
        for sub in (base / CUDA_ADDON_DIRNAME / "bin", base / CUDA_ADDON_DIRNAME):
            if sub.is_dir():
                candidates.append(sub)

    cuda_path = (os.environ.get("CUDA_PATH") or "").strip()
    if cuda_path:
        p = Path(cuda_path) / "bin"
        if p.is_dir():
            candidates.append(p)

    cudnn_path = (os.environ.get("CUDNN_PATH") or "").strip()
    if cudnn_path:
        for sub in (Path(cudnn_path) / "bin", Path(cudnn_path) / "bin" / "12.9", Path(cudnn_path) / "bin" / "12.6"):
            if sub.is_dir():
                candidates.append(sub)

    toolkit_root = Path(r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA")
    if toolkit_root.is_dir():
        try:
            for ver_dir in sorted(toolkit_root.iterdir(), reverse=True):
                if ver_dir.name.startswith("v12.") and (ver_dir / "bin").is_dir():
                    candidates.append(ver_dir / "bin")
        except OSError:
            pass

    cudnn_root = Path(r"C:\Program Files\NVIDIA\CUDNN")
    if cudnn_root.is_dir():
        try:
            for ver_dir in sorted(cudnn_root.iterdir(), reverse=True):
                if ver_dir.name.startswith("v9.") and (ver_dir / "bin").is_dir():
                    for sub in sorted((ver_dir / "bin").iterdir(), reverse=True):
                        if sub.is_dir():
                            candidates.append(sub)
                    candidates.append(ver_dir / "bin")
        except OSError:
            pass

    candidates.extend(_discover_python_nvidia_dirs())

    unique: list[Path] = []
    seen: set[str] = set()
    for d in candidates:
        try:
            key = str(d.resolve()).lower()
        except OSError:
            key = str(d).lower()
        if key not in seen and d.is_dir():
            seen.add(key)
            unique.append(d)
    return unique


def register_cuda_dll_dirs(extra_roots: tuple[Path, ...] = ()) -> list[str]:
    """Register CUDA 12 / cuDNN 9 DLL directories into Windows loader & PATH."""
    if sys.platform != "win32":
        return []
    dirs = candidate_cuda_dll_dirs(extra_roots)
    cur_path_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    cur_lower = {p.lower() for p in cur_path_parts}
    new_path_parts: list[str] = []

    for d in dirs:
        s = str(d)
        key = s.lower()
        if key not in _REGISTERED_DLL_DIRS:
            _REGISTERED_DLL_DIRS.add(key)
            if hasattr(os, "add_dll_directory"):
                try:
                    _DLL_DIR_HANDLES.append(os.add_dll_directory(s))
                except OSError:
                    pass
        if key not in cur_lower:
            cur_lower.add(key)
            new_path_parts.append(s)

    if new_path_parts:
        os.environ["PATH"] = os.pathsep.join([*new_path_parts, *cur_path_parts])

    # Pre-load cudnn64_9/cublas64_12/cudart64_12 dependencies cleanly by ensuring dirs stay registered
    return [str(d) for d in dirs]


def find_cuda_dlls(extra_roots: tuple[Path, ...] = ()) -> tuple[dict[str, str], list[str]]:
    """Return ({dll_name: full_path}, missing_dll_names)."""
    if sys.platform != "win32":
        return {}, list(CUDA_REQUIRED_DLLS)
    search_dirs = candidate_cuda_dll_dirs(extra_roots)
    # Also inspect System32 + PATH entries
    for p_str in os.environ.get("PATH", "").split(os.pathsep):
        if p_str:
            p = Path(p_str)
            if p.is_dir() and p not in search_dirs:
                search_dirs.append(p)

    found: dict[str, str] = {}
    missing: list[str] = []
    for dll in CUDA_REQUIRED_DLLS:
        hit = ""
        for d in search_dirs:
            cand = d / dll
            if cand.is_file():
                hit = str(cand)
                break
        if hit:
            found[dll] = hit
        else:
            missing.append(dll)
    return found, missing


def sherpa_cuda_ep_compiled() -> bool:
    """Return True if the installed sherpa_onnx package bundles onnxruntime_providers_cuda.dll."""
    if sys.platform != "win32":
        return False
    try:
        import sherpa_onnx  # type: ignore

        pkg_dir = Path(sherpa_onnx.__file__).resolve().parent
        if (pkg_dir / "lib" / "onnxruntime_providers_cuda.dll").is_file():
            return True
        if any(pkg_dir.rglob("onnxruntime_providers_cuda.dll")):
            return True
    except Exception:
        pass
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        if any((mp / sub / "onnxruntime_providers_cuda.dll").is_file() for sub in ("sherpa_onnx/lib", ".")):
            return True
    return False


def probe_nvidia_gpu() -> tuple[bool, str, int]:
    """Detect NVIDIA GPU presence, model name, and VRAM (MB) without loading heavy drivers."""
    global _GPU_PROBE_CACHE
    if _GPU_PROBE_CACHE is not None:
        return (
            bool(_GPU_PROBE_CACHE["detected"]),
            str(_GPU_PROBE_CACHE["name"]),
            int(_GPU_PROBE_CACHE["vramMb"]),
        )
    if sys.platform != "win32":
        _GPU_PROBE_CACHE = {"detected": False, "name": "", "vramMb": 0}
        return False, "", 0

    nvcuda = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvcuda.dll"
    has_driver = nvcuda.is_file()
    gpu_name = ""
    vram_mb = 0
    if has_driver:
        smi = shutil.which("nvidia-smi")
        if not smi:
            std_smi = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
            if std_smi.is_file():
                smi = str(std_smi)
        if smi:
            try:
                out = subprocess.check_output(
                    [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                    text=True,
                    errors="ignore",
                    timeout=3,
                    creationflags=0x08000000,
                ).strip()
                if out:
                    first = out.splitlines()[0]
                    parts = [p.strip() for p in first.split(",")]
                    if parts and parts[0]:
                        gpu_name = parts[0]
                    if len(parts) >= 2 and parts[1].isdigit():
                        vram_mb = int(parts[1])
            except Exception:
                pass
        if not gpu_name:
            gpu_name = "NVIDIA CUDA GPU"

    _GPU_PROBE_CACHE = {"detected": has_driver, "name": gpu_name, "vramMb": vram_mb}
    return has_driver, gpu_name, vram_mb


def _classify_gpu_vendor(name: str, vendor_id: int = 0) -> str:
    if vendor_id == 0x10DE:
        return "nvidia"
    if vendor_id == 0x1002 or vendor_id == 0x1022:
        return "amd"
    if vendor_id == 0x8086:
        return "intel"
    low = (name or "").lower()
    if "nvidia" in low or "geforce" in low or "rtx" in low or "gtx" in low or "quadro" in low:
        return "nvidia"
    if "amd" in low or "radeon" in low or "ati " in low:
        return "amd"
    if "intel" in low or "arc(" in low or "arc " in low or "iris" in low or "uhd graphics" in low:
        return "intel"
    if "apple" in low:
        return "apple"
    return "other" if low else ""


def probe_windows_dxgi_gpu() -> tuple[bool, str, int, str]:
    """Enumerate Windows DX12 hardware adapters (NVIDIA / AMD / Intel) via DXGI without subprocesses."""
    if sys.platform != "win32":
        return False, "", 0, ""

    class _DXGI_ADAPTER_DESC1(ctypes.Structure):
        _fields_ = [
            ("Description", ctypes.c_wchar * 128),
            ("VendorId", ctypes.c_uint32),
            ("DeviceId", ctypes.c_uint32),
            ("SubSysId", ctypes.c_uint32),
            ("Revision", ctypes.c_uint32),
            ("DedicatedVideoMemory", ctypes.c_size_t),
            ("DedicatedSystemMemory", ctypes.c_size_t),
            ("SharedSystemMemory", ctypes.c_size_t),
            ("AdapterLuid", ctypes.c_int64),
            ("Flags", ctypes.c_uint32),
        ]

    dxgi = None
    factory = ctypes.c_void_p()
    try:
        dxgi = ctypes.windll.LoadLibrary("dxgi.dll")
        create_fn = dxgi.CreateDXGIFactory1
        create_fn.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        create_fn.restype = ctypes.c_int32
        iid_bytes = uuid.UUID("{770aae78-f26f-4dba-a829-253c83d1b387}").bytes_le
        hr = create_fn(iid_bytes, ctypes.byref(factory))
        if hr != 0 or not factory.value:
            return False, "", 0, ""

        # COM IDXGIFactory1 vtable slot 12 = EnumAdapters1, slot 2 = Release
        vtbl = ctypes.cast(factory.value, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        enum_adapters1 = ctypes.WINFUNCTYPE(
            ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
        )(vtbl[12])
        release_factory = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(vtbl[2])

        best: tuple[int, str, int, str] | None = None
        for idx in range(8):
            adapter = ctypes.c_void_p()
            if enum_adapters1(factory, idx, ctypes.byref(adapter)) != 0 or not adapter.value:
                break
            try:
                avtbl = ctypes.cast(adapter.value, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                get_desc1 = ctypes.WINFUNCTYPE(
                    ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(_DXGI_ADAPTER_DESC1)
                )(avtbl[10])
                release_adapter = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(avtbl[2])
                try:
                    desc = _DXGI_ADAPTER_DESC1()
                    if get_desc1(adapter, ctypes.byref(desc)) == 0:
                        is_software = bool(desc.Flags & 2)
                        name = str(desc.Description or "").strip()
                        if is_software or "microsoft basic render" in name.lower():
                            continue
                        vram_mb = int(desc.DedicatedVideoMemory // (1024 * 1024))
                        shared_mb = int(desc.SharedSystemMemory // (1024 * 1024))
                        effective_mb = vram_mb if vram_mb > 0 else shared_mb
                        vendor = _classify_gpu_vendor(name, int(desc.VendorId))
                        # Prefer discrete VRAM and hardware vendors
                        score = vram_mb * 10 + (50 if vendor in ("nvidia", "amd", "intel") else 0)
                        if best is None or score > best[0]:
                            best = (score, name, effective_mb, vendor)
                finally:
                    release_adapter(adapter)
            except Exception:
                pass
        release_factory(factory)
        if best is not None:
            return True, best[1], best[2], best[3]
    except Exception:
        pass
    return False, "", 0, ""


def probe_macos_gpu() -> tuple[bool, str, int, str]:
    """Detect Apple Silicon ANE/GPU or Intel Mac GPU memory on macOS."""
    if sys.platform != "darwin":
        return False, "", 0, ""
    brand = ""
    mem_mb = 0
    try:
        brand = subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"],
            text=True,
            errors="ignore",
            timeout=2,
        ).strip()
    except Exception:
        brand = ""
    try:
        raw_mem = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            errors="ignore",
            timeout=2,
        ).strip()
        if raw_mem.isdigit():
            mem_mb = int(int(raw_mem) // (1024 * 1024))
    except Exception:
        mem_mb = 0
    if "apple" in brand.lower():
        return True, brand, mem_mb, "apple"
    return True, brand or "macOS CoreML", mem_mb, "other"


def probe_any_gpu() -> tuple[bool, str, int, str]:
    """Return (detected, gpu_name, vram_mb, vendor) across NVIDIA CUDA, Windows DX12 (AMD/Intel/NVIDIA), and macOS."""
    global _ANY_GPU_PROBE_CACHE
    if _ANY_GPU_PROBE_CACHE is not None:
        return (
            bool(_ANY_GPU_PROBE_CACHE["detected"]),
            str(_ANY_GPU_PROBE_CACHE["name"]),
            int(_ANY_GPU_PROBE_CACHE["vramMb"]),
            str(_ANY_GPU_PROBE_CACHE["vendor"]),
        )
    if sys.platform == "win32":
        dx_det, dx_name, dx_vram, dx_vendor = probe_windows_dxgi_gpu()
        nv_det, nv_name, nv_vram = probe_nvidia_gpu()
        if nv_det:
            res = (True, nv_name or dx_name or "NVIDIA CUDA GPU", nv_vram or dx_vram, "nvidia")
        elif dx_det:
            res = (True, dx_name, dx_vram, dx_vendor)
        else:
            res = (False, "", 0, "")
    elif sys.platform == "darwin":
        res = probe_macos_gpu()
    else:
        nv_det, nv_name, nv_vram = probe_nvidia_gpu()
        res = (True, nv_name, nv_vram, "nvidia") if nv_det else (False, "", 0, "")

    _ANY_GPU_PROBE_CACHE = {"detected": res[0], "name": res[1], "vramMb": res[2], "vendor": res[3]}
    return res


def is_directml_available() -> bool:
    """Return True on Windows when onnxruntime-directml DirectML.dll is present without importing onnxruntime.

    IMPORTANT: Importing onnxruntime-directml into a process that also uses sherpa-onnx CUDA
    maps a second onnxruntime.dll / onnxruntime_providers_shared.dll into Win32 process space,
    causing access violations during CUDA decode_streams. Always probe on disk only.
    """
    global _DIRECTML_AVAIL_CACHE
    if _DIRECTML_AVAIL_CACHE is not None:
        return _DIRECTML_AVAIL_CACHE
    if sys.platform != "win32":
        _DIRECTML_AVAIL_CACHE = False
        return False
    available = False
    try:
        spec = importlib.util.find_spec("onnxruntime")
        if spec is not None and spec.origin:
            capi_dir = Path(spec.origin).resolve().parent / "capi"
            if (capi_dir / "DirectML.dll").is_file() or (capi_dir.is_dir() and any(capi_dir.glob("*dml*"))):
                available = True
        if not available:
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                mp = Path(meipass)
                if (mp / "onnxruntime" / "capi" / "DirectML.dll").is_file() or (mp / "DirectML.dll").is_file():
                    available = True
    except Exception:
        available = False
    _DIRECTML_AVAIL_CACHE = available
    return _DIRECTML_AVAIL_CACHE


def is_coreml_available() -> bool:
    """Return True on macOS when sherpa_onnx is importable (supports CoreML EP on Apple Silicon & Intel)."""
    if sys.platform != "darwin":
        return False
    try:
        import sherpa_onnx  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False


def is_cuda_runtime_ready(extra_roots: tuple[Path, ...] = ()) -> bool:
    if sys.platform != "win32":
        return False
    gpu_detected, _name, _vram = probe_nvidia_gpu()
    if not gpu_detected or not sherpa_cuda_ep_compiled():
        return False
    register_cuda_dll_dirs(extra_roots)
    _found, missing = find_cuda_dlls(extra_roots)
    return len(missing) == 0


def gpu_status(
    extra_roots: tuple[Path, ...] = (),
    *,
    active_provider: str | None = None,
    gpu_enabled: bool = True,
) -> dict:
    any_detected, any_name, any_vram, vendor = probe_any_gpu()
    nv_detected, nv_name, nv_vram = probe_nvidia_gpu()
    ep_compiled = sherpa_cuda_ep_compiled()
    if nv_detected and ep_compiled:
        register_cuda_dll_dirs(extra_roots)
    found, missing = find_cuda_dlls(extra_roots) if nv_detected else ({}, list(CUDA_REQUIRED_DLLS))
    cuda_ready = nv_detected and ep_compiled and len(missing) == 0
    dll_dirs = sorted({str(Path(p).parent) for p in found.values()})

    dml_ready = sys.platform == "win32" and any_detected and is_directml_available()
    coreml_ready = sys.platform == "darwin" and is_coreml_available()

    if not gpu_enabled:
        default_provider = "cpu"
    elif sys.platform == "win32":
        if cuda_ready:
            default_provider = "cuda"
        elif dml_ready:
            default_provider = "directml"
        else:
            default_provider = "cpu"
    elif sys.platform == "darwin":
        default_provider = "coreml" if coreml_ready else "cpu"
    else:
        default_provider = "cuda" if cuda_ready else "cpu"

    provider = active_provider or default_provider
    return {
        "gpuDetected": any_detected,
        "gpuName": any_name or nv_name,
        "gpuVramMb": any_vram or nv_vram,
        "gpuVendor": vendor,
        "cudaProviderCompiled": ep_compiled,
        "cudaRuntimeReady": cuda_ready,
        "directmlReady": dml_ready,
        "coremlReady": coreml_ready,
        "gpuBackend": provider,
        "gpuEnabled": bool(gpu_enabled),
        "missingCudaDlls": missing if nv_detected else [],
        "cudaDllDirs": dll_dirs,
        "activeProvider": provider,
    }


def _pick_win_amd64_wheel(meta: dict) -> tuple[str, int]:
    urls = meta.get("urls") or []
    for item in urls:
        fname = str(item.get("filename") or "")
        if item.get("packagetype") == "bdist_wheel" and "win_amd64" in fname:
            return str(item.get("url") or ""), int(item.get("size") or 0)
    raise ValueError("未找到 win_amd64 CUDA 运行库 wheel 包")


async def _fetch_wheel_meta(client: httpx.AsyncClient, package_name: str) -> tuple[str, int]:
    last_exc: Exception | None = None
    for base in CUDA_WHEEL_PYPI_BASES:
        url = f"{base.rstrip('/')}/{package_name}/json"
        try:
            resp = await client.get(url, follow_redirects=True, timeout=20.0)
            resp.raise_for_status()
            return _pick_win_amd64_wheel(resp.json())
        except Exception as exc:
            last_exc = exc
            logger.debug("PyPI mirror %s failed for %s: %s", base, package_name, exc)
    raise RuntimeError(f"无法获取 {package_name} 下载地址") from last_exc


def _extract_dlls_from_wheel(wheel_path: Path, bin_dir: Path) -> int:
    bin_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with zipfile.ZipFile(wheel_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name_lower = info.filename.lower()
            if not name_lower.endswith(".dll"):
                continue
            target = bin_dir / Path(info.filename).name
            tmp = target.with_suffix(".dll.part")
            with zf.open(info, "r") as src, tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=524_288)
            os.replace(tmp, target)
            extracted += 1
    return extracted


async def download_cuda_runtime_stream(
    client: httpx.AsyncClient,
    dest_dir: Path,
) -> AsyncIterator[dict]:
    """Download NVIDIA CUDA 12 & cuDNN 9 DLLs from PyPI mirrors into `<dest_dir>/bin/`."""
    bin_dir = dest_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    yield {
        "type": "progress",
        "stage": "connecting",
        "downloadedBytes": 0,
        "totalBytes": 420_000_000,
        "percent": 0,
    }

    resolved_wheels: list[tuple[str, str, str, int]] = []
    for pkg, label in CUDA_WHEEL_PACKAGES:
        wurl, wsize = await _fetch_wheel_meta(client, pkg)
        resolved_wheels.append((pkg, label, wurl, max(1, wsize)))

    grand_total = sum(w[3] for w in resolved_wheels)
    total_got = 0
    last_emit = 0.0
    last_pct = -1
    timeout = httpx.Timeout(connect=20.0, read=45.0, write=20.0, pool=20.0)

    wheel_files: list[Path] = []
    try:
        for pkg, _label, wurl, _wsize in resolved_wheels:
            part_whl = dest_dir / f"{pkg}.whl.part"
            part_whl.unlink(missing_ok=True)
            wheel_files.append(part_whl)
            async with client.stream("GET", wurl, follow_redirects=True, timeout=timeout) as resp:
                resp.raise_for_status()
                with part_whl.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(524_288):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        total_got += len(chunk)
                        pct = min(96, int(total_got * 96 / max(1, grand_total)))
                        now = time.monotonic()
                        if (now - last_emit) >= 0.12 or pct > last_pct:
                            last_emit = now
                            last_pct = pct
                            yield {
                                "type": "progress",
                                "stage": "downloading",
                                "downloadedBytes": total_got,
                                "totalBytes": max(grand_total, total_got),
                                "percent": pct,
                            }

        yield {
            "type": "progress",
            "stage": "verifying",
            "downloadedBytes": total_got,
            "totalBytes": max(grand_total, total_got),
            "percent": 98,
        }
        for whl in wheel_files:
            await asyncio.to_thread(_extract_dlls_from_wheel, whl, bin_dir)
            whl.unlink(missing_ok=True)
    finally:
        for whl in wheel_files:
            whl.unlink(missing_ok=True)

    register_cuda_dll_dirs((dest_dir.parent,))
    _found, missing = find_cuda_dlls((dest_dir.parent,))
    if missing:
        raise RuntimeError(f"CUDA 运行库缺失必要 DLL：{', '.join(missing)}")

    (dest_dir / ".ready").write_text("cuda12-cudnn9\n", encoding="utf-8")
    yield {
        "type": "progress",
        "stage": "ready",
        "downloadedBytes": total_got,
        "totalBytes": max(grand_total, total_got),
        "percent": 100,
    }
    yield {"type": "done", "data": True}
