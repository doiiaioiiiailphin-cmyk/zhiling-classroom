# 知聆课堂 Windows 桌面应用构建脚本（Edge WebView2 无边框圆角原生方案）
# 用法：powershell -ExecutionPolicy Bypass -File scripts/build_windows.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

python -B -c "import sys, sysconfig; raise SystemExit(not (sys.implementation.name == 'cpython' and (3, 11) <= sys.version_info[:2] <= (3, 14) and not sysconfig.get_config_var('Py_GIL_DISABLED')))"
if ($LASTEXITCODE -ne 0) {
    throw "打包需要常规 CPython 3.11 至 3.14"
}

Write-Host "[1/4] 生成多尺寸高清透明应用图标 (assets/zhiling.ico)..." -ForegroundColor Cyan
python -X utf8 "$Root\scripts\generate_icon.py"
if ($LASTEXITCODE -ne 0) {
    throw "应用图标生成失败"
}

Write-Host "[2/4] 构建前端生产静态资源 (dist/)..." -ForegroundColor Cyan
$env:VITE_USE_MOCK = "false"
$env:VITE_API_BASE_URL = "/api/v1"
npm run build
if ($LASTEXITCODE -ne 0) {
    throw "前端构建失败"
}

Write-Host "[3/4] 准备 Windows 桌面包依赖（含 CUDA + DirectML 通用 GPU 版推理引擎）..." -ForegroundColor Cyan
$BaseReqs = Get-Content "$Root\backend\requirements-runtime.txt" | Where-Object {
    $_ -and ($_ -notmatch '^\s*#') -and ($_ -notmatch '^\s*sherpa-onnx\b') -and ($_ -notmatch '^\s*onnxruntime\b')
}
python -m pip install @BaseReqs pywebview pyinstaller
if ($LASTEXITCODE -ne 0) {
    throw "依赖安装失败"
}
python -c "import onnxruntime as ort; raise SystemExit(0 if 'DmlExecutionProvider' in ort.get_available_providers() else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "正在安装 Windows 通用 DirectML GPU 运行时 (兼容 AMD / Intel / NVIDIA)..." -ForegroundColor Yellow
    python -m pip uninstall -y onnxruntime onnxruntime-gpu
    python -m pip install --no-cache-dir onnxruntime-directml
    if ($LASTEXITCODE -ne 0) {
        throw "Windows DirectML 运行时安装失败"
    }
}
python -c "import pathlib, sherpa_onnx; p = pathlib.Path(sherpa_onnx.__file__).parent; raise SystemExit(0 if any(p.rglob('onnxruntime_providers_cuda.dll')) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "正在安装 Windows CUDA 12 版 sherpa-onnx..." -ForegroundColor Yellow
    python -m pip uninstall -y sherpa-onnx sherpa-onnx-core
    $PyTag = python -c "import sys; print(f'cp{sys.version_info[0]}{sys.version_info[1]}')"
    $CudaWheelUrl = "https://hf-mirror.com/csukuangfj2/sherpa-onnx-wheels/resolve/main/cuda/2.0.1/sherpa_onnx-2.0.1%2Bcuda12.cudnn9-$PyTag-$PyTag-win_amd64.whl"
    python -m pip install --no-cache-dir "$CudaWheelUrl"
    if ($LASTEXITCODE -ne 0) {
        python -m pip install --no-cache-dir "sherpa-onnx==2.0.1+cuda12.cudnn9" --no-index -f https://k2-fsa.github.io/sherpa/onnx/cuda.html
        if ($LASTEXITCODE -ne 0) {
            throw "Windows CUDA 版 sherpa-onnx 安装失败"
        }
    }
}

Write-Host "[4/4] 使用 PyInstaller 构建 Windows 独立桌面客户端 (release/ZhilingClassroom)..." -ForegroundColor Cyan
if (Test-Path "$Root\release\ZhilingClassroom") {
    Remove-Item -Recurse -Force "$Root\release\ZhilingClassroom"
}

