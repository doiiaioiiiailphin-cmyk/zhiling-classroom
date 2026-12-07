"""Unit and integration tests for ONNX INT8->FP16 GPU conversion, CUDA runtime, and batched ASR."""
from __future__ import annotations

from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np
import onnxruntime as ort

from backend.app.providers.asr.builtin_shell import segment_wav_archive_for_batch
from backend.app.services import cuda_runtime
from backend.app.services.builtin_asr import BuiltinAsrRuntime, LOCAL_ENHANCEMENT_ADDONS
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


if __name__ == "__main__":
    unittest.main()
