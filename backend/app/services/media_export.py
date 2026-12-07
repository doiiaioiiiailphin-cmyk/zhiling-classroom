"""课堂完整音频导出、GTCRN 神经语音降噪与前端渲染媒体分片暂存服务。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import threading
import time
from typing import Literal
from urllib.parse import quote

import httpx

from ..errors import AppError
from ..providers.asr.base import BYTES_PER_MS, SAMPLE_RATE
from .audio import AudioStorage, WAV_HEADER, _resolve_ffmpeg_executable, wav_header

logger = logging.getLogger(__name__)

GTCRN_MODEL_FILENAME = "gtcrn_simple.onnx"
GTCRN_EXPECTED_BYTES = 535_638
GTCRN_MIRRORS: tuple[str, ...] = (
    "https://www.modelscope.cn/models/zyaztec/sherpa-onnx-gtcrn-simple/resolve/master/gtcrn_simple.onnx",
    "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/speech-enhancement-models/gtcrn_simple.onnx",
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speech-enhancement-models/gtcrn_simple.onnx",
)

SAFE_JOB_ID_RE = re.compile(r"^[a-f0-9]{16,32}$")
EXPORT_TTL_SECONDS = 2 * 3600
MAX_UPLOAD_JOB_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
IO_CHUNK_BYTES = 524_288


@dataclass(frozen=True)
class ExportJobMeta:
    job_id: str
    filename: str
    mime_type: str
    file_path: Path


def _safe_filename(name: str, fallback: str = "课堂导出.bin") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "").strip())
    cleaned = re.sub(r"\.\.+", "_", cleaned).strip("._ ")
    return cleaned[:120] or fallback


def _content_disposition(filename: str) -> str:
    ext = Path(filename).suffix or ".bin"
    ascii_fallback = f"export{ext}"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def spectral_denoise_int16_pcm(pcm_int16_bytes: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """向量化 numpy 80Hz 高通滤波 + 噪声门限谱减 + 柔和平滑（无神经网络模型时的离线兜底）。"""
    import numpy as np

    samples = np.frombuffer(pcm_int16_bytes, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size == 0:
        return b""

    # 1. 去直流并计算 80 Hz 一阶高通频率响应，消除空调低频隆隆声与直流偏移
    hp = samples - np.float32(np.mean(samples, dtype=np.float64))
    sr = float(max(8000, sample_rate))
    win_len = 512
    hop = 256
    if hp.size < win_len:
        freqs = np.fft.rfftfreq(hp.size, d=1.0 / sr).astype(np.float32)
        hp_resp = (freqs / np.sqrt(freqs * freqs + np.float32(80.0 * 80.0))).astype(np.float32)
        hp = np.fft.irfft(np.fft.rfft(hp) * hp_resp, n=hp.size).astype(np.float32)
        peak = float(np.max(np.abs(hp))) or 1.0
        out = np.clip(hp * min(1.5, 0.92 / peak), -1.0, 1.0)
        return (out * 32767.0).astype("<i2").tobytes()

    # 2. 短时傅里叶变换（512 点 Hann 窗，50% 重叠），两端补足一个 hop 消除边界窗衰落放大
    pad_left = hop
    min_total = hp.size + pad_left + hop
    rem = (min_total - win_len) % hop
    pad_right = hop + ((hop - rem) % hop)
    padded = np.pad(hp, (pad_left, pad_right), mode="reflect" if hp.size > hop else "constant")
    window = np.hanning(win_len).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(padded, win_len)[::hop]
    spectra = np.fft.rfft(frames * window, axis=1)
    mag = np.abs(spectra)

    # 使用每频带 20% 分位数作为平稳背景噪声基线，避免损伤突发人声
    noise_floor = np.percentile(mag, 20, axis=0, keepdims=True) * 1.35
    gain = np.maximum(0.14, 1.0 - noise_floor / np.maximum(mag, 1e-6)).astype(np.float32)
    # 轻微频率平滑减少音乐噪声
    if gain.shape[1] >= 3:
        gain[:, 1:-1] = 0.25 * gain[:, :-2] + 0.5 * gain[:, 1:-1] + 0.25 * gain[:, 2:]

    freqs = np.fft.rfftfreq(win_len, d=1.0 / sr).astype(np.float32)
    hp_resp = (freqs / np.sqrt(freqs * freqs + np.float32(80.0 * 80.0))).astype(np.float32)
    gain *= hp_resp[None, :]

    cleaned_frames = np.fft.irfft(spectra * gain, n=win_len, axis=1).astype(np.float32) * window
    out_buf = np.zeros(padded.size, dtype=np.float32)
    norm_buf = np.zeros(padded.size, dtype=np.float32)
    win_sq = window * window
    even = cleaned_frames[0::2]
    even_end = even.shape[0] * win_len
    out_buf[:even_end] += even.reshape(-1)
    norm_buf[:even_end] += np.tile(win_sq, even.shape[0])
    odd = cleaned_frames[1::2]
    if odd.shape[0] > 0:
        odd_end = hop + odd.shape[0] * win_len
        out_buf[hop:odd_end] += odd.reshape(-1)
        norm_buf[hop:odd_end] += np.tile(win_sq, odd.shape[0])
    out = out_buf[pad_left : pad_left + hp.size] / np.maximum(norm_buf[pad_left : pad_left + hp.size], 1e-6)

    # 3. 轻度 RMS 响度归一化，确保人声清晰不过载
    rms = float(np.sqrt(np.mean(out * out)))
    if rms > 1e-4:
        target_rms = 0.14
        gain_rms = min(2.4, max(0.7, target_rms / rms))
        out = out * gain_rms
    peak = float(np.max(np.abs(out)))
    if peak > 0.96:
        out = out * (0.96 / peak)
    return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


class MediaExportService:
    """负责课堂录音原声/降噪导出以及桌面端大模型视频的本地分片暂存。"""

    def __init__(self, data_root: Path):
        self.data_root = Path(data_root).resolve()
        self.exports_dir = self.data_root / "exports"
        self.denoiser_dir = self.data_root / "addons" / "speech-denoiser"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self.denoiser_dir.mkdir(parents=True, exist_ok=True)
        self._download_lock = asyncio.Lock()
        self._denoiser_lock = threading.Lock()
        self._denoiser_instance = None
        self._denoiser_prefer_gpu: bool | None = None

    @property
    def gtcrn_model_path(self) -> Path:
        return self.denoiser_dir / GTCRN_MODEL_FILENAME

    def _cleanup_stale_exports(self) -> None:
        cutoff = time.time() - EXPORT_TTL_SECONDS
        try:
            for item in self.exports_dir.iterdir():
                try:
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def _meta_path(self, job_id: str) -> Path:
        if not SAFE_JOB_ID_RE.fullmatch(job_id or ""):
            raise AppError(400, "INVALID_MEDIA_JOB", "无效的导出任务 ID")
        return self.exports_dir / f"{job_id}.json"

    def _save_job_meta(self, meta: ExportJobMeta) -> None:
        payload = {
            "jobId": meta.job_id,
            "filename": meta.filename,
            "mimeType": meta.mime_type,
            "fileNameOnDisk": meta.file_path.name,
            "createdAt": time.time(),
        }
        self._meta_path(meta.job_id).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def get_job_file(self, job_id: str) -> tuple[Path, str, str]:
        meta_path = self._meta_path(job_id)
        if not meta_path.is_file():
            raise AppError(404, "MEDIA_JOB_NOT_FOUND", "导出文件已过期或不存在，请重新生成")
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AppError(404, "MEDIA_JOB_NOT_FOUND", "导出文件元数据损坏") from exc
        disk_name = Path(str(data.get("fileNameOnDisk") or "")).name
        file_path = (self.exports_dir / disk_name).resolve()
        if not disk_name or not file_path.is_relative_to(self.exports_dir) or not file_path.is_file():
            raise AppError(404, "MEDIA_JOB_NOT_FOUND", "导出文件不存在，请重新生成")
        filename = _safe_filename(str(data.get("filename") or disk_name), disk_name)
        mime_type = str(data.get("mimeType") or "application/octet-stream")
        return file_path, filename, mime_type

    def init_upload_job(self, filename: str, mime_type: str = "application/octet-stream") -> dict:
        self._cleanup_stale_exports()
        job_id = secrets.token_hex(12)
        safe_name = _safe_filename(filename, "课堂导出.mp4")
        ext = Path(safe_name).suffix.lower()
        if ext not in {".mp4", ".webm", ".mp3", ".m4a", ".wav"}:
            ext = ".mp4"
            safe_name = f"{safe_name}.mp4"
        file_path = self.exports_dir / f"{job_id}{ext}"
        file_path.write_bytes(b"")
        self._save_job_meta(
            ExportJobMeta(
                job_id=job_id,
                filename=safe_name,
                mime_type=mime_type or "application/octet-stream",
                file_path=file_path,
            )
        )
        return {"jobId": job_id, "filename": safe_name, "mimeType": mime_type}

    def append_upload_chunk(self, job_id: str, chunk: bytes, *, offset: int | None = None) -> int:
        file_path, _filename, _mime = self.get_job_file(job_id)
        current_size = file_path.stat().st_size
        if offset is None:
            if current_size + len(chunk) > MAX_UPLOAD_JOB_BYTES:
                raise AppError(413, "EXPORT_FILE_TOO_LARGE", "单次导出媒体文件不能超过 2 GB")
            if chunk:
                with file_path.open("ab") as fh:
                    fh.write(chunk)
            return current_size + len(chunk)

        if offset < 0 or offset + len(chunk) > MAX_UPLOAD_JOB_BYTES:
            raise AppError(413, "EXPORT_FILE_TOO_LARGE", "写入偏移越界或单次导出媒体文件超过 2 GB")
        if chunk:
            with file_path.open("r+b") as fh:
                fh.seek(offset)
                fh.write(chunk)
        return file_path.stat().st_size

    def delete_job(self, job_id: str) -> None:
        meta_path = self._meta_path(job_id)
        if meta_path.is_file():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                disk_name = Path(str(data.get("fileNameOnDisk") or "")).name
                if disk_name:
                    candidate = (self.exports_dir / disk_name).resolve()
                    if candidate.is_relative_to(self.exports_dir):
                        candidate.unlink(missing_ok=True)
            except Exception:
                pass
            meta_path.unlink(missing_ok=True)

    async def _ensure_gtcrn_model(self, client: httpx.AsyncClient) -> Path | None:
        target = self.gtcrn_model_path
        if target.is_file() and target.stat().st_size > 100_000:
            return target
        async with self._download_lock:
            if target.is_file() and target.stat().st_size > 100_000:
                return target
            part = target.with_suffix(".onnx.part")
            for url in GTCRN_MIRRORS:
                part.unlink(missing_ok=True)
                try:
                    timeout = httpx.Timeout(connect=12.0, read=25.0, write=15.0, pool=15.0)
                    got = 0
                    async with client.stream("GET", url, follow_redirects=True, timeout=timeout) as resp:
                        resp.raise_for_status()
                        with part.open("wb") as fh:
                            async for chunk in resp.aiter_bytes(65_536):
                                if chunk:
                                    fh.write(chunk)
                                    got += len(chunk)
                    if got > 100_000:
                        part.replace(target)
                        logger.info("Downloaded GTCRN speech denoiser (%d bytes) from %s", got, url)
                        return target
                except Exception as exc:
                    logger.warning("GTCRN download failed from %s: %s", url, exc)
                    part.unlink(missing_ok=True)
        return None

    def _get_gtcrn_denoiser(self, model_path: Path, *, prefer_gpu: bool = True):
        import sherpa_onnx  # type: ignore

        with self._denoiser_lock:
            if self._denoiser_instance is not None and self._denoiser_prefer_gpu == prefer_gpu:
                return self._denoiser_instance
            num_threads = min(4, max(1, (os.cpu_count() or 2) // 2 or 1))
            provider = "cpu"
            if prefer_gpu:
                from . import cuda_runtime

                if sys.platform == "win32":
                    asr_root = self.data_root / "addons" / "builtin-asr"
                    cuda_runtime.register_cuda_dll_dirs((asr_root,))
                    if cuda_runtime.is_cuda_runtime_ready((asr_root,)):
                        provider = "cuda"
                        num_threads = 2
                elif sys.platform == "darwin" and cuda_runtime.is_coreml_available():
                    provider = "coreml"
                    num_threads = 2
            try:
                cfg = sherpa_onnx.OfflineSpeechDenoiserConfig(
                    model=sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                        gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path)),
                        num_threads=num_threads,
                        debug=False,
                        provider=provider,
                    )
                )
                denoiser = sherpa_onnx.OfflineSpeechDenoiser(cfg)
            except Exception as exc:
                if provider != "cpu":
                    logger.warning("%s GTCRN denoiser init failed (%s); falling back to CPU", provider, exc)
                    cfg = sherpa_onnx.OfflineSpeechDenoiserConfig(
                        model=sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                            gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path)),
                            num_threads=min(4, max(1, (os.cpu_count() or 2) // 2 or 1)),
                            debug=False,
                            provider="cpu",
                        )
                    )
                    denoiser = sherpa_onnx.OfflineSpeechDenoiser(cfg)
                else:
                    raise
            self._denoiser_instance = denoiser
            self._denoiser_prefer_gpu = prefer_gpu
            return denoiser

    @staticmethod
    def _run_gtcrn_window(denoiser, pcm_int16_bytes: bytes) -> bytes:
        import numpy as np

        arr = np.frombuffer(pcm_int16_bytes, dtype="<i2").astype(np.float32) / 32768.0
        if arr.size == 0:
            return b""
        result = denoiser(arr, SAMPLE_RATE)
        out = np.asarray(getattr(result, "samples", arr), dtype=np.float32)
        out_rate = int(getattr(result, "sample_rate", SAMPLE_RATE) or SAMPLE_RATE)
        if out_rate != SAMPLE_RATE and out.size > 1:
            new_len = max(1, int(round(out.size * SAMPLE_RATE / out_rate)))
            x_old = np.linspace(0.0, 1.0, num=out.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
            out = np.interp(x_new, x_old, out).astype(np.float32)
        return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    @staticmethod
    def _encode_wav_to_mp3_lameenc(input_wav_path: Path, output_mp3_path: Path) -> None:
        import lameenc  # type: ignore

        encoder = lameenc.Encoder()
        encoder.set_bit_rate(128)
        encoder.set_in_sample_rate(SAMPLE_RATE)
        encoder.set_channels(1)
        encoder.set_quality(5)
        tmp_path = output_mp3_path.with_suffix(".mp3.part")
        try:
            with input_wav_path.open("rb") as src, tmp_path.open("wb") as dst:
                src.seek(WAV_HEADER.size)
                while True:
                    chunk = src.read(262_144)
                    if not chunk:
                        break
                    usable = len(chunk) & ~1
                    if usable > 0:
                        dst.write(encoder.encode(chunk[:usable]))
                dst.write(encoder.flush())
            os.replace(tmp_path, output_mp3_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    @staticmethod
    async def _run_ffmpeg_audio_encode(
        ffmpeg_bin: str,
        input_path: Path,
        output_path: Path,
        target_format: Literal["mp3", "m4a"],
        codec: str,
        duration_ms: int,
        *,
        pct_start: int,
        pct_end: int,
        message_prefix: str,
    ) -> AsyncIterator[dict]:
        extra_args = (
            ["-c:a", codec, "-b:a", "128k", "-ac", "1", "-ar", str(SAMPLE_RATE)]
            if target_format == "mp3"
            else [
                "-c:a",
                codec,
                "-b:a",
                "128k",
                "-ac",
                "1",
                "-ar",
                str(SAMPLE_RATE),
                "-movflags",
                "+faststart",
            ]
        )
        cmd = [
            ffmpeg_bin,
            "-y",
            "-nostdin",
            "-loglevel",
            "error",
            "-progress",
            "pipe:1",
            "-i",
            str(input_path),
            "-vn",
            *extra_args,
            str(output_path),
        ]
        popen_kwargs: dict = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = 0x08000000

        proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)
        started_at = time.monotonic()
        last_pct = -1
        last_emit = 0.0
        span = max(1, pct_end - pct_start)
        total_ms = max(1, duration_ms)
        out_ms = 0

        try:
            assert proc.stdout is not None
            while True:
                line_bytes = await proc.stdout.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="ignore").strip()
                if line.startswith("out_time_us="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit():
                        out_ms = max(out_ms, int(val) // 1000)
                elif line.startswith("out_time_ms="):
                    val = line.split("=", 1)[1].strip()
                    if val.isdigit():
                        # FFmpeg -progress historically writes microseconds to out_time_ms
                        parsed = int(val)
                        out_ms = max(out_ms, parsed // 1000 if parsed > total_ms * 2 else parsed)
                elif line == "progress=continue":
                    frac = min(0.99, out_ms / float(total_ms))
                    pct = min(pct_end, pct_start + int(frac * span))
                    now = time.monotonic()
                    elapsed = now - started_at
                    if pct > last_pct or (now - last_emit) >= 0.25:
                        last_pct = pct
                        last_emit = now
                        eta_s: int | None = None
                        if elapsed >= 0.5 and out_ms > 0 and out_ms < total_ms:
                            rate = out_ms / elapsed
                            if rate > 0:
                                eta_s = max(1, int(round((total_ms - out_ms) / rate)))
                        ev = {
                            "type": "progress",
                            "stage": "encoding",
                            "percent": pct,
                            "message": f"{message_prefix}（{pct}%）...",
                        }
                        if eta_s is not None:
                            ev["etaSeconds"] = eta_s
                        yield ev

            rc = await proc.wait()
            if rc != 0:
                err_bytes = await proc.stderr.read() if proc.stderr is not None else b""
                err_txt = err_bytes.decode("utf-8", errors="ignore").strip()
                raise RuntimeError(f"ffmpeg exited with {rc}: {err_txt[:300]}")
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            output_path.unlink(missing_ok=True)
            raise

    async def mux_video_with_audio_stream(
        self,
        *,
        video_job_id: str,
        audio_job_id: str,
        filename: str = "课堂视频.mp4",
        duration_ms: int = 0,
    ) -> AsyncIterator[dict]:
        """使用原生 FFmpeg 将纯视频流与音频流无重编码视频轨合并为 faststart MP4。"""
        video_path, _vid_name, _vid_mime = self.get_job_file(video_job_id)
        audio_path, _aud_name, _aud_mime = self.get_job_file(audio_job_id)
        ffmpeg_bin = _resolve_ffmpeg_executable()
        if not ffmpeg_bin:
            raise AppError(400, "FFMPEG_REQUIRED", "未检测到 FFmpeg，无法在后端合成音视频")

        out_job_id = secrets.token_hex(12)
        safe_name = _safe_filename(filename, "课堂视频.mp4")
        if not safe_name.lower().endswith(".mp4"):
            safe_name = f"{Path(safe_name).stem or '课堂视频'}.mp4"
        out_path = self.exports_dir / f"{out_job_id}.mp4"
        codecs = ["aac_at", "aac"] if sys.platform == "darwin" else ["aac"]
        total_ms = max(1, duration_ms)

        yield {
            "type": "progress",
            "stage": "muxing",
            "percent": 5,
            "message": "正在使用 FFmpeg 快速封装音视频轨道...",
        }

        last_err: Exception | None = None
        for codec in codecs:
            out_path.unlink(missing_ok=True)
            cmd = [
                ffmpeg_bin,
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-progress",
                "pipe:1",
                "-i",
                str(video_path),
                "-i",
                str(audio_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                codec,
                "-b:a",
                "128k",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            popen_kwargs: dict = {
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = 0x08000000

            proc = await asyncio.create_subprocess_exec(*cmd, **popen_kwargs)
            started_at = time.monotonic()
            last_pct = 5
            last_emit = 0.0
            out_ms = 0
            try:
                assert proc.stdout is not None
                while True:
                    line_bytes = await proc.stdout.readline()
                    if not line_bytes:
                        break
                    line = line_bytes.decode("utf-8", errors="ignore").strip()
                    if line.startswith("out_time_us="):
                        val = line.split("=", 1)[1].strip()
                        if val.isdigit():
                            out_ms = max(out_ms, int(val) // 1000)
                    elif line.startswith("out_time_ms="):
                        val = line.split("=", 1)[1].strip()
                        if val.isdigit():
                            parsed = int(val)
                            out_ms = max(out_ms, parsed // 1000 if parsed > total_ms * 2 else parsed)
                    elif line == "progress=continue":
                        frac = min(0.99, out_ms / float(total_ms))
                        pct = min(98, 5 + int(frac * 93))
                        now = time.monotonic()
                        elapsed = now - started_at
                        if pct > last_pct or (now - last_emit) >= 0.25:
                            last_pct = pct
                            last_emit = now
                            eta_s: int | None = None
                            if elapsed >= 0.5 and out_ms > 0 and out_ms < total_ms:
                                rate = out_ms / elapsed
                                if rate > 0:
                                    eta_s = max(1, int(round((total_ms - out_ms) / rate)))
                            ev = {
                                "type": "progress",
                                "stage": "muxing",
                                "percent": pct,
                                "message": f"正在封装 MP4 音视频（{pct}%）...",
                            }
                            if eta_s is not None:
                                ev["etaSeconds"] = eta_s
                            yield ev
                rc = await proc.wait()
                if rc != 0:
                    err_bytes = await proc.stderr.read() if proc.stderr is not None else b""
                    raise RuntimeError(
                        f"ffmpeg video mux exited with {rc}: {err_bytes.decode('utf-8', errors='ignore')[:300]}"
                    )
                if out_path.is_file() and out_path.stat().st_size > 0:
                    last_err = None
                    break
            except BaseException as exc:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                out_path.unlink(missing_ok=True)
                if not isinstance(exc, Exception):
                    raise
                last_err = exc
                logger.warning("FFmpeg video+audio mux failed with %s: %s", codec, exc)

        if last_err is not None or not out_path.is_file() or out_path.stat().st_size <= 0:
            raise AppError(500, "VIDEO_MUX_FAILED", f"FFmpeg 合并音视频失败：{last_err or '输出为空'}")

        self._save_job_meta(
            ExportJobMeta(
                job_id=out_job_id,
                filename=safe_name,
                mime_type="video/mp4",
                file_path=out_path,
            )
        )
        yield {
            "type": "done",
            "data": {
                "jobId": out_job_id,
                "filename": safe_name,
                "sizeBytes": out_path.stat().st_size,
                "durationMs": duration_ms,
                "downloadUrl": f"/api/v1/media-exports/{out_job_id}/download",
            },
        }

    async def prepare_audio_export_stream(
        self,
        session_id: str,
        audio_storage: AudioStorage,
        *,
        denoise: bool,
        client: httpx.AsyncClient,
        suggested_title: str = "",
        output_format: str = "wav",
        prefer_gpu: bool = True,
    ) -> AsyncIterator[dict]:
        self._cleanup_stale_exports()
        src_path = audio_storage.path(session_id)
        if not src_path.is_file():
            raise AppError(404, "AUDIO_NOT_FOUND", "该课堂暂无已保存的本地录音文件")
        file_size = src_path.stat().st_size
        pcm_total_bytes = max(0, file_size - WAV_HEADER.size) & ~1
        if pcm_total_bytes <= 0:
            raise AppError(404, "AUDIO_NOT_FOUND", "该课堂录音文件尚未写入有效音频采样")

        req_fmt: Literal["wav", "mp3", "m4a"] = (
            output_format if output_format in ("wav", "mp3", "m4a") else "wav"  # type: ignore[assignment]
        )
        duration_ms = pcm_total_bytes // BYTES_PER_MS
        job_id = secrets.token_hex(12)
        stem = _safe_filename(suggested_title or "课堂录音", "课堂录音")
        if stem.lower().endswith(".wav"):
            stem = stem[:-4]
        suffix_tag = "-降噪版" if denoise else "-完整原声"
        wav_filename = f"{stem}{suffix_tag}.wav"
        dest_wav = self.exports_dir / f"{job_id}.wav"

        ffmpeg_bin = _resolve_ffmpeg_executable()
        has_ffmpeg = bool(ffmpeg_bin)
        has_lameenc = (
            req_fmt == "mp3"
            and not has_ffmpeg
            and importlib.util.find_spec("lameenc") is not None
        )
        can_native_encode = req_fmt in ("mp3", "m4a") and (has_ffmpeg or has_lameenc)

        async def _try_native_encode(
            source_wav: Path,
            *,
            pct_start: int,
            pct_end: int,
        ) -> AsyncIterator[tuple[dict | None, tuple[Path, str, str, str, str] | None]]:
            assert req_fmt in ("mp3", "m4a")
            dest_encoded = self.exports_dir / f"{job_id}.{req_fmt}"
            encoded_name = f"{stem}{suffix_tag}.{req_fmt}"
            mime_type = "audio/mpeg" if req_fmt == "mp3" else "audio/mp4"
            msg_prefix = "正在原生高速编码 MP3" if req_fmt == "mp3" else "正在原生高速编码 M4A"
            if ffmpeg_bin:
                codecs = (
                    ["libmp3lame"]
                    if req_fmt == "mp3"
                    else (["aac_at", "aac"] if sys.platform == "darwin" else ["aac"])
                )
                last_err: Exception | None = None
                for codec in codecs:
                    dest_encoded.unlink(missing_ok=True)
                    try:
                        async for ev in self._run_ffmpeg_audio_encode(
                            ffmpeg_bin,
                            source_wav,
                            dest_encoded,
                            req_fmt,
                            codec,
                            duration_ms,
                            pct_start=pct_start,
                            pct_end=pct_end,
                            message_prefix=msg_prefix,
                        ):
                            yield ev, None
                        if dest_encoded.is_file() and dest_encoded.stat().st_size > 0:
                            yield None, (dest_encoded, encoded_name, mime_type, req_fmt, f"ffmpeg-{codec}")
                            return
                    except Exception as exc:
                        last_err = exc
                        logger.warning("Native ffmpeg %s encoding failed: %s", codec, exc)
                if last_err is not None:
                    dest_encoded.unlink(missing_ok=True)
            if req_fmt == "mp3" and importlib.util.find_spec("lameenc") is not None:
                dest_encoded.unlink(missing_ok=True)
                yield (
                    {
                        "type": "progress",
                        "stage": "encoding",
                        "percent": pct_start,
                        "message": f"{msg_prefix}...",
                    },
                    None,
                )
                try:
                    await asyncio.to_thread(self._encode_wav_to_mp3_lameenc, source_wav, dest_encoded)
                    if dest_encoded.is_file() and dest_encoded.stat().st_size > 0:
                        yield None, (dest_encoded, encoded_name, mime_type, "mp3", "lameenc")
                        return
                except Exception as exc:
                    dest_encoded.unlink(missing_ok=True)
                    logger.warning("Native lameenc encoding failed: %s", exc)
            yield None, None

        yield {
            "type": "progress",
            "stage": "preparing",
            "percent": 4,
            "message": "正在读取课堂完整录音...",
        }

        if not denoise:
            if can_native_encode:
                yield {
                    "type": "progress",
                    "stage": "encoding",
                    "percent": 6,
                    "message": f"正在使用原生编码器导出 {req_fmt.upper()}...",
                }
                encoded_meta: tuple[Path, str, str, str, str] | None = None
                async for ev, meta in _try_native_encode(src_path, pct_start=8, pct_end=98):
                    if ev is not None:
                        yield ev
                    if meta is not None:
                        encoded_meta = meta
                if encoded_meta is not None:
                    out_path, out_name, out_mime, out_fmt, encoder_label = encoded_meta
                    self._save_job_meta(
                        ExportJobMeta(
                            job_id=job_id,
                            filename=out_name,
                            mime_type=out_mime,
                            file_path=out_path,
                        )
                    )
                    yield {
                        "type": "done",
                        "data": {
                            "jobId": job_id,
                            "filename": out_name,
                            "sizeBytes": out_path.stat().st_size,
                            "durationMs": duration_ms,
                            "denoised": False,
                            "engine": "raw",
                            "format": out_fmt,
                            "encoder": encoder_label,
                            "ffmpegAvailable": has_ffmpeg,
                            "downloadUrl": f"/api/v1/media-exports/{job_id}/download",
                        },
                    }
                    return

            # 直接写出带标准 RIFF 头的完整无损 WAV（或无原生编码器时兜底传给前端）
            copied = 0
            with src_path.open("rb") as src, dest_wav.open("wb") as dst:
                dst.write(wav_header(pcm_total_bytes))
                src.seek(WAV_HEADER.size)
                while copied < pcm_total_bytes:
                    to_read = min(IO_CHUNK_BYTES, pcm_total_bytes - copied)
                    chunk = src.read(to_read)
                    if not chunk:
                        break
                    dst.write(chunk)
                    copied += len(chunk)
                    pct = min(98, 5 + int(copied * 93 / max(1, pcm_total_bytes)))
                    yield {
                        "type": "progress",
                        "stage": "copying",
                        "percent": pct,
                        "message": "正在封装完整原声 WAV...",
                    }
            self._save_job_meta(
                ExportJobMeta(
                    job_id=job_id,
                    filename=wav_filename,
                    mime_type="audio/wav",
                    file_path=dest_wav,
                )
            )
            yield {
                "type": "done",
                "data": {
                    "jobId": job_id,
                    "filename": wav_filename,
                    "sizeBytes": dest_wav.stat().st_size,
                    "durationMs": duration_ms,
                    "denoised": False,
                    "engine": "raw",
                    "format": "wav",
                    "encoder": "wav",
                    "ffmpegAvailable": has_ffmpeg,
                    "downloadUrl": f"/api/v1/media-exports/{job_id}/download",
                },
            }
            return

        # 降噪模式：优先加载/拉取 GTCRN 神经语音降噪，否则离线自动切换 numpy 频谱降噪
        denoiser = None
        engine = "spectral-fallback"
        try:
            import sherpa_onnx  # type: ignore  # noqa: F401

            if not self.gtcrn_model_path.is_file():
                yield {
                    "type": "progress",
                    "stage": "downloading-denoiser",
                    "percent": 10,
                    "message": "正在从魔搭获取 GTCRN 神经语音降噪模型 (~523 KB)...",
                }
            model_path = await self._ensure_gtcrn_model(client)
            if model_path is not None:
                denoiser = await asyncio.to_thread(
                    self._get_gtcrn_denoiser, model_path, prefer_gpu=prefer_gpu
                )
                engine = "gtcrn"
        except Exception as exc:
            logger.info("GTCRN unavailable, falling back to spectral denoiser: %s", exc)
            denoiser = None
            engine = "spectral-fallback"

        yield {
            "type": "progress",
            "stage": "denoising",
            "percent": 16,
            "message": (
                "正在使用 GTCRN 神经网络降噪处理人声..."
                if engine == "gtcrn"
                else "正在执行离线频谱降噪处理..."
            ),
        }

        window_bytes = SAMPLE_RATE * 20 * 2  # 每批 20 秒 (16kHz 16-bit mono)
        overlap_samples = int(SAMPLE_RATE * 0.25)  # 0.25s 上下文重叠避免分块接缝咔哒声
        overlap_bytes = overlap_samples * 2

        processed_src_bytes = 0
        written_pcm_bytes = 0
        prev_tail_bytes = b""
        denoise_pct_end = 78 if can_native_encode else 97
        denoise_pct_span = denoise_pct_end - 16

        try:
            with src_path.open("rb") as src, dest_wav.open("wb") as dst:
                dst.write(wav_header(0))
                src.seek(WAV_HEADER.size)
                while processed_src_bytes < pcm_total_bytes:
                    to_read = min(window_bytes, pcm_total_bytes - processed_src_bytes)
                    raw_win = src.read(to_read)
                    if not raw_win:
                        break
                    is_last = processed_src_bytes + len(raw_win) >= pcm_total_bytes
                    feed = prev_tail_bytes + raw_win
                    if denoiser is not None:
                        cleaned_feed = await asyncio.to_thread(self._run_gtcrn_window, denoiser, feed)
                    else:
                        cleaned_feed = await asyncio.to_thread(spectral_denoise_int16_pcm, feed, SAMPLE_RATE)

                    if prev_tail_bytes:
                        skip = min(len(prev_tail_bytes), len(cleaned_feed))
                        emit_pcm = cleaned_feed[skip:]
                    else:
                        emit_pcm = cleaned_feed

                    dst.write(emit_pcm)
                    written_pcm_bytes += len(emit_pcm)
                    prev_tail_bytes = raw_win[-overlap_bytes:] if (not is_last and len(raw_win) > overlap_bytes) else b""

                    processed_src_bytes += len(raw_win)
                    pct = min(denoise_pct_end, 16 + int(processed_src_bytes * denoise_pct_span / max(1, pcm_total_bytes)))
                    yield {
                        "type": "progress",
                        "stage": "denoising",
                        "percent": pct,
                        "message": (
                            f"正在降噪人声（{pct}%）..."
                            if engine == "gtcrn"
                            else f"正在离线频谱降噪（{pct}%）..."
                        ),
                    }

                dst.seek(0)
                dst.write(wav_header(written_pcm_bytes))
        except Exception:
            dest_wav.unlink(missing_ok=True)
            raise

        final_duration_ms = max(duration_ms, written_pcm_bytes // BYTES_PER_MS)
        if can_native_encode:
            encoded_meta = None
            async for ev, meta in _try_native_encode(dest_wav, pct_start=80, pct_end=98):
                if ev is not None:
                    yield ev
                if meta is not None:
                    encoded_meta = meta
            if encoded_meta is not None:
                out_path, out_name, out_mime, out_fmt, encoder_label = encoded_meta
                dest_wav.unlink(missing_ok=True)
                self._save_job_meta(
                    ExportJobMeta(
                        job_id=job_id,
                        filename=out_name,
                        mime_type=out_mime,
                        file_path=out_path,
                    )
                )
                yield {
                    "type": "done",
                    "data": {
                        "jobId": job_id,
                        "filename": out_name,
                        "sizeBytes": out_path.stat().st_size,
                        "durationMs": final_duration_ms,
                        "denoised": True,
                        "engine": engine,
                        "format": out_fmt,
                        "encoder": encoder_label,
                        "ffmpegAvailable": has_ffmpeg,
                        "downloadUrl": f"/api/v1/media-exports/{job_id}/download",
                    },
                }
                return

        self._save_job_meta(
            ExportJobMeta(
                job_id=job_id,
                filename=wav_filename,
                mime_type="audio/wav",
                file_path=dest_wav,
            )
        )
        yield {
            "type": "done",
            "data": {
                "jobId": job_id,
                "filename": wav_filename,
                "sizeBytes": dest_wav.stat().st_size,
                "durationMs": final_duration_ms,
                "denoised": True,
                "engine": engine,
                "format": "wav",
                "encoder": "wav",
                "ffmpegAvailable": has_ffmpeg,
                "downloadUrl": f"/api/v1/media-exports/{job_id}/download",
            },
        }
