"""基于 CNB（cnb.cool）Release 的跨平台软件自动更新服务。

能力特性：
1. 公开 CNB 仓库免 Token 检查更新：请求 `https://cnb.cool/{repo}/-/releases/latest`
   并携带 `Accept: application/vnd.cnb.web+json`，直接获取版本标签、更新说明及每个附件的
   原生 SHA-256 校验值与国内高速 COS 下载直链；
2. 可选私有仓库支持：当环境变量 `ZHILING_CNB_TOKEN` 存在时，走 `https://api.cnb.cool` Bearer 鉴权；
3. 按运行平台与 CPU 架构精准匹配 Windows x64 ZIP、macOS arm64 DMG、macOS x86_64 DMG；
4. 流式下载并通过 SSE 实时回报百分比与网速，同步计算 SHA-256 强校验防篡改；
5. 分离进程跨平台热更新：
   - Windows：PowerShell 等待旧进程退出 -> 自动备份 -> 解压覆盖 -> 失败自动回滚 -> 重启新版；
   - macOS：POSIX sh 等待旧进程退出 -> `hdiutil` 静默挂载 DMG -> `ditto` 原子替换 `.app` ->
     清除 `com.apple.quarantine` 隔离属性 -> 卸载 DMG -> `open -n` 拉起新版。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import shlex
import subprocess
import sys
import time
from urllib.parse import urljoin, urlsplit

import httpx

from ..errors import AppError
from ..schemas import UpdateApplyResult, UpdateAssetInfo, UpdateCheckResult
from ..version import (
    APP_VERSION,
    CNB_API_BASE,
    CNB_WEB_BASE,
    get_cnb_repo,
    get_cnb_token,
    is_newer_version,
    normalize_version,
)

logger = logging.getLogger(__name__)

_CHECK_CACHE_TTL_S = 300.0
_MAX_UPDATE_BYTES = 512 * 1024 * 1024  # 512 MB 安全上限
_CHUNK_SIZE = 128 * 1024


def _safe_asset_filename(name: str) -> str:
    cleaned = Path((name or "").replace("\\", "/")).name.strip()
    if not cleaned or cleaned in (".", ".."):
        raise AppError(502, "UPDATE_INVALID_ASSET", "远端更新包文件名无效")
    return cleaned


def _detect_platform_arch(
    platform_name: str | None = None,
    arch_name: str | None = None,
) -> tuple[str, str]:
    plat = (platform_name or sys.platform).lower()
    raw_arch = (arch_name or platform.machine() or "x86_64").lower()
    if raw_arch in ("amd64", "x64", "x86_64"):
        arch = "x86_64"
    elif raw_arch in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        arch = raw_arch
    return plat, arch


def select_platform_asset(
    assets: list[dict],
    *,
    platform_name: str,
    arch_name: str,
    web_base: str = CNB_WEB_BASE,
) -> UpdateAssetInfo | None:
    """从 CNB Release 附件列表中匹配当前平台与架构对应的热更新安装包。"""
    candidates: list[tuple[int, dict]] = []
    for item in assets:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        if not raw_name:
            continue
        low = raw_name.lower()
        score = 0
        if platform_name == "win32":
            if low.endswith(".zip") and ("win" in low or "windows" in low):
                score = 100
                if "x86_64" in low or "x64" in low or "amd64" in low:
                    score += 10
        elif platform_name == "darwin":
            if low.endswith(".dmg") and ("mac" in low or "darwin" in low or "osx" in low):
                if arch_name == "arm64" and ("arm64" in low or "aarch64" in low):
                    score = 110
                elif arch_name == "x86_64" and ("x86_64" in low or "x64" in low or "intel" in low):
                    score = 110
                elif "universal" in low:
                    score = 95
        if score > 0:
            candidates.append((score, item))

    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    chosen = candidates[0][1]

    name = _safe_asset_filename(str(chosen.get("name") or ""))
    size_bytes = int(chosen.get("size_in_byte") or chosen.get("size") or 0)
    hash_algo = str(chosen.get("hash_algo") or "").lower().strip()
    hash_value = str(chosen.get("hash_value") or "").lower().strip()
    sha256 = hash_value if hash_algo == "sha256" and len(hash_value) == 64 else ""

    download_url = str(
        chosen.get("browser_download_url")
        or chosen.get("brower_download_url")
        or ""
    ).strip()
    if not download_url:
        rel_path = str(chosen.get("path") or "").strip()
        if rel_path.startswith("http://") or rel_path.startswith("https://"):
            download_url = rel_path
        elif rel_path.startswith("/"):
            download_url = f"{web_base.rstrip('/')}{rel_path}"
    if not download_url:
        return None

    return UpdateAssetInfo(
        name=name,
        size_bytes=max(0, size_bytes),
        sha256=sha256,
        download_url=download_url,
    )


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _resolve_windows_powershell() -> str:
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else "powershell.exe"


def _launch_windows_update_script(script_path: Path, *, require_elevation: bool = False) -> subprocess.Popen:
    """拉起独立后台 PowerShell 执行热更新。

    注意：Windows 下严禁同时传 DETACHED_PROCESS 与 CREATE_NO_WINDOW，否则 powershell.exe 会以
    退出码 0 静默秒退而不执行脚本任何一行；仅使用 CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    配合 DEVNULL 才能稳定脱离宿主进程并在后台完整执行替换与重启。
    """
    ps_exe = _resolve_windows_powershell()
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    )
    if not require_elevation:
        return subprocess.Popen(
            [
                ps_exe,
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    elev_cmd = (
        f"Start-Process {_ps_single_quote(ps_exe)} -Verb RunAs -WindowStyle Hidden "
        f"-ArgumentList @('-NoProfile','-WindowStyle','Hidden','-ExecutionPolicy','Bypass','-File',{_ps_single_quote(str(script_path))})"
    )
    return subprocess.Popen(
        [ps_exe, "-NoProfile", "-WindowStyle", "Hidden", "-Command", elev_cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )


def build_windows_update_script(
    *,
    old_pid: int,
    zip_path: Path,
    install_dir: Path,
    exe_name: str,
    log_path: Path,
    version: str = "",
    staged_meta_path: Path | None = None,
    move_retries: int = 25,
    move_retry_ms: int = 300,
) -> str:
    """生成 Windows 原子目录替换热更新 PowerShell 脚本（同盘暂存、防嵌套重命名、完整回滚与日志）。"""
    staged_str = str(staged_meta_path) if staged_meta_path is not None else ""
    retries_val = max(1, int(move_retries))
    retry_ms_val = max(10, int(move_retry_ms))
    return f"""$ErrorActionPreference = 'Stop'
