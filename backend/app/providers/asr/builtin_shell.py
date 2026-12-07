"""本地离线多引擎语音识别适配器（sherpa-onnx：SenseVoice / Qwen3-ASR / Fun-ASR-Nano / FireRedASR2-CTC）。

将连续的 16kHz / 16-bit signed LE / mono PCM 音频流切分为带前导预缓冲的自然语句：
- `send_audio()` 永不阻塞等待 CPU 推理，杜绝因解码耗时触发 `ASR_BACKPRESSURE`；
- 若用户下载了 `silero-vad`，优先使用 Silero 神经网络断点检测，显著降低吞首字与噪声误触发；
- 若开启说话人分离且已下载 `speaker-3dspeaker`，自动对每段 final 提取 3D-Speaker 声纹并做在线聚类；
- 支持运行时通过 `update_hotwords()` 动态注入前文课堂术语，直接偏置 `Qwen3-ASR` / `Fun-ASR-Nano` 解码。
"""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Sequence
import logging
from pathlib import Path
import time

try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None

from ...errors import AppError
from ...services.audio import WAV_HEADER
from ...services.builtin_asr import (
    DEFAULT_MODEL_ID,
    BuiltinAsrRuntime,
    LocalSpeakerTracker,
    active_builtin_asr_runtime,
    pcm16le_to_floats,
)
from .base import ASRStreamAdapter, BYTES_PER_MS, Recognition, Transcript, pcm_has_speech

logger = logging.getLogger(__name__)

_PRE_ROLL_CHUNKS = 15           # 15 * 20ms = 300ms 前导缓冲，避免吃掉首字
_MIN_SPEECH_MS = 280            # 忽略极短瞬态噪声
_ENDPOINT_SILENCE_MS = 720      # 句末静音判定阈值
_SOFT_MAX_UTTERANCE_MS = 8_000  # 8 秒以上遇短停顿（>= 240ms）即断句
_SOFT_SILENCE_MS = 240
_HARD_MAX_UTTERANCE_MS = 12_000
_PARTIAL_MIN_AUDIO_MS = 700
_PARTIAL_INTERVAL_WALL_S = 0.95
_SAMPLES_PER_MS = 16
_VAD_WINDOW_SIZE = 512          # Silero VAD 标准 16kHz 推理窗口（512 采样点 = 32ms）


def _to_float_list(floats) -> list[float]:
    if not len(floats):
        return []
    return floats.tolist() if hasattr(floats, "tolist") else list(floats)


