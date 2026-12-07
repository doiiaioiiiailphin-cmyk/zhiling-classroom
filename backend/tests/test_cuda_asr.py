"""Unit and integration tests for ONNX INT8->FP16 GPU conversion, CUDA runtime, and batched ASR."""
from __future__ import annotations

import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np
import onnxruntime as ort
from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.providers.asr.builtin_shell import segment_wav_archive_for_batch
from backend.app.services import cuda_runtime, onnx_gpu_convert
from backend.app.services.builtin_asr import (
    BuiltinAsrRuntime,
    LOCAL_ENHANCEMENT_ADDONS,
    clean_sensevoice_text,
)
from backend.app.services.directml_asr import _decode_ctc_greedy, extract_kaldi_fbank
from backend.app.services.onnx_gpu_convert import (
    _ATTR_INT,
    _ONNX_FLOAT,
    _ONNX_FLOAT16,
    _ONNX_INT8,
    _ONNX_UINT8,
    _build_int_attr,
    _build_node_proto,
    _encode_bytes_field,
    _encode_tag,
    _encode_varint,
    dequantize_dynamic_int8_to_fp16,
    ensure_cuda_fp16_onnx,
)


def _tensor_proto(name: str, arr: np.ndarray, onnx_dtype: int) -> bytes:
    arr = np.ascontiguousarray(arr)
    parts = [_encode_tag(1, 0) + _encode_varint(int(d)) for d in arr.shape]
    parts.append(_encode_tag(2, 0) + _encode_varint(onnx_dtype))
    parts.append(_encode_bytes_field(8, name.encode("utf-8")))
    parts.append(_encode_bytes_field(9, arr.tobytes()))
    return b"".join(parts)


def _value_info_proto(name: str, shape: tuple[int, ...], elem_type: int) -> bytes:
    dims_bytes = b"".join(
        _encode_bytes_field(1, _encode_tag(1, 0) + _encode_varint(int(d)))
        for d in shape
    )
    tensor_type = _encode_tag(1, 0) + _encode_varint(elem_type) + _encode_bytes_field(2, dims_bytes)
    type_proto = _encode_bytes_field(1, tensor_type)
    return _encode_bytes_field(1, name.encode("utf-8")) + _encode_bytes_field(2, type_proto)


def _ints_attr(attr_name: str, values: list[int]) -> bytes:
    # AttributeProto: name=1, ints=8, type=20 (INTS=7)
    parts = [_encode_bytes_field(1, attr_name.encode("utf-8"))]
    for v in values:
        parts.append(_encode_tag(8, 0) + _encode_varint(int(v)))
    parts.append(_encode_tag(20, 0) + _encode_varint(7))
    return _encode_bytes_field(5, b"".join(parts))