$OldPid = {int(old_pid)}
$ZipPath = {_ps_single_quote(str(zip_path))}
$InstallDir = {_ps_single_quote(str(install_dir))}
$ExeName = {_ps_single_quote(exe_name)}
$LogPath = {_ps_single_quote(str(log_path))}
$NewVersion = {_ps_single_quote(version)}
$StagedMetaPath = {_ps_single_quote(staged_str)}
$MoveRetries = {retries_val}
$MoveRetryMs = {retry_ms_val}

function Write-UpdateLog([string]$Msg) {{
    try {{
        $dir = Split-Path -Parent $LogPath
        if (-not (Test-Path -LiteralPath $dir)) {{ [void][System.IO.Directory]::CreateDirectory($dir) }}
        $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Msg"
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    }} catch {{}}
}}

function Move-Atomically([string]$Src, [string]$Dst, [bool]$IsDir) {{
    if (-not (Test-Path -LiteralPath $Src)) {{
        throw "Source path missing for atomic move: $Src"
    }}
    if (Test-Path -LiteralPath $Dst) {{
        throw "Refusing to overwrite or nest into existing destination: $Dst"
    }}
    $ParentDir = Split-Path -Parent $Dst
    if ($ParentDir -and -not (Test-Path -LiteralPath $ParentDir)) {{
        [void][System.IO.Directory]::CreateDirectory($ParentDir)
    }}
    for ($retry = 0; $retry -lt $MoveRetries; $retry++) {{
        try {{
            if ($IsDir) {{
                [System.IO.Directory]::Move($Src, $Dst)
            }} else {{
                [System.IO.File]::Move($Src, $Dst)
            }}
            return
        }} catch {{
            if ($retry -ge ($MoveRetries - 1)) {{
                throw "Failed to move locked item atomically ($Src -> $Dst): $($_.Exception.Message)"
            }}
            Start-Sleep -Milliseconds $MoveRetryMs
        }}
    }}
}}

Write-UpdateLog "Updater started for PID=$OldPid InstallDir=$InstallDir Version=$NewVersion"

# 1. 等待旧主进程退出；若超时仍驻留则强制结束，并清理同安装目录下的残留子进程避免锁死 _internal
$Exited = $false
for ($i = 0; $i -lt 100; $i++) {{
    if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) {{
        $Exited = $true
        break
    }}
    Start-Sleep -Milliseconds 200
}}
if (-not $Exited) {{
    Write-UpdateLog "Old PID=$OldPid still running after 20s; forcing termination"
    Stop-Process -Id $OldPid -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 600
}}
try {{
    $InstallDirPrefix = ([System.IO.Path]::GetFullPath($InstallDir)).TrimEnd('\\') + '\\'
    $Stragglers = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {{
        $_.ExecutablePath -and ($_.ProcessId -ne $PID) -and $_.ExecutablePath.StartsWith($InstallDirPrefix, [System.StringComparison]::OrdinalIgnoreCase)
    }})
    foreach ($Proc in $Stragglers) {{
        Write-UpdateLog "Stopping lingering process under install dir: PID=$($Proc.ProcessId) Path=$($Proc.ExecutablePath)"
        Stop-Process -Id $Proc.ProcessId -Force -ErrorAction SilentlyContinue
    }}
    if ($Stragglers.Count -gt 0) {{
        Start-Sleep -Milliseconds 500
    }}
}} catch {{}}
Start-Sleep -Milliseconds 350

$RunId = [Guid]::NewGuid().ToString("N")
$WorkRoot = Join-Path (Split-Path -Parent $ZipPath) ("apply_" + $RunId)
$ExtractDir = Join-Path $WorkRoot "extracted"
# 暂存、备份与失败隔离目录均放在安装目录同卷内，保证 Directory::Move 为单卷原子重命名
$StageDir = Join-Path $InstallDir (".zhiling_update_stage_" + $RunId)
$BackupDir = Join-Path $InstallDir (".zhiling_update_backup_" + $RunId)
$FailedDir = Join-Path $InstallDir (".zhiling_update_failed_" + $RunId)
$BackedUp = New-Object System.Collections.ArrayList

