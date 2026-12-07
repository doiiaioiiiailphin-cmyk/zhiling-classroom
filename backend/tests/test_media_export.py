import json
import math
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from backend.app.main import create_app
from backend.app.services.audio import AudioArchive


def _parse_sse_events(body: str) -> list[dict]:
    events = []
    for line in body.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


class MediaExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "app_data"
        self.root.mkdir(parents=True, exist_ok=True)

    def _seed_session_wav(self, app, sid: str, seconds: float = 0.6) -> bytes:
        sample_count = int(16000 * seconds)
        pcm = bytearray()
        for i in range(sample_count):
            tone = int(6000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0))
            noise = 350 if (i % 7 < 3) else -300
            val = max(-32767, min(32767, tone + noise))
            pcm.extend(struct.pack("<h", val))
        arc = AudioArchive(app.state.audio.path(sid))
        try:
            arc.append(bytes(pcm))
        finally:
            arc.close()
        return bytes(pcm)

    def test_raw_and_denoised_audio_export_stream_and_download(self):
        # 模拟无法访问外网下载 GTCRN，验证离线频谱降噪兜底路径与 GTCRN 主路径均能输出合法 WAV
        def fail_http(request: httpx.Request):
            return httpx.Response(503, text="offline")

        app = create_app(
            self.root,
            http_transport=httpx.MockTransport(fail_http),
            enable_os_hotkeys=False,
        )

        with TestClient(app, base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={}).json()["data"]["session"]["id"]
            self.assertEqual(client.patch(f"/api/v1/sessions/{sid}", json={"title": "微积分信号课"}).status_code, 200)
            raw_pcm = self._seed_session_wav(app, sid, seconds=0.5)

            # 1. 原声直出 WAV
            raw_resp = client.post(
                f"/api/v1/sessions/{sid}/export-audio/stream",
                json={"denoise": False},
            )
            self.assertEqual(raw_resp.status_code, 200)
            events = _parse_sse_events(raw_resp.text)
            done = next(e["data"] for e in events if e.get("type") == "done")
            self.assertFalse(done["denoised"])
            self.assertEqual(done["engine"], "raw")

            dl = client.get(done["downloadUrl"])
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.content[:4], b"RIFF")
            self.assertEqual(dl.content[44:], raw_pcm)

            # 2. 离线频谱降噪兜底路径（GTCRN 不可用时自动切换 spectral-fallback）
            den_resp = client.post(
                f"/api/v1/sessions/{sid}/export-audio/stream",
                json={"denoise": True},
            )
            self.assertEqual(den_resp.status_code, 200)
            den_events = _parse_sse_events(den_resp.text)
            den_done = next(e["data"] for e in den_events if e.get("type") == "done")
            self.assertTrue(den_done["denoised"])
            self.assertEqual(den_done["engine"], "spectral-fallback")
            den_dl = client.get(den_done["downloadUrl"])
            self.assertEqual(den_dl.status_code, 200)
            self.assertEqual(den_dl.content[:4], b"RIFF")
            self.assertEqual(len(den_dl.content[44:]), len(raw_pcm))

            # 3. 模拟 GTCRN 模型存在与 sherpa_onnx.OfflineSpeechDenoiser 路径
            gtcrn_path = app.state.media_export.gtcrn_model_path
            gtcrn_path.write_bytes(b"gtcrn" * 30000)

            class FakeDenoiser:
                def __call__(self, samples, sr):
                    return types.SimpleNamespace(samples=[s * 0.5 for s in samples], sample_rate=sr)

            with patch.object(app.state.media_export, "_get_gtcrn_denoiser", return_value=FakeDenoiser()):
                gtcrn_resp = client.post(
                    f"/api/v1/sessions/{sid}/export-audio/stream",
                    json={"denoise": True},
                )
            self.assertEqual(gtcrn_resp.status_code, 200)
            gtcrn_done = next(e["data"] for e in _parse_sse_events(gtcrn_resp.text) if e.get("type") == "done")
            self.assertEqual(gtcrn_done["engine"], "gtcrn")
            gtcrn_dl = client.get(gtcrn_done["downloadUrl"])
            self.assertEqual(gtcrn_dl.status_code, 200)
            self.assertEqual(gtcrn_dl.content[:4], b"RIFF")

    def test_chunked_media_staging_and_path_traversal_guard(self):
        app = create_app(self.root, enable_os_hotkeys=False)
        with TestClient(app, base_url="http://localhost") as client:
            init = client.post(
                "/api/v1/media-exports/init",
                json={"filename": "../../课堂回放:视频?.mp4", "mimeType": "video/mp4"},
            )
            self.assertEqual(init.status_code, 200)
            meta = init.json()["data"]
            job_id = meta["jobId"]
            self.assertNotIn("..", meta["filename"])

            c1 = client.post(
                f"/api/v1/media-exports/{job_id}/chunk",
                content=b"ftypmp42",
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(c1.status_code, 200)
            c2 = client.post(
                f"/api/v1/media-exports/{job_id}/chunk",
                content=b"\x00\x01\x02mdat",
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(c2.status_code, 200)
            self.assertEqual(c2.json()["data"]["sizeBytes"], 15)

            dl = client.get(f"/api/v1/media-exports/{job_id}/download")
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.content, b"ftypmp42\x00\x01\x02mdat")

            bad = client.get("/api/v1/media-exports/not_valid_job_id/download")
            self.assertEqual(bad.status_code, 400)

            deleted = client.delete(f"/api/v1/media-exports/{job_id}")
            self.assertEqual(deleted.status_code, 204)
            after = client.get(f"/api/v1/media-exports/{job_id}/download")
            self.assertEqual(after.status_code, 404)

    def test_native_mp3_and_m4a_export_with_ffmpeg_and_wav_fallback(self):
        def fail_http(request: httpx.Request):
            return httpx.Response(503, text="offline")

        app = create_app(
            self.root,
            http_transport=httpx.MockTransport(fail_http),
            enable_os_hotkeys=False,
        )

        with TestClient(app, base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={}).json()["data"]["session"]["id"]
            self.assertEqual(
                client.patch(f"/api/v1/sessions/{sid}", json={"title": "高等数学原生编码测试"}).status_code,
                200,
            )
            self._seed_session_wav(app, sid, seconds=1.2)

            # 1. 原声 MP3 导出（FFmpeg libmp3lame）
            mp3_resp = client.post(
                f"/api/v1/sessions/{sid}/export-audio/stream",
                json={"denoise": False, "format": "mp3"},
            )
            self.assertEqual(mp3_resp.status_code, 200)
            mp3_events = _parse_sse_events(mp3_resp.text)
            mp3_done = next(e["data"] for e in mp3_events if e.get("type") == "done")
            self.assertEqual(mp3_done["format"], "mp3")
            self.assertTrue(mp3_done["filename"].endswith(".mp3"))
            self.assertEqual(mp3_done["encoder"], "ffmpeg-libmp3lame")
            mp3_dl = client.get(mp3_done["downloadUrl"])
            self.assertEqual(mp3_dl.status_code, 200)
            self.assertIn("audio/mpeg", mp3_dl.headers.get("content-type", ""))
            # Valid MP3 starts with ID3 tag or MPEG frame sync (0xFF 0xFB/0xF3/0xF2)
            self.assertTrue(
                mp3_dl.content[:3] == b"ID3" or (mp3_dl.content[0] == 0xFF and (mp3_dl.content[1] & 0xE0) == 0xE0)
            )

            # 2. 降噪 + MP3 导出
            den_mp3_resp = client.post(
                f"/api/v1/sessions/{sid}/export-audio/stream",
                json={"denoise": True, "format": "mp3"},
            )
            self.assertEqual(den_mp3_resp.status_code, 200)
            den_mp3_done = next(e["data"] for e in _parse_sse_events(den_mp3_resp.text) if e.get("type") == "done")
            self.assertTrue(den_mp3_done["denoised"])
            self.assertEqual(den_mp3_done["format"], "mp3")
            self.assertTrue(den_mp3_done["filename"].endswith(".mp3"))

            # 3. M4A (AAC + faststart) 导出
            m4a_resp = client.post(
                f"/api/v1/sessions/{sid}/export-audio/stream",
                json={"denoise": False, "format": "m4a"},
            )
            self.assertEqual(m4a_resp.status_code, 200)
            m4a_done = next(e["data"] for e in _parse_sse_events(m4a_resp.text) if e.get("type") == "done")
            self.assertEqual(m4a_done["format"], "m4a")
            self.assertTrue(m4a_done["filename"].endswith(".m4a"))
            m4a_dl = client.get(m4a_done["downloadUrl"])
            self.assertEqual(m4a_dl.status_code, 200)
            self.assertIn(b"ftyp", m4a_dl.content[:32])

            # 4. 无 FFmpeg 且无 lameenc 时自动降级返回 WAV 供前端兜底编码
            with (
                patch("backend.app.services.media_export._resolve_ffmpeg_executable", return_value=None),
                patch("backend.app.services.media_export.importlib.util.find_spec", return_value=None),
            ):
                fb_resp = client.post(
                    f"/api/v1/sessions/{sid}/export-audio/stream",
                    json={"denoise": False, "format": "mp3"},
                )
            self.assertEqual(fb_resp.status_code, 200)
            fb_done = next(e["data"] for e in _parse_sse_events(fb_resp.text) if e.get("type") == "done")
            self.assertEqual(fb_done["format"], "wav")
            self.assertTrue(fb_done["filename"].endswith(".wav"))

    def test_desktop_shell_has_shutil_and_aac_resample_guards(self):
        import backend.desktop_shell as desktop_shell

        self.assertTrue(hasattr(desktop_shell, "shutil"))
        repo_root = Path(__file__).resolve().parents[2]
        enc_src = (repo_root / "src" / "utils" / "audioEncoders.ts").read_text(encoding="utf-8")
        store_src = (repo_root / "src" / "store" / "useAppStore.ts").read_text(encoding="utf-8")
        self.assertIn("resampleFloat32Mono", enc_src)
        self.assertIn("pickSupportedAacSampleRate", enc_src)
        self.assertIn("savedPath === null", store_src)

    def test_vectorized_spectral_denoise_stream_slice_and_video_mux(self):
        import time as _t
        import wave as _wave
        import numpy as _np
        from backend.app.services.media_export import spectral_denoise_int16_pcm

        # 1. Verify vectorized spectral_denoise_int16_pcm attenuates 20 Hz DC/rumble & runs fast
        sr = 16000
        t = _np.arange(sr * 5, dtype=_np.float32) / sr
        # Bursty speech-like 440 Hz on alternating 0.5s intervals + constant 20 Hz rumble + DC offset
        speech_env = ((_np.floor(t * 2.0) % 2) == 0).astype(_np.float32)
        sig = 0.25 * speech_env * _np.sin(2.0 * _np.pi * 440.0 * t) + 0.15 * _np.sin(2.0 * _np.pi * 20.0 * t) + 0.08
        pcm_in = (_np.clip(sig, -0.95, 0.95) * 32767.0).astype("<i2").tobytes()
        t0 = _t.monotonic()
        pcm_out = spectral_denoise_int16_pcm(pcm_in, sr)
        elapsed = _t.monotonic() - t0
        self.assertEqual(len(pcm_out), len(pcm_in))
        self.assertLess(elapsed, 0.5)
        out_arr = _np.frombuffer(pcm_out, dtype="<i2").astype(_np.float32) / 32768.0
        # DC offset removed & speech energy retained while 20Hz rumble is attenuated
        self.assertLess(abs(float(_np.mean(out_arr))), 0.01)
        self.assertGreater(float(_np.sqrt(_np.mean(out_arr * out_arr))), 0.05)
        spec_freqs = _np.fft.rfftfreq(out_arr.size, d=1.0 / sr)
        spec_mag = _np.abs(_np.fft.rfft(out_arr))
        mag_440 = float(_np.max(spec_mag[(_np.abs(spec_freqs - 440.0) < 5.0)]))
        mag_20 = float(_np.max(spec_mag[(_np.abs(spec_freqs - 20.0) < 5.0)]))
        self.assertGreater(mag_440, mag_20 * 3.0)
        # Also verify short buffer (<512 samples) path
        short_out = spectral_denoise_int16_pcm(pcm_in[:400], sr)
        self.assertEqual(len(short_out), 400)

        # 2. Verify stream_wav_slice HTTP 200 & 206 match read_wav_slice byte-for-byte
        app = create_app(self.root, enable_os_hotkeys=False)
        with TestClient(app, base_url="http://localhost") as client:
            sid = client.post("/api/v1/sessions", json={}).json()["data"]["session"]["id"]
            self._seed_session_wav(app, sid, seconds=0.6)
            expected_all, st_all, _ = app.state.audio.read_wav_slice(sid, None)
            self.assertEqual(st_all, 200)
            resp_all = client.get(f"/api/v1/sessions/{sid}/audio")
            self.assertEqual(resp_all.status_code, 200)
            self.assertEqual(resp_all.content, expected_all)

            resp_206 = client.get(f"/api/v1/sessions/{sid}/audio", headers={"Range": "bytes=44-500"})
            self.assertEqual(resp_206.status_code, 206)
            self.assertEqual(resp_206.content, expected_all[44:501])

            # 3. Verify offset chunk writes and FFmpeg video+audio muxing
            vid_init = client.post(
                "/api/v1/media-exports/init",
                json={"filename": "clip.video.mp4", "mimeType": "video/mp4"},
            ).json()["data"]
            vid_job = vid_init["jobId"]
            r1 = client.post(
                f"/api/v1/media-exports/{vid_job}/chunk?offset=0",
                content=b"AAAA____",
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(r1.status_code, 200)
            r2 = client.post(
                f"/api/v1/media-exports/{vid_job}/chunk?offset=4",
                content=b"BBBB",
                headers={"Content-Type": "application/octet-stream"},
            )
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(client.get(f"/api/v1/media-exports/{vid_job}/download").content, b"AAAABBBB")

            from backend.app.services.audio import _resolve_ffmpeg_executable
            ffmpeg_bin = _resolve_ffmpeg_executable()
            if ffmpeg_bin:
                import subprocess
                vid_path, _, _ = app.state.media_export.get_job_file(vid_job)
                subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-nostdin", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=black:s=320x180:r=10:d=0.6",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(vid_path),
                    ],
                    check=True,
                )
                aud_resp = client.post(f"/api/v1/sessions/{sid}/export-audio/stream", json={"denoise": False})
                aud_done = next(e["data"] for e in _parse_sse_events(aud_resp.text) if e.get("type") == "done")
                self.assertTrue(aud_done.get("ffmpegAvailable"))

                mux_resp = client.post(
                    "/api/v1/media-exports/mux-video/stream",
                    json={
                        "videoJobId": vid_job,
                        "audioJobId": aud_done["jobId"],
                        "filename": "课堂测试视频.mp4",
                        "durationMs": 600,
                    },
                )
                self.assertEqual(mux_resp.status_code, 200)
                mux_done = next(e["data"] for e in _parse_sse_events(mux_resp.text) if e.get("type") == "done")
                mux_dl = client.get(mux_done["downloadUrl"])
                self.assertEqual(mux_dl.status_code, 200)
                self.assertIn(b"ftyp", mux_dl.content[:32])
                self.assertGreater(len(mux_dl.content), 1000)


if __name__ == "__main__":
    unittest.main()
