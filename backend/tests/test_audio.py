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

from backend.app.services.audio import AudioArchive, WebmDecoder, decode_media_to_pcm16k
from backend.app.services.stream import ClassroomConnection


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