try {{
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [void][System.IO.Directory]::CreateDirectory($ExtractDir)
    Write-UpdateLog "Extracting $ZipPath -> $ExtractDir"
    [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPath, $ExtractDir)

    $PayloadDir = $ExtractDir
    if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir $ExeName) -PathType Leaf)) {{
        $Nested = Get-ChildItem -LiteralPath $ExtractDir -Directory | Where-Object {{ Test-Path -LiteralPath (Join-Path $_.FullName $ExeName) -PathType Leaf }} | Select-Object -First 1
        if ($Nested) {{
            $PayloadDir = $Nested.FullName
        }} else {{
            throw "Extracted archive does not contain $ExeName"
        }}
    }}

    # 1.5 替换任何现有文件前，先严格校验新包完整性（含 dist 与 certifi 根证书）
    if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir "_internal") -PathType Container)) {{
        throw "Extracted payload missing _internal directory"
    }}
    foreach ($ReqRel in @($ExeName, "_internal\\dist\\index.html", "_internal\\certifi\\cacert.pem")) {{
        $ReqPath = Join-Path $PayloadDir $ReqRel
        if (-not (Test-Path -LiteralPath $ReqPath -PathType Leaf)) {{
            throw "Extracted payload incomplete; missing $ReqRel"
        }}
    }}

    # 1.8 先复制到安装目录同盘暂存目录，避免磁盘满或拷贝中断破坏现网文件
    Write-UpdateLog "Staging validated payload into $StageDir"
    [void][System.IO.Directory]::CreateDirectory($StageDir)
    Get-ChildItem -LiteralPath $PayloadDir -Force | ForEach-Object {{
        Copy-Item -LiteralPath $_.FullName -Destination $StageDir -Recurse -Force
    }}
    foreach ($ReqRel in @($ExeName, "_internal\\dist\\index.html", "_internal\\certifi\\cacert.pem")) {{
        $StageCheck = Join-Path $StageDir $ReqRel
        if (-not (Test-Path -LiteralPath $StageCheck -PathType Leaf)) {{
            throw "Staged payload verification failed; missing $ReqRel"
        }}
    }}

    # 2. 同卷原子备份旧版（先 _internal 后主 exe；Directory::Move 若遇子文件占用会零破坏直接抛错）
    [void][System.IO.Directory]::CreateDirectory($BackupDir)
    $OldInternal = Join-Path $InstallDir "_internal"
    if (Test-Path -LiteralPath $OldInternal) {{
        Write-UpdateLog "Backing up $OldInternal (atomic)"
        Move-Atomically -Src $OldInternal -Dst (Join-Path $BackupDir "_internal") -IsDir $true
        [void]$BackedUp.Add(@{{ Name = "_internal"; IsDir = $true }})
    }}
    $OldExePath = Join-Path $InstallDir $ExeName
    if (Test-Path -LiteralPath $OldExePath) {{
        Write-UpdateLog "Backing up $OldExePath (atomic)"
        Move-Atomically -Src $OldExePath -Dst (Join-Path $BackupDir $ExeName) -IsDir $false
        [void]$BackedUp.Add(@{{ Name = $ExeName; IsDir = $false }})
    }}

    # 3. 原子切入新版文件（绝不使用会嵌套目录的壳层移动命令）
    Write-UpdateLog "Swapping new payload from $StageDir -> $InstallDir"
    Move-Atomically -Src (Join-Path $StageDir "_internal") -Dst (Join-Path $InstallDir "_internal") -IsDir $true
    Move-Atomically -Src (Join-Path $StageDir $ExeName) -Dst (Join-Path $InstallDir $ExeName) -IsDir $false
    Get-ChildItem -LiteralPath $StageDir -Force | Where-Object {{ $_.Name -ne $ExeName -and $_.Name -ne "_internal" }} | ForEach-Object {{
        Copy-Item -LiteralPath $_.FullName -Destination $InstallDir -Recurse -Force
    }}

    $NewExe = Join-Path $InstallDir $ExeName
    foreach ($ReqRel in @($ExeName, "_internal\\dist\\index.html", "_internal\\certifi\\cacert.pem")) {{
        $PostPath = Join-Path $InstallDir $ReqRel
        if (-not (Test-Path -LiteralPath $PostPath -PathType Leaf)) {{
            throw "Post-swap verification failed; missing $ReqRel"
        }}
    }}

    # 4. 同步 Windows 控制面板/已安装应用版本号（若通过 NSIS 安装）
    if ($NewVersion) {{
        try {{
            $UninstKey = 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\ZhilingClassroom'
            if (Test-Path $UninstKey) {{
                Set-ItemProperty -Path $UninstKey -Name 'DisplayVersion' -Value $NewVersion -ErrorAction SilentlyContinue
            }}
        }} catch {{}}
    }}

    # 清理可能从旧版 PyInstaller 继承的环境变量，防止新版启动时读到旧路径或直接退出
    foreach ($PyiVar in @(
        '_MEIPASS',
        '_MEIPASS2',
        '_PYI_ARCHIVE_FILE',
        '_PYI_APPLICATION_HOME_DIR',
        '_PYI_PARENT_PROCESS_LEVEL',
        'PYTHONHOME',
        'PYTHONPATH',
        'ZHILING_DATA_DIR',
        'ZHILING_DIST_DIR',
        'ZHILING_SERVE_DIST',
        'ZHILING_ALLOWED_ORIGINS',
        'SSL_CERT_FILE',
        'REQUESTS_CA_BUNDLE',
        'WEBVIEW2_DEFAULT_BACKGROUND_COLOR',
        'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS'
    )) {{
        Remove-Item "Env:$PyiVar" -ErrorAction SilentlyContinue
    }}

    Write-UpdateLog "Update installed successfully. Launching $NewExe"
    try {{
        $Launched = Start-Process -FilePath $NewExe -WorkingDirectory $InstallDir -WindowStyle Normal -PassThru
        Write-UpdateLog "Launched new process PID=$($Launched.Id)"
    }} catch {{
        Write-UpdateLog "Start-Process failed ($($_.Exception.Message)); falling back to explorer.exe"
        Start-Process -FilePath 'explorer.exe' -ArgumentList $NewExe -ErrorAction SilentlyContinue
    }}
    Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $ZipPath -Force -ErrorAction SilentlyContinue
    if ($StagedMetaPath -and (Test-Path -LiteralPath $StagedMetaPath)) {{
        Remove-Item -LiteralPath $StagedMetaPath -Force -ErrorAction SilentlyContinue
    }}
}} catch {{
    Write-UpdateLog "Update FAILED: $($_.Exception.Message)"
    $RollbackOk = $true
    try {{
        if (($BackedUp.Count -gt 0) -and (Test-Path -LiteralPath $BackupDir)) {{
            Write-UpdateLog "Rolling back previous version from $BackupDir"
            foreach ($Entry in $BackedUp) {{
                $Name = [string]$Entry.Name
                $IsDir = [bool]$Entry.IsDir
                $BakItem = Join-Path $BackupDir $Name
                $DstItem = Join-Path $InstallDir $Name
                if (-not (Test-Path -LiteralPath $BakItem)) {{
                    continue
                }}
                try {{
                    if (Test-Path -LiteralPath $DstItem) {{
                        [void][System.IO.Directory]::CreateDirectory($FailedDir)
                        Move-Atomically -Src $DstItem -Dst (Join-Path $FailedDir $Name) -IsDir $IsDir
                    }}
                    if (-not (Test-Path -LiteralPath $DstItem)) {{
                        Move-Atomically -Src $BakItem -Dst $DstItem -IsDir $IsDir
                    }} else {{
                        $RollbackOk = $false
                        Write-UpdateLog "Rollback blocked: destination still exists at $DstItem"
                    }}
                }} catch {{
                    $RollbackOk = $false
                    Write-UpdateLog "Rollback error for $($Name): $($_.Exception.Message)"
                }}
            }}
        }}
    }} catch {{
        $RollbackOk = $false
        Write-UpdateLog "Rollback error: $($_.Exception.Message)"
    }}
    if ($RollbackOk) {{
        if (Test-Path -LiteralPath $FailedDir) {{ Remove-Item -LiteralPath $FailedDir -Recurse -Force -ErrorAction SilentlyContinue }}
        if (Test-Path -LiteralPath $BackupDir) {{ Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue }}
    }} else {{
        Write-UpdateLog "Preserving backup dir after incomplete rollback: $BackupDir"
    }}
    if (Test-Path -LiteralPath $StageDir) {{ Remove-Item -LiteralPath $StageDir -Recurse -Force -ErrorAction SilentlyContinue }}
    if (Test-Path -LiteralPath $WorkRoot) {{ Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue }}
    $OldExe = Join-Path $InstallDir $ExeName
    if (Test-Path -LiteralPath $OldExe) {{
        Start-Process -FilePath $OldExe -WorkingDirectory $InstallDir -WindowStyle Normal -ErrorAction SilentlyContinue
    }}
}}
"""


def build_macos_update_script(
    *,
    old_pid: int,
    dmg_path: Path,
    target_app: Path,
    log_path: Path,
    staged_meta_path: Path | None = None,
    expected_version: str = "",
) -> str:
    """生成 macOS 分离进程热更新 Shell 脚本（静默挂载 DMG + 强校验替换 + 全量清缓存 + 失败明确弹窗）。"""
    q_dmg = shlex.quote(str(dmg_path))
    q_target = shlex.quote(str(target_app))
    q_log = shlex.quote(str(log_path))
    q_staged = shlex.quote(str(staged_meta_path)) if staged_meta_path is not None else "''"
    q_expected = shlex.quote((expected_version or "").strip())
    return f"""#!/bin/sh
