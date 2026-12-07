"""课堂完整音频导出、GTCRN 神经语音降噪与前端渲染媒体分片暂存服务。"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time
from urllib.parse import quote

import httpx

from ..errors import AppError
from ..providers.asr.base import BYTES_PER_MS, SAMPLE_RATE
from .audio import AudioStorage, WAV_HEADER, wav_header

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
    """纯 numpy 80Hz 高通滤波 + 噪声门限谱减 + 柔和平滑（无神经网络模型时的零依赖离线兜底）。"""
    import numpy as np

    samples = np.frombuffer(pcm_int16_bytes, dtype="<i2").astype(np.float32) / 32768.0
    if samples.size == 0:
        return b""

    # 1. 一阶 IIR 高通滤波（~80 Hz），消除空调低频隆隆声与直流偏移
    rc = 1.0 / (2.0 * np.pi * 80.0)
    dt = 1.0 / float(max(8000, sample_rate))
    alpha = rc / (rc + dt)
    hp = np.empty_like(samples)
    prev_y = 0.0
    prev_x = float(samples[0])
    hp[0] = 0.0
    # 按短块递推并保持低内存开销
    for idx in range(1, samples.size):
        x = float(samples[idx])
        prev_y = alpha * (prev_y + x - prev_x)
        prev_x = x
        hp[idx] = prev_y

    # 2. 短时傅里叶变换（512 点 Hann 窗，50% 重叠）估算底层平稳噪声谱
    win_len = 512
    hop = 256
    if hp.size < win_len:
        peak = float(np.max(np.abs(hp))) or 1.0
        out = np.clip(hp * min(1.5, 0.92 / peak), -1.0, 1.0)
        return (out * 32767.0).astype("<i2").tobytes()

    pad_tail = (hop - (hp.size - win_len) % hop) % hop
    padded = np.pad(hp, (0, pad_tail), mode="constant")
    window = np.hanning(win_len).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(padded, win_len)[::hop]
    spectra = np.fft.rfft(frames * window, axis=1)
    mag = np.abs(spectra)
    phase = np.angle(spectra)

    # 使用每频带 20% 分位数作为平稳背景噪声基线，避免损伤突发人声
    noise_floor = np.percentile(mag, 20, axis=0, keepdims=True) * 1.35
    gain = np.maximum(0.14, 1.0 - noise_floor / np.maximum(mag, 1e-6))
    # 轻微频率平滑减少音乐噪声
    if gain.shape[1] >= 3:
        gain[:, 1:-1] = 0.25 * gain[:, :-2] + 0.5 * gain[:, 1:-1] + 0.25 * gain[:, 2:]

    cleaned_frames = np.fft.irfft(mag * gain * np.exp(1j * phase), n=win_len, axis=1) * window
    out_buf = np.zeros(padded.size, dtype=np.float32)
    norm_buf = np.zeros(padded.size, dtype=np.float32)
    win_sq = window * window
    for i in range(cleaned_frames.shape[0]):
        start = i * hop
        out_buf[start : start + win_len] += cleaned_frames[i]
        norm_buf[start : start + win_len] += win_sq
    out = out_buf[: hp.size] / np.maximum(norm_buf[: hp.size], 1e-6)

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

    def append_upload_chunk(self, job_id: str, chunk: bytes) -> int:
        file_path, _filename, _mime = self.get_job_file(job_id)
        current_size = file_path.stat().st_size
        if current_size + len(chunk) > MAX_UPLOAD_JOB_BYTES:
            raise AppError(413, "EXPORT_FILE_TOO_LARGE", "单次导出媒体文件不能超过 2 GB")
        if chunk:
            with file_path.open("ab") as fh:
                fh.write(chunk)
        return current_size + len(chunk)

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

    def _get_gtcrn_denoiser(self, model_path: Path):
        import sherpa_onnx  # type: ignore

        with self._denoiser_lock:
            if self._denoiser_instance is not None:
                return self._denoiser_instance
            num_threads = min(4, max(1, (os.cpu_count() or 2) // 2 or 1))
            cfg = sherpa_onnx.OfflineSpeechDenoiserConfig(
                model=sherpa_onnx.OfflineSpeechDenoiserModelConfig(
                    gtcrn=sherpa_onnx.OfflineSpeechDenoiserGtcrnModelConfig(model=str(model_path)),
                    num_threads=num_threads,
                    debug=False,
                    provider="cpu",
                )
            )
            denoiser = sherpa_onnx.OfflineSpeechDenoiser(cfg)
            self._denoiser_instance = denoiser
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

    async def prepare_audio_export_stream(
        self,
        session_id: str,
        audio_storage: AudioStorage,
        *,
        denoise: bool,
        client: httpx.AsyncClient,
        suggested_title: str = "",
    ) -> AsyncIterator[dict]:
        self._cleanup_stale_exports()
        src_path = audio_storage.path(session_id)
        if not src_path.is_file():
            raise AppError(404, "AUDIO_NOT_FOUND", "该课堂暂无已保存的本地录音文件")
        file_size = src_path.stat().st_size
        pcm_total_bytes = max(0, file_size - WAV_HEADER.size) & ~1
        if pcm_total_bytes <= 0:
            raise AppError(404, "AUDIO_NOT_FOUND", "该课堂录音文件尚未写入有效音频采样")

        duration_ms = pcm_total_bytes // BYTES_PER_MS
        job_id = secrets.token_hex(12)
        stem = _safe_filename(suggested_title or "课堂录音", "课堂录音")
        if stem.lower().endswith(".wav"):
            stem = stem[:-4]
        suffix_tag = "-降噪版" if denoise else "-完整原声"
        out_filename = f"{stem}{suffix_tag}.wav"
        dest_path = self.exports_dir / f"{job_id}.wav"

        yield {
            "type": "progress",
            "stage": "preparing",
            "percent": 4,
            "message": "正在读取课堂完整录音...",
        }

        if not denoise:
            # 直接写出带标准 RIFF 头的完整无损 WAV
            copied = 0
            with src_path.open("rb") as src, dest_path.open("wb") as dst:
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
                    filename=out_filename,
                    mime_type="audio/wav",
                    file_path=dest_path,
                )
            )
            yield {
                "type": "done",
                "data": {
                    "jobId": job_id,
                    "filename": out_filename,
                    "sizeBytes": dest_path.stat().st_size,
                    "durationMs": duration_ms,
                    "denoised": False,
                    "engine": "raw",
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
                denoiser = await asyncio.to_thread(self._get_gtcrn_denoiser, model_path)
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

        try:
            with src_path.open("rb") as src, dest_path.open("wb") as dst:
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
                    pct = min(97, 16 + int(processed_src_bytes * 81 / max(1, pcm_total_bytes)))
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
            dest_path.unlink(missing_ok=True)
            raise

        self._save_job_meta(
            ExportJobMeta(
                job_id=job_id,
                filename=out_filename,
                mime_type="audio/wav",
                file_path=dest_path,
            )
        )
        yield {
            "type": "done",
            "data": {
                "jobId": job_id,
                "filename": out_filename,
                "sizeBytes": dest_path.stat().st_size,
                "durationMs": max(duration_ms, written_pcm_bytes // BYTES_PER_MS),
                "denoised": True,
                "engine": engine,
                "downloadUrl": f"/api/v1/media-exports/{job_id}/download",
            },
        }