def _build_synthetic_quant_model(path: Path) -> None:
    rng = np.random.default_rng(42)

    # Branch 1: MatMulInteger with uint8 weights + scalar scale/zp
    w_mm_f = rng.normal(0.0, 0.25, size=(8, 4)).astype(np.float32)
    w_mm_scale = np.float32(0.004)
    w_mm_zp = np.uint8(128)
    w_mm_q = np.clip(np.rint(w_mm_f / w_mm_scale) + w_mm_zp, 0, 255).astype(np.uint8)

    # Branch 2: ConvInteger with uint8 weights + scalar zp + per-channel scale
    w_cv_f = rng.normal(0.0, 0.2, size=(3, 2, 3, 3)).astype(np.float32)
    w_cv_scale = np.array([[[0.003]], [[0.005]], [[0.004]]], dtype=np.float32)
    w_cv_zp = np.uint8(128)
    w_cv_q = np.clip(
        np.rint(w_cv_f / w_cv_scale.reshape(3, 1, 1, 1)) + w_cv_zp,
        0,
        255,
    ).astype(np.uint8)

    cast_f32_attr = _encode_bytes_field(5, _build_int_attr("to", _ONNX_FLOAT))
    nodes = [
        _build_node_proto("DynamicQuantizeLinear", ["X_vec"], ["x_v_q", "x_v_s", "x_v_zp"]),
        _build_node_proto("Mul", ["x_v_s", "W_mm_scale"], ["mm_s_mul"]),
        _build_node_proto("MatMulInteger", ["x_v_q", "W_mm_q", "x_v_zp", "W_mm_zp"], ["y_mm_q"]),
        _build_node_proto("Cast", ["y_mm_q"], ["y_mm_f32"], attr_bytes=[cast_f32_attr]),
        _build_node_proto("Mul", ["y_mm_f32", "mm_s_mul"], ["Y_mm"]),
        _build_node_proto("DynamicQuantizeLinear", ["X_img"], ["x_c_q", "x_c_s", "x_c_zp"]),
        _build_node_proto("Mul", ["W_cv_scale", "x_c_s"], ["cv_s_mul"]),
        _build_node_proto(
            "ConvInteger",
            ["x_c_q", "W_cv_q", "x_c_zp", "W_cv_zp"],
            ["y_cv_q"],
            attr_bytes=[_ints_attr("strides", [1, 1]), _ints_attr("pads", [1, 1, 1, 1])],
        ),
        _build_node_proto("Cast", ["y_cv_q"], ["y_cv_f32"], attr_bytes=[cast_f32_attr]),
        _build_node_proto("Mul", ["cv_s_mul", "y_cv_f32"], ["Y_conv"]),
    ]

    inits = [
        _tensor_proto("W_mm_q", w_mm_q, _ONNX_UINT8),
        _tensor_proto("W_mm_zp", np.array(w_mm_zp, dtype=np.uint8), _ONNX_UINT8),
        _tensor_proto("W_mm_scale", np.array(w_mm_scale, dtype=np.float32), _ONNX_FLOAT),
        _tensor_proto("W_cv_q", w_cv_q, _ONNX_UINT8),
        _tensor_proto("W_cv_zp", w_cv_zp, _ONNX_UINT8),
        _tensor_proto("W_cv_scale", w_cv_scale, _ONNX_FLOAT),
    ]

    graph_parts = [
        *(_encode_bytes_field(1, n) for n in nodes),
        _encode_bytes_field(2, b"test_quant_graph"),
        *(_encode_bytes_field(5, t) for t in inits),
        _encode_bytes_field(11, _value_info_proto("X_vec", (2, 8), _ONNX_FLOAT)),
        _encode_bytes_field(11, _value_info_proto("X_img", (1, 2, 5, 5), _ONNX_FLOAT)),
        _encode_bytes_field(12, _value_info_proto("Y_mm", (2, 4), _ONNX_FLOAT)),
        _encode_bytes_field(12, _value_info_proto("Y_conv", (1, 3, 5, 5), _ONNX_FLOAT)),
    ]
    graph_bytes = b"".join(graph_parts)
    opset_bytes = _encode_bytes_field(1, b"") + _encode_tag(2, 0) + _encode_varint(13)
    meta_bytes = _encode_bytes_field(1, b"model_type") + _encode_bytes_field(2, b"fire_red_ctc")
    model_bytes = b"".join([
        _encode_tag(1, 0) + _encode_varint(7),  # ir_version=7
        _encode_bytes_field(7, graph_bytes),
        _encode_bytes_field(8, opset_bytes),
        _encode_bytes_field(14, meta_bytes),
    ])
    path.write_bytes(model_bytes)


