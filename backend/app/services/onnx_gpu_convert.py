"""Pure-Python / NumPy ONNX dynamic-INT8 to FP16 dequantizer for Tensor-Core CUDA acceleration.

Transforms CPU-bound ONNX dynamic quantization subgraphs:
    DynamicQuantizeLinear(x) -> (x_q, x_scale, x_zp)
    MatMulInteger / ConvInteger(x_q, W_q, x_zp, W_zp) -> Cast -> Mul(x_scale * W_scale) -> y_f32
into GPU-native FP16 operators:
    Cast(x -> float16) -> MatMul / Conv(x_f16, W_f16) -> Cast(y_f16 -> float32)

Requires zero external packages beyond NumPy and preserves all ModelProto / GraphProto
metadata_props (used by sherpa-onnx), opset imports, and non-quantized subgraphs verbatim.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import mmap
import os
from pathlib import Path
import struct
import time

import numpy as np

logger = logging.getLogger(__name__)

_CONVERTER_VERSION = "fp16_v1"

# ONNX TensorProto DataType enum
_ONNX_FLOAT = 1
_ONNX_UINT8 = 2
_ONNX_INT8 = 3
_ONNX_FLOAT16 = 10

# ONNX AttributeProto AttributeType enum
_ATTR_INT = 2


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _encode_tag(field_num: int, wire_type: int) -> bytes:
    return _encode_varint((field_num << 3) | wire_type)


def _encode_bytes_field(field_num: int, payload: bytes) -> bytes:
    return _encode_tag(field_num, 2) + _encode_varint(len(payload)) + payload


def _read_varint(buf: memoryview | bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _iter_raw_field_spans(buf: memoryview | bytes, start: int = 0, end: int | None = None):
    """Yield pure-integer (field_num, wire_type, rec_start, rec_end, val_start_or_int, val_end) spans."""
    pos = start
    limit = len(buf) if end is None else end
    while pos < limit:
        rec_start = pos
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 7
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, rec_start, pos, val, 0
        elif wire_type == 1:
            val_start = pos
            pos += 8
            yield field_num, wire_type, rec_start, pos, val_start, pos
        elif wire_type == 2:
            ln, pos = _read_varint(buf, pos)
            val_start = pos
            pos += ln
            yield field_num, wire_type, rec_start, pos, val_start, pos
        elif wire_type == 5:
            val_start = pos
            pos += 4
            yield field_num, wire_type, rec_start, pos, val_start, pos
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type} at offset {rec_start}")


def _iter_raw_fields(buf: memoryview | bytes):
    """Yield (field_num, wire_type, raw_record_bytes, value_bytes_or_int)."""
    mv = buf if isinstance(buf, memoryview) else memoryview(buf)
    for fn, wt, rec_start, rec_end, val_or_start, val_end in _iter_raw_field_spans(mv):
        if wt == 0:
            yield fn, wt, mv[rec_start:rec_end], val_or_start
        else:
            yield fn, wt, mv[rec_start:rec_end], mv[val_or_start:val_end]


@dataclass
class _NodeMeta:
    index: int
    raw_bytes: bytes
    op_type: str
    name: str
    inputs: list[str]
    outputs: list[str]
    attr_raws: list[bytes]


def _parse_node_meta(raw: memoryview, index: int) -> _NodeMeta:
    inputs: list[str] = []
    outputs: list[str] = []
    op_type = ""
    name = ""
    attr_raws: list[bytes] = []
    for fn, wt, rec, val in _iter_raw_fields(raw):
        if fn == 1 and wt == 2:
            inputs.append(bytes(val).decode("utf-8", errors="replace"))
        elif fn == 2 and wt == 2:
            outputs.append(bytes(val).decode("utf-8", errors="replace"))
        elif fn == 3 and wt == 2:
            name = bytes(val).decode("utf-8", errors="replace")
        elif fn == 4 and wt == 2:
            op_type = bytes(val).decode("utf-8", errors="replace")
        elif fn == 5 and wt == 2:
            attr_raws.append(bytes(rec))
    return _NodeMeta(
        index=index,
        raw_bytes=bytes(raw),
        op_type=op_type,
        name=name,
        inputs=inputs,
        outputs=outputs,
        attr_raws=attr_raws,
    )


def _tensor_name_only(raw: memoryview) -> str:
    for fn, wt, _rec, val in _iter_raw_fields(raw):
        if fn == 8 and wt == 2:
            return bytes(val).decode("utf-8", errors="replace")
    return ""


def _tensor_shape_only(raw: memoryview) -> tuple[str, tuple[int, ...]]:
    """Extract TensorProto (name, shape) without decoding bulk tensor data."""
    name = ""
    dims: list[int] = []
    for fn, wt, _rec, val in _iter_raw_fields(raw):
        if fn == 1:
            if wt == 0:
                dims.append(int(val))
            elif wt == 2:
                sub = val
                p = 0
                while p < len(sub):
                    d, p = _read_varint(sub, p)
                    dims.append(int(d))
        elif fn == 8 and wt == 2:
            name = bytes(val).decode("utf-8", errors="replace")
    return name, tuple(dims)


def _decode_tensor_array(raw: bytes | memoryview) -> tuple[str, np.ndarray]:
    """Decode an ONNX TensorProto into (name, numpy ndarray) with zero-copy raw_data view."""
    mv = raw if isinstance(raw, memoryview) else memoryview(raw)
    dims: list[int] = []
    dtype = 0
    name = ""
    raw_data: memoryview | None = None
    float_parts: list[bytes] = []
    int32_vals: list[int] = []

    for fn, wt, _rec, val in _iter_raw_fields(mv):
        if fn == 1:
            if wt == 0:
                dims.append(int(val))
            elif wt == 2:
                sub = val
                p = 0
                while p < len(sub):
                    d, p = _read_varint(sub, p)
                    dims.append(int(d))
        elif fn == 2 and wt == 0:
            dtype = int(val)
        elif fn == 4:
            float_parts.append(bytes(val))
        elif fn == 5:
            if wt == 0:
                iv = int(val) & 0xFFFFFFFF
                if iv >= 0x80000000:
                    iv -= 0x100000000
                int32_vals.append(iv)
            elif wt == 2:
                sub = val
                p = 0
                while p < len(sub):
                    iv, p = _read_varint(sub, p)
                    iv &= 0xFFFFFFFF
                    if iv >= 0x80000000:
                        iv -= 0x100000000
                    int32_vals.append(iv)
        elif fn == 8 and wt == 2:
            name = bytes(val).decode("utf-8", errors="replace")
        elif fn == 9 and wt == 2:
            raw_data = val

    shape = tuple(dims)
    if raw_data is not None:
        dt_map = {
            _ONNX_FLOAT: np.dtype("<f4"),
            _ONNX_UINT8: np.dtype("uint8"),
            _ONNX_INT8: np.dtype("int8"),
            _ONNX_FLOAT16: np.dtype("<f2"),
            6: np.dtype("<i4"),
            7: np.dtype("<i8"),
        }
        np_dt = dt_map.get(dtype)
        if np_dt is None:
            raise ValueError(f"Unsupported ONNX raw_data tensor dtype={dtype} ({name})")
        arr = np.frombuffer(raw_data, dtype=np_dt)
        return name, arr.reshape(shape) if shape else arr.reshape(())

    if float_parts:
        joined = b"".join(float_parts)
        arr = np.frombuffer(joined, dtype="<f4")
        return name, arr.reshape(shape) if shape else (arr[0] if arr.size == 1 else arr)

    if int32_vals:
        if dtype == _ONNX_UINT8:
            arr = np.array(int32_vals, dtype=np.uint8)
        elif dtype == _ONNX_INT8:
            arr = np.array(int32_vals, dtype=np.int8)
        else:
            arr = np.array(int32_vals, dtype=np.int32)
        return name, arr.reshape(shape) if shape else (arr[0] if arr.size == 1 else arr)

    return name, np.array(0, dtype=np.float32)


def _tensor_proto_fp16_header(name: str, shape: tuple[int, ...], raw_nbytes: int) -> bytes:
    """Serialize TensorProto header fields + raw_data length prefix (without payload copy)."""
    parts = [_encode_tag(1, 0) + _encode_varint(int(d)) for d in shape]
    parts.append(_encode_tag(2, 0) + _encode_varint(_ONNX_FLOAT16))
    parts.append(_encode_bytes_field(8, name.encode("utf-8")))
    parts.append(_encode_tag(9, 2))
    parts.append(_encode_varint(raw_nbytes))
    return b"".join(parts)


def _build_tensor_proto_fp16(name: str, arr_f16: np.ndarray) -> bytes:
    """Serialize a FLOAT16 TensorProto with raw_data."""
    arr_le = np.ascontiguousarray(arr_f16, dtype="<f2")
    raw_bytes = arr_le.tobytes()
    return _tensor_proto_fp16_header(name, arr_le.shape, len(raw_bytes)) + raw_bytes


def _build_int_attr(attr_name: str, value: int) -> bytes:
    return b"".join([
        _encode_bytes_field(1, attr_name.encode("utf-8")),
        _encode_tag(3, 0) + _encode_varint(value),
        _encode_tag(20, 0) + _encode_varint(_ATTR_INT),
    ])


def _build_node_proto(
    op_type: str,
    inputs: list[str],
    outputs: list[str],
    *,
    name: str = "",
    attr_bytes: list[bytes] | None = None,
) -> bytes:
    parts: list[bytes] = []
    for inp in inputs:
        parts.append(_encode_bytes_field(1, inp.encode("utf-8")))
    for out in outputs:
        parts.append(_encode_bytes_field(2, out.encode("utf-8")))
    if name:
        parts.append(_encode_bytes_field(3, name.encode("utf-8")))
    parts.append(_encode_bytes_field(4, op_type.encode("utf-8")))
    if attr_bytes:
        for attr in attr_bytes:
            # attr_bytes are complete field-5 NodeProto records if extracted from attr_raws,
            # or un-wrapped AttributeProto payloads if prefixed explicitly.
            parts.append(attr)
    return b"".join(parts)


def file_contains_dynamic_int8(src_path: Path) -> bool:
    """Quick streaming scan to check whether an ONNX model contains dynamic INT8 CPU-only operators."""
    try:
        chunk_size = 4 * 1024 * 1024
        overlap = 32
        tail = b""
        with src_path.open("rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    return False
                window = tail + chunk if tail else chunk
                if b"MatMulInteger" in window or b"ConvInteger" in window:
                    return True
                tail = window[-overlap:] if len(window) >= overlap else window
    except OSError:
        return False


def dequantize_dynamic_int8_to_fp16(src_path: Path, dst_path: Path) -> dict[str, int]:
    """Convert dynamic-INT8 MatMulInteger/ConvInteger subgraphs in an ONNX model to FP16 MatMul/Conv."""
    t0 = time.monotonic()
    src_size = int(src_path.stat().st_size)
    if src_size <= 0:
        raise ValueError(f"Empty ONNX file: {src_path}")

    f_src = src_path.open("rb")
    mm = mmap.mmap(f_src.fileno(), 0, access=mmap.ACCESS_READ)
    init_span_by_name: dict[str, tuple[int, int]] = {}
    small_decoded_inits: dict[str, np.ndarray] = {}

    try:
        with memoryview(mm) as model_mv:
            model_prefix_parts: list[bytes] = []
            model_suffix_parts: list[bytes] = []
            graph_span: tuple[int, int] | None = None

            for fn, _wt, rec_start, rec_end, val_start, val_end in _iter_raw_field_spans(model_mv):
                if fn == 7 and graph_span is None:
                    graph_span = (val_start, val_end)
                elif graph_span is None:
                    model_prefix_parts.append(mm[rec_start:rec_end])
                else:
                    model_suffix_parts.append(mm[rec_start:rec_end])

            if graph_span is None:
                raise ValueError(f"Missing GraphProto in ONNX file: {src_path}")

            nodes: list[_NodeMeta] = []
            init_shape_by_name: dict[str, tuple[int, ...]] = {}
            init_order: list[str] = []
            other_graph_parts: list[tuple[int, bytes]] = []  # (kind: 0=before_nodes, 1=after_nodes)

            g_start, g_end = graph_span
            for fn, wt, rec_start, rec_end, val_start, val_end in _iter_raw_field_spans(model_mv, g_start, g_end):
                if fn == 1 and wt == 2:
                    with model_mv[val_start:val_end] as node_mv:
                        nodes.append(_parse_node_meta(node_mv, len(nodes)))
                elif fn == 5 and wt == 2:
                    with model_mv[val_start:val_end] as tensor_mv:
                        tname, tshape = _tensor_shape_only(tensor_mv)
                    init_span_by_name[tname] = (val_start, val_end)
                    init_shape_by_name[tname] = tshape
                    init_order.append(tname)
                else:
                    # Preserve graph name (2), doc_string (10), input (11), output (12), value_info (13), etc.
                    pos_tag = 0 if fn in (2, 10) else 1
                    other_graph_parts.append((pos_tag, mm[rec_start:rec_end]))

            # Map tensor producers & consumers
            dql_by_q: dict[str, _NodeMeta] = {}
            consumers_by_tensor: dict[str, list[_NodeMeta]] = {}
            for nd in nodes:
                for inp in nd.inputs:
                    if inp:
                        consumers_by_tensor.setdefault(inp, []).append(nd)
                if nd.op_type == "DynamicQuantizeLinear" and nd.outputs:
                    dql_by_q[nd.outputs[0]] = nd

            def get_small_init(tname: str) -> np.ndarray | None:
                span = init_span_by_name.get(tname) if tname else None
                if span is None:
                    return None
                cached = small_decoded_inits.get(tname)
                if cached is None:
                    s_off, e_off = span
                    with model_mv[s_off:e_off] as t_mv:
                        _, arr = _decode_tensor_array(t_mv)
                        cached = np.array(arr, copy=True)
                        del arr
                    small_decoded_inits[tname] = cached
                return cached

            # Locate convertible MatMulInteger / ConvInteger subgraphs
            removed_indices: set[int] = set()
            replacements: dict[int, list[bytes]] = {}
            dql_needs_fp16_cast: dict[int, tuple[str, str]] = {}  # dql_idx -> (orig_x, x_fp16_name)
            dql_indices: set[int] = set()

            # Defer FP16 weight conversion until streaming write:
            # (w_fp16_name, w_q_name, w_scale_name, w_zp_name, is_conv, header_bytes, fp16_nbytes)
            fp16_recipes: list[tuple[str, str, str, str, bool, bytes, int]] = []
            fp16_init_by_key: dict[tuple[str, str, str], str] = {}
            used_init_names: set[str] = set(init_order)
            seq = 0

            def next_unique_name(prefix: str) -> str:
                nonlocal seq
                seq += 1
                candidate = f"{prefix}__gpu_{seq}"
                while candidate in used_init_names:
                    seq += 1
                    candidate = f"{prefix}__gpu_{seq}"
                used_init_names.add(candidate)
                return candidate

            cast_to_f16_attr = _encode_bytes_field(5, _build_int_attr("to", _ONNX_FLOAT16))
            cast_to_f32_attr = _encode_bytes_field(5, _build_int_attr("to", _ONNX_FLOAT))

            converted_matmul = 0
            converted_conv = 0

            for nd in nodes:
                if nd.op_type not in ("MatMulInteger", "ConvInteger"):
                    continue
                if len(nd.inputs) < 2 or not nd.outputs:
                    continue
                x_q = nd.inputs[0]
                w_q_name = nd.inputs[1]
                dql = dql_by_q.get(x_q)
                if dql is None or w_q_name not in init_span_by_name or len(dql.inputs) < 1 or len(dql.outputs) < 2:
                    continue

                x_scale_name = dql.outputs[1]
                w_zp_name = nd.inputs[3] if len(nd.inputs) > 3 else ""
                w_zp_arr = get_small_init(w_zp_name) if w_zp_name else None

                # Expected downstream chain: y_q -> Cast -> Mul(cast, scale_mul_out)
                q_consumers = consumers_by_tensor.get(nd.outputs[0], [])
                if len(q_consumers) != 1 or q_consumers[0].op_type != "Cast":
                    continue
                cast_node = q_consumers[0]
                if not cast_node.outputs:
                    continue
                cast_consumers = consumers_by_tensor.get(cast_node.outputs[0], [])
                if len(cast_consumers) != 1 or cast_consumers[0].op_type != "Mul":
                    continue
                out_mul = cast_consumers[0]
                if len(out_mul.inputs) != 2 or not out_mul.outputs:
                    continue

                scale_mul_out = (
                    out_mul.inputs[1] if out_mul.inputs[0] == cast_node.outputs[0] else out_mul.inputs[0]
                )
                scale_mul_candidates = [
                    c
                    for c in consumers_by_tensor.get(x_scale_name, [])
                    if c.op_type == "Mul" and c.outputs and c.outputs[0] == scale_mul_out
                ]
                if not scale_mul_candidates:
                    continue
                scale_mul = scale_mul_candidates[0]
                w_scale_name = (
                    scale_mul.inputs[1] if scale_mul.inputs[0] == x_scale_name else scale_mul.inputs[0]
                )
                w_scale_arr = get_small_init(w_scale_name)
                if w_scale_arr is None:
                    continue

                is_conv = nd.op_type == "ConvInteger"
                cache_key = (w_q_name, w_scale_name, w_zp_name)
                w_fp16_name = fp16_init_by_key.get(cache_key)
                if w_fp16_name is None:
                    w_shape = init_shape_by_name.get(w_q_name, ())
                    scale_shape = np.asarray(w_scale_arr, dtype=np.float32).shape
                    zp_shape = np.asarray(w_zp_arr, dtype=np.float32).shape if w_zp_arr is not None else ()
                    if is_conv and len(w_shape) >= 2:
                        out_ch = w_shape[0]
                        scale_np = np.asarray(w_scale_arr, dtype=np.float32)
                        if scale_np.size == out_ch and scale_np.ndim >= 1 and scale_np.squeeze().shape == (out_ch,):
                            scale_shape = (out_ch,) + (1,) * (len(w_shape) - 1)
                        if w_zp_arr is not None:
                            zp_np = np.asarray(w_zp_arr, dtype=np.float32)
                            if zp_np.size == out_ch and zp_np.ndim >= 1 and zp_np.squeeze().shape == (out_ch,):
                                zp_shape = (out_ch,) + (1,) * (len(w_shape) - 1)
                    out_shape = np.broadcast_shapes(w_shape, zp_shape, scale_shape)
                    out_elems = 1 if out_shape == () else math.prod(out_shape)
                    fp16_nbytes = int(out_elems * 2)
                    w_fp16_name = next_unique_name(w_q_name)
                    header_bytes = _tensor_proto_fp16_header(w_fp16_name, out_shape, fp16_nbytes)
                    fp16_recipes.append(
                        (w_fp16_name, w_q_name, w_scale_name, w_zp_name, is_conv, header_bytes, fp16_nbytes)
                    )
                    fp16_init_by_key[cache_key] = w_fp16_name

                # Shared Cast(orig_x -> float16) at the DynamicQuantizeLinear site
                dql_indices.add(dql.index)
                if dql.index not in dql_needs_fp16_cast:
                    orig_x = dql.inputs[0]
                    x_fp16_name = next_unique_name(f"{dql.outputs[0]}_f16")
                    dql_needs_fp16_cast[dql.index] = (orig_x, x_fp16_name)
                else:
                    _, x_fp16_name = dql_needs_fp16_cast[dql.index]

                target_op = "Conv" if is_conv else "MatMul"
                y_fp16_name = next_unique_name(f"{out_mul.outputs[0]}_f16")
                y_final_name = out_mul.outputs[0]

                op_node_bytes = _build_node_proto(
                    target_op,
                    [x_fp16_name, w_fp16_name],
                    [y_fp16_name],
                    name=nd.name,
                    attr_bytes=nd.attr_raws if target_op == "Conv" else None,
                )
                cast_out_bytes = _build_node_proto(
                    "Cast",
                    [y_fp16_name],
                    [y_final_name],
                    attr_bytes=[cast_to_f32_attr],
                )

                removed_indices.add(nd.index)
                removed_indices.add(cast_node.index)
                if len(consumers_by_tensor.get(scale_mul_out, [])) <= 1:
                    removed_indices.add(scale_mul.index)
                replacements[out_mul.index] = [op_node_bytes, cast_out_bytes]

                if target_op == "MatMul":
                    converted_matmul += 1
                else:
                    converted_conv += 1

            if converted_matmul == 0 and converted_conv == 0:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_dst = dst_path.with_suffix(".onnx.tmp")
                with tmp_dst.open("wb") as f_out:
                    for off in range(0, src_size, 4 * 1024 * 1024):
                        f_out.write(mm[off : min(src_size, off + 4 * 1024 * 1024)])
                os.replace(tmp_dst, dst_path)
                return {"convertedMatMul": 0, "convertedConv": 0, "prunedDql": 0, "outputBytes": int(dst_path.stat().st_size)}

            # Check which DynamicQuantizeLinear nodes still have live consumers outside removed nodes
            live_inputs: set[str] = set()
            for nd in nodes:
                if nd.index in removed_indices or nd.index in replacements or nd.index in dql_indices:
                    continue
                for inp in nd.inputs:
                    if inp:
                        live_inputs.add(inp)

            pruned_dql = 0
            for dql_idx in dql_indices:
                dql = nodes[dql_idx]
                orig_x, x_fp16_name = dql_needs_fp16_cast[dql_idx]
                cast_in_bytes = _build_node_proto(
                    "Cast",
                    [orig_x],
                    [x_fp16_name],
                    attr_bytes=[cast_to_f16_attr],
                )
                still_used = any(out in live_inputs for out in dql.outputs)
                if still_used:
                    replacements[dql_idx] = [dql.raw_bytes, cast_in_bytes]
                else:
                    replacements[dql_idx] = [cast_in_bytes]
                    pruned_dql += 1

            # Serialize surviving / replacement nodes and track actually referenced initializers
            final_nodes_records: list[bytes] = []
            referenced_tensors: set[str] = set()

            def _record_node(node_payload: bytes) -> None:
                final_nodes_records.append(_encode_bytes_field(1, node_payload))
                with memoryview(node_payload) as node_payload_mv:
                    for fn, wt, _rec, val in _iter_raw_fields(node_payload_mv):
                        if fn == 1 and wt == 2:
                            referenced_tensors.add(bytes(val).decode("utf-8", errors="replace"))

            for idx, nd in enumerate(nodes):
                if idx in replacements:
                    for rep in replacements[idx]:
                        _record_node(rep)
                elif idx not in removed_indices:
                    final_nodes_records.append(_encode_bytes_field(1, nd.raw_bytes))
                    for inp in nd.inputs:
                        if inp:
                            referenced_tensors.add(inp)

            # Compute exact GraphProto length up front without copying 1.4GB+ tensor buffers
            kept_init_names = [tname for tname in init_order if tname in referenced_tensors and tname in init_span_by_name]
            kept_init_tags = [
                _encode_tag(5, 2) + _encode_varint(init_span_by_name[tname][1] - init_span_by_name[tname][0])
                for tname in kept_init_names
            ]
            kept_recipes = [r for r in fp16_recipes if r[0] in referenced_tensors]
            kept_recipe_tags = [
                _encode_tag(5, 2) + _encode_varint(len(header_bytes) + fp16_nbytes)
                for _fn, _wq, _ws, _wz, _ic, header_bytes, fp16_nbytes in kept_recipes
            ]

            graph_len = (
                sum(len(rec) for pos_tag, rec in other_graph_parts if pos_tag == 0)
                + sum(len(rec) for rec in final_nodes_records)
                + sum(
                    len(tag) + (init_span_by_name[tname][1] - init_span_by_name[tname][0])
                    for tag, tname in zip(kept_init_tags, kept_init_names)
                )
                + sum(len(tag) + len(r[5]) + r[6] for tag, r in zip(kept_recipe_tags, kept_recipes))
                + sum(len(rec) for pos_tag, rec in other_graph_parts if pos_tag == 1)
            )
            if graph_len >= 0x7FFF_FFFF:
                logger.warning("Converted ONNX GraphProto is >= 2GB (%d bytes), may exceed protobuf limit", graph_len)

            dst_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_dst = dst_path.with_suffix(".onnx.tmp")

            with tmp_dst.open("wb") as fh:
                for p in model_prefix_parts:
                    fh.write(p)
                fh.write(_encode_tag(7, 2))
                fh.write(_encode_varint(graph_len))
                for pos_tag, rec in other_graph_parts:
                    if pos_tag == 0:
                        fh.write(rec)
                for rec in final_nodes_records:
                    fh.write(rec)
                final_nodes_records.clear()

                for tag, tname in zip(kept_init_tags, kept_init_names):
                    fh.write(tag)
                    s_off, e_off = init_span_by_name[tname]
                    for off in range(s_off, e_off, 4 * 1024 * 1024):
                        fh.write(mm[off : min(e_off, off + 4 * 1024 * 1024)])

                for tag, (w_fp16_name, w_q_name, w_scale_name, w_zp_name, is_conv, header_bytes, fp16_nbytes) in zip(
                    kept_recipe_tags, kept_recipes
                ):
                    s_off, e_off = init_span_by_name[w_q_name]
                    with model_mv[s_off:e_off] as wq_mv:
                        _, w_q_arr = _decode_tensor_array(wq_mv)
                        w_f32 = w_q_arr.astype(np.float32)
                        del w_q_arr
                    w_scale_arr = small_decoded_inits[w_scale_name]
                    w_zp_arr = small_decoded_inits.get(w_zp_name) if w_zp_name else None

                    scale_f32 = np.asarray(w_scale_arr, dtype=np.float32)
                    zp_f32 = (
                        np.asarray(w_zp_arr, dtype=np.float32)
                        if w_zp_arr is not None
                        else np.array(0.0, dtype=np.float32)
                    )
                    if is_conv and w_f32.ndim >= 2:
                        out_ch = w_f32.shape[0]
                        if scale_f32.size == out_ch and scale_f32.ndim >= 1 and scale_f32.squeeze().shape == (out_ch,):
                            scale_f32 = scale_f32.reshape((out_ch,) + (1,) * (w_f32.ndim - 1))
                        if zp_f32.size == out_ch and zp_f32.ndim >= 1 and zp_f32.squeeze().shape == (out_ch,):
                            zp_f32 = zp_f32.reshape((out_ch,) + (1,) * (w_f32.ndim - 1))

                    dequant = (w_f32 - zp_f32) * scale_f32
                    del w_f32
                    arr_le = np.ascontiguousarray(np.clip(dequant, -65504.0, 65504.0), dtype="<f2")
                    del dequant
                    if arr_le.nbytes != fp16_nbytes:
                        raise ValueError(
                            f"FP16 size mismatch for {w_fp16_name}: expected {fp16_nbytes}, got {arr_le.nbytes}"
                        )
                    fh.write(tag)
                    fh.write(header_bytes)
                    with memoryview(arr_le) as arr_mv:
                        with arr_mv.cast("B") as byte_mv:
                            fh.write(byte_mv)
                    del arr_le

                for pos_tag, rec in other_graph_parts:
                    if pos_tag == 1:
                        fh.write(rec)
                for p in model_suffix_parts:
                    fh.write(p)

            os.replace(tmp_dst, dst_path)
    finally:
        small_decoded_inits.clear()
        init_span_by_name.clear()
        mm.close()
        f_src.close()

    out_bytes = int(dst_path.stat().st_size)

    elapsed = time.monotonic() - t0
    logger.info(
        "Converted ONNX INT8->FP16 (%s -> %s) in %.2fs: matmul=%d conv=%d pruned_dql=%d size=%.1fMB",
        src_path.name,
        dst_path.name,
        elapsed,
        converted_matmul,
        converted_conv,
        pruned_dql,
        out_bytes / (1024 * 1024),
    )
    return {
        "convertedMatMul": converted_matmul,
        "convertedConv": converted_conv,
        "prunedDql": pruned_dql,
        "outputBytes": out_bytes,
    }


def ensure_cuda_fp16_onnx(src_path: Path, cache_dir: Path) -> Path:
    """Return a cached GPU-native FP16 ONNX path if src_path uses dynamic INT8 quantization."""
    if not src_path.is_file() or not file_contains_dynamic_int8(src_path):
        return src_path

    cache_dir.mkdir(parents=True, exist_ok=True)
    base_stem = src_path.stem[:-5] if src_path.stem.endswith(".int8") else src_path.stem
    dst_path = cache_dir / f"{base_stem}.fp16.onnx"
    meta_path = cache_dir / f"{base_stem}.fp16.meta.json"

    st = src_path.stat()
    expected_sig = {
        "version": _CONVERTER_VERSION,
        "srcName": src_path.name,
        "srcBytes": int(st.st_size),
        "srcMtimeNs": int(st.st_mtime_ns),
    }
    if dst_path.is_file() and meta_path.is_file():
        try:
            saved = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                isinstance(saved, dict)
                and all(saved.get(k) == v for k, v in expected_sig.items())
                and dst_path.stat().st_size > 64
            ):
                return dst_path
        except (OSError, ValueError):
            pass

    stats = dequantize_dynamic_int8_to_fp16(src_path, dst_path)
    meta_path.write_text(json.dumps({**expected_sig, **stats}, ensure_ascii=False), encoding="utf-8")
    return dst_path