set -u

OLD_PID={int(old_pid)}
DMG_PATH={q_dmg}
TARGET_APP={q_target}
LOG_PATH={q_log}
STAGED_META_PATH={q_staged}
EXPECTED_VERSION={q_expected}
MNT_DIR="/tmp/zhiling-update-mnt-$$"
BACKUP_APP="${{TARGET_APP}}.zhiling-backup-$$"
LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
CURRENT_USER="$(id -un 2>/dev/null || true)"
CURRENT_GROUP="$(id -gn 2>/dev/null || true)"

# 清理从旧版 PyInstaller / 运行期继承的环境变量，避免新版启动读取旧路径或旧 CA 路径
unset _MEIPASS _MEIPASS2 _PYI_ARCHIVE_FILE _PYI_APPLICATION_HOME_DIR _PYI_PARENT_PROCESS_LEVEL
unset PYTHONHOME PYTHONPATH
unset ZHILING_DATA_DIR ZHILING_DIST_DIR ZHILING_SERVE_DIST ZHILING_ALLOWED_ORIGINS
unset SSL_CERT_FILE REQUESTS_CA_BUNDLE

log_msg() {{
    mkdir -p "$(dirname "$LOG_PATH")" 2>/dev/null || true
    printf '%s %s\\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG_PATH" 2>/dev/null || true
}}

cleanup_mount() {{
    if [ -d "$MNT_DIR" ]; then
        hdiutil detach "$MNT_DIR" -force >/dev/null 2>&1 || true
        rmdir "$MNT_DIR" >/dev/null 2>&1 || true
    fi
}}

purge_macos_caches() {{
    rm -rf "$HOME/Library/Caches/com.zhiling.classroom.desktop" \
           "$HOME/Library/HTTPStorages/com.zhiling.classroom.desktop" \
           "$HOME/Library/WebKit/com.zhiling.classroom.desktop/WebsiteData/NetworkCache" 2>/dev/null || true
    if [ -d "$HOME/Library/WebKit/com.zhiling.classroom.desktop/WebsiteData" ]; then
        find "$HOME/Library/WebKit/com.zhiling.classroom.desktop/WebsiteData" -type d -name "NetworkCache" -exec rm -rf {{}} + 2>/dev/null || true
    fi
    rm -f "$HOME/Library/Application Support/ZhilingClassroom/.last_ui_build" 2>/dev/null || true
}}

find_bundle_index() {{
    bundle="$1"
    for cand in \
        "$bundle/Contents/Resources/dist/index.html" \
        "$bundle/Contents/Frameworks/dist/index.html" \
        "$bundle/Contents/MacOS/dist/index.html"; do
        if [ -f "$cand" ]; then
            printf '%s\\n' "$cand"
            return 0
        fi
    done
    return 1
}}

verify_replaced_bundle() {{
    if [ ! -f "$TARGET_APP/Contents/Info.plist" ]; then
        log_msg "ERROR: Verification failed: missing $TARGET_APP/Contents/Info.plist"
        return 1
    fi
    if [ -n "$EXPECTED_VERSION" ] && [ -x /usr/libexec/PlistBuddy ]; then
        ACTUAL_VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$TARGET_APP/Contents/Info.plist" 2>/dev/null || true)"
        if [ "$ACTUAL_VER" != "$EXPECTED_VERSION" ]; then
            log_msg "ERROR: Verification failed: CFBundleShortVersionString='$ACTUAL_VER' expected='$EXPECTED_VERSION'"
            return 1
        fi
    fi
    SRC_IDX="$(find_bundle_index "$SRC_APP" || true)"
    DST_IDX="$(find_bundle_index "$TARGET_APP" || true)"
    if [ -z "$SRC_IDX" ] || [ -z "$DST_IDX" ]; then
        log_msg "ERROR: Verification failed: dist/index.html missing (src='$SRC_IDX' dst='$DST_IDX')"
        return 1
    fi
    if ! cmp -s "$SRC_IDX" "$DST_IDX"; then
        log_msg "ERROR: Verification failed: dist/index.html content mismatch"
        return 1
    fi
    return 0
}}

notify_update_failed() {{
    FAIL_REASON="$1"
    log_msg "ERROR: macOS update failed ($FAIL_REASON); preserving DMG at $DMG_PATH"
    cleanup_mount
    if [ -f "$DMG_PATH" ]; then
        open "$DMG_PATH" >/dev/null 2>&1 || true
    fi
    osascript - "$FAIL_REASON" >/dev/null 2>&1 <<'EOF' || true
on run argv
    set reasonText to item 1 of argv
    display dialog "自动更新安装未完成（" & reasonText & "）。" & return & return & "请先按 Command+Q 完全退出旧版「知聆课堂」，并在已为您打开的 DMG 窗口中将「知聆课堂」拖入「Applications（应用程序）」选择「替换」。" with title "知聆课堂更新提示" buttons {{"好"}} default button "好" with icon caution
end run
EOF
}}

register_app_bundle() {{
    if [ -x "$LSREGISTER" ] && [ -d "$TARGET_APP" ]; then
        "$LSREGISTER" -f "$TARGET_APP" >>"$LOG_PATH" 2>&1 || true
    fi
}}

