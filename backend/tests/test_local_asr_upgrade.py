import asyncio
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import types
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.providers.asr.base import Recognition
from backend.app.providers.asr.builtin_shell import BuiltinFreeAsrAdapter, segment_pcm_for_batch
from backend.app.services.builtin_asr import (
    ALL_LOCAL_SPECS,
    BuiltinAsrRuntime,
    LOCAL_ASR_MODELS,
    LOCAL_ENHANCEMENT_ADDONS,
    LocalSpeakerTracker,
    is_local_asr_provider,
    list_storage_drives,
    resolve_local_model_id,
)
from backend.app.services.classroom_ai import _guard_segment_terminology_refinement
from backend.app.schemas import Regrouping, Term


def _make_qwen3_tar_bz2() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tf:
        top = "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
        files = {
            f"{top}/conv_frontend.onnx": b"conv-onnx",
            f"{top}/encoder.int8.onnx": b"enc-onnx",
            f"{top}/decoder.int8.onnx": b"dec-onnx",
            f"{top}/vocab.json": b"{}",
            f"{top}/tokenizer_config.json": b"{}",
        }
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class LocalAsrUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "app_data"
        self.root.mkdir(parents=True, exist_ok=True)

    def test_provider_mapping_and_drives(self):
        self.assertTrue(is_local_asr_provider("builtin-free-asr"))
        self.assertTrue(is_local_asr_provider("local-qwen3-asr"))
        self.assertTrue(is_local_asr_provider("local-funasr-nano"))
        self.assertTrue(is_local_asr_provider("local-firered-asr2"))
        self.assertFalse(is_local_asr_provider("openai-audio"))
        self.assertEqual(resolve_local_model_id("builtin-free-asr"), "sense-voice-small-int8")
        self.assertEqual(resolve_local_model_id("local-qwen3-asr"), "qwen3-asr-0.6b-int8")
        self.assertEqual(resolve_local_model_id("local-funasr-nano"), "funasr-nano-2512-int8")
        self.assertEqual(resolve_local_model_id("local-firered-asr2"), "fire-red-asr2-ctc-int8")

        drives = list_storage_drives(self.root / "addons" / "builtin-free-asr")
        self.assertGreaterEqual(len(drives), 1)
        self.assertEqual(drives[0]["id"], "default")
        self.assertGreaterEqual(drives[0]["totalBytes"], 0)

    def test_tar_download_to_custom_dir_hotwords_and_delete(self):
        archive_bytes = _make_qwen3_tar_bz2()
        custom_disk_dir = Path(self.tmp.name) / "OtherDrive" / "ZhilingModels" / "builtin-asr"

        def handler(request: httpx.Request):
            return httpx.Response(
                200,
                content=archive_bytes,
                headers={"content-length": str(len(archive_bytes))},
            )

        app = create_app(
            self.root,
            http_transport=httpx.MockTransport(handler),
            enable_os_hotkeys=False,
        )

        recorded_options = []

        class FakeStream:
            def __init__(self):
                self.result = types.SimpleNamespace(text="梯度下降和反向传播")

            def set_option(self, k, v):
                recorded_options.append((k, v))

            def accept_waveform(self, sr, floats):
                _ = (sr, floats)

        class FakeRecognizer:
            def create_stream(self):
                return FakeStream()

            def decode_stream(self, stream):
                _ = stream

        fake_sherpa = types.SimpleNamespace(
            OfflineRecognizer=types.SimpleNamespace(
                from_qwen3_asr=lambda **kwargs: FakeRecognizer(),
            )
        )

        with (
            TestClient(app, base_url="http://localhost") as client,
            patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa}),
            patch("backend.app.services.builtin_asr._sherpa_available", return_value=True),
        ):
            runtime: BuiltinAsrRuntime = app.state.builtin_asr
            cat_resp = client.get("/api/v1/addons/builtin-free-asr/catalog")
            self.assertEqual(cat_resp.status_code, 200)
            cat_data = cat_resp.json()["data"]
            self.assertEqual(len(cat_data["models"]), 4)
            self.assertEqual(len(cat_data["addons"]), 2)
            self.assertFalse(cat_data["models"][1]["installed"])

            # 下载 Qwen3-ASR 到自定义磁盘目录
            dl_resp = client.post(
                "/api/v1/addons/builtin-free-asr/models/qwen3-asr-0.6b-int8/download/stream",
                json={"confirmed": True, "targetBaseDir": str(custom_disk_dir)},
            )
            self.assertEqual(dl_resp.status_code, 200)
            self.assertTrue((custom_disk_dir / "qwen3-asr-0.6b-int8" / "encoder.int8.onnx").is_file())
            self.assertTrue((custom_disk_dir / "qwen3-asr-0.6b-int8" / ".ready").is_file())
            self.assertTrue(runtime.is_model_ready("qwen3-asr-0.6b-int8"))

            # 验证动态热词注入到 stream.set_option("hotwords", ...)
            text = runtime.decode_pcm(
                b"\x10\x05" * 1600,
                "zh",
                model_id="qwen3-asr-0.6b-int8",
                hotwords=("梯度下降", "Transformer", "反向传播"),
            )
            self.assertIn("反向传播", text)
            self.assertEqual(recorded_options, [("hotwords", "梯度下降,Transformer,反向传播")])

            # 验证可删除进阶模型并释放文件与内存
            del_resp = client.delete("/api/v1/addons/builtin-free-asr/models/qwen3-asr-0.6b-int8")
            self.assertEqual(del_resp.status_code, 200)
            del_data = del_resp.json()["data"]
            qwen_item = next(m for m in del_data["models"] if m["id"] == "qwen3-asr-0.6b-int8")
            self.assertFalse(qwen_item["installed"])
            self.assertFalse((custom_disk_dir / "qwen3-asr-0.6b-int8").exists())

    def test_local_speaker_tracker_and_adapter_flags(self):
        class FakeOnlineStream:
            def __init__(self):
                self.samples = []

            def accept_waveform(self, sr, samples):
                _ = sr
                self.samples = list(samples)

            def input_finished(self):
                pass

        class FakeExtractor:
            dim = 4

            def create_stream(self):
                return FakeOnlineStream()

            def is_ready(self, stream):
                return len(stream.samples) >= 8800

            def compute(self, stream):
                val = stream.samples[0]
                return [1.0, 0.0, 0.0, 0.0] if val > 0 else [0.0, 1.0, 0.0, 0.0]

        class FakeManager:
            def __init__(self, dim):
                _ = dim
                self.db = {}

            @property
            def num_speakers(self):
                return len(self.db)

            def add(self, name, v):
                self.db[name] = list(v)
                return True

            def search(self, v, threshold):
                for name, emb in self.db.items():
                    dot = sum(a * b for a, b in zip(emb, v))
                    if dot >= threshold:
                        return name
                return ""

        fake_sherpa = types.SimpleNamespace(
            SpeakerEmbeddingExtractorConfig=lambda **kwargs: kwargs,
            SpeakerEmbeddingExtractor=lambda cfg: FakeExtractor(),
            SpeakerEmbeddingManager=FakeManager,
        )

        with patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa}):
            tracker = LocalSpeakerTracker(self.root / "fake_spk.onnx", expected_mode="dual")
            spk_a1 = tracker.identify([0.2] * 10000, 16000)
            spk_b1 = tracker.identify([-0.2] * 10000, 16000)
            spk_a2 = tracker.identify([0.25] * 10000, 16000)
            self.assertEqual(spk_a1, "local_spk_1")
            self.assertEqual(spk_b1, "local_spk_2")
            self.assertEqual(spk_a2, "local_spk_1")

    def test_post_segment_refinement_guard_and_pipeline(self):
        # 允许同音术语微调，阻止大幅扩写或误删
        self.assertEqual(
            _guard_segment_terminology_refinement("今天讲一下反向穿波算法", "今天讲一下反向传播算法"),
            "今天讲一下反向传播算法",
        )
        self.assertEqual(
            _guard_segment_terminology_refinement(
                "我们看公式",
                "我们看公式一以及它在卷积神经网络和自注意力机制里的全面数学推导过程",
            ),
            "我们看公式",
        )
        self.assertEqual(_guard_segment_terminology_refinement("梯度下降收敛", ""), "梯度下降收敛")

        def llm_handler(request: httpx.Request):
            body = json.loads(request.content)
            sys_prompt = ""
            for msg in body.get("messages", []):
                if msg.get("role") == "system":
                    sys_prompt = str(msg.get("content", ""))
            user_msg = str(body["messages"][-1]["content"])
            if "同音错别字" in sys_prompt:
                ctx = json.loads(user_msg)
                items = [
                    {
                        "utteranceId": u["utteranceId"],
                        "refinedText": u["text"].replace("反向穿波", "反向传播"),
                    }
                    for u in ctx["utterances"]
                ]
                reply = json.dumps({"items": items}, ensure_ascii=False)
            elif "utterances" in user_msg and "rawText" in user_msg:
                ctx = json.loads(user_msg)
                items = [
                    {"utteranceId": u["utteranceId"], "refinedText": u["rawText"]}
                    for u in ctx["utterances"]
                ]
                reply = json.dumps({"items": items}, ensure_ascii=False)
            elif "rawText" in user_msg:
                ctx = json.loads(user_msg)
                reply = json.dumps({"refinedText": ctx["rawText"]}, ensure_ascii=False)
            elif "recentSegments" in user_msg:
                ctx = json.loads(user_msg)
                if "decisions" in sys_prompt or isinstance(ctx.get("utterances"), list):
                    decisions = [
                        {
                            "utteranceId": u["utteranceId"],
                            "action": "create_new_segment" if "新的部分" in u["text"] else "append_to_last",
                            "updatedTopicTitle": "新主题" if "新的部分" in u["text"] else "反向传播",
                        }
                        for u in ctx["utterances"]
                    ]
                    reply = json.dumps({"decisions": decisions}, ensure_ascii=False)
                else:
                    is_new = "新的部分" in ctx.get("utterance", "")
                    reply = json.dumps(
                        {
                            "action": "create_new_segment" if is_new else "append_to_last",
                            "updatedTopicTitle": "新主题" if is_new else "反向传播",
                        },
                        ensure_ascii=False,
                    )
            elif "alreadyHighlighted" in user_msg or "subjectHotwords" in user_msg or "utterances" in user_msg:
                reply = json.dumps(
                    {"highlights": [{"term": "模型部署", "explanation": "模型工程化上线流程"}]},
                    ensure_ascii=False,
                )
            else:
                reply = json.dumps({"items": []}, ensure_ascii=False)

            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": reply}}]},
            )

        app = create_app(
            self.root,
            http_transport=httpx.MockTransport(llm_handler),
            enable_os_hotkeys=False,
        )

        with TestClient(app, base_url="http://localhost") as client:
            settings = client.get("/api/v1/settings").json()["data"]
            settings["llmProviders"]["openai"]["apiKey"] = "test-key"
            settings["llmProviders"]["openai"]["availableModels"] = ["gpt-4o-mini"]
            for feat in ("sentenceCorrection", "resegmentation", "keyTermHighlight"):
                settings["featureRouting"][feat] = {
                    "enabled": True,
                    "providerId": "openai",
                    "modelId": "gpt-4o-mini",
                }
            settings["enablePostSegmentRefinement"] = True
            self.assertEqual(client.put("/api/v1/settings", json=settings).status_code, 200)

            folder = client.post("/api/v1/folders", json={"name": "AI课程", "hotwords": ["反向传播"]}).json()["data"]
            sid = client.post("/api/v1/sessions", json={"folderId": folder["id"]}).json()["data"]["session"]["id"]

            async def run_pipeline_check():
                repo = app.state.repo
                ai = app.state.ai
                streams = app.state.streams
                f1, _ = await repo.save_final(sid, "default", "今天重点介绍反向穿波算法", 0, 2000)
                f2, _ = await repo.save_final(sid, "default", "现在进入新的部分模型部署", 2100, 4200)
                loaded_settings = await app.state.settings.get()
                await streams.pipeline.process_batch(sid, [f1.utterance.id, f2.utterance.id], loaded_settings)
                # 验证前文高亮术语已合并进 merged_session_hotwords
                hotwords = await ai.merged_session_hotwords(sid, loaded_settings)
                ws = await repo.workspace(sid)
                return ws, hotwords

            ws, hotwords = app.state.builtin_asr and asyncio.run(run_pipeline_check()) if False else client.portal.call(run_pipeline_check)
            all_texts = [u.refined_text for seg in ws.segments for u in seg.utterances]
            self.assertTrue(any("反向传播算法" in t for t in all_texts), f"Expected refined term in {all_texts}")
            self.assertIn("反向传播", hotwords)
            self.assertIn("模型部署", hotwords)

    def test_all_modelscope_primary_sources_and_bundle_fallback(self):
        self.assertEqual(len(LOCAL_ASR_MODELS), 4)
        self.assertEqual(len(LOCAL_ENHANCEMENT_ADDONS), 2)
        for spec in ALL_LOCAL_SPECS.values():
            self.assertTrue(
                spec.mirrors and spec.mirrors[0].startswith("https://www.modelscope.cn/"),
                f"{spec.id} primary mirror is not ModelScope: {spec.mirrors}",
            )

        archive_bytes = _make_qwen3_tar_bz2()
        tar_dest_dir = Path(self.tmp.name) / "TarFallbackDrive" / "ZhilingModels"
        attempted_urls: list[str] = []

        def fallback_handler(request: httpx.Request):
            url_str = str(request.url)
            attempted_urls.append(url_str)
            if not url_str.endswith(".tar.bz2"):
                return httpx.Response(503, text="mirror busy")
            return httpx.Response(
                200,
                content=archive_bytes,
                headers={"content-length": str(len(archive_bytes))},
            )

        app = create_app(
            self.root,
            http_transport=httpx.MockTransport(fallback_handler),
            enable_os_hotkeys=False,
        )

        class FakeRecognizer:
            pass

        fake_sherpa = types.SimpleNamespace(
            OfflineRecognizer=types.SimpleNamespace(
                from_qwen3_asr=lambda **kwargs: FakeRecognizer(),
            )
        )

        with (
            TestClient(app, base_url="http://localhost") as client,
            patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa}),
            patch("backend.app.services.builtin_asr._sherpa_available", return_value=True),
        ):
            resp = client.post(
                "/api/v1/addons/builtin-free-asr/models/qwen3-asr-0.6b-int8/download/stream",
                json={"confirmed": True, "targetBaseDir": str(tar_dest_dir)},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(any("modelscope.cn" in u for u in attempted_urls))
            self.assertTrue(any(u.endswith(".tar.bz2") for u in attempted_urls))
            self.assertTrue((tar_dest_dir / "qwen3-asr-0.6b-int8" / "conv_frontend.onnx").is_file())
            self.assertTrue((tar_dest_dir / "qwen3-asr-0.6b-int8" / "encoder.int8.onnx").is_file())
            self.assertTrue((tar_dest_dir / "qwen3-asr-0.6b-int8" / "decoder.int8.onnx").is_file())
            self.assertTrue((tar_dest_dir / "qwen3-asr-0.6b-int8" / "vocab.json").is_file())
            self.assertTrue((tar_dest_dir / "qwen3-asr-0.6b-int8" / ".ready").is_file())

    def test_batch_import_silero_vad_windowing_no_drop_and_real_progress(self):
        import io as _io
        import wave as _wave
        from collections import deque as _deque

        class FakeVad:
            def __init__(self):
                self.window_sizes: list[int] = []
                self.windows_seen = 0
                self._ready = _deque()

            def accept_waveform(self, samples):
                self.window_sizes.append(len(samples))
                self.windows_seen += 1
                # 每收到 16 个 512-sample 窗口（约 0.512s）就切出 1 段，总计超过旧队列 maxlen=24 上限
                if self.windows_seen % 16 == 0:
                    start_sample = (self.windows_seen - 16) * 512
                    seg_samples = [0.1] * (16 * 512)
                    self._ready.append(types.SimpleNamespace(samples=seg_samples, start=start_sample))

            def flush(self):
                pass

            def empty(self):
                return len(self._ready) == 0

            @property
            def front(self):
                return self._ready[0]

            def pop(self):
                self._ready.popleft()

        app = create_app(self.root, enable_os_hotkeys=False)
        with TestClient(app, base_url="http://localhost") as client:
            runtime: BuiltinAsrRuntime = app.state.builtin_asr
            model_dir = runtime.get_model_dir("sense-voice-small-int8")
            model_dir.mkdir(parents=True, exist_ok=True)
            (model_dir / "model.int8.onnx").write_bytes(b"onnx")
            (model_dir / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
            (model_dir / ".ready").write_text("ok", encoding="utf-8")

            # 生成 30 * 16 * 512 = 245,760 采样点（15.36 秒 @ 16kHz）的 WAV 文件 -> 精确触发 30 段
            total_samples = 30 * 16 * 512
            pcm_bytes = b"\x00\x02" * total_samples
            wav_buf = _io.BytesIO()
            with _wave.open(wav_buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_bytes)

            vad_direct = FakeVad()
            with patch.object(runtime, "create_vad", return_value=vad_direct):
                segs = segment_pcm_for_batch(pcm_bytes, runtime)
            self.assertEqual(len(segs), 30)
            self.assertTrue(vad_direct.window_sizes and all(sz == 512 for sz in vad_direct.window_sizes))

            vad_stream = FakeVad()
            decode_idx = 0

            def fake_decode_floats(floats, language="auto", *, model_id=None, hotwords=()):
                nonlocal decode_idx
                _ = (floats, language, model_id, hotwords)
                decode_idx += 1
                return f"第{decode_idx}句语音内容"

            with (
                patch.object(runtime, "create_vad", return_value=vad_stream),
                patch.object(runtime, "get_recognizer", return_value=object()),
                patch.object(runtime, "decode_floats", side_effect=fake_decode_floats),
            ):
                resp = client.post(
                    "/api/v1/sessions/import-audio?fileName=lecture.wav&title=SileroBatch",
                    content=wav_buf.getvalue(),
                )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(vad_stream.window_sizes and all(sz == 512 for sz in vad_stream.window_sizes))

            frames = [
                json.loads(line[5:].strip())
                for line in resp.text.splitlines()
                if line.startswith("data:")
            ]
            transcribing_pcts = [
                f["percent"]
                for f in frames
                if f.get("type") == "progress" and f.get("stage") == "transcribing"
            ]
            self.assertGreater(len(transcribing_pcts), 10)
            self.assertEqual(transcribing_pcts[0], 15)
            self.assertEqual(transcribing_pcts[-1], 85)
            self.assertEqual(frames[-1]["type"], "done")
            ws = frames[-1]["data"]
            utterances = [u for seg in ws["segments"] for u in seg["utterances"]]
            self.assertEqual(len(utterances), 30)
            self.assertEqual(utterances[0]["rawText"], "第1句语音内容")
            self.assertEqual(utterances[-1]["rawText"], "第30句语音内容")

    def test_live_adapter_silero_vad_slices_512_windows(self):
        from collections import deque as _deque

        class FakeVad:
            def __init__(self):
                self.window_sizes: list[int] = []
                self.speech_chunks = 0
                self._ready = _deque()

            def accept_waveform(self, samples):
                self.window_sizes.append(len(samples))
                self.speech_chunks += 1

            def is_speech_detected(self):
                return self.speech_chunks > 0

            def flush(self):
                self._ready.append(types.SimpleNamespace(samples=[0.1] * 8000, start=0))

            def empty(self):
                return len(self._ready) == 0

            @property
            def front(self):
                return self._ready[0]

            def pop(self):
                self._ready.popleft()

        runtime = BuiltinAsrRuntime(self.root / "live_vad")
        fake_vad = FakeVad()
        adapter = BuiltinFreeAsrAdapter(Recognition("zh", False, "auto", True), runtime=runtime)

        async def run_live():
            with (
                patch.object(runtime, "require", return_value=None),
                patch.object(runtime, "get_recognizer", return_value=object()),
                patch.object(runtime, "create_vad", return_value=fake_vad),
                patch.object(runtime, "decode_floats", return_value="实时切分句子"),
            ):
                await adapter.start()
                # 500ms = 8000 samples (非 512 整数倍)
                await adapter.send_audio(b"\x10\x02" * 8000)
                await adapter.finish()
                items = [item async for item in adapter.results()]
            await adapter.close()
            return items

        items = asyncio.run(run_live())
        self.assertTrue(fake_vad.window_sizes)
        self.assertTrue(all(sz == 512 for sz in fake_vad.window_sizes), fake_vad.window_sizes)
        self.assertEqual([i.text for i in items if i.final], ["实时切分句子"])

    def test_import_audio_path_zero_copy_and_validation(self):
        import io as _io
        import json
        import wave as _wave
        from collections import deque as _deque
        from fastapi.testclient import TestClient

        from backend.app.main import create_app
        from backend.app.services.audio import MAX_IMPORT_MEDIA_BYTES

        self.assertEqual(MAX_IMPORT_MEDIA_BYTES, 4 * 1024 * 1024 * 1024)

        class FakeVad:
            def __init__(self):
                self.window_sizes: list[int] = []
                self.windows_seen = 0
                self._ready = _deque()

            def accept_waveform(self, samples):
                self.window_sizes.append(len(samples))
                self.windows_seen += 1
                if self.windows_seen % 16 == 0:
                    start_sample = (self.windows_seen - 16) * 512
                    seg_samples = [0.1] * (16 * 512)
                    self._ready.append(types.SimpleNamespace(samples=seg_samples, start=start_sample))

            def flush(self):
                pass

            def empty(self):
                return len(self._ready) == 0

            @property
            def front(self):
                return self._ready[0]

            def pop(self):
                self._ready.popleft()

        app = create_app(self.root / "path_import", enable_os_hotkeys=False)
        with TestClient(app, base_url="http://localhost") as client:
            runtime: BuiltinAsrRuntime = app.state.builtin_asr
            model_dir = runtime.get_model_dir("sense-voice-small-int8")
            model_dir.mkdir(parents=True, exist_ok=True)
            (model_dir / "model.int8.onnx").write_bytes(b"onnx")
            (model_dir / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
            (model_dir / ".ready").write_text("ok", encoding="utf-8")

            total_samples = 30 * 16 * 512
            pcm_bytes = b"\x00\x02" * total_samples
            local_wav = self.root / "disk_lecture.wav"
            with _wave.open(str(local_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(pcm_bytes)

            # 1. 不存在路径与非法扩展名拦截
            missing_resp = client.post(
                "/api/v1/sessions/import-audio-path",
                json={"filePath": str(self.root / "not_exist.wav")},
            )
            self.assertEqual(missing_resp.status_code, 400)

            bad_txt = self.root / "notes.txt"
            bad_txt.write_text("hello", encoding="utf-8")
            bad_ext_resp = client.post(
                "/api/v1/sessions/import-audio-path",
                json={"filePath": str(bad_txt)},
            )
            self.assertEqual(bad_ext_resp.status_code, 400)

            # 2. 本地路径零拷贝导入成功且保留原文件
            vad_stream = FakeVad()
            decode_idx = 0

            def fake_decode_floats(floats, language="auto", *, model_id=None, hotwords=()):
                nonlocal decode_idx
                _ = (floats, language, model_id, hotwords)
                decode_idx += 1
                return f"直读第{decode_idx}句"

            with (
                patch.object(runtime, "create_vad", return_value=vad_stream),
                patch.object(runtime, "get_recognizer", return_value=object()),
                patch.object(runtime, "decode_floats", side_effect=fake_decode_floats),
            ):
                resp = client.post(
                    "/api/v1/sessions/import-audio-path",
                    json={"filePath": str(local_wav), "title": "本地直读课堂"},
                )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(local_wav.is_file())
            self.assertTrue(vad_stream.window_sizes and all(sz == 512 for sz in vad_stream.window_sizes))
            frames = [
                json.loads(line[5:].strip())
                for line in resp.text.splitlines()
                if line.startswith("data:")
            ]
            self.assertEqual(frames[-1]["type"], "done")
            ws = frames[-1]["data"]
            self.assertEqual(ws["session"]["title"], "本地直读课堂")
            utterances = [u for seg in ws["segments"] for u in seg["utterances"]]
            self.assertEqual(len(utterances), 30)
            self.assertEqual(utterances[0]["rawText"], "直读第1句")
            self.assertEqual(utterances[-1]["rawText"], "直读第30句")


if __name__ == "__main__":
    unittest.main()
