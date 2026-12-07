import asyncio
import io
import math
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.app.services.audio import (
    AudioArchive, WAV_HEADER, WebmDecoder, decode_media_file_to_archive, decode_media_to_pcm16k,
)
from backend.app.services.stream import ClassroomConnection
from backend.desktop_shell import should_reload_on_webview_process_failed


class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def test_wav_append_recovers_an_uncheckpointed_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recording.wav"
            archive = AudioArchive(path)
            archive.append(b"\x01\x08" * 1600)
            archive.file.close()
            recovered = AudioArchive(path)
            recovered.append(b"\x01\x08" * 1600)
            recovered.close()
            with wave.open(str(path), "rb") as recording:
                self.assertEqual(
                    (recording.getframerate(), recording.getnchannels(), recording.getsampwidth()), (16000, 1, 2),
                )
                self.assertEqual(recording.getnframes(), 3200)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is optional for PCM clients")
    async def test_webm_opus_decodes_to_16k_pcm(self):
        encoded = await asyncio.to_thread(subprocess.check_output, [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=0.32", "-c:a", "libopus", "-f", "webm", "pipe:1",
        ])
        frames = []

        async def receive(frame):
            frames.append(frame)

        decoder = WebmDecoder(receive)
        await decoder.start()
        try:
            for index in range(0, len(encoded), 650):
                await decoder.send(encoded[index:index + 650])
            await decoder.finish()
        finally:
            await decoder.close()
        pcm = b"".join(frames)
        self.assertGreaterEqual(len(pcm), 10_200)
        self.assertLessEqual(len(pcm), 10_280)
        self.assertTrue(any(pcm))

    async def test_long_silence_drains_asr_and_voice_resumes_with_preroll(self):
        connection = ClassroomConnection(SimpleNamespace(), "session", AsyncMock(), 0, False)
        run = SimpleNamespace(
            options=SimpleNamespace(vad=True), settings=object(), end_ms=400, finish=AsyncMock(),
        )
        next_run = SimpleNamespace()
        connection.recognition = run
        connection.store_pcm = AsyncMock()
        voiced, silent = b"\x00\x08" * 1600, bytes(3200)

        with patch("backend.app.services.stream.SILENCE_PAUSE_MS", 300), patch(
            "backend.app.services.stream.RecognitionRun", return_value=next_run,
        ) as restart:
            await connection.accept_pcm(voiced)
            for _ in range(8):
                await connection.accept_pcm(silent)
            self.assertTrue(connection.auto_paused)
            run.finish.assert_awaited_once()
            self.assertEqual(connection.store_pcm.await_count, 4)
            await connection.accept_pcm(voiced)
            restart.assert_called_once_with(connection, run.settings, 400)
            self.assertFalse(connection.auto_paused)
            self.assertIs(connection.recognition, next_run)
            self.assertEqual(
                [call.args for call in connection.store_pcm.await_args_list[-3:]],
                [(next_run, silent), (next_run, silent), (next_run, voiced)],
            )

    async def test_decode_wav_stereo_48k_vectorized_fast_and_accurate(self):
        sr = 48000
        duration_s = 2
        frames = sr * duration_s
        interleaved = []
        for i in range(frames):
            val = int(math.sin(2.0 * math.pi * 440.0 * i / sr) * 12000)
            interleaved.append(val)
            interleaved.append(val)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(struct.pack(f"<{len(interleaved)}h", *interleaved))

        t0 = time.monotonic()
        pcm = await decode_media_to_pcm16k(buf.getvalue(), "lecture_stereo_48k.wav")
        elapsed = time.monotonic() - t0
        self.assertEqual(len(pcm), duration_s * 16000 * 2)
        self.assertLess(elapsed, 0.5)
        self.assertTrue(any(pcm))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg optional for container decode")
    async def test_decode_media_ffmpeg_seekable_temp_file_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp4_path = Path(tmp) / "clip.mp4"
            await asyncio.to_thread(subprocess.check_call, [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                "sine=frequency=520:sample_rate=44100:duration=0.4",
                "-c:a", "aac", "-f", "mp4", str(mp4_path),
            ])
            pcm = await decode_media_to_pcm16k(mp4_path.read_bytes(), "clip.mp4")
        self.assertGreaterEqual(len(pcm), 10_000)
        self.assertTrue(any(pcm))

    async def test_decode_media_file_to_archive_large_290mb_wav(self):
        sr = 48000
        one_sec_frames = sr
        one_sec_block = bytearray()
        for i in range(one_sec_frames):
            val = int(math.sin(2.0 * math.pi * 440.0 * i / sr) * 10000)
            one_sec_block.extend(struct.pack("<hh", val, val))
        # 1560 秒 48kHz stereo 16-bit WAV ≈ 299.5 MB (> 280 MiB，超过 260 MB 旧上限)
        total_seconds = 1560
        with tempfile.TemporaryDirectory() as tmp:
            src_wav = Path(tmp) / "huge_lecture.wav"
            dst_wav = Path(tmp) / "archive.wav"
            with wave.open(str(src_wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                # 一次性写入倍增块以快速生成 291 MB 测试音频
                ten_sec_block = bytes(one_sec_block) * 10
                for _ in range(total_seconds // 10):
                    wf.writeframesraw(ten_sec_block)

            src_size = src_wav.stat().st_size
            self.assertGreater(src_size, 280 * 1024 * 1024)

            progress_ticks: list[tuple[int, int]] = []
            t0 = time.monotonic()
            pcm_bytes = await decode_media_file_to_archive(
                src_wav,
                dst_wav,
                "huge_lecture.wav",
                on_progress=lambda d, tot: progress_ticks.append((d, tot)),
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(pcm_bytes, total_seconds * 16000 * 2)
            self.assertEqual(dst_wav.stat().st_size, WAV_HEADER.size + pcm_bytes)
            self.assertGreaterEqual(len(progress_ticks), 2)
            self.assertLess(elapsed, 20.0)
            with wave.open(str(dst_wav), "rb") as out_wf:
                self.assertEqual((out_wf.getnchannels(), out_wf.getsampwidth(), out_wf.getframerate()), (1, 2, 16000))
                sample_head = out_wf.readframes(1000)
                self.assertTrue(any(sample_head))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg optional for IEEE float WAV fallback")
    async def test_decode_media_file_to_archive_float32_wav_ffmpeg_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            float_wav = Path(tmp) / "float32.wav"
            dst_wav = Path(tmp) / "archive.wav"
            await asyncio.to_thread(subprocess.check_call, [
                "ffmpeg", "-y", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=44100:duration=0.5",
                "-c:a", "pcm_f32le", "-f", "wav", str(float_wav),
            ])
            pcm_bytes = await decode_media_file_to_archive(float_wav, dst_wav, "float32.wav")
            self.assertGreaterEqual(pcm_bytes, 14_000)
            self.assertTrue(dst_wav.is_file())

    def test_webview_process_failed_reload_policy(self):
        self.assertFalse(should_reload_on_webview_process_failed("GpuProcessExited"))
        self.assertFalse(should_reload_on_webview_process_failed("UtilityProcessExited"))
        self.assertFalse(should_reload_on_webview_process_failed("FrameRenderProcessExited"))
        self.assertFalse(should_reload_on_webview_process_failed("RenderProcessUnresponsive"))
        self.assertFalse(should_reload_on_webview_process_failed("unknown"))
        self.assertFalse(should_reload_on_webview_process_failed(""))
        self.assertTrue(should_reload_on_webview_process_failed("BrowserProcessExited"))
        self.assertTrue(should_reload_on_webview_process_failed("RenderProcessExited"))