launch_app() {{
    sleep 0.25
    attempt=1
    while [ "$attempt" -le 3 ]; do
        OPEN_ERR="$(open "$TARGET_APP" 2>&1)"
        OPEN_RC=$?
        if [ "$OPEN_RC" -eq 0 ]; then
            log_msg "Launched $TARGET_APP (attempt $attempt)"
            osascript - "$TARGET_APP" >/dev/null 2>&1 <<'EOF' || true
on run argv
    tell application (item 1 of argv) to activate
end run
EOF
            return 0
        fi
        log_msg "WARN: open attempt $attempt failed (rc=$OPEN_RC): $OPEN_ERR"
        register_app_bundle
        sleep 0.6
        attempt=$((attempt + 1))
    done

    CF_EXEC=""
    if [ -x /usr/libexec/PlistBuddy ] && [ -f "$TARGET_APP/Contents/Info.plist" ]; then
        CF_EXEC="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$TARGET_APP/Contents/Info.plist" 2>/dev/null || true)"
    fi
    BIN_EXEC="$TARGET_APP/Contents/MacOS/${{CF_EXEC:-ZhilingClassroom}}"
    if [ -x "$BIN_EXEC" ]; then
        log_msg "Fallback: direct detached launch of $BIN_EXEC"
        nohup "$BIN_EXEC" >/dev/null 2>&1 &
        return 0
    fi
    log_msg "ERROR: Unable to launch $TARGET_APP"
    return 1
}}

log_msg "macOS updater started for PID=$OLD_PID TARGET_APP=$TARGET_APP EXPECTED_VERSION=$EXPECTED_VERSION"

# 1. 等待旧主进程退出，并清理残留同包路径子进程，确保文件锁与端口彻底释放
i=0
while [ "$i" -lt 45 ]; do
    if ! kill -0 "$OLD_PID" 2>/dev/null; then
        break
    fi
    sleep 0.2
    i=$((i + 1))
done
if kill -0 "$OLD_PID" 2>/dev/null; then
    log_msg "WARN: OLD_PID=$OLD_PID still alive after 9s, sending SIGTERM"
    kill -TERM "$OLD_PID" >/dev/null 2>&1 || true
    sleep 1.5
fi
if kill -0 "$OLD_PID" 2>/dev/null; then
    log_msg "WARN: OLD_PID=$OLD_PID still alive after SIGTERM, sending SIGKILL"
    kill -KILL "$OLD_PID" >/dev/null 2>&1 || true
    sleep 0.4
fi
pkill -TERM -f "$TARGET_APP/Contents/MacOS/" >/dev/null 2>&1 || true
sleep 0.5
pkill -KILL -f "$TARGET_APP/Contents/MacOS/" >/dev/null 2>&1 || true
sleep 0.3

# 2. 静默快速只读挂载 DMG 并校验新包结构
mkdir -p "$MNT_DIR"
ATTACH_OUT="$(hdiutil attach -noverify -noautoopen -nobrowse -readonly -mountpoint "$MNT_DIR" "$DMG_PATH" 2>&1)"
ATTACH_RC=$?
if [ "$ATTACH_RC" -ne 0 ]; then
    log_msg "ERROR: hdiutil attach failed (rc=$ATTACH_RC) for $DMG_PATH: $ATTACH_OUT"
    notify_update_failed "DMG 磁盘映像挂载失败"
    exit 1
fi

SRC_APP="$MNT_DIR/ZhilingClassroom.app"
if [ ! -d "$SRC_APP" ]; then
    SRC_APP="$(find "$MNT_DIR" -maxdepth 2 -name '*.app' -type d | head -n 1)"
fi

if [ -z "$SRC_APP" ] || [ ! -d "$SRC_APP" ] || [ ! -f "$SRC_APP/Contents/Info.plist" ] || ! find_bundle_index "$SRC_APP" >/dev/null 2>&1; then
    log_msg "ERROR: Invalid .app bundle inside mounted DMG"
    notify_update_failed "下载包应用结构不完整"
    exit 1
fi

# 3. 备份旧版并用 ditto 无损复制新版（保留代码签名与符号链接；受 macOS 应用管理保护时弹窗提权）
rm -rf "$BACKUP_APP" 2>/dev/null || true
HAD_OLD=0
NEED_ADMIN=0
if [ -d "$TARGET_APP" ]; then
    if mv "$TARGET_APP" "$BACKUP_APP" 2>/dev/null; then
        HAD_OLD=1
    else
        NEED_ADMIN=1
    fi
fi

if [ "$NEED_ADMIN" -eq 0 ]; then
    if ditto "$SRC_APP" "$TARGET_APP" >>"$LOG_PATH" 2>&1; then
        xattr -dr com.apple.quarantine "$TARGET_APP" >/dev/null 2>&1 || true
        if verify_replaced_bundle; then
            rm -rf "$BACKUP_APP" 2>/dev/null || true
            purge_macos_caches
            cleanup_mount
            rm -f "$DMG_PATH" 2>/dev/null || true
            if [ -n "$STAGED_META_PATH" ] && [ -f "$STAGED_META_PATH" ]; then
                rm -f "$STAGED_META_PATH" 2>/dev/null || true
            fi
            register_app_bundle
            log_msg "Update succeeded and verified ($EXPECTED_VERSION). Launching $TARGET_APP"
            launch_app || true
            exit 0
        fi
    fi
    log_msg "ERROR: Direct ditto or bundle verification failed, rolling back"
    rm -rf "$TARGET_APP" 2>/dev/null || true
    if [ "$HAD_OLD" -eq 1 ] && [ -d "$BACKUP_APP" ]; then
        mv "$BACKUP_APP" "$TARGET_APP" 2>/dev/null || true
    fi
    register_app_bundle
    notify_update_failed "写入或校验新版本应用包失败"
    exit 1
else
    log_msg "INFO: Direct move of $TARGET_APP refused; requesting administrator privileges"
    ADMIN_SH="$(mktemp /tmp/zhiling-admin-update.XXXXXX.sh)"
    cat >"$ADMIN_SH" <<'ADMIN_EOF'
#!/bin/sh
set -e
SRC_APP="$1"
TARGET_APP="$2"
BACKUP_APP="$3"
OWNER_USER="$4"
OWNER_GROUP="$5"
EXPECTED_VER="$6"

rm -rf "$BACKUP_APP"
if [ -d "$TARGET_APP" ]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi
rollback() {{
  rm -rf "$TARGET_APP" || true
  if [ -d "$BACKUP_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP" || true
  fi
}}
if ! ditto "$SRC_APP" "$TARGET_APP"; then
  rollback
  exit 1
fi
xattr -dr com.apple.quarantine "$TARGET_APP" || true
if [ -n "$EXPECTED_VER" ] && [ -x /usr/libexec/PlistBuddy ]; then
  ACTUAL_VER="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$TARGET_APP/Contents/Info.plist" 2>/dev/null || true)"
  if [ "$ACTUAL_VER" != "$EXPECTED_VER" ]; then
    rollback
    exit 1
  fi