def _drain_vad_into(
    vad,
    out: list[tuple[bytes | None, object | None, int, int]],
) -> int:
    """从 VoiceActivityDetector 弹出已完成语音段并写入 out，返回追加段数。"""
    added = 0
    while not vad.empty():
        seg = vad.front
        raw_samples = seg.samples
        samples = raw_samples.tolist() if hasattr(raw_samples, "tolist") else list(raw_samples)
        start_sample = int(getattr(seg, "start", 0))
        vad.pop()
        if len(samples) >= _SAMPLES_PER_MS * _MIN_SPEECH_MS:
            start_ms = max(0, start_sample // _SAMPLES_PER_MS)
            end_ms = start_ms + (len(samples) // _SAMPLES_PER_MS)
            out.append((None, samples, start_ms, end_ms))
            added += 1
    return added


def _segment_pcm_energy(pcm: bytes) -> list[tuple[bytes | None, object | None, int, int]]:
    """无队列上限的能量门限切句（20ms 步进），供离线批量导入及 VAD 兜底使用。"""
    segments: list[tuple[bytes | None, object | None, int, int]] = []
    pre_roll: deque[bytes] = deque(maxlen=_PRE_ROLL_CHUNKS)
    speech_buf = bytearray()
    in_speech = False
    cursor_ms = 0
    segment_start_ms = 0
    speech_ms = 0
    silence_ms = 0
    step = BYTES_PER_MS * 20
    full_frames = len(pcm) // step
    usable = full_frames * step

    if _np is not None and full_frames > 0:
        frame_samples = _SAMPLES_PER_MS * 20
        arr = _np.frombuffer(pcm, dtype="<i2", count=full_frames * frame_samples).reshape(
            full_frames, frame_samples
        )
        voice_flags: list[bool] = (
            _np.abs(arr.astype(_np.int32)).sum(axis=1) >= frame_samples * 150
        ).tolist()
    else:
        voice_flags = [pcm_has_speech(pcm[pos : pos + step]) for pos in range(0, usable, step)]

    for frame_idx, has_voice in enumerate(voice_flags):
        pos = frame_idx * step
        chunk = pcm[pos : pos + step]
        chunk_ms = 20
        if not in_speech:
            if has_voice:
                in_speech = True
                pre_bytes = b"".join(pre_roll)
                pre_roll.clear()
                pre_ms = len(pre_bytes) // BYTES_PER_MS
                segment_start_ms = max(0, cursor_ms - pre_ms)
                speech_buf.clear()
                speech_buf.extend(pre_bytes)
                speech_buf.extend(chunk)
                speech_ms = chunk_ms
                silence_ms = 0
            else:
                pre_roll.append(chunk)
            cursor_ms += chunk_ms
            continue

        speech_buf.extend(chunk)
        cursor_ms += chunk_ms
        if has_voice:
            speech_ms += chunk_ms
            silence_ms = 0
        else:
            silence_ms += chunk_ms

        utterance_ms = len(speech_buf) // BYTES_PER_MS
        should_finalize = (
            silence_ms >= _ENDPOINT_SILENCE_MS
            or utterance_ms >= _HARD_MAX_UTTERANCE_MS
            or (utterance_ms >= _SOFT_MAX_UTTERANCE_MS and silence_ms >= _SOFT_SILENCE_MS)
        )
        if should_finalize:
            end_ms = max(segment_start_ms, cursor_ms - min(silence_ms, _ENDPOINT_SILENCE_MS))
            if speech_ms >= _MIN_SPEECH_MS and speech_buf:
                segments.append((bytes(speech_buf), None, segment_start_ms, end_ms))
            speech_buf.clear()
            in_speech = False
            speech_ms = 0
            silence_ms = 0

    if usable < len(pcm):
        chunk = pcm[usable:]
        chunk_ms = max(1, len(chunk) // BYTES_PER_MS)
        has_voice = pcm_has_speech(chunk)
        if not in_speech:
            if has_voice:
                in_speech = True
                pre_bytes = b"".join(pre_roll)
                pre_roll.clear()
                pre_ms = len(pre_bytes) // BYTES_PER_MS
                segment_start_ms = max(0, cursor_ms - pre_ms)
                speech_buf.clear()
                speech_buf.extend(pre_bytes)
                speech_buf.extend(chunk)
                speech_ms = chunk_ms
                silence_ms = 0
            else:
                pre_roll.append(chunk)
        else:
            speech_buf.extend(chunk)
            if has_voice:
                speech_ms += chunk_ms
                silence_ms = 0
            else:
                silence_ms += chunk_ms
        cursor_ms += chunk_ms

    if in_speech and speech_buf and speech_ms >= _MIN_SPEECH_MS:
        end_ms = max(segment_start_ms, cursor_ms - min(silence_ms, _ENDPOINT_SILENCE_MS))
        segments.append((bytes(speech_buf), None, segment_start_ms, end_ms))
    return segments


def segment_pcm_for_batch(
    pcm: bytes,
    runtime: BuiltinAsrRuntime,
) -> list[tuple[bytes | None, object | None, int, int]]:
    """
    为本地离线音频导入执行无阻塞整段预切分（供 `asyncio.to_thread` 调用）：
    - 若已下载 Silero VAD，按标准 512-sample 窗口喂入并在每个窗口后即时排空结果，不设队列上限、不丢句；
    - 否则或异常时自动降级为无上限能量门限切句。
    """
    if not pcm:
        return []
    create_vad = getattr(runtime, "create_vad", None)
    if callable(create_vad):
        try:
            vad = create_vad(16000)
        except Exception as exc:
            logger.warning("Failed initializing Silero VAD for batch import, falling back to energy threshold: %s", exc)
            vad = None
        if vad is not None:
            try:
                floats = pcm16le_to_floats(pcm)
                total_samples = len(floats)
                vad_segments: list[tuple[bytes | None, object | None, int, int]] = []
                pos = 0
                while pos + _VAD_WINDOW_SIZE <= total_samples:
                    vad.accept_waveform(floats[pos:pos + _VAD_WINDOW_SIZE])
                    _drain_vad_into(vad, vad_segments)
                    pos += _VAD_WINDOW_SIZE
                if pos < total_samples:
                    tail = _to_float_list(floats[pos:])
                    if len(tail) < _VAD_WINDOW_SIZE:
                        tail.extend([0.0] * (_VAD_WINDOW_SIZE - len(tail)))
                    vad.accept_waveform(tail)
                    _drain_vad_into(vad, vad_segments)
                vad.flush()
                _drain_vad_into(vad, vad_segments)
                if vad_segments:
                    return vad_segments
            except Exception as exc:
                logger.warning("Silero VAD batch segmentation failed, falling back to energy threshold: %s", exc)
    return _segment_pcm_energy(pcm)


def _drain_vad_ranges_into(vad, out: list[tuple[int, int]]) -> int:
    """从 VoiceActivityDetector 弹出已完成语音段，仅记录 (start_ms, end_ms) 起止时间戳并立刻释放采样内存。"""
    added = 0
    while not vad.empty():
        seg = vad.front
        samples = seg.samples
        sample_count = len(samples)
        start_sample = int(getattr(seg, "start", 0))
        vad.pop()
        if sample_count >= _SAMPLES_PER_MS * _MIN_SPEECH_MS:
            start_ms = max(0, start_sample // _SAMPLES_PER_MS)
            end_ms = start_ms + (sample_count // _SAMPLES_PER_MS)
            out.append((start_ms, end_ms))
            added += 1
    return added


def _segment_wav_archive_energy(archive_path: Path, on_progress=None) -> list[tuple[int, int]]:
    """流式遍历磁盘 WAV Archive，按能量门限生成 (start_ms, end_ms) 分段列表（恒定低内存）。"""
    segments: list[tuple[int, int]] = []
    step = BYTES_PER_MS * 20
    in_speech = False
    cursor_ms = 0
    segment_start_ms = 0
    pre_ms_avail = 0
    speech_ms = 0
    silence_ms = 0
    pre_max_ms = _PRE_ROLL_CHUNKS * 20
    total_pcm = max(1, archive_path.stat().st_size - WAV_HEADER.size)
    scanned_bytes = 0
    last_cb_bytes = 0

    frame_samples = _SAMPLES_PER_MS * 20
    with archive_path.open("rb") as fh:
        fh.seek(WAV_HEADER.size)
        carry = b""
        while True:
            block = fh.read(320_000)
            if not block:
                break
            scanned_bytes += len(block)
            buf = carry + block if carry else block
            n_frames = len(buf) // step
            usable = n_frames * step
            carry = buf[usable:]
            if n_frames > 0:
                if _np is not None:
                    arr = _np.frombuffer(buf, dtype="<i2", count=n_frames * frame_samples).reshape(
                        n_frames, frame_samples
                    )
                    voice_flags: list[bool] = (
                        _np.abs(arr.astype(_np.int32)).sum(axis=1) >= frame_samples * 150
                    ).tolist()
                else:
                    voice_flags = [
                        pcm_has_speech(buf[pos : pos + step]) for pos in range(0, usable, step)
                    ]
                chunk_ms = 20
                for has_voice in voice_flags:
                    if not in_speech:
                        if has_voice:
                            in_speech = True
                            segment_start_ms = max(0, cursor_ms - min(pre_max_ms, pre_ms_avail))
                            speech_ms = chunk_ms
                            silence_ms = 0
                            pre_ms_avail = 0
                        else:
                            pre_ms_avail = min(pre_max_ms, pre_ms_avail + chunk_ms)
                        cursor_ms += chunk_ms
                        continue

                    cursor_ms += chunk_ms
                    if has_voice:
                        speech_ms += chunk_ms
                        silence_ms = 0
                    else:
                        silence_ms += chunk_ms

                    utterance_ms = max(0, cursor_ms - segment_start_ms)
                    should_finalize = (
                        silence_ms >= _ENDPOINT_SILENCE_MS
                        or utterance_ms >= _HARD_MAX_UTTERANCE_MS
                        or (utterance_ms >= _SOFT_MAX_UTTERANCE_MS and silence_ms >= _SOFT_SILENCE_MS)
                    )
                    if should_finalize:
                        end_ms = max(segment_start_ms, cursor_ms - min(silence_ms, _ENDPOINT_SILENCE_MS))
                        if speech_ms >= _MIN_SPEECH_MS and end_ms > segment_start_ms:
                            segments.append((segment_start_ms, end_ms))
                        in_speech = False
                        speech_ms = 0
                        silence_ms = 0
            if on_progress is not None and (scanned_bytes - last_cb_bytes >= 1_600_000 or scanned_bytes >= total_pcm):
                last_cb_bytes = scanned_bytes
                on_progress(min(scanned_bytes, total_pcm), total_pcm)
        if len(carry) >= 2:
            tail = carry[: len(carry) & ~1]
            chunk_ms = max(1, len(tail) // BYTES_PER_MS)
            has_voice = pcm_has_speech(tail)
            if not in_speech and has_voice:
                in_speech = True
                segment_start_ms = max(0, cursor_ms - min(pre_max_ms, pre_ms_avail))
                speech_ms = chunk_ms
                silence_ms = 0
            elif in_speech:
                if has_voice:
                    speech_ms += chunk_ms
                    silence_ms = 0
                else:
                    silence_ms += chunk_ms
            cursor_ms += chunk_ms

    if in_speech and speech_ms >= _MIN_SPEECH_MS:
        end_ms = max(segment_start_ms, cursor_ms - min(silence_ms, _ENDPOINT_SILENCE_MS))
        if end_ms > segment_start_ms:
            segments.append((segment_start_ms, end_ms))
    return segments


def segment_wav_archive_for_batch(
    archive_path: Path,
    runtime: BuiltinAsrRuntime,
    on_progress=None,
) -> tuple[bool, list[tuple[int, int]]]:
    """
    流式遍历磁盘 16kHz WAV Archive，仅返回 (used_vad, [(start_ms, end_ms), ...])，
    避免将数小时整段音频 float 列表缓存在内存中。
    """
    if not archive_path.is_file() or archive_path.stat().st_size <= WAV_HEADER.size:
        return False, []

    total_pcm = max(1, archive_path.stat().st_size - WAV_HEADER.size)
    scanned_bytes = 0
    last_cb_bytes = 0

    create_vad = getattr(runtime, "create_vad", None)
    if callable(create_vad):
        try:
            vad = create_vad(16000)
        except Exception as exc:
            logger.warning(
                "Failed initializing Silero VAD for batch archive import, falling back to energy threshold: %s",
                exc,
            )
            vad = None
        if vad is not None:
            try:
                vad_ranges: list[tuple[int, int]] = []
                tail_arr = None
                tail_floats: list[float] = []
                read_bytes = 320_000  # 10s @ 16kHz int16 mono
                with archive_path.open("rb") as fh:
                    fh.seek(WAV_HEADER.size)
                    carry = b""
                    while True:
                        block = fh.read(read_bytes)
                        if not block:
                            break
                        scanned_bytes += len(block)
                        buf = carry + block if carry else block
                        usable = len(buf) & ~1
                        carry = buf[usable:]
                        if not usable:
                            continue
                        floats = pcm16le_to_floats(buf[:usable])
                        if _np is not None and isinstance(floats, _np.ndarray):
                            combined_arr = (
                                _np.concatenate((tail_arr, floats))
                                if (tail_arr is not None and tail_arr.size > 0)
                                else floats
                            )
                            total_len = int(combined_arr.size)
                            pos = 0
                            while pos + _VAD_WINDOW_SIZE <= total_len:
                                vad.accept_waveform(combined_arr[pos : pos + _VAD_WINDOW_SIZE])
                                _drain_vad_ranges_into(vad, vad_ranges)
                                pos += _VAD_WINDOW_SIZE
                            tail_arr = combined_arr[pos:].copy() if pos < total_len else None
                        else:
                            float_list = _to_float_list(floats)
                            if tail_floats:
                                tail_floats.extend(float_list)
                                combined = tail_floats
                            else:
                                combined = float_list
                            total_len = len(combined)
                            pos = 0
                            while pos + _VAD_WINDOW_SIZE <= total_len:
                                vad.accept_waveform(combined[pos : pos + _VAD_WINDOW_SIZE])
                                _drain_vad_ranges_into(vad, vad_ranges)
                                pos += _VAD_WINDOW_SIZE
                            tail_floats = list(combined[pos:]) if pos < total_len else []
                        if on_progress is not None and (
                            scanned_bytes - last_cb_bytes >= 1_600_000 or scanned_bytes >= total_pcm
                        ):
                            last_cb_bytes = scanned_bytes
                            on_progress(min(scanned_bytes, total_pcm), total_pcm)

                if tail_arr is not None and tail_arr.size > 0 and _np is not None:
                    if tail_arr.size < _VAD_WINDOW_SIZE:
                        tail_arr = _np.pad(
                            tail_arr, (0, _VAD_WINDOW_SIZE - tail_arr.size), mode="constant"
                        )
                    vad.accept_waveform(tail_arr[:_VAD_WINDOW_SIZE])
                    _drain_vad_ranges_into(vad, vad_ranges)
                elif tail_floats:
                    if len(tail_floats) < _VAD_WINDOW_SIZE:
                        tail_floats.extend([0.0] * (_VAD_WINDOW_SIZE - len(tail_floats)))
                    vad.accept_waveform(tail_floats[:_VAD_WINDOW_SIZE])
                    _drain_vad_ranges_into(vad, vad_ranges)
                vad.flush()
                _drain_vad_ranges_into(vad, vad_ranges)
                if vad_ranges:
                    return True, vad_ranges
            except Exception as exc:
                logger.warning(
                    "Silero VAD batch archive segmentation failed, falling back to energy threshold: %s",
                    exc,
                )

    return False, _segment_wav_archive_energy(archive_path, on_progress=on_progress)


class BuiltinFreeAsrAdapter(ASRStreamAdapter):
    supports_diarization = False

    def __init__(
        self,
        options: Recognition,
        runtime: BuiltinAsrRuntime | None = None,
        *,
        model_id: str = DEFAULT_MODEL_ID,
    ):
        self.options = options
        self.model_id = model_id or DEFAULT_MODEL_ID
        self._runtime = runtime
        self._hotwords: tuple[str, ...] = tuple(options.hotwords or ())
        self._queue: asyncio.Queue[Transcript | BaseException | None] = asyncio.Queue()
        self._final_jobs: deque[tuple[bytes | None, object | None, int, int]] = deque(maxlen=24)
        self._pending_partial: tuple[bytes, int, int] | None = None
        self._work_event = asyncio.Event()
        self._worker_task: asyncio.Task | None = None
        self._eof = False

        self._vad = None
        self._vad_tail: list[float] = []
        self._speaker_tracker: LocalSpeakerTracker | None = None
        self.supports_diarization = False

        self._pre_roll: deque[bytes] = deque(maxlen=_PRE_ROLL_CHUNKS)
        self._speech_buf = bytearray()
        self._in_speech = False
        self._cursor_ms = 0
        self._segment_start_ms = 0
        self._speech_ms = 0
        self._silence_ms = 0
        self._last_partial_wall = 0.0
        self._last_partial_text = ""
        self._closed = False
        self._started = False

    def update_hotwords(self, hotwords: Sequence[str]) -> None:
        self._hotwords = tuple(dict.fromkeys(str(w).strip() for w in hotwords if str(w).strip()))

    def _resolve_runtime(self) -> BuiltinAsrRuntime:
        runtime = self._runtime or active_builtin_asr_runtime()
        if runtime is None:
            raise AppError(
                503,
                "ASR_DEPENDENCY_UNAVAILABLE",
                "本地语音识别运行时未初始化",
            )
        return runtime

    async def start(self):
        runtime = self._resolve_runtime()
        if self.model_id == DEFAULT_MODEL_ID:
            runtime.require()
            await asyncio.to_thread(runtime.get_recognizer, self.options.language)
        else:
            runtime.require(self.model_id)
            await asyncio.to_thread(runtime.get_recognizer, self.options.language, model_id=self.model_id)
        create_vad = getattr(runtime, "create_vad", None)
        if callable(create_vad):
            try:
                self._vad = await asyncio.to_thread(create_vad, 16000)
            except Exception as exc:
                logger.warning("Failed initializing Silero VAD, falling back to energy threshold: %s", exc)
                self._vad = None
        if self.options.diarization:
            create_tracker = getattr(runtime, "create_speaker_tracker", None)
            if callable(create_tracker):
                try:
                    self._speaker_tracker = await asyncio.to_thread(
                        create_tracker, self.options.speaker_mode
                    )
                    self.supports_diarization = self._speaker_tracker is not None
                except Exception as exc:
                    logger.warning("Failed initializing local speaker tracker: %s", exc)
                    self._speaker_tracker = None
                    self.supports_diarization = False
        self._started = True
        self._eof = False
        self._last_partial_wall = time.monotonic()
        self._worker_task = asyncio.create_task(self._decode_worker())

    async def _decode_worker(self):
        runtime = self._resolve_runtime()
        try:
            while not self._closed:
                if self._final_jobs:
                    pcm_payload, float_payload, start_ms, end_ms = self._final_jobs.popleft()
                    try:
                        hotwords_snapshot = self._hotwords
                        if pcm_payload is not None:
                            if self.model_id == DEFAULT_MODEL_ID and not hotwords_snapshot:
                                text = await asyncio.to_thread(
                                    runtime.decode_pcm, pcm_payload, self.options.language
                                )
                            else:
                                text = await asyncio.to_thread(
                                    runtime.decode_pcm,
                                    pcm_payload,
                                    self.options.language,
                                    model_id=self.model_id,
                                    hotwords=hotwords_snapshot,
                                )
                        else:
                            text = await asyncio.to_thread(
                                runtime.decode_floats,
                                float_payload,
                                self.options.language,
                                model_id=self.model_id,
                                hotwords=hotwords_snapshot,
                            )
                        speaker: str | None = None
                        if text and self._speaker_tracker is not None:
                            samples = (
                                float_payload
                                if float_payload is not None
                                else pcm16le_to_floats(pcm_payload or b"")
                            )
                            try:
                                speaker = await asyncio.to_thread(
                                    self._speaker_tracker.identify, samples, 16000
                                )
                            except Exception as exc:
                                logger.debug("Local speaker identification failed: %s", exc)
                    except Exception as exc:
                        logger.warning("Local ASR final decode error (%s): %s", self.model_id, exc)
                        await self._queue.put(
                            AppError(500, "ASR_LOCAL_DECODE_FAILED", "本地语音识别推理异常，请重试")
                        )
                        return
                    if text and not self._closed:
                        await self._queue.put(
                            Transcript(
                                text=text,
                                final=True,
                                speaker=speaker,
                                start_ms=start_ms,
                                end_ms=end_ms,
                            )
                        )
                    continue

                if self._pending_partial is not None and not self._eof:
                    snapshot, start_ms, end_ms = self._pending_partial
                    self._pending_partial = None
                    try:
                        hotwords_snapshot = self._hotwords
                        if self.model_id == DEFAULT_MODEL_ID and not hotwords_snapshot:
                            text = await asyncio.to_thread(
                                runtime.decode_pcm, snapshot, self.options.language
                            )
                        else:
                            text = await asyncio.to_thread(
                                runtime.decode_pcm,
                                snapshot,
                                self.options.language,
                                model_id=self.model_id,
                                hotwords=hotwords_snapshot,
                            )
                    except Exception as exc:
                        logger.warning("Local ASR partial decode error (%s): %s", self.model_id, exc)
                        continue
                    # 若解码期间已有新的 final 入队，则放弃过期 partial
                    if (
                        text
                        and text != self._last_partial_text
                        and not self._closed
                        and not self._final_jobs
                        and not self._eof
                    ):
                        self._last_partial_text = text
                        await self._queue.put(
                            Transcript(text=text, final=False, start_ms=start_ms, end_ms=end_ms)
                        )
                    continue

                if self._eof:
                    return

                self._work_event.clear()
                if not self._final_jobs and self._pending_partial is None and not self._eof:
                    await self._work_event.wait()
        finally:
            await self._queue.put(None)

    def _drain_vad_segments(self) -> bool:
        if self._vad is None:
            return False
        drained: list[tuple[bytes | None, object | None, int, int]] = []
        added = _drain_vad_into(self._vad, drained)
        if added <= 0:
            return False
        self._final_jobs.extend(drained)
        self._pending_partial = None
        self._speech_buf.clear()
        self._speech_ms = 0
        self._last_partial_text = ""
        self._work_event.set()
        return True

    async def send_audio(self, pcm: bytes):
        if self._closed or not pcm:
            return
        chunk_ms = max(1, len(pcm) // BYTES_PER_MS)

        if self._vad is not None:
            self._vad_tail.extend(_to_float_list(pcm16le_to_floats(pcm)))
            emitted = False
            while len(self._vad_tail) >= _VAD_WINDOW_SIZE:
                window = self._vad_tail[:_VAD_WINDOW_SIZE]
                del self._vad_tail[:_VAD_WINDOW_SIZE]
                self._vad.accept_waveform(window)
                if self._drain_vad_segments():
                    emitted = True
            self._cursor_ms += chunk_ms
            if self._vad.is_speech_detected():
                if not self._in_speech:
                    self._in_speech = True
                    self._segment_start_ms = max(0, self._cursor_ms - chunk_ms)
                    self._speech_buf.clear()
                    self._speech_ms = 0
                    self._last_partial_text = ""
                    self._last_partial_wall = time.monotonic()
                self._speech_buf.extend(pcm)
                self._speech_ms += chunk_ms
                now = time.monotonic()
                if (
                    self._speech_ms >= _PARTIAL_MIN_AUDIO_MS
                    and not self._final_jobs
                    and not emitted
                    and (now - self._last_partial_wall) >= _PARTIAL_INTERVAL_WALL_S
                ):
                    self._last_partial_wall = now
                    self._pending_partial = (bytes(self._speech_buf), self._segment_start_ms, self._cursor_ms)
                    self._work_event.set()
            else:
                if self._in_speech and not emitted:
                    self._in_speech = False
                    self._speech_buf.clear()
                    self._speech_ms = 0
            return

        has_voice = pcm_has_speech(pcm)
        if not self._in_speech:
            if has_voice:
                self._in_speech = True
                pre_bytes = b"".join(self._pre_roll)
                self._pre_roll.clear()
                pre_ms = len(pre_bytes) // BYTES_PER_MS
                self._segment_start_ms = max(0, self._cursor_ms - pre_ms)
                self._speech_buf.clear()
                self._speech_buf.extend(pre_bytes)
                self._speech_buf.extend(pcm)
                self._speech_ms = chunk_ms
                self._silence_ms = 0
                self._last_partial_text = ""
                self._last_partial_wall = time.monotonic()
            else:
                self._pre_roll.append(pcm)
            self._cursor_ms += chunk_ms
            return

        self._speech_buf.extend(pcm)
        self._cursor_ms += chunk_ms
        if has_voice:
            self._speech_ms += chunk_ms
            self._silence_ms = 0
        else:
            self._silence_ms += chunk_ms

        utterance_ms = len(self._speech_buf) // BYTES_PER_MS
        should_finalize = (
            self._silence_ms >= _ENDPOINT_SILENCE_MS
            or utterance_ms >= _HARD_MAX_UTTERANCE_MS
            or (utterance_ms >= _SOFT_MAX_UTTERANCE_MS and self._silence_ms >= _SOFT_SILENCE_MS)
        )

        if should_finalize:
            self._enqueue_final()
            return

        now = time.monotonic()
        if (
            self._speech_ms >= _PARTIAL_MIN_AUDIO_MS
            and not self._final_jobs
            and (now - self._last_partial_wall) >= _PARTIAL_INTERVAL_WALL_S
        ):
            self._last_partial_wall = now
            self._pending_partial = (bytes(self._speech_buf), self._segment_start_ms, self._cursor_ms)
            self._work_event.set()

    def _enqueue_final(self):
        if not self._speech_buf:
            self._reset_segment()
            return
        speech_ms = self._speech_ms
        start_ms = self._segment_start_ms
        end_ms = max(start_ms, self._cursor_ms - min(self._silence_ms, _ENDPOINT_SILENCE_MS))
        pcm_payload = bytes(self._speech_buf)
        self._reset_segment()

        if speech_ms < _MIN_SPEECH_MS:
            return
        self._pending_partial = None
        self._final_jobs.append((pcm_payload, None, start_ms, end_ms))
        self._work_event.set()

    def _reset_segment(self):
        self._speech_buf.clear()
        self._in_speech = False
        self._speech_ms = 0
        self._silence_ms = 0
        self._last_partial_text = ""

    async def finish(self):
        if self._closed:
            return
        if self._vad is not None:
            try:
                if self._vad_tail:
                    if len(self._vad_tail) < _VAD_WINDOW_SIZE:
                        self._vad_tail.extend([0.0] * (_VAD_WINDOW_SIZE - len(self._vad_tail)))
                    self._vad.accept_waveform(self._vad_tail[:_VAD_WINDOW_SIZE])
                    self._vad_tail.clear()
                self._vad.flush()
                self._drain_vad_segments()
            except Exception as exc:
                logger.debug("VAD flush failed: %s", exc)
        elif self._in_speech and self._speech_buf:
            self._enqueue_final()
        self._pending_partial = None
        self._eof = True
        self._work_event.set()
        if self._worker_task is not None:
            await self._worker_task
        else:
            await self._queue.put(None)

    async def results(self) -> AsyncIterator[Transcript]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._eof = True
        self._reset_segment()
        self._pre_roll.clear()
        self._final_jobs.clear()
        self._pending_partial = None
        self._vad = None
        self._vad_tail.clear()
        self._speaker_tracker = None
        self._work_event.set()
        if self._worker_task is not None:
            if not self._worker_task.done():
                self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None
        await self._queue.put(None)
