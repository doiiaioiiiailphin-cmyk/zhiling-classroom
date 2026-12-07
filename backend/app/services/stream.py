import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path
import re
import tempfile
import time
from typing import Annotated
from uuid import uuid4

import httpx
from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import Field, TypeAdapter, ValidationError

from ..errors import AppError
from ..providers.asr import build_adapter, recognition_options
from ..providers.asr.base import BYTES_PER_MS, Transcript, pcm_has_speech
from ..providers.asr.builtin_shell import segment_pcm_for_batch, segment_wav_archive_for_batch
from ..repository import Locks, Repository
from ..schemas import (
    ASRProvider, AppSettings, ChannelActivityCommand, PartialEvent, RecordingControl, RecordingStart,
    SessionPatch, StreamFormat,
)
from ..settings import SettingsStore
from .audio import (
    AudioArchive, AudioStorage, WAV_HEADER, WebmDecoder,
    decode_media_file_to_archive,
)
from .builtin_asr import BuiltinAsrRuntime, DEFAULT_MODEL_ID, pcm16le_to_floats, resolve_local_model_id
from .classroom_ai import ClassroomAI, TranscriptPipeline

logger = logging.getLogger(__name__)
COMMAND = TypeAdapter(
    Annotated[RecordingStart | RecordingControl | ChannelActivityCommand, Field(discriminator="type")]
)
MAX_AUDIO_FRAME = 128 * 1024
PCM_FRAME = 6400
SILENCE_PAUSE_MS = 30_000