fi
SRC_IDX=""
DST_IDX=""
for sub in Resources Frameworks MacOS; do
  if [ -z "$SRC_IDX" ] && [ -f "$SRC_APP/Contents/$sub/dist/index.html" ]; then
    SRC_IDX="$SRC_APP/Contents/$sub/dist/index.html"
  fi
  if [ -z "$DST_IDX" ] && [ -f "$TARGET_APP/Contents/$sub/dist/index.html" ]; then
    DST_IDX="$TARGET_APP/Contents/$sub/dist/index.html"
  fi
done
if [ -z "$SRC_IDX" ] || [ -z "$DST_IDX" ] || ! cmp -s "$SRC_IDX" "$DST_IDX"; then
  rollback
  exit 1
fi
if [ -n "$OWNER_USER" ]; then
  if [ -n "$OWNER_GROUP" ]; then
    chown -R "${{OWNER_USER}}:${{OWNER_GROUP}}" "$TARGET_APP" || chown -R "${{OWNER_USER}}:staff" "$TARGET_APP" || true
  else
    chown -R "${{OWNER_USER}}:staff" "$TARGET_APP" || true
  fi
fi
rm -rf "$BACKUP_APP" || true
ADMIN_EOF
    chmod 700 "$ADMIN_SH"
    if osascript \
        -e 'on run argv' \
        -e 'do shell script ((quoted form of (item 1 of argv)) & " " & (quoted form of (item 2 of argv)) & " " & (quoted form of (item 3 of argv)) & " " & (quoted form of (item 4 of argv)) & " " & (quoted form of (item 5 of argv)) & " " & (quoted form of (item 6 of argv)) & " " & (quoted form of (item 7 of argv))) with administrator privileges' \
        -e 'end run' \
        "$ADMIN_SH" "$SRC_APP" "$TARGET_APP" "$BACKUP_APP" "$CURRENT_USER" "$CURRENT_GROUP" "$EXPECTED_VERSION" >>"$LOG_PATH" 2>&1; then
        rm -f "$ADMIN_SH" 2>/dev/null || true
        if verify_replaced_bundle; then
            purge_macos_caches
            cleanup_mount
            rm -f "$DMG_PATH" 2>/dev/null || true
            if [ -n "$STAGED_META_PATH" ] && [ -f "$STAGED_META_PATH" ]; then
                rm -f "$STAGED_META_PATH" 2>/dev/null || true
            fi
            register_app_bundle
            log_msg "Privileged update succeeded and verified ($EXPECTED_VERSION). Launching $TARGET_APP"
            launch_app || true
            exit 0
        fi
        register_app_bundle
        notify_update_failed "管理员替换后校验未通过"
        exit 1
    else
        rm -f "$ADMIN_SH" 2>/dev/null || true
        log_msg "ERROR: Privileged replacement failed or cancelled (macOS App Management permission or user cancel)"
        register_app_bundle
        notify_update_failed "系统拒绝替换应用程序（可能未授予应用程序管理权限或已取消授权）"
        exit 1
    fi
