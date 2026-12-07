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

    def test_desktop_shell_has_shutil_and_aac_resample_guards(self):
        import backend.desktop_shell as desktop_shell

        self.assertTrue(hasattr(desktop_shell, "shutil"))
        repo_root = Path(__file__).resolve().parents[2]
        enc_src = (repo_root / "src" / "utils" / "audioEncoders.ts").read_text(encoding="utf-8")
        store_src = (repo_root / "src" / "store" / "useAppStore.ts").read_text(encoding="utf-8")
        self.assertIn("resampleFloat32Mono", enc_src)
        self.assertIn("pickSupportedAacSampleRate", enc_src)
        self.assertIn("savedPath === null", store_src)


if __name__ == "__main__":
    unittest.main()