class CudaAsrTests(unittest.TestCase):
    def test_onnx_dynamic_int8_to_fp16_matmul_and_conv_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            src = tdir / "synth.int8.onnx"
            dst = tdir / "synth.fp16.onnx"
            _build_synthetic_quant_model(src)

            stats = dequantize_dynamic_int8_to_fp16(src, dst)
            self.assertEqual(stats["convertedMatMul"], 1)
            self.assertEqual(stats["convertedConv"], 1)
            self.assertEqual(stats["prunedDql"], 2)

            out_raw = dst.read_bytes()
            self.assertIn(b"fire_red_ctc", out_raw)
            self.assertNotIn(b"DynamicQuantizeLinear", out_raw)
            self.assertNotIn(b"MatMulInteger", out_raw)
            self.assertNotIn(b"ConvInteger", out_raw)

            # Cached wrapper returns same dst without reconverting on second call
            cache_dir = tdir / ".cuda_fp16"
            cached1 = ensure_cuda_fp16_onnx(src, cache_dir)
            with patch.object(
                onnx_gpu_convert,
                "dequantize_dynamic_int8_to_fp16",
                side_effect=AssertionError("Should hit FP16 cache cleanly"),
            ):
                cached2 = ensure_cuda_fp16_onnx(src, cache_dir)
            self.assertEqual(cached1, cached2)

            rng = np.random.default_rng(7)
            x_vec = rng.normal(0.0, 1.0, size=(2, 8)).astype(np.float32)
            x_img = rng.normal(0.0, 1.0, size=(1, 2, 5, 5)).astype(np.float32)

            sess_q = ort.InferenceSession(str(src), providers=["CPUExecutionProvider"])
            sess_f16 = ort.InferenceSession(str(dst), providers=["CPUExecutionProvider"])

            y_q_mm, y_q_cv = sess_q.run(None, {"X_vec": x_vec, "X_img": x_img})
            y_f_mm, y_f_cv = sess_f16.run(None, {"X_vec": x_vec, "X_img": x_img})

            np.testing.assert_allclose(y_f_mm, y_q_mm, atol=0.08)
            np.testing.assert_allclose(y_f_cv, y_q_cv, atol=0.08)

    def test_cuda_status_and_automatic_cpu_fallback_on_recognizer_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "asr"
            runtime = BuiltinAsrRuntime(root, idle_unload_seconds=0)
            model_dir = runtime.get_model_dir("sense-voice-small-int8")
            model_dir.mkdir(parents=True, exist_ok=True)
            (model_dir / "model.int8.onnx").write_bytes(b"fake_onnx")
            (model_dir / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
            (model_dir / ".ready").write_text("ok", encoding="utf-8")

            calls: list[tuple[str, int]] = []

            def fake_create(spec, files, lang_key, *, provider: str, num_threads: int):
                calls.append((provider, num_threads))
                if provider == "cuda":
                    raise RuntimeError("CUDA out of memory")
                return "CPU_RECOGNIZER"

            with (
                patch.object(runtime, "resolve_execution_provider", return_value="cuda"),
                patch.object(runtime, "_prepare_files_for_provider", side_effect=lambda s, m, f, p: f),
                patch.object(runtime, "_create_recognizer_instance", side_effect=fake_create),
            ):
                rec = runtime.get_recognizer("auto")

            self.assertEqual(rec, "CPU_RECOGNIZER")
            self.assertEqual(calls[0][0], "cuda")
            self.assertEqual(calls[1][0], "cpu")
            self.assertGreaterEqual(calls[1][1], 2)

            status = runtime.catalog_status()
            self.assertIn("gpu", status)
            self.assertEqual(len(LOCAL_ENHANCEMENT_ADDONS), 2)

    def test_decode_floats_batch_uses_decode_streams_and_segment_progress(self):
        class FakeStream:
            def __init__(self):
                self.samples = None
                self.result = type("Res", (), {"text": ""})()

            def accept_waveform(self, sr, fl):
                self.samples = fl

        class FakeBatchRecognizer:
            def __init__(self):
                self.batch_sizes: list[int] = []

            def create_stream(self):
                return FakeStream()

            def decode_streams(self, streams):
                self.batch_sizes.append(len(streams))
                for idx, st in enumerate(streams, start=1):
                    st.result.text = f"<|zh|>第{idx}句测试"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "asr_batch"
            runtime = BuiltinAsrRuntime(root, idle_unload_seconds=0)
            fake_rec = FakeBatchRecognizer()

            with patch.object(runtime, "get_recognizer", return_value=fake_rec):
                outs = runtime.decode_floats_batch(
                    [[0.1] * 3200, [], [0.2] * 3200, [0.3] * 3200],
                    "zh",
                )
            self.assertEqual(fake_rec.batch_sizes, [3])
            self.assertEqual(outs, ["第1句测试", "", "第2句测试", "第3句测试"])

            # Verify archive VAD segmentation emits byte progress callbacks
            wav_path = Path(tmp) / "prog.wav"
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(struct.pack("<h", 800) * 16000 * 60)  # 1.92 MB -> 60s

            ticks: list[tuple[int, int]] = []
            used_vad, segs = segment_wav_archive_for_batch(
                wav_path,
                runtime,
                on_progress=lambda d, tot: ticks.append((d, tot)),
            )
            self.assertFalse(used_vad)
            self.assertGreaterEqual(len(segs), 1)
            self.assertTrue(ticks)
            self.assertEqual(ticks[-1][0], ticks[-1][1])

    def test_clean_ctc_tokens_universal_gpu_providers_and_fbank(self):
        self.assertEqual(clean_sensevoice_text("<|zh|>你好<sil>世界<blank><|en|>"), "你好世界")
        self.assertEqual(clean_sensevoice_text("别<sil>"), "别")

        wav = (0.2 * np.sin(2.0 * np.pi * 440.0 * np.arange(16000) / 16000.0)).astype(np.float32)
        fb = extract_kaldi_fbank(wav, sample_rate=16000, num_mel_bins=80, window_type="povey")
        self.assertEqual(fb.shape, (98, 80))
        self.assertTrue(np.all(np.isfinite(fb)))

        table = ["<blk>", "你", "好", "▁hi"]
        decoded = _decode_ctc_greedy(np.array([0, 1, 1, 0, 2, 3]), table, blank_id=0)
        self.assertEqual(decoded, "你好 hi")

        with tempfile.TemporaryDirectory() as tmp:
            runtime = BuiltinAsrRuntime(Path(tmp) / "asr_uni", idle_unload_seconds=0)
            runtime.set_prefer_gpu(False)
            self.assertEqual(runtime.resolve_execution_provider(), "cpu")
            self.assertEqual(runtime.active_device_label(), "CPU")

            runtime.set_prefer_gpu(True)
            with (
                patch.object(sys, "platform", "win32"),
                patch.object(cuda_runtime, "is_cuda_runtime_ready", return_value=False),
                patch.object(cuda_runtime, "probe_any_gpu", return_value=(True, "AMD Radeon RX 7800 XT", 16384, "amd")),
                patch.object(cuda_runtime, "is_directml_available", return_value=True),
            ):
                self.assertEqual(runtime.resolve_execution_provider(), "directml")
                self.assertIn("DirectML", runtime.active_device_label())

            with (
                patch.object(sys, "platform", "darwin"),
                patch.object(cuda_runtime, "probe_any_gpu", return_value=(True, "Apple M3 Pro", 18432, "apple")),
                patch.object(cuda_runtime, "is_coreml_available", return_value=True),
            ):
                self.assertEqual(runtime.resolve_execution_provider(), "coreml")
                self.assertIn("Apple CoreML", runtime.active_device_label())

    def test_import_emits_session_created_initial_detail_eta_and_async_refining(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app_data"
            root.mkdir(parents=True, exist_ok=True)
            app = create_app(root, enable_os_hotkeys=False)

            with TestClient(app, base_url="http://localhost") as client:
                runtime: BuiltinAsrRuntime = app.state.builtin_asr
                model_dir = runtime.get_model_dir("sense-voice-small-int8")
                model_dir.mkdir(parents=True, exist_ok=True)
                (model_dir / "model.int8.onnx").write_bytes(b"onnx")
                (model_dir / "tokens.txt").write_text("<blk> 0\n", encoding="utf-8")
                (model_dir / ".ready").write_text("ok", encoding="utf-8")

                # Update settings so LLM features are considered ready -> >20 utterances offload to background refining
                put_resp = client.get("/api/v1/settings")
                self.assertEqual(put_resp.status_code, 200)
                cur_settings = put_resp.json()["data"]
                cur_settings["enableLocalAsrGpu"] = False
                cur_settings["selectedLlmProviderId"] = "openai"
                cur_settings["llmProviders"]["openai"]["apiKey"] = "sk-test-123"
                cur_settings["llmProviders"]["openai"]["availableModels"] = ["gpt-4o-mini"]
                for feat in ("sentenceCorrection", "resegmentation", "keyTermHighlight"):
                    cur_settings["featureRouting"][feat]["providerId"] = "openai"
                    cur_settings["featureRouting"][feat]["modelId"] = "gpt-4o-mini"
                    cur_settings["featureRouting"][feat]["enabled"] = True
                save_resp = client.put("/api/v1/settings", json=cur_settings)
                self.assertEqual(save_resp.status_code, 200)
                self.assertFalse(app.state.builtin_asr._prefer_gpu)

                # Build 26 voiced-silence segments (0.5s speech + 0.7s silence * 26)
                speech_unit = struct.pack("<h", 900) * (16000 // 2)
                silence_unit = b"\x00\x00" * int(16000 * 0.75)
                wav_buf = io.BytesIO()
                with wave.open(wav_buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes((speech_unit + silence_unit) * 26)

                idx = 0

                def slow_decode(floats, language="auto", *, model_id=None, hotwords=()):
                    nonlocal idx
                    _ = (floats, language, model_id, hotwords)
                    idx += 1
                    import time as _t
                    _t.sleep(0.025)
                    return f"第{idx}句课堂内容"

                offloaded: list[tuple[str, int]] = []

                def fake_submit_many(session_id: str, utt_ids: list[str]) -> int:
                    offloaded.append((session_id, len(utt_ids)))
                    return len(utt_ids)

                with (
                    patch.object(runtime, "get_recognizer", return_value=object()),
                    patch.object(runtime, "decode_floats", side_effect=slow_decode),
                    patch.object(app.state.streams.pipeline, "submit_many", side_effect=fake_submit_many),
                ):
                    resp = client.post(
                        "/api/v1/sessions/import-audio?fileName=long_lecture.wav&title=AsyncTest",
                        content=wav_buf.getvalue(),
                    )
                self.assertEqual(resp.status_code, 200)
                frames = [
                    json.loads(line[5:].strip())
                    for line in resp.text.splitlines()
                    if line.startswith("data:")
                ]
                session_created = [f for f in frames if f.get("type") == "session-created"]
                self.assertEqual(len(session_created), 1)
                self.assertEqual(session_created[0]["session"]["title"], "AsyncTest")

                details = [f.get("detail", "") for f in frames if f.get("type") == "progress"]
                self.assertTrue(any("识别引擎" in d for d in details), f"Expected initial engine detail in {details}")

                etas = [
                    f["etaSeconds"]
                    for f in frames
                    if f.get("type") == "progress" and isinstance(f.get("etaSeconds"), int)
                ]
                self.assertTrue(etas, "Expected etaSeconds in progress frames")
                self.assertEqual(frames[-1]["type"], "done")
                self.assertTrue(offloaded and offloaded[0][1] > 20)

    def test_vectorized_vad_batch_db_and_sql_search_global(self):
        import asyncio
        from backend.app.providers.asr.base import pcm_has_speech
        from backend.app.providers.asr.builtin_shell import _segment_pcm_energy

        # 1. pcm_has_speech -32768 int16 overflow edge case & silence
        min_int16_pcm = struct.pack("<h", -32768) * 320
        self.assertTrue(pcm_has_speech(min_int16_pcm))
        self.assertFalse(pcm_has_speech(b"\x00\x00" * 320))
        self.assertFalse(pcm_has_speech(b""))

        speech_pcm = struct.pack("<h", 900) * 16000
        silence_pcm = b"\x00\x00" * 16000
        segs = _segment_pcm_energy(silence_pcm + speech_pcm + silence_pcm)
        self.assertEqual(len(segs), 1)

        # 2. save_finals_batch, batch filler ops, and SQL-prefiltered search_global
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app_data"
            root.mkdir(parents=True, exist_ok=True)
            app = create_app(root, enable_os_hotkeys=False)

            async def _run():
                repo = app.state.repo
                ws = await repo.create_session(None)
                sid = ws.session.id
                finals, initial = await repo.save_finals_batch(
                    sid,
                    [
                        ("default", "嗯", 0, 400),
                        ("default", "Gradient Descent 算法核心推导 100% 有效_test", 500, 2500),
                        ("spk2", "另一条微积分极限内容", 2600, 4200),
                    ],
                )
                self.assertEqual(len(finals), 3)
                self.assertIsNotNone(initial)

                uids = [f.utterance.id for f in finals]
                batch_info = await repo.utterances_raw_and_segment_batch(uids)
                self.assertEqual(set(batch_info.keys()), set(uids))

                filler_seg_map = await repo.mark_fillers_refined_batch([uids[0]], clear_text=True)
                self.assertIn(uids[0], filler_seg_map)

                # SQL-prefiltered search_global: mixed-case multi-token + literal '%' and '_'
                hits1 = await repo.search_global("gradient 100% _test")
                self.assertEqual(len(hits1), 1)
                self.assertIn("Gradient Descent", hits1[0].snippet)

                hits2 = await repo.search_global("微积分 极限")
                self.assertEqual(len(hits2), 1)
                self.assertEqual(hits2[0].kind, "utterance")

            with TestClient(app, base_url="http://localhost"):
                asyncio.run(_run())

        # 3. Ensure DirectML availability probe never loads onnxruntime DLLs into process
        with patch.object(cuda_runtime, "_DIRECTML_AVAIL_CACHE", None):
            had_ort_before = "onnxruntime" in sys.modules
            dml_flag = cuda_runtime.is_directml_available()
            status = cuda_runtime.gpu_status()
            self.assertIsInstance(dml_flag, bool)
            self.assertIn("directmlReady", status)
            if not had_ort_before:
                self.assertNotIn("onnxruntime", sys.modules)


if __name__ == "__main__":
    unittest.main()