fi
"""


def _resolve_macos_app_bundle(executable: Path) -> Path:
    for parent in executable.resolve().parents:
        if parent.suffix == ".app":
            posix = parent.as_posix()
            if posix.startswith("/Volumes/") or "/Volumes/" in posix or "/AppTranslocation/" in posix:
                sys_app = Path("/Applications") / parent.name
                user_app = Path.home() / "Applications" / parent.name
                if sys_app.exists() or _can_write_directory(Path("/Applications")):
                    return sys_app
                if user_app.exists():
                    return user_app
                return sys_app
            return parent
    return Path("/Applications/ZhilingClassroom.app")


def _can_write_directory(directory: Path) -> bool:
    try:
        probe = directory / f".zhiling_write_probe_{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _validate_https_url(url: str, *, allow_insecure_localhost: bool = False) -> None:
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc:
        return
    if allow_insecure_localhost and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return
    raise AppError(502, "UPDATE_INSECURE_URL", "更新下载地址必须使用 HTTPS 安全协议")


class AppUpdaterService:
    def __init__(
        self,
        data_dir: Path,
        http: httpx.AsyncClient,
        *,
        cnb_repo: str | None = None,
        cnb_token: str | None = None,
        current_version: str | None = None,
        platform_name: str | None = None,
        arch_name: str | None = None,
        frozen_override: bool | None = None,
        executable_override: Path | None = None,
    ):
        self.data_dir = data_dir
        self.updates_dir = data_dir / "updates"
        self.logs_dir = data_dir / "logs"
        self.http = http
        self._cnb_repo_override = cnb_repo
        self._cnb_token_override = cnb_token
        self._frozen_override = frozen_override
        dev_ver = "" if self.is_frozen else os.getenv("ZHILING_DEV_APP_VERSION", "").strip()
        self.current_version = normalize_version(current_version or dev_ver or APP_VERSION)
        self.platform_name, self.arch_name = _detect_platform_arch(platform_name, arch_name)
        self._executable_override = executable_override
        self._lock = asyncio.Lock()
        self._apply_lock = asyncio.Lock()
        self._apply_scheduled = False
        self._cached_at = 0.0
        self._cached_result: UpdateCheckResult | None = None

    @property
    def cnb_repo(self) -> str:
        return get_cnb_repo(self._cnb_repo_override)

    @property
    def cnb_token(self) -> str:
        return get_cnb_token(self._cnb_token_override)

    @property
    def is_frozen(self) -> bool:
        if self._frozen_override is not None:
            return self._frozen_override
        return bool(getattr(sys, "frozen", False))

    @property
    def current_executable(self) -> Path:
        if self._executable_override is not None:
            return self._executable_override
        return Path(sys.executable).resolve()

    def _staged_meta_path(self) -> Path:
        return self.updates_dir / "staged.json"

    def _read_staged_meta(self) -> dict | None:
        meta_path = self._staged_meta_path()
        if not meta_path.is_file():
            return None
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return None

    async def _fetch_latest_release_raw(self, repo: str) -> dict:
        token = self.cnb_token
        if token:
            url = f"{CNB_API_BASE}/{repo}/-/releases/latest"
            headers = {
                "Accept": "application/vnd.cnb.api+json",
                "Authorization": f"Bearer {token}",
            }
        else:
            url = f"{CNB_WEB_BASE}/{repo}/-/releases/latest"
            headers = {
                "Accept": "application/vnd.cnb.web+json",
            }
        try:
            resp = await self.http.get(url, headers=headers, follow_redirects=True, timeout=15.0)
        except httpx.HTTPError as exc:
            logger.warning("CNB update check failed (%s): %s", type(exc).__name__, exc)
            raise AppError(502, "UPDATE_CHECK_NETWORK_ERROR", "连接 CNB 更新服务器失败，请检查网络后重试") from exc

        if resp.status_code == 404:
            raise AppError(404, "UPDATE_RELEASE_NOT_FOUND", "CNB 仓库尚未发布任何正式版本")
        if resp.status_code in (401, 403):
            raise AppError(502, "UPDATE_AUTH_REQUIRED", "CNB 更新仓库需要访问权限，请确认仓库已设为公开")
        if resp.status_code != 200:
            raise AppError(502, "UPDATE_CHECK_FAILED", f"CNB 更新接口返回异常状态（HTTP {resp.status_code}）")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise AppError(502, "UPDATE_INVALID_RESPONSE", "CNB 更新元数据格式无法解析") from exc
        if not isinstance(payload, dict):
            raise AppError(502, "UPDATE_INVALID_RESPONSE", "CNB 更新元数据格式异常")
        return payload

    async def check_update(self, *, force: bool = False) -> UpdateCheckResult:
        now = time.monotonic()
        if not force and self._cached_result is not None and (now - self._cached_at) < _CHECK_CACHE_TTL_S:
            return self._cached_result

        repo = self.cnb_repo
        checked_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        if not repo:
            result = UpdateCheckResult(
                current_version=self.current_version,
                latest_version=self.current_version,
                has_update=False,
                platform=self.platform_name,
                arch=self.arch_name,
                repo="",
                can_auto_apply=self.is_frozen,
                checked_at=checked_at,
            )
            self._cached_result = result
            self._cached_at = now
            return result

        raw = await self._fetch_latest_release_raw(repo)
        raw_tag = str(raw.get("tag_name") or raw.get("tag_ref") or "").strip()
        latest_version = normalize_version(raw_tag)
        release_title = str(raw.get("title") or raw.get("name") or f"v{latest_version}").strip()
        release_notes = str(raw.get("body") or "").strip()
        published_at = str(raw.get("published_at") or raw.get("created_at") or "").strip()
        is_draft = bool(raw.get("is_draft") or raw.get("draft"))
        is_prerelease = bool(raw.get("is_prerelease") or raw.get("prerelease"))
        assets_raw = raw.get("assets") if isinstance(raw.get("assets"), list) else []

        asset = select_platform_asset(
            assets_raw,
            platform_name=self.platform_name,
            arch_name=self.arch_name,
        )
        tag_slug = raw_tag[len("refs/tags/"):] if raw_tag.startswith("refs/tags/") else raw_tag
        release_url = f"{CNB_WEB_BASE}/{repo}/-/releases/tag/{tag_slug}" if tag_slug else f"{CNB_WEB_BASE}/{repo}/-/releases"

        has_update = (
            not is_draft
            and not is_prerelease
            and bool(latest_version)
            and is_newer_version(latest_version, self.current_version)
            and asset is not None
        )

        # 检查是否已有同版本已校验的本地更新包
        staged_ready = False
        if has_update and asset is not None:
            meta = self._read_staged_meta()
            if (
                meta
                and meta.get("version") == latest_version
                and meta.get("assetName") == asset.name
                and Path(str(meta.get("filePath") or "")).is_file()
            ):
                staged_ready = True

        result = UpdateCheckResult(
            current_version=self.current_version,
            latest_version=latest_version or self.current_version,
            has_update=has_update,
            release_title=release_title,
            release_notes=release_notes,
            release_url=release_url,
            published_at=published_at,
            platform=self.platform_name,
            arch=self.arch_name,
            repo=repo,
            can_auto_apply=self.is_frozen,
            staged_ready=staged_ready,
            asset=asset,
            checked_at=checked_at,
        )
        self._cached_result = result
        self._cached_at = now
        return result

    async def download_update_stream(self) -> AsyncIterator[dict]:
        info = await self.check_update(force=True)
        if not info.has_update or info.asset is None:
            raise AppError(400, "UPDATE_NOT_AVAILABLE", "当前已是最新版本，或未找到适配本机架构的安装包")

        asset = info.asset
        _validate_https_url(asset.download_url)

        target_dir = self.updates_dir / info.latest_version
        target_dir.mkdir(parents=True, exist_ok=True)
        final_path = target_dir / _safe_asset_filename(asset.name)
        part_path = final_path.with_name(f".{final_path.name}.{os.getpid()}.part")

        async with self._lock:
            # 1. 若本地缓存文件存在且 SHA-256 匹配，直接复用
            if final_path.is_file():
                cached_sha = await asyncio.to_thread(self._compute_sha256, final_path)
                cached_size = final_path.stat().st_size
                if (not asset.sha256 or cached_sha == asset.sha256) and cached_size > 0:
                    self._save_staged_meta(info.latest_version, asset, final_path, cached_sha)
                    yield {
                        "type": "progress",
                        "stage": "ready",
                        "downloadedBytes": cached_size,
                        "totalBytes": cached_size,
                        "percent": 100,
                        "speedBytesPerSec": 0,
                    }
                    yield {"type": "done", "data": {"version": info.latest_version, "filePath": str(final_path), "sha256": cached_sha}}
                    return
                final_path.unlink(missing_ok=True)

            yield {
                "type": "progress",
                "stage": "connecting",
                "downloadedBytes": 0,
                "totalBytes": asset.size_bytes,
                "percent": 0,
                "speedBytesPerSec": 0,
            }

            headers = {}
            if self.cnb_token and urlsplit(asset.download_url).hostname in ("cnb.cool", "api.cnb.cool"):
                headers["Authorization"] = f"Bearer {self.cnb_token}"

            hasher = hashlib.sha256()
            downloaded = 0
            total = asset.size_bytes
            t_start = time.monotonic()
            last_emit = 0.0

            try:
                async with self.http.stream(
                    "GET",
                    asset.download_url,
                    headers=headers,
                    follow_redirects=True,
                    timeout=httpx.Timeout(300.0, connect=20.0, read=45.0),
                ) as resp:
                    _validate_https_url(str(resp.url))
                    if resp.status_code != 200:
                        raise AppError(502, "UPDATE_DOWNLOAD_FAILED", f"更新包下载失败（HTTP {resp.status_code}）")
                    header_len = int(resp.headers.get("content-length") or 0)
                    if header_len > 0:
                        total = header_len
                    if total > _MAX_UPDATE_BYTES:
                        raise AppError(502, "UPDATE_PACKAGE_TOO_LARGE", "更新包体积超过安全限制")

                    with part_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(_CHUNK_SIZE):
                            if not chunk:
                                continue
                            downloaded += len(chunk)
                            if downloaded > _MAX_UPDATE_BYTES:
                                raise AppError(502, "UPDATE_PACKAGE_TOO_LARGE", "更新包体积超过安全限制")
                            fh.write(chunk)
                            hasher.update(chunk)
                            now = time.monotonic()
                            if now - last_emit >= 0.12 or (total > 0 and downloaded >= total):
                                elapsed = max(0.05, now - t_start)
                                speed = int(downloaded / elapsed)
                                pct = int(min(99, round(downloaded * 100 / total))) if total > 0 else 0
                                last_emit = now
                                yield {
                                    "type": "progress",
                                    "stage": "downloading",
                                    "downloadedBytes": downloaded,
                                    "totalBytes": total,
                                    "percent": pct,
                                    "speedBytesPerSec": speed,
                                }
            except AppError:
                part_path.unlink(missing_ok=True)
                raise
            except httpx.HTTPError as exc:
                part_path.unlink(missing_ok=True)
                raise AppError(502, "UPDATE_DOWNLOAD_FAILED", f"更新包下载中断：{type(exc).__name__}") from exc
            except OSError as exc:
                part_path.unlink(missing_ok=True)
                raise AppError(500, "UPDATE_WRITE_FAILED", f"更新包写入磁盘失败：{exc}") from exc

            yield {
                "type": "progress",
                "stage": "verifying",
                "downloadedBytes": downloaded,
                "totalBytes": total or downloaded,
                "percent": 99,
                "speedBytesPerSec": 0,
            }

            digest = hasher.hexdigest().lower()
            if asset.sha256 and digest != asset.sha256:
                part_path.unlink(missing_ok=True)
                raise AppError(
                    502,
                    "UPDATE_CHECKSUM_MISMATCH",
                    "更新包 SHA-256 完整性校验未通过，已自动丢弃损坏文件，请重试",
                )

            os.replace(part_path, final_path)
            self._save_staged_meta(info.latest_version, asset, final_path, digest)
            # 刷新缓存状态使 staged_ready = True
            self._cached_result = None

            yield {
                "type": "progress",
                "stage": "ready",
                "downloadedBytes": downloaded,
                "totalBytes": total or downloaded,
                "percent": 100,
                "speedBytesPerSec": 0,
            }
            yield {
                "type": "done",
                "data": {
                    "version": info.latest_version,
                    "filePath": str(final_path),
                    "sha256": digest,
                },
            }

    @staticmethod
    def _compute_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                buf = fh.read(_CHUNK_SIZE)
                if not buf:
                    break
                h.update(buf)
        return h.hexdigest().lower()

    def _save_staged_meta(self, version: str, asset: UpdateAssetInfo, file_path: Path, sha256: str) -> None:
        self.updates_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": version,
            "assetName": asset.name,
            "filePath": str(file_path),
            "sha256": sha256,
            "expectedSha256": asset.sha256,
            "platform": self.platform_name,
            "arch": self.arch_name,
        }
        self._staged_meta_path().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    async def apply_staged_update(self) -> UpdateApplyResult:
        async with self._apply_lock:
            if self._apply_scheduled:
                staged_meta = self._read_staged_meta() or {}
                return UpdateApplyResult(
                    scheduled=True,
                    mode="auto-replace",
                    version=str(staged_meta.get("version") or ""),
                    download_path=str(staged_meta.get("filePath") or ""),
                    message="更新脚本已在执行中，软件即将自动退出并重启。",
                )

            meta = self._read_staged_meta()
            if not meta:
                raise AppError(400, "UPDATE_NOT_DOWNLOADED", "请先下载新版本安装包")

            file_path = Path(str(meta.get("filePath") or ""))
            if not file_path.is_file():
                raise AppError(400, "UPDATE_FILE_MISSING", "已下载的更新包不存在，请重新下载")

            expected_sha = str(meta.get("expectedSha256") or meta.get("sha256") or "").lower().strip()
            actual_sha = await asyncio.to_thread(self._compute_sha256, file_path)
            if expected_sha and actual_sha != expected_sha:
                file_path.unlink(missing_ok=True)
                raise AppError(502, "UPDATE_CHECKSUM_MISMATCH", "安装前二次校验失败，更新包已损坏，请重新下载")

            version = str(meta.get("version") or "")
            if not self.is_frozen:
                return UpdateApplyResult(
                    scheduled=False,
                    mode="dev-manual",
                    version=version,
                    download_path=str(file_path),
                    message="当前为源码开发运行模式，已将校验通过的新版安装包保存在本地目录，请手动安装或打包测试。",
                )

            self.logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.logs_dir / "updater.log"

            if self.platform_name == "win32":
                install_dir = self.current_executable.parent
                exe_name = self.current_executable.name
                script_path = file_path.parent / "apply_update.ps1"
                script_body = build_windows_update_script(
                    old_pid=os.getpid(),
                    zip_path=file_path,
                    install_dir=install_dir,
                    exe_name=exe_name,
                    log_path=log_path,
                    version=version,
                    staged_meta_path=self._staged_meta_path(),
                )
                script_path.write_text(script_body, encoding="utf-8-sig")

                _launch_windows_update_script(
                    script_path,
                    require_elevation=not _can_write_directory(install_dir),
                )
                self._apply_scheduled = True

                return UpdateApplyResult(
                    scheduled=True,
                    mode="auto-replace",
                    version=version,
                    download_path=str(file_path),
                    message="更新脚本已就绪，软件即将自动退出、替换新版并重启。",
                )

            if self.platform_name == "darwin":
                target_app = _resolve_macos_app_bundle(self.current_executable)
                script_path = file_path.parent / "apply_update.sh"
                script_body = build_macos_update_script(
                    old_pid=os.getpid(),
                    dmg_path=file_path,
                    target_app=target_app,
                    log_path=log_path,
                    staged_meta_path=self._staged_meta_path(),
                    expected_version=version,
                )
                script_path.write_text(script_body, encoding="utf-8", newline="\n")
                os.chmod(script_path, 0o755)
                subprocess.Popen(
                    ["/bin/sh", str(script_path)],
                    start_new_session=True,
                    close_fds=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._apply_scheduled = True
                return UpdateApplyResult(
                    scheduled=True,
                    mode="auto-replace",
                    version=version,
                    download_path=str(file_path),
                    message="更新脚本已就绪，应用即将自动退出、替换新版 .app 并重新启动。",
                )

            return UpdateApplyResult(
                scheduled=False,
                mode="dev-manual",
                version=version,
                download_path=str(file_path),
                message="当前系统暂不支持自动替换，已为您下载好最新安装包。",
            )