python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --name "ZhilingClassroom" `
    --icon "$Root\assets\zhiling.ico" `
    --distpath "$Root\release" `
    --workpath "$Root\build\pyinstaller" `
    --specpath "$Root\build\pyinstaller" `
    --paths "$Root\backend" `
    --add-data "$Root\dist;dist" `
    --add-data "$Root\assets\zhiling.ico;assets" `
    --hidden-import "greenlet" `
    --hidden-import "aiosqlite" `
    --hidden-import "sqlalchemy.dialects.sqlite.aiosqlite" `
    --hidden-import "uvicorn.logging" `
    --hidden-import "uvicorn.loops.auto" `
    --hidden-import "uvicorn.loops.asyncio" `
    --hidden-import "uvicorn.protocols.http.auto" `
    --hidden-import "uvicorn.protocols.http.h11_impl" `
    --hidden-import "uvicorn.protocols.websockets.auto" `
    --hidden-import "uvicorn.protocols.websockets.websockets_impl" `
    --hidden-import "uvicorn.lifespan.on" `
    --hidden-import "websockets.legacy" `
    --hidden-import "websockets.legacy.server" `
    --hidden-import "websockets.legacy.client" `
    --collect-all "sherpa_onnx" `
    --collect-all "onnxruntime" `
    --collect-data "certifi" `
    --collect-data "tzdata" `
    --collect-data "webview" `
    --collect-binaries "webview" `
    --collect-all "pythonnet" `
    --collect-all "clr_loader" `
    --exclude-module "pygame" `
    --exclude-module "matplotlib" `
    --exclude-module "scipy" `
    --exclude-module "pandas" `
    --exclude-module "torch" `
    --exclude-module "tensorflow" `
    --exclude-module "tkinter" `
    --exclude-module "PyQt5" `
    --exclude-module "PyQt6" `
    --exclude-module "PySide2" `
    --exclude-module "PySide6" `
    --exclude-module "wx" `
    --exclude-module "IPython" `
    --exclude-module "pytest" `
    "$Root\backend\desktop_shell.py"

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 打包失败"
}

Write-Host "[5/6] 封装 Windows 便携热更新压缩包 (release/ZhilingClassroom-Windows-x86_64.zip)..." -ForegroundColor Cyan
$AppVersion = (Get-Content "$Root\package.json" -Raw | ConvertFrom-Json).version
$WinZip = "$Root\release\ZhilingClassroom-Windows-x86_64.zip"
if (Test-Path $WinZip) {
    Remove-Item -Force $WinZip
}
Compress-Archive -Path "$Root\release\ZhilingClassroom\*" -DestinationPath $WinZip -CompressionLevel Optimal

Write-Host "[6/6] 构建 Windows 图形化安装程序 (release/ZhilingClassroom-Setup-$AppVersion-x86_64.exe)..." -ForegroundColor Cyan
$Makensis = Get-Command makensis.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
if (-not $Makensis) {
    $DefaultNsis = "C:\Program Files (x86)\NSIS\makensis.exe"
    if (Test-Path $DefaultNsis) {
        $Makensis = $DefaultNsis
    }
}
$SetupExe = "$Root\release\ZhilingClassroom-Setup-$AppVersion-x86_64.exe"
if ($Makensis) {
    if (Test-Path $SetupExe) {
        Remove-Item -Force $SetupExe
    }
    & $Makensis `
        /INPUTCHARSET UTF8 `
        "/DAPP_VERSION=$AppVersion" `
        "/DSOURCE_DIR=$Root\release\ZhilingClassroom" `
        "/DOUT_FILE=$SetupExe" `
        "/DICON_FILE=$Root\assets\zhiling.ico" `
        "$Root\scripts\installer_windows.nsi"
    if ($LASTEXITCODE -ne 0) {
        throw "NSIS 安装程序构建失败"
    }
    Write-Host "Windows 安装程序：$SetupExe" -ForegroundColor Green
} else {
    Write-Warning "未检测到 NSIS (makensis.exe)，已跳过图形化安装程序构建。"
}

Write-Host "打包完成！可执行文件：$Root\release\ZhilingClassroom\ZhilingClassroom.exe" -ForegroundColor Green
Write-Host "热更新压缩包：$WinZip" -ForegroundColor Green