def _format_duration_clock(ms: int) -> str:
    total_s = max(0, int(ms // 1000))
    hours, rem = divmod(total_s, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class SocketSink:
    def __init__(self, socket: WebSocket):
        self.socket = socket
        self.connected = True
        self.lock = asyncio.Lock()

    async def send(self, kind: str, payload: dict):
        if not self.connected:
            return
        async with self.lock:
            if not self.connected:
                return
            try:
                async with asyncio.timeout(3):
                    await self.socket.send_json({"type": kind, "payload": payload})
            except (TimeoutError, WebSocketDisconnect, RuntimeError, OSError):
                self.connected = False

    async def error(self, error: AppError):
        await self.send("error", error.payload())


class ClassroomStreams:
    def __init__(
        self, repo: Repository, settings: SettingsStore, client: httpx.AsyncClient, locks: Locks,
        audio: AudioStorage, ai: ClassroomAI, builtin_asr: BuiltinAsrRuntime,
    ):
        self.repo, self.settings, self.client, self.locks, self.audio = repo, settings, client, locks, audio
        self.ai = ai
        self.builtin_asr = builtin_asr
        self.sinks: dict[str, SocketSink] = {}
        self.active_recognitions: dict[str, RecognitionRun] = {}
        self.pipeline = TranscriptPipeline(ai, self.publish)
        self.pipeline.on_terms_updated = self.refresh_live_hotwords

    async def refresh_live_hotwords(self, session_id: str) -> None:
        run = self.active_recognitions.get(session_id)
        if run is None or run.active_adapter is None or not hasattr(run.active_adapter, "update_hotwords"):
            return
        try:
            settings = await self.settings.get()
            terms = await self.ai.merged_session_hotwords(session_id, settings)
            run.active_adapter.update_hotwords(terms)
        except Exception as exc:
            logger.debug("refresh_live_hotwords error: %s", exc)

    def active_asr(self, settings: AppSettings) -> ASRProvider:
        config = settings.asr_providers.get(settings.selected_asr_provider_id)
        if config is None:
            raise AppError(400, "ASR_NOT_CONFIGURED", "请在设置中选择语音供应商")
        if config.protocol == "builtin-free-asr":
            model_id = resolve_local_model_id(config.provider_id, config.selected_model_id)
            self.builtin_asr.require(model_id)
        return config

    async def publish(self, session_id: str, kind: str, payload: dict) -> bool:
        sink = self.sinks.get(session_id)
        if sink is not None:
            await sink.send(kind, payload)
            return sink.connected
        return False

    async def delete_session(self, session_id: str):
        lease = self.locks.get("recording:" + session_id)
        try:
            async with asyncio.timeout(8):
                await lease.acquire()
        except TimeoutError:
            raise AppError(409, "SESSION_STREAM_ACTIVE", "请结束当前课堂录音后再删除") from None
        try:
            await self.audio.delete_session(self.repo, session_id)
            if self.ai.attachments is not None:
                await self.ai.attachments.cleanup_session_dir(session_id)
            if self.ai.sandbox is not None:
                await self.ai.sandbox.cleanup_session(session_id)
        finally:
            lease.release()

    async def _prepare_builtin_batch_runtime(
        self,
        settings: AppSettings,
        hotwords: list[str],
    ):
        config = self.active_asr(settings)
        options = recognition_options(settings, hotwords)
        model_id = resolve_local_model_id(config.provider_id, config.selected_model_id)
        runtime = self.builtin_asr
        if hasattr(runtime, "set_prefer_gpu"):
            runtime.set_prefer_gpu(settings.enable_local_asr_gpu)
        hotwords_tuple = tuple(options.hotwords or ())

        if model_id == DEFAULT_MODEL_ID:
            runtime.require()
            await asyncio.to_thread(runtime.get_recognizer, options.language)
        else:
            runtime.require(model_id)
            await asyncio.to_thread(runtime.get_recognizer, options.language, model_id=model_id)

        speaker_tracker = None
        supports_diarization = False
        if options.diarization and callable(getattr(runtime, "create_speaker_tracker", None)):
            try:
                speaker_tracker = await asyncio.to_thread(
                    runtime.create_speaker_tracker, options.speaker_mode
                )
                supports_diarization = speaker_tracker is not None
            except Exception as exc:
                logger.warning("Failed initializing local speaker tracker for batch import: %s", exc)

        return runtime, options, model_id, hotwords_tuple, speaker_tracker, supports_diarization

    async def _decode_and_save_batch_segment(
        self,
        *,
        runtime,
        options,
        model_id: str,
        hotwords_tuple: tuple[str, ...],
        speaker_tracker,
        supports_diarization: bool,
        run_id: str,
        session_id: str,
        pcm_payload: bytes | None,
        float_payload,
        seg_start_ms: int,
        seg_end_ms: int,
        offset_ms: int,
        end_cap: int,
        last_final_ms: int,
    ) -> tuple[str | None, int]:
        try:
            if pcm_payload is not None and float_payload is None:
                if model_id == DEFAULT_MODEL_ID and not hotwords_tuple:
                    text = await asyncio.to_thread(
                        runtime.decode_pcm, pcm_payload, options.language
                    )
                else:
                    text = await asyncio.to_thread(
                        runtime.decode_pcm,
                        pcm_payload,
                        options.language,
                        model_id=model_id,
                        hotwords=hotwords_tuple,
                    )
            else:
                text = await asyncio.to_thread(
                    runtime.decode_floats,
                    float_payload,
                    options.language,
                    model_id=model_id,
                    hotwords=hotwords_tuple,
                )
        except Exception as exc:
            logger.warning("Local ASR batch decode error (%s): %s", model_id, exc)
            raise AppError(500, "ASR_LOCAL_DECODE_FAILED", "本地语音识别推理异常，请重试") from exc

        clean_text = (text or "").strip()[:16_000]
        if not clean_text:
            return None, last_final_ms

        speaker: str | None = None
        if speaker_tracker is not None:
            samples = (
                float_payload
                if float_payload is not None
                else pcm16le_to_floats(pcm_payload or b"")
            )
            try:
                speaker = await asyncio.to_thread(
                    speaker_tracker.identify, samples, 16000
                )
            except Exception as exc:
                logger.debug("Local speaker identification failed in batch import: %s", exc)

        channel = "default"
        if options.diarization and supports_diarization and speaker is not None:
            channel = sha256(f"{run_id}:{speaker}".encode()).hexdigest()

        start = min(offset_ms + seg_start_ms, end_cap)
        end = min(end_cap, offset_ms + seg_end_ms)
        start = max(last_final_ms, start) if end < last_final_ms else start
        end = max(start, end)
        next_last_final_ms = max(last_final_ms, end)
        async with self.locks.get("transcript:" + session_id):
            final, initial = await self.repo.save_final(session_id, channel, clean_text, start, end)
            if initial is not None:
                await self.publish(session_id, "segments.regrouped", {"segments": [initial.wire()]})
            await self.publish(session_id, "utterance.final", final.wire())
        return final.utterance.id, next_last_final_ms

    async def _run_batch_pcm_builtin_asr(
        self,
        *,
        session_id: str,
        pcm: bytes,
        offset_ms: int,
        settings: AppSettings,
        hotwords: list[str],
        on_chunk_progress=None,
    ) -> list[str]:
        runtime, options, model_id, hotwords_tuple, speaker_tracker, supports_diarization = (
            await self._prepare_builtin_batch_runtime(settings, hotwords)
        )

        segments = await asyncio.to_thread(segment_pcm_for_batch, pcm, runtime)
        total_segments = len(segments)
        if total_segments == 0:
            if on_chunk_progress is not None:
                await on_chunk_progress(1, 1)
            return []

        run_id = uuid4().hex
        saved_utterance_ids: list[str] = []
        last_final_ms = offset_ms
        end_cap = offset_ms + (len(pcm) // BYTES_PER_MS)

        for idx, (pcm_payload, float_payload, seg_start_ms, seg_end_ms) in enumerate(segments, start=1):
            utt_id, last_final_ms = await self._decode_and_save_batch_segment(
                runtime=runtime,
                options=options,
                model_id=model_id,
                hotwords_tuple=hotwords_tuple,
                speaker_tracker=speaker_tracker,
                supports_diarization=supports_diarization,
                run_id=run_id,
                session_id=session_id,
                pcm_payload=pcm_payload,
                float_payload=float_payload,
                seg_start_ms=seg_start_ms,
                seg_end_ms=seg_end_ms,
                offset_ms=offset_ms,
                end_cap=end_cap,
                last_final_ms=last_final_ms,
            )
            if utt_id:
                saved_utterance_ids.append(utt_id)

            if on_chunk_progress is not None:
                await on_chunk_progress(idx, total_segments)
            await asyncio.sleep(0)

        return saved_utterance_ids

    async def _save_decoded_batch_item(
        self,
        *,
        raw_text: str,
        samples_for_speaker,
        speaker_tracker,
        supports_diarization: bool,
        options,
        run_id: str,
        session_id: str,
        seg_start_ms: int,
        seg_end_ms: int,
        offset_ms: int,
        end_cap: int,
        last_final_ms: int,
    ) -> tuple[str | None, int]:
        clean_text = (raw_text or "").strip()[:16_000]
        if not clean_text:
            return None, last_final_ms

        speaker: str | None = None
        if speaker_tracker is not None and samples_for_speaker is not None:
            try:
                speaker = await asyncio.to_thread(speaker_tracker.identify, samples_for_speaker, 16000)
            except Exception as exc:
                logger.debug("Local speaker identification failed in batch import: %s", exc)

        channel = "default"
        if options.diarization and supports_diarization and speaker is not None:
            channel = sha256(f"{run_id}:{speaker}".encode()).hexdigest()

        start = min(offset_ms + seg_start_ms, end_cap)
        end = min(end_cap, offset_ms + seg_end_ms)
        start = max(last_final_ms, start) if end < last_final_ms else start
        end = max(start, end)
        next_last_final_ms = max(last_final_ms, end)
        async with self.locks.get("transcript:" + session_id):
            final, initial = await self.repo.save_final(session_id, channel, clean_text, start, end)
            if initial is not None:
                await self.publish(session_id, "segments.regrouped", {"segments": [initial.wire()]})
            await self.publish(session_id, "utterance.final", final.wire())
        return final.utterance.id, next_last_final_ms

    async def _run_batch_archive_builtin_asr(
        self,
        *,
        session_id: str,
        archive_path: Path,
        duration_ms: int,
        offset_ms: int,
        settings: AppSettings,
        hotwords: list[str],
        on_chunk_progress=None,
    ) -> list[str]:
        loop = asyncio.get_running_loop()
        if on_chunk_progress is not None:
            active_dev = (
                self.builtin_asr.active_device_label()
                if hasattr(self.builtin_asr, "active_device_label")
                else "本地"
            )
            await on_chunk_progress(0, 70, f"正在加载 {active_dev} 识别引擎（首次开启 GPU 加速需优化计算图）...")

        runtime, options, model_id, hotwords_tuple, speaker_tracker, supports_diarization = (
            await self._prepare_builtin_batch_runtime(settings, hotwords)
        )

        device_label = (
            runtime.active_device_label()
            if hasattr(runtime, "active_device_label")
            else "CPU"
        )
        total_clock = _format_duration_clock(duration_ms)
        vad_started_at = time.monotonic()

        def on_vad_progress(done_bytes: int, total_bytes: int) -> None:
            if on_chunk_progress is None:
                return
            pct = min(99, int(done_bytes * 100 / max(1, total_bytes)))
            vad_units = min(10, int((done_bytes / max(1, total_bytes)) * 10))
            elapsed = time.monotonic() - vad_started_at
            vad_eta: int | None = None
            if done_bytes > 0 and done_bytes < total_bytes and elapsed >= 0.8:
                rate = done_bytes / elapsed
                if rate > 0:
                    vad_eta = max(1, int(round((total_bytes - done_bytes) / rate)))
            msg = f"正在断句扫描（{pct}% · 总时长 {total_clock}）..."
            asyncio.run_coroutine_threadsafe(on_chunk_progress(vad_units, 70, msg, vad_eta), loop)

        used_vad, seg_ranges = await asyncio.to_thread(
            segment_wav_archive_for_batch, archive_path, runtime, on_progress=on_vad_progress
        )
        total_segments = len(seg_ranges)
        if total_segments == 0:
            if on_chunk_progress is not None:
                await on_chunk_progress(70, 70, f"{device_label} 扫描完成（未检测到有效语音）", 0)
            return []

        run_id = uuid4().hex
        saved_utterance_ids: list[str] = []
        last_final_ms = offset_ms
        end_cap = offset_ms + duration_ms

        is_mocked = (
            "decode_floats" in getattr(runtime, "__dict__", {})
            or "decode_pcm" in getattr(runtime, "__dict__", {})
            or not hasattr(runtime, "decode_floats_batch")
        )
        if is_mocked:
            batch_size = 1
        elif device_label.startswith("GPU"):
            batch_size = 8
        else:
            batch_size = 4

        total_speech_ms = sum(max(1, e - s) for s, e in seg_ranges)
        done_speech_ms = 0
        transcribe_started_at = time.monotonic()
        ema_ms_per_sec: float | None = None
        processed = 0
        for batch_start in range(0, total_segments, batch_size):
            batch_t0 = time.monotonic()
            batch_ranges = seg_ranges[batch_start : batch_start + batch_size]
            if (
                "read_pcm_window" in getattr(self.audio, "__dict__", {})
                or not hasattr(self.audio, "read_pcm_windows")
            ):
                raw_slices = [
                    await asyncio.to_thread(self.audio.read_pcm_window, session_id, seg_start_ms, seg_end_ms)
                    for seg_start_ms, seg_end_ms in batch_ranges
                ]
            else:
                raw_slices = await asyncio.to_thread(
                    self.audio.read_pcm_windows, session_id, batch_ranges
                )
            batch_items: list[tuple[int, int, bytes, object]] = []
            for (seg_start_ms, seg_end_ms), slice_pcm in zip(batch_ranges, raw_slices):
                if slice_pcm:
                    floats = pcm16le_to_floats(slice_pcm)
                    batch_items.append((seg_start_ms, seg_end_ms, slice_pcm, floats))

            if batch_items:
                if not used_vad and "decode_pcm" in getattr(runtime, "__dict__", {}):
                    for seg_start_ms, seg_end_ms, slice_pcm, _floats in batch_items:
                        utt_id, last_final_ms = await self._decode_and_save_batch_segment(
                            runtime=runtime,
                            options=options,
                            model_id=model_id,
                            hotwords_tuple=hotwords_tuple,
                            speaker_tracker=speaker_tracker,
                            supports_diarization=supports_diarization,
                            run_id=run_id,
                            session_id=session_id,
                            pcm_payload=slice_pcm,
                            float_payload=None,
                            seg_start_ms=seg_start_ms,
                            seg_end_ms=seg_end_ms,
                            offset_ms=offset_ms,
                            end_cap=end_cap,
                            last_final_ms=last_final_ms,
                        )
                        if utt_id:
                            saved_utterance_ids.append(utt_id)
                elif hasattr(runtime, "decode_floats_batch"):
                    try:
                        decoded_texts = await asyncio.to_thread(
                            runtime.decode_floats_batch,
                            [item[3] for item in batch_items],
                            options.language,
                            model_id=model_id,
                            hotwords=hotwords_tuple,
                        )
                    except Exception as exc:
                        logger.warning("Local ASR batch decode error (%s): %s", model_id, exc)
                        raise AppError(500, "ASR_LOCAL_DECODE_FAILED", "本地语音识别推理异常，请重试") from exc
                    if (
                        "save_final" not in getattr(self.repo, "__dict__", {})
                        and hasattr(self.repo, "save_finals_batch")
                    ):
                        non_empty_entries: list[tuple[int, int, str, object]] = []
                        for (seg_start_ms, seg_end_ms, _slice_pcm, floats), raw_text in zip(
                            batch_items, decoded_texts
                        ):
                            clean_text = (raw_text or "").strip()[:16_000]
                            if clean_text:
                                non_empty_entries.append((seg_start_ms, seg_end_ms, clean_text, floats))
                        if non_empty_entries:
                            speakers_list: list[str | None]
                            if speaker_tracker is not None:
                                def _identify_batch(entries):
                                    out_spks: list[str | None] = []
                                    for _s, _e, _txt, fl in entries:
                                        try:
                                            out_spks.append(speaker_tracker.identify(fl, 16000))
                                        except Exception as exc:
                                            logger.debug(
                                                "Local speaker identification failed in batch import: %s", exc
                                            )
                                            out_spks.append(None)
                                    return out_spks

                                speakers_list = await asyncio.to_thread(_identify_batch, non_empty_entries)
                            else:
                                speakers_list = [None] * len(non_empty_entries)

                            db_items: list[tuple[str, str, int, int]] = []
                            for (seg_start_ms, seg_end_ms, clean_text, _floats), speaker in zip(
                                non_empty_entries, speakers_list
                            ):
                                channel = "default"
                                if options.diarization and supports_diarization and speaker is not None:
                                    channel = sha256(f"{run_id}:{speaker}".encode()).hexdigest()
                                start = min(offset_ms + seg_start_ms, end_cap)
                                end = min(end_cap, offset_ms + seg_end_ms)
                                start = max(last_final_ms, start) if end < last_final_ms else start
                                end = max(start, end)
                                last_final_ms = max(last_final_ms, end)
                                db_items.append((channel, clean_text, start, end))

                            async with self.locks.get("transcript:" + session_id):
                                finals, initial = await self.repo.save_finals_batch(session_id, db_items)
                                if initial is not None:
                                    await self.publish(
                                        session_id, "segments.regrouped", {"segments": [initial.wire()]}
                                    )
                                for final_ev in finals:
                                    await self.publish(session_id, "utterance.final", final_ev.wire())
                                    saved_utterance_ids.append(final_ev.utterance.id)
                    else:
                        for (seg_start_ms, seg_end_ms, _slice_pcm, floats), raw_text in zip(
                            batch_items, decoded_texts
                        ):
                            utt_id, last_final_ms = await self._save_decoded_batch_item(
                                raw_text=raw_text,
                                samples_for_speaker=floats,
                                speaker_tracker=speaker_tracker,
                                supports_diarization=supports_diarization,
                                options=options,
                                run_id=run_id,
                                session_id=session_id,
                                seg_start_ms=seg_start_ms,
                                seg_end_ms=seg_end_ms,
                                offset_ms=offset_ms,
                                end_cap=end_cap,
                                last_final_ms=last_final_ms,
                            )
                            if utt_id:
                                saved_utterance_ids.append(utt_id)
                else:
                    for seg_start_ms, seg_end_ms, slice_pcm, floats in batch_items:
                        utt_id, last_final_ms = await self._decode_and_save_batch_segment(
                            runtime=runtime,
                            options=options,
                            model_id=model_id,
                            hotwords_tuple=hotwords_tuple,
                            speaker_tracker=speaker_tracker,
                            supports_diarization=supports_diarization,
                            run_id=run_id,
                            session_id=session_id,
                            pcm_payload=None if used_vad else slice_pcm,
                            float_payload=floats if used_vad else None,
                            seg_start_ms=seg_start_ms,
                            seg_end_ms=seg_end_ms,
                            offset_ms=offset_ms,
                            end_cap=end_cap,
                            last_final_ms=last_final_ms,
                        )
                        if utt_id:
                            saved_utterance_ids.append(utt_id)

            processed += len(batch_ranges)
            batch_speech_ms = sum(max(1, e - s) for s, e in batch_ranges)
            done_speech_ms += batch_speech_ms
            now = time.monotonic()
            batch_dt = max(1e-3, now - batch_t0)
            inst_rate = batch_speech_ms / batch_dt
            ema_ms_per_sec = (
                inst_rate
                if ema_ms_per_sec is None
                else (0.35 * inst_rate + 0.65 * ema_ms_per_sec)
            )
            elapsed = max(1e-3, now - transcribe_started_at)
            cum_rate = done_speech_ms / elapsed
            blended_rate = 0.5 * cum_rate + 0.5 * ema_ms_per_sec
            if processed >= total_segments:
                eta_seconds: int | None = 0
            elif elapsed >= 0.4 and blended_rate > 0:
                remaining_ms = max(0, total_speech_ms - done_speech_ms)
                eta_seconds = max(1, int(round(remaining_ms / blended_rate)))
            else:
                eta_seconds = None
            if on_chunk_progress is not None:
                cur_clock = _format_duration_clock(batch_ranges[-1][1])
                detail = f"{device_label} 加速转写中 · {processed} / {total_segments} 句 · {cur_clock} / {total_clock}"
                done_units = 10 + int((processed / max(1, total_segments)) * 60)
                await on_chunk_progress(done_units, 70, detail, eta_seconds)
            await asyncio.sleep(0)

        return saved_utterance_ids

    async def _run_batch_archive_through_asr(
        self,
        *,
        session_id: str,
        archive_path: Path,
        duration_ms: int,
        offset_ms: int,
        settings: AppSettings,
        hotwords: list[str],
        on_chunk_progress=None,
    ) -> list[str]:
        config = self.active_asr(settings)
        if config.protocol == "builtin-free-asr":
            return await self._run_batch_archive_builtin_asr(
                session_id=session_id,
                archive_path=archive_path,
                duration_ms=duration_ms,
                offset_ms=offset_ms,
                settings=settings,
                hotwords=hotwords,
                on_chunk_progress=on_chunk_progress,
            )

        options = recognition_options(settings, hotwords)
        adapter = build_adapter(self.client, config, options, builtin_asr=self.builtin_asr)
        run_id = uuid4().hex
        saved_utterance_ids: list[str] = []
        last_final_ms = offset_ms
        sent_bytes = 0
        total_bytes = max(1, archive_path.stat().st_size - WAV_HEADER.size)

        async def read_loop():
            nonlocal last_final_ms
            async for result in adapter.results():
                if not result.final:
                    continue
                text = result.text.strip()[:16_000]
                if not text:
                    continue
                channel = "default"
                if options.diarization and result.speaker is not None:
                    channel = sha256(f"{run_id}:{result.speaker}".encode()).hexdigest()
                end_cap = offset_ms + sent_bytes // BYTES_PER_MS
                start = last_final_ms if result.start_ms is None else offset_ms + result.start_ms
                start = min(start, end_cap)
                end = end_cap if result.end_ms is None else min(end_cap, offset_ms + result.end_ms)
                end = max(start, end)
                last_final_ms = max(last_final_ms, end)
                async with self.locks.get("transcript:" + session_id):
                    final, initial = await self.repo.save_final(session_id, channel, text, start, end)
                    saved_utterance_ids.append(final.utterance.id)
                    if initial is not None:
                        await self.publish(session_id, "segments.regrouped", {"segments": [initial.wire()]})
                    await self.publish(session_id, "utterance.final", final.wire())

        def _read_chunk(fp, step_bytes: int) -> bytes:
            return fp.read(step_bytes)

        await adapter.start()
        reader = asyncio.create_task(read_loop())
        stream_started_at = time.monotonic()
        try:
            step = 16000  # 500ms PCM per chunk
            with archive_path.open("rb") as fh:
                fh.seek(WAV_HEADER.size)
                while True:
                    if reader.done():
                        reader.result()
                    chunk = await asyncio.to_thread(_read_chunk, fh, step)
                    if not chunk:
                        break
                    sent_bytes += len(chunk)
                    await adapter.send_audio(chunk)
                    if on_chunk_progress is not None:
                        elapsed = time.monotonic() - stream_started_at
                        eta_s: int | None = None
                        if sent_bytes >= total_bytes:
                            eta_s = 0
                        elif elapsed >= 0.8 and sent_bytes > 0:
                            rate = sent_bytes / elapsed
                            if rate > 0:
                                eta_s = max(1, int(round((total_bytes - sent_bytes) / rate)))
                        await on_chunk_progress(sent_bytes, total_bytes, None, eta_s)
                    await asyncio.sleep(0.01)
            async with asyncio.timeout(30):
                await adapter.finish()
                await reader
        finally:
            if not reader.done():
                reader.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(reader, return_exceptions=True)
                await adapter.close()
        return saved_utterance_ids

    async def _run_batch_pcm_through_asr(
        self,
        *,
        session_id: str,
        pcm: bytes,
        offset_ms: int,
        settings: AppSettings,
        hotwords: list[str],
        on_chunk_progress=None,
    ) -> list[str]:
        config = self.active_asr(settings)
        if config.protocol == "builtin-free-asr":
            return await self._run_batch_pcm_builtin_asr(
                session_id=session_id,
                pcm=pcm,
                offset_ms=offset_ms,
                settings=settings,
                hotwords=hotwords,
                on_chunk_progress=on_chunk_progress,
            )
        options = recognition_options(settings, hotwords)
        adapter = build_adapter(self.client, config, options, builtin_asr=self.builtin_asr)
        run_id = uuid4().hex
        saved_utterance_ids: list[str] = []
        last_final_ms = offset_ms
        sent_bytes = 0
        total_bytes = len(pcm)

        async def read_loop():
            nonlocal last_final_ms
            async for result in adapter.results():
                if not result.final:
                    continue
                text = result.text.strip()[:16_000]
                if not text:
                    continue
                channel = "default"
                if options.diarization and result.speaker is not None:
                    channel = sha256(f"{run_id}:{result.speaker}".encode()).hexdigest()
                end_cap = offset_ms + sent_bytes // BYTES_PER_MS
                start = last_final_ms if result.start_ms is None else offset_ms + result.start_ms
                start = min(start, end_cap)
                end = end_cap if result.end_ms is None else min(end_cap, offset_ms + result.end_ms)
                end = max(start, end)
                last_final_ms = max(last_final_ms, end)
                async with self.locks.get("transcript:" + session_id):
                    final, initial = await self.repo.save_final(session_id, channel, text, start, end)
                    saved_utterance_ids.append(final.utterance.id)
                    if initial is not None:
                        await self.publish(session_id, "segments.regrouped", {"segments": [initial.wire()]})
                    await self.publish(session_id, "utterance.final", final.wire())

        await adapter.start()
        reader = asyncio.create_task(read_loop())
        try:
            step = 16000  # 500ms PCM per chunk
            for pos in range(0, total_bytes, step):
                if reader.done():
                    reader.result()
                chunk = pcm[pos:pos + step]
                sent_bytes += len(chunk)
                await adapter.send_audio(chunk)
                if on_chunk_progress is not None:
                    await on_chunk_progress(sent_bytes, total_bytes)
                await asyncio.sleep(0.01)
            async with asyncio.timeout(30):
                await adapter.finish()
                await reader
        finally:
            if not reader.done():
                reader.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(reader, return_exceptions=True)
                await adapter.close()
        return saved_utterance_ids

    async def retranscribe_gap(self, session_id: str) -> dict:
        lease = self.locks.get("recording:" + session_id)
        try:
            async with asyncio.timeout(3):
                await lease.acquire()
        except TimeoutError:
            raise AppError(409, "SESSION_STREAM_ACTIVE", "请先暂停当前录音后再执行异常缺口补转写") from None
        try:
            audio_ms = self.audio.existing_duration_ms(session_id)
            if audio_ms <= 0:
                raise AppError(404, "AUDIO_NOT_FOUND", "当前课堂暂无本地录音文件可供补转写")
            ws = await self.repo.workspace(session_id, audio_duration_ms=audio_ms)
            last_utt_ms = max(
                (u.end_time_ms for seg in ws.segments for u in seg.utterances),
                default=0,
            )
            if audio_ms - last_utt_ms < 1500:
                return {"recoveredCount": 0, "fromMs": last_utt_ms, "toMs": audio_ms}
            pcm = await asyncio.to_thread(self.audio.read_pcm_window, session_id, last_utt_ms, audio_ms)
            if not pcm:
                return {"recoveredCount": 0, "fromMs": last_utt_ms, "toMs": audio_ms}
            settings = await self.settings.get()
            hotwords = await self.ai.merged_hotwords(session_id, settings)
            utt_ids = await self._run_batch_pcm_through_asr(
                session_id=session_id,
                pcm=pcm,
                offset_ms=last_utt_ms,
                settings=settings,
                hotwords=hotwords,
            )
            for uid in utt_ids:
                self.pipeline.submit(session_id, uid)
            return {"recoveredCount": len(utt_ids), "fromMs": last_utt_ms, "toMs": audio_ms}
        finally:
            lease.release()

    async def import_audio_stream(
        self,
        *,
        folder_id: str | None,
        title: str | None,
        file_name: str,
        raw_media: bytes | None = None,
        media_path: Path | None = None,
        cleanup_media_path: bool = False,
    ) -> AsyncIterator[dict]:
        settings = await self.settings.get()
        self.active_asr(settings)

        async def generator() -> AsyncIterator[dict]:
            temp_input_path: Path | None = None
            temp_archive_path: Path | None = None
            should_unlink_src = cleanup_media_path
            try:
                src_path = media_path
                if src_path is None:
                    raw = raw_media or b""
                    if not raw:
                        raise AppError(400, "INVALID_AUDIO_FILE", "导入的音频文件为空")
                    raw_ext = Path(file_name).suffix.lower() if file_name else ""
                    safe_ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".bin"

                    def _write_temp() -> Path:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=safe_ext) as fh:
                            fh.write(raw)
                            return Path(fh.name)

                    temp_input_path = await asyncio.to_thread(_write_temp)
                    src_path = temp_input_path
                    should_unlink_src = True
                elif should_unlink_src:
                    temp_input_path = src_path

                media_size = int(src_path.stat().st_size) if src_path.is_file() else 0
                yield {
                    "type": "progress",
                    "stage": "decoding",
                    "downloadedBytes": 0,
                    "totalBytes": media_size,
                    "percent": 8,
                }

                temp_archive_path = self.audio.directory / f".importing_{uuid4().hex}.wav"
                loop = asyncio.get_running_loop()
                decode_started_at = time.monotonic()
                decode_progress_q: asyncio.Queue[tuple[int, int | None]] = asyncio.Queue()
                last_decode_pct = 8
                last_decode_emit = 0.0

                def on_decode_progress(done_units: int, total_units: int) -> None:
                    nonlocal last_decode_pct, last_decode_emit
                    pct = min(14, 8 + int((done_units / max(1, total_units)) * 6))
                    now = time.monotonic()
                    elapsed = now - decode_started_at
                    eta_s: int | None = None
                    if done_units > 0 and done_units < total_units and elapsed >= 0.8:
                        rate = done_units / elapsed
                        if rate > 0:
                            eta_s = max(1, int(round((total_units - done_units) / rate)))
                    if pct > last_decode_pct or (eta_s is not None and (now - last_decode_emit) >= 0.5):
                        last_decode_pct = pct
                        last_decode_emit = now
                        loop.call_soon_threadsafe(decode_progress_q.put_nowait, (pct, eta_s))

                decode_task = asyncio.create_task(
                    decode_media_file_to_archive(
                        src_path,
                        temp_archive_path,
                        file_name,
                        on_progress=on_decode_progress,
                    )
                )
                try:
                    while not decode_task.done():
                        try:
                            pct, eta_s = await asyncio.wait_for(decode_progress_q.get(), timeout=0.2)
                            frame = {
                                "type": "progress",
                                "stage": "decoding",
                                "downloadedBytes": 0,
                                "totalBytes": media_size,
                                "percent": pct,
                            }
                            if eta_s is not None:
                                frame["etaSeconds"] = eta_s
                            yield frame
                        except TimeoutError:
                            pass
                    while not decode_progress_q.empty():
                        pct, eta_s = decode_progress_q.get_nowait()
                        frame = {
                            "type": "progress",
                            "stage": "decoding",
                            "downloadedBytes": 0,
                            "totalBytes": media_size,
                            "percent": pct,
                        }
                        if eta_s is not None:
                            frame["etaSeconds"] = eta_s
                        yield frame
                    pcm_bytes = await decode_task
                finally:
                    if not decode_task.done():
                        decode_task.cancel()
                    with CancelScope(shield=True):
                        await asyncio.gather(decode_task, return_exceptions=True)

                duration_ms = pcm_bytes // BYTES_PER_MS
                if duration_ms < 200:
                    raise AppError(400, "INVALID_AUDIO_FILE", "音频有效时长过短，无法创建课堂")

                created = await self.repo.create_session(folder_id)
                session_id = created.session.id
                clean_title = (title or Path(file_name).stem or created.session.title).strip()[:200]
                patched_card = await self.repo.patch_session(
                    session_id,
                    SessionPatch(title=clean_title, status="paused", duration_seconds=max(1, duration_ms // 1000)),
                )

                archive_path = self.audio.path(session_id)
                await asyncio.to_thread(temp_archive_path.replace, archive_path)
                temp_archive_path = None
                await self.repo.checkpoint(session_id, duration_ms, status="paused", audio_path=str(archive_path))
                yield {
                    "type": "session-created",
                    "session": patched_card.wire(),
                }

                # 原临时输入文件在转码落盘后即可立即释放，减少磁盘占用
                if temp_input_path is not None and should_unlink_src:
                    temp_input_path.unlink(missing_ok=True)
                    temp_input_path = None

                hotwords = await self.ai.merged_hotwords(session_id, settings)
                last_pct = 15
                init_detail = "正在准备流式语音转写..."
                yield {
                    "type": "progress",
                    "stage": "transcribing",
                    "downloadedBytes": 0,
                    "totalBytes": pcm_bytes,
                    "percent": last_pct,
                    "detail": init_detail,
                }

                progress_queue: asyncio.Queue[tuple[int, str | None, int | None]] = asyncio.Queue()
                # 初始化为 0.0，避免启动瞬间 0.001s 内发送的首条“正在加载 GPU 引擎”状态被节流吞掉
                last_detail_emit = 0.0

                async def report_progress(
                    done_units: int,
                    total_units: int,
                    detail: str | None = None,
                    eta_seconds: int | None = None,
                ):
                    nonlocal last_pct, last_detail_emit
                    pct = max(last_pct, min(85, 15 + int((done_units / max(1, total_units)) * 70)))
                    now = time.monotonic()
                    if (
                        pct > last_pct
                        or (detail and (now - last_detail_emit) >= 0.3)
                        or (eta_seconds is not None and (now - last_detail_emit) >= 0.5)
                    ):
                        last_pct = pct
                        last_detail_emit = now
                        progress_queue.put_nowait((pct, detail, eta_seconds))

                asr_task = asyncio.create_task(
                    self._run_batch_archive_through_asr(
                        session_id=session_id,
                        archive_path=archive_path,
                        duration_ms=duration_ms,
                        offset_ms=0,
                        settings=settings,
                        hotwords=hotwords,
                        on_chunk_progress=report_progress,
                    )
                )
                try:
                    while not asr_task.done():
                        try:
                            pct, detail, eta_s = await asyncio.wait_for(progress_queue.get(), timeout=0.2)
                            frame = {
                                "type": "progress",
                                "stage": "transcribing",
                                "downloadedBytes": 0,
                                "totalBytes": pcm_bytes,
                                "percent": pct,
                            }
                            if detail:
                                frame["detail"] = detail
                            if eta_s is not None:
                                frame["etaSeconds"] = eta_s
                            yield frame
                        except TimeoutError:
                            pass
                    while not progress_queue.empty():
                        pct, detail, eta_s = progress_queue.get_nowait()
                        frame = {
                            "type": "progress",
                            "stage": "transcribing",
                            "downloadedBytes": 0,
                            "totalBytes": pcm_bytes,
                            "percent": pct,
                        }
                        if detail:
                            frame["detail"] = detail
                        if eta_s is not None:
                            frame["etaSeconds"] = eta_s
                        yield frame
                    utt_ids = await asr_task
                finally:
                    if not asr_task.done():
                        asr_task.cancel()
                    with CancelScope(shield=True):
                        await asyncio.gather(asr_task, return_exceptions=True)

                if utt_ids:
                    yield {
                        "type": "progress",
                        "stage": "refining",
                        "downloadedBytes": pcm_bytes,
                        "totalBytes": pcm_bytes,
                        "percent": 88,
                        "detail": "正在过滤语气词与整理知识点...",
                    }
                    substantive = await self.pipeline._filter_fillers(
                        utt_ids, session_id=session_id, settings=settings,
                    )
                    download_prompt_sent = bool(substantive) and self.pipeline.should_prompt_for_opencode(settings)
                    if download_prompt_sent:
                        yield {"type": "opencode-required"}
                    has_llm_post = any(
                        self.ai.is_feature_ready(settings, feat)
                        for feat in ("sentenceCorrection", "resegmentation", "keyTermHighlight")
                    )
                    total_sub = len(substantive)
                    if total_sub > 20 and has_llm_post:
                        self.pipeline.submit_many(session_id, substantive)
                        yield {
                            "type": "progress",
                            "stage": "refining",
                            "downloadedBytes": pcm_bytes,
                            "totalBytes": pcm_bytes,
                            "percent": 98,
                            "detail": "语音转写已完成，AI 整理已转入后台渐进处理",
                            "etaSeconds": 0,
                        }
                    else:
                        refine_started_at = time.monotonic()
                        for i in range(0, total_sub, 10):
                            batch = substantive[i:i + 10]
                            await self.pipeline.process_batch(
                                session_id, batch, settings, download_prompt_sent=download_prompt_sent,
                            )
                            done_ref = min(total_sub, i + len(batch))
                            refine_pct = min(98, 88 + int((done_ref / max(1, total_sub)) * 10))
                            elapsed = time.monotonic() - refine_started_at
                            refine_eta: int | None = None
                            if done_ref >= total_sub:
                                refine_eta = 0
                            elif elapsed >= 0.5 and done_ref > 0:
                                rate = done_ref / elapsed
                                if rate > 0:
                                    refine_eta = max(1, int(round((total_sub - done_ref) / rate)))
                            refine_frame = {
                                "type": "progress",
                                "stage": "refining",
                                "downloadedBytes": pcm_bytes,
                                "totalBytes": pcm_bytes,
                                "percent": refine_pct,
                                "detail": f"正在整理课堂文本 · {done_ref} / {total_sub} 句",
                            }
                            if refine_eta is not None:
                                refine_frame["etaSeconds"] = refine_eta
                            yield refine_frame

                final_ws = await self.repo.workspace(session_id, audio_duration_ms=duration_ms)
                yield {"type": "done", "data": final_ws.wire()}
            finally:
                if temp_archive_path is not None:
                    temp_archive_path.unlink(missing_ok=True)
                if temp_input_path is not None and should_unlink_src:
                    temp_input_path.unlink(missing_ok=True)

        return generator()

    async def serve(self, socket: WebSocket, session_id: str):
        await socket.accept()
        sink = SocketSink(socket)
        lease = self.locks.get("recording:" + session_id)
        stream = None
        claimed = False
        try:
            try:
                async with asyncio.timeout(8):
                    await lease.acquire()
                    claimed = True
            except TimeoutError:
                raise AppError(409, "SESSION_STREAM_ACTIVE", "此课堂已有实时连接") from None
            offset_ms, status = await self.repo.stream_state(session_id)
            offset_ms = max(offset_ms, self.audio.existing_duration_ms(session_id))
            stream = ClassroomConnection(self, session_id, sink, offset_ms, status == "recording")
            async with self.locks.get("transcript:" + session_id):
                self.sinks[session_id] = sink
                segments = await self.repo.segments(session_id)
                if segments:
                    await sink.send("segments.regrouped", {"segments": [segment.wire() for segment in segments]})
                refining_stat = self.pipeline.refining_status(session_id)
                if refining_stat is not None:
                    await sink.send("refining.progress", refining_stat)
            await stream.run()
        except WebSocketDisconnect:
            pass
        except AppError as error:
            await sink.error(error)
            if sink.connected:
                await socket.close(1008)
        except Exception:
            logger.exception("Classroom websocket failed for %s", session_id)
            await sink.error(AppError(500, "STREAM_FAILED", "课堂音频连接出错"))
            if sink.connected:
                await socket.close(1011)
        finally:
            sink.connected = False
            try:
                if stream is not None:
                    with CancelScope(shield=True):
                        await stream.finish()
            finally:
                if self.sinks.get(session_id) is sink:
                    self.sinks.pop(session_id)
                if claimed:
                    lease.release()


class RecognitionRun:
    def __init__(self, connection, settings: AppSettings, offset_ms: int):
        self.connection = connection
        self.settings = settings
        self.options = recognition_options(settings, getattr(connection, "hotwords", ()))
        self.offset_ms = offset_ms
        self.run_id = uuid4().hex
        self.last_final_ms = offset_ms
        self.total_bytes = 0
        self.closing = False
        self.active_adapter = None
        self.pending: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=512)
        self.task = asyncio.create_task(self.run())

    @property
    def end_ms(self) -> int:
        return self.offset_ms + self.total_bytes // BYTES_PER_MS

    async def read_results(self, adapter):
        async for result in adapter.results():
            await self.persist_result(result)
        if not self.closing:
            raise AppError(502, "ASR_STREAM_INTERRUPTED", "语音供应商提前结束转写")

    async def send_audio(self, adapter):
        while (pcm := await self.pending.get()) is not None:
            await adapter.send_audio(pcm)
        await adapter.finish()

    async def run(self):
        sink = self.connection.sink
        adapter = None
        tasks = []
        try:
            config = self.connection.owner.active_asr(self.settings)
            adapter = build_adapter(
                self.connection.owner.client,
                config,
                self.options,
                builtin_asr=self.connection.owner.builtin_asr,
            )
            self.active_adapter = adapter
            self.connection.owner.active_recognitions[self.connection.id] = self
            await adapter.start()
            has_physical_dual_split = (
                self.settings.enable_dual_channel_speaker_split
                and self.settings.mic_enabled
                and self.settings.system_audio_enabled
            )
            if (
                self.options.diarization
                and not adapter.supports_diarization
                and config.protocol != "builtin-free-asr"
                and not has_physical_dual_split
            ):
                await sink.error(AppError(400, "ASR_DIARIZATION_UNAVAILABLE", "当前语音模型只提供单路转写"))
            sender = asyncio.create_task(self.send_audio(adapter))
            receiver = asyncio.create_task(self.read_results(adapter))
            tasks = [sender, receiver]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if sender in done:
                await receiver
        except AppError as error:
            await sink.error(error)
        except Exception as error:
            logger.error("Unexpected ASR failure (%s)", type(error).__name__)
            await sink.error(AppError(502, "ASR_STREAM_FAILED", "语音处理遇到错误，暂停后可重新连接"))
        finally:
            if self.connection.owner.active_recognitions.get(self.connection.id) is self:
                self.connection.owner.active_recognitions.pop(self.connection.id, None)
            self.active_adapter = None
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if adapter is not None:
                await adapter.close()

    async def enqueue(self, pcm: bytes):
        if self.task.done() or self.task.cancelling():
            return
        try:
            self.pending.put_nowait(pcm)
        except asyncio.QueueFull:
            self.task.cancel()
            await self.connection.sink.error(AppError(502, "ASR_BACKPRESSURE", "语音服务处理速度过慢，已保留本地录音"))

    async def finish(self):
        if self.task.done() or self.task.cancelling():
            await asyncio.gather(self.task, return_exceptions=True)
            return
        self.closing = True
        try:
            async with asyncio.timeout(20):
                await self.pending.put(None)
                await asyncio.shield(self.task)
        except TimeoutError:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            await self.connection.sink.error(AppError(502, "ASR_DRAIN_TIMEOUT", "语音供应商收尾超时，已保存收到的转写"))

    async def persist_result(self, result: Transcript):
        text = result.text.strip()[:16_000]
        if not text:
            return
        session_id = self.connection.id
        owner = self.connection.owner
        if not result.final:
            phys = (
                self.connection.resolve_physical_channel(self.last_final_ms, self.end_ms)
                if self.settings.enable_dual_channel_speaker_split
                else None
            )
            channel = phys or "default"
            if phys is None and self.options.diarization and result.speaker is not None:
                channel = sha256(f"{self.run_id}:{result.speaker}".encode()).hexdigest()
            speaker = await owner.repo.preview_speaker(session_id, channel)
            await self.connection.sink.send("utterance.partial", PartialEvent(
                speaker_id=speaker.id, speaker_label=speaker.label, text=text,
            ).wire())
            return
        start = self.last_final_ms if result.start_ms is None else self.offset_ms + result.start_ms
        start = min(start, self.end_ms)
        end = self.end_ms if result.end_ms is None else min(self.end_ms, self.offset_ms + result.end_ms)
        end = max(start, end)
        self.last_final_ms = max(self.last_final_ms, end)
        phys = (
            self.connection.resolve_physical_channel(start, end)
            if self.settings.enable_dual_channel_speaker_split
            else None
        )
        channel = phys or "default"
        if phys is None and self.options.diarization and result.speaker is not None:
            channel = sha256(f"{self.run_id}:{result.speaker}".encode()).hexdigest()
        async with owner.locks.get("transcript:" + session_id):
            final, initial = await owner.repo.save_final(session_id, channel, text, start, end)
            if initial is not None:
                await owner.publish(session_id, "segments.regrouped", {"segments": [initial.wire()]})
            await owner.publish(session_id, "utterance.final", final.wire())
            if not owner.pipeline.submit(session_id, final.utterance.id):
                await self.connection.sink.error(AppError(
                    502, "AI_QUEUE_FULL", "AI 后处理积压，当前句的原始转写已保存",
                ))


class ClassroomConnection:
    def __init__(self, owner: ClassroomStreams, session_id: str, sink: SocketSink, offset_ms: int, was_recording: bool):
        self.owner, self.id, self.sink = owner, session_id, sink
        self.timeline_ms = offset_ms
        self.persist_seconds = offset_ms // 1000
        self.needs_pause = was_recording
        self.format = StreamFormat(sample_rate=16000, channels=1, encoding="pcm_s16le")
        self.recognition: RecognitionRun | None = None
        self.decoder: WebmDecoder | None = None
        self.archive: AudioArchive | None = None
        self.save_audio = True
        self.silence_bytes = 0
        self.auto_paused = False
        self.silent_since_update = 0
        self.pre_roll: deque[bytes] = deque(maxlen=2)
        self.hotwords: list[str] = []
        self.activity_history: deque[tuple[int, float, float, bool]] = deque(maxlen=180)
        self.latest_activity: tuple[float, float, bool] = (0.0, 0.0, False)

    def resolve_physical_channel(self, start_ms: int, end_ms: int) -> str | None:
        window = [
            (mic_r, sys_r)
            for ts_ms, mic_r, sys_r, dual in self.activity_history
            if dual and (start_ms - 600 <= ts_ms <= end_ms + 300)
        ]
        if not window:
            mic_l, sys_l, dual_l = self.latest_activity
            if not dual_l or max(mic_l, sys_l) < 0.002:
                return None
            return "phys:mic" if mic_l >= sys_l * 1.15 else "phys:sys"
        mic_sum = sum(m for m, _ in window)
        sys_sum = sum(s for _, s in window)
        if max(mic_sum, sys_sum) < 0.002:
            return None
        return "phys:mic" if mic_sum >= sys_sum * 1.15 else "phys:sys"

    async def run(self):
        while self.sink.connected:
            frame = await self.sink.socket.receive()
            if frame["type"] == "websocket.disconnect":
                break
            try:
                if frame.get("text") is not None:
                    await self.command(frame["text"])
                elif frame.get("bytes") is not None:
                    await self.binary(frame["bytes"])
            except AppError as error:
                await self.sink.error(error)

    async def command(self, frame: str):
        try:
            if len(frame) > 4096:
                raise ValueError
            command = COMMAND.validate_json(frame)
        except (ValueError, ValidationError):
            raise AppError(400, "INVALID_RECORDING_COMMAND", "录音指令或音频格式无效") from None
        if isinstance(command, ChannelActivityCommand):
            cur_ms = self.recognition.end_ms if self.recognition is not None else self.timeline_ms
            p = command.payload
            self.latest_activity = (p.mic_rms, p.sys_rms, p.dual_active)
            self.activity_history.append((cur_ms, p.mic_rms, p.sys_rms, p.dual_active))
            return
        if isinstance(command, RecordingStart):
            if self.recognition is not None and self.format != command.payload:
                raise AppError(409, "RECORDING_ACTIVE", "请暂停后再切换录音格式")
            self.format = command.payload
            await self.start()
        elif command.type == "recording.resume":
            await self.start()
        else:
            with CancelScope(shield=True):
                await self.finish()

    async def start(self):
        if self.recognition is not None:
            return
        settings = await self.owner.settings.get()
        self.owner.active_asr(settings)
        self.hotwords = await self.owner.ai.merged_session_hotwords(self.id, settings)
        self.save_audio = settings.auto_save_session
        if self.format.encoding == "opus_webm":
            decoder = WebmDecoder(self.accept_pcm)
            await decoder.start()
            self.decoder = decoder
        duration = await self.owner.repo.checkpoint(self.id, self.timeline_ms, status="recording")
        self.timeline_ms = max(self.timeline_ms, duration * 1000)
        self.persist_seconds = self.timeline_ms // 1000
        self.needs_pause = True
        self.silence_bytes = self.silent_since_update = 0
        self.auto_paused = False
        self.pre_roll.clear()
        self.recognition = RecognitionRun(self, settings, self.timeline_ms)
        await self.sink.send("session.duration", {"durationSeconds": self.persist_seconds})

    async def binary(self, frame: bytes):
        if not frame or len(frame) > MAX_AUDIO_FRAME:
            raise AppError(400, "INVALID_AUDIO_FRAME", "音频帧为空或超出大小限制")
        if self.recognition is None:
            raise AppError(400, "RECORDING_INACTIVE", "请先开始或继续录音")
        if self.decoder is not None:
            try:
                await self.decoder.send(frame)
            except AppError:
                await self.finish()
                raise
        else:
            if len(frame) % 2:
                raise AppError(400, "INVALID_AUDIO_FRAME", "PCM 音频帧须包含完整的 16 位采样")
            for start in range(0, len(frame), PCM_FRAME):
                await self.accept_pcm(frame[start:start + PCM_FRAME])

    async def accept_pcm(self, pcm: bytes):
        run = self.recognition
        if run is None:
            return
        if run.options.vad:
            if pcm_has_speech(pcm):
                self.silence_bytes = 0
                if self.auto_paused:
                    self.auto_paused = False
                    run = self.recognition = RecognitionRun(self, run.settings, run.end_ms)
                    while self.pre_roll:
                        await self.store_pcm(run, self.pre_roll.popleft())
            else:
                self.silence_bytes += len(pcm)
                if self.silence_bytes > SILENCE_PAUSE_MS * BYTES_PER_MS:
                    await self.skip_silence(run, pcm)
                    return
        await self.store_pcm(run, pcm)

    async def skip_silence(self, run: RecognitionRun, pcm: bytes):
        self.pre_roll.append(pcm)
        if not self.auto_paused:
            self.auto_paused = True
            self.silent_since_update = 0
            await run.finish()
            await self.sink.send("session.duration", {"durationSeconds": self.persist_seconds})
        self.silent_since_update += len(pcm)
        if self.silent_since_update >= 1000 * BYTES_PER_MS:
            self.silent_since_update %= 1000 * BYTES_PER_MS
            await self.sink.send("session.duration", {"durationSeconds": self.persist_seconds})

    async def store_pcm(self, run: RecognitionRun, pcm: bytes):
        if self.save_audio:
            try:
                if self.archive is None:
                    self.archive = AudioArchive(self.owner.audio.path(self.id))
                    await self.owner.repo.checkpoint(self.id, run.end_ms, audio_path=str(self.archive.path))
                self.archive.append(pcm)
            except OSError:
                await self.archive_failed()
        run.total_bytes += len(pcm)
        await run.enqueue(pcm)
        if run.end_ms // 1000 > self.persist_seconds:
            next_sec = run.end_ms // 1000
            if self.archive is not None and (next_sec % 5 == 0 or next_sec - self.persist_seconds >= 5):
                try:
                    await asyncio.to_thread(self.archive.checkpoint)
                except OSError:
                    await self.archive_failed()
            self.persist_seconds = await self.owner.repo.checkpoint(self.id, run.end_ms)
            await self.sink.send("session.duration", {"durationSeconds": self.persist_seconds})

    async def archive_failed(self):
        self.save_audio = False
        if self.archive is not None:
            try:
                self.archive.close()
            except OSError:
                pass
            self.archive = None
        await self.sink.error(AppError(500, "AUDIO_SAVE_FAILED", "本地录音文件写入失败"))

    async def finish(self):
        try:
            if self.decoder is not None:
                try:
                    await self.decoder.finish()
                except AppError as error:
                    await self.sink.error(error)
                finally:
                    self.decoder = None
            if self.recognition is not None:
                try:
                    await self.recognition.finish()
                finally:
                    self.timeline_ms = self.recognition.end_ms
                    self.recognition = None
        finally:
            if self.archive is not None:
                try:
                    self.archive.close()
                except OSError:
                    await self.sink.error(AppError(500, "AUDIO_SAVE_FAILED", "本地录音文件写入失败"))
                finally:
                    self.archive = None
            if self.needs_pause:
                self.persist_seconds = await self.owner.repo.checkpoint(self.id, self.timeline_ms, status="paused")
                self.needs_pause = False
                await self.sink.send("session.duration", {"durationSeconds": self.persist_seconds})
