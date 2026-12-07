"""本地离线语音识别模型管理与多引擎推理运行时（sherpa-onnx 2.0.2）。

特性：
- 推理引擎 `sherpa-onnx` 随桌面端一起打包（Windows / macOS 免签名风险）；
- 支持多档位本地模型按需下载与随时删除，且下载前可自由选择存储盘符/路径：
  1. `sense-voice-small-int8`（默认轻量，239 MB）
  2. `qwen3-asr-0.6b-int8`（通义千问旗舰 ASR，支持原生 `hotwords`）
  3. `funasr-nano-2512-int8`（FunASR 强抗噪/方言，支持原生 `hotwords`）
  4. `fire-red-asr2-ctc-int8`（小红书 FireRedASR2-CTC，高速中文/方言/英文）
- 可选本地精度增强组件（均按需下载/可删除）：
  - `silero-vad`：Silero 神经网络端点检测（~0.6 MB），替代能量门限切句；
  - `speaker-3dspeaker`：3D-Speaker 本地声纹提取与说话人在线聚类（~38 MB）；
- 保持单活跃识别模型槽位 + 90 秒闲置自动卸载与 Windows 工作集释放，不录音时零大模型内存常驻。
"""
from __future__ import annotations

from array import array
import asyncio
from collections.abc import AsyncIterator, Sequence
import ctypes
from dataclasses import dataclass
from datetime import UTC, datetime
import gc
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile
import threading
import time

import httpx

from ..errors import AppError
from . import cuda_runtime
from .onnx_gpu_convert import ensure_cuda_fp16_onnx

logger = logging.getLogger(__name__)

DEFAULT_MODEL_ID = "sense-voice-small-int8"
MODEL_DIRNAME = "sense-voice-small-int8"
MODEL_FILENAME = "model.int8.onnx"
TOKENS_FILENAME = "tokens.txt"
READY_MARKER = ".ready"
MANIFEST_FILENAME = "models_manifest.json"
MODEL_EXPECTED_BYTES = 239_233_841
MODEL_SHA256 = "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"
TOKENS_SHA256 = "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"
CHUNK_BYTES = 524_288
CHUNK_TIMEOUT_SECONDS = 30.0
PROGRESS_INTERVAL_SECONDS = 0.12

MODEL_MIRRORS: tuple[str, ...] = (
    "https://www.modelscope.cn/models/poloniumrock/SenseVoiceSmallOnnx/resolve/master",
    "https://www.modelscope.cn/models/gomodels/sherpa-small/resolve/master/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+\|>|<\s*(?:sil|blank|sos|eos|unk)\s*>", re.IGNORECASE)
_ACTIVE_RUNTIME: BuiltinAsrRuntime | None = None


@dataclass(frozen=True)
class LocalAsrModelSpec:
    id: str
    provider_id: str
    kind: str  # "asr" | "addon"
    engine_type: str  # "sense_voice" | "qwen3_asr" | "funasr_nano" | "fire_red_ctc" | "vad" | "speaker"
    name: str
    vendor: str
    description: str
    tags: tuple[str, ...]
    dirname: str
    expected_bytes: int
    package_format: str  # "sensevoice_pair" | "tar_bz2" | "single_onnx" | "file_bundle"
    mirrors: tuple[str, ...]
    supports_hotwords: bool = False
    single_filename: str = ""
    bundle_files: tuple[str, ...] = ()


LOCAL_ASR_MODELS: tuple[LocalAsrModelSpec, ...] = (
    LocalAsrModelSpec(
        id=DEFAULT_MODEL_ID,
        provider_id="builtin-free-asr",
        kind="asr",
        engine_type="sense_voice",
        name="SenseVoice-Small（本地轻量）",
        vendor="FunASR",
        description="默认轻量级离线模型，启动快、CPU 占用低，支持中英日韩粤与自动标点。",
        tags=("默认轻量", "速度快", "支持自动标点"),
        dirname=MODEL_DIRNAME,
        expected_bytes=MODEL_EXPECTED_BYTES,
        package_format="sensevoice_pair",
        mirrors=MODEL_MIRRORS,
        supports_hotwords=False,
    ),
    LocalAsrModelSpec(
        id="qwen3-asr-0.6b-int8",
        provider_id="local-qwen3-asr",
        kind="asr",
        engine_type="qwen3_asr",
        name="Qwen3-ASR 0.6B（本地旗舰）",
        vendor="Qwen",
        description="通义千问 0.6B 语音大模型，中英混读与学术术语准确率显著提升，支持动态热词注入。",
        tags=("旗舰精度", "原生热词", "中英学术推荐"),
        dirname="qwen3-asr-0.6b-int8",
        expected_bytes=987_015_347,
        package_format="file_bundle",
        bundle_files=(
            "conv_frontend.onnx",
            "encoder.int8.onnx",
            "decoder.int8.onnx",
            "tokenizer/merges.txt",
            "tokenizer/tokenizer_config.json",
            "tokenizer/vocab.json",
        ),
        mirrors=(
            "https://www.modelscope.cn/models/jkman2023/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/master",
            "https://www.modelscope.cn/models/bujidc/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/master",
            "https://www.modelscope.cn/models/fjqz177/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/master",
            "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25.tar.bz2",
        ),
        supports_hotwords=True,
    ),
    LocalAsrModelSpec(
        id="funasr-nano-2512-int8",
        provider_id="local-funasr-nano",
        kind="asr",
        engine_type="funasr_nano",
        name="Fun-ASR-Nano（本地抗噪/方言）",
        vendor="FunASR",
        description="阿里通义实验室语音大模型，针对课堂嘈杂环境、口音与方言优化，支持前文热词偏置。",
        tags=("强抗噪", "原生热词", "方言优化"),
        dirname="funasr-nano-2512-int8",
        expected_bytes=750_635_863,
        package_format="tar_bz2",
        mirrors=(
            "https://www.modelscope.cn/models/csukuangfj/asr-models/resolve/master/sherpa-onnx-funasr-nano-int8-2025-12-30.tar.bz2",
            "https://www.modelscope.cn/models/ZhaoChaoqun/sherpa-onnx-asr-models/resolve/master/sherpa-onnx-funasr-nano-int8-2025-12-30.tar.bz2",
            "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-funasr-nano-int8-2025-12-30.tar.bz2",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-funasr-nano-int8-2025-12-30.tar.bz2",
        ),
        supports_hotwords=True,
    ),
    LocalAsrModelSpec(
        id="fire-red-asr2-ctc-int8",
        provider_id="local-firered-asr2",
        kind="asr",
        engine_type="fire_red_ctc",
        name="FireRedASR2-CTC（本地旗舰）",
        vendor="FireRed",
        description="小红书开源工业级中文/方言/英文 CTC 模型，识别精度高；开启 GPU 加速后可达约 80x 实时加速（纯 CPU 较慢）。",
        tags=("GPU 极速推荐", "中文高准", "体积均衡"),
        dirname="fire-red-asr2-ctc-int8",
        expected_bytes=520_516_278,
        package_format="tar_bz2",
        mirrors=(
            "https://www.modelscope.cn/models/csukuangfj/asr-models/resolve/master/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25.tar.bz2",
            "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25.tar.bz2",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25.tar.bz2",
        ),
        supports_hotwords=False,
    ),
)

LOCAL_ENHANCEMENT_ADDONS: tuple[LocalAsrModelSpec, ...] = (
    LocalAsrModelSpec(
        id="silero-vad",
        provider_id="addon-silero-vad",
        kind="addon",
        engine_type="vad",
        name="Silero 神经网络断句",
        vendor="FunASR",
        description="高精度语音端点检测，过滤教室空调/键盘底噪，只在真实语句停顿处断句（约 0.6 MB）。",
        tags=("防吞首字", "精准断句"),
        dirname="silero-vad",
        expected_bytes=643_854,
        package_format="single_onnx",
        single_filename="silero_vad.onnx",
        mirrors=(
            "https://www.modelscope.cn/models/liaowenbin/silero_vad/resolve/master/silero_vad.onnx",
            "https://www.modelscope.cn/models/jkman2023/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/master/silero_vad.onnx",
            "https://www.modelscope.cn/models/bujidc/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/master/silero_vad.onnx",
            "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        ),
    ),
    LocalAsrModelSpec(
        id="speaker-3dspeaker",
        provider_id="addon-speaker-3dspeaker",
        kind="addon",
        engine_type="speaker",
        name="3D-Speaker 本地说话人识别",
        vendor="FunASR",
        description="本地实时声纹聚类识别，区分师生及不同发言人并对接课堂发言人列表（约 38 MB）。",
        tags=("离线声纹", "说话人区分"),
        dirname="speaker-3dspeaker",
        expected_bytes=39_593_761,
        package_format="single_onnx",
        single_filename="3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
        mirrors=(
            "https://www.modelscope.cn/models/liaowenbin/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k/resolve/master/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
            "https://www.modelscope.cn/models/RanK37/ParrotMeet-3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx/resolve/master/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
            "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx",
        ),
    ),
)

ALL_LOCAL_SPECS: dict[str, LocalAsrModelSpec] = {
    spec.id: spec for spec in (*LOCAL_ASR_MODELS, *LOCAL_ENHANCEMENT_ADDONS)
}
LOCAL_PROVIDER_TO_MODEL: dict[str, str] = {
    spec.provider_id: spec.id for spec in LOCAL_ASR_MODELS
}


def is_local_asr_provider(provider_id: str) -> bool:
    return provider_id in LOCAL_PROVIDER_TO_MODEL


def provider_id_to_local_model_id(provider_id: str) -> str:
    return LOCAL_PROVIDER_TO_MODEL.get(provider_id, DEFAULT_MODEL_ID)


def resolve_local_model_id(provider_id: str, selected_model_id: str = "") -> str:
    candidate = (selected_model_id or "").strip()
    if candidate == "sensevoice-small-int8":
        return DEFAULT_MODEL_ID
    if candidate in ALL_LOCAL_SPECS and ALL_LOCAL_SPECS[candidate].kind == "asr":
        return candidate
    return provider_id_to_local_model_id(provider_id)


def active_builtin_asr_runtime() -> BuiltinAsrRuntime | None:
    return _ACTIVE_RUNTIME


def _sherpa_available() -> bool:
    return importlib.util.find_spec("sherpa_onnx") is not None


def _normalize_sensevoice_language(language: str) -> str:
    value = (language or "auto").strip().lower()
    if value in {"zh", "en", "ja", "ko", "yue"}:
        return value
    return "auto"


def _normalize_funasr_language(language: str) -> str:
    value = (language or "").strip().lower()
    if value == "zh":
        return "中文"
    if value == "en":
        return "英文"
    if value == "ja":
        return "日文"
    return ""


def clean_sensevoice_text(text: str) -> str:
    cleaned = _SENSEVOICE_TAG_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def format_hotwords_option(hotwords: Sequence[str], *, limit: int = 60) -> str:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in hotwords:
        word = re.sub(r"[,，\r\n\t]+", " ", str(raw or "")).strip()
        if not word or len(word) > 40:
            continue
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(word)
        if len(cleaned) >= limit:
            break
    return ",".join(cleaned)


try:
    import numpy as _np  # type: ignore
except ImportError:  # pragma: no cover
    _np = None


def pcm16le_to_floats(pcm: bytes):
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return []
    if _np is not None:
        return _np.frombuffer(pcm[:usable], dtype="<i2").astype(_np.float32) * (1.0 / 32768.0)
    samples = array("h")
    samples.frombytes(pcm[:usable])
    if sys.byteorder == "big":
        samples.byteswap()
    inv = 1.0 / 32768.0
    return [sample * inv for sample in samples]


def list_storage_drives(default_root: Path) -> list[dict]:
    """枚举当前系统中适合存放大体积离线语音模型的磁盘位置。"""
    drives: list[dict] = []
    try:
        default_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        default_usage = shutil.disk_usage(default_root if default_root.exists() else default_root.anchor or "/")
        default_free = default_usage.free
        default_total = default_usage.total
    except OSError:
        default_free = 0
        default_total = 0

    drives.append({
        "id": "default",
        "rootPath": str(default_root),
        "label": f"默认应用目录 ({default_root.drive or '/'})",
        "recommendedDir": str(default_root),
        "freeBytes": default_free,
        "totalBytes": default_total,
        "isDefault": True,
    })

    if sys.platform == "win32":
        try:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for idx in range(26):
                if not (bitmask & (1 << idx)):
                    continue
                letter = chr(ord("A") + idx)
                root_path = f"{letter}:\\"
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(root_path)
                if drive_type not in (2, 3):  # DRIVE_REMOVABLE=2, DRIVE_FIXED=3
                    continue
                try:
                    usage = shutil.disk_usage(root_path)
                except OSError:
                    continue
                recommended = str(Path(root_path) / "ZhilingModels" / "builtin-asr")
                kind_label = "移动磁盘" if drive_type == 2 else "本地磁盘"
                drives.append({
                    "id": f"drive-{letter.lower()}",
                    "rootPath": root_path,
                    "label": f"{letter}: 盘（{kind_label}）",
                    "recommendedDir": recommended,
                    "freeBytes": usage.free,
                    "totalBytes": usage.total,
                    "isDefault": False,
                })
        except Exception as exc:
            logger.debug("Failed enumerating Windows drives: %s", exc)
    elif sys.platform == "darwin":
        volumes_dir = Path("/Volumes")
        if volumes_dir.is_dir():
            for child in sorted(volumes_dir.iterdir()):
                if not child.is_dir():
                    continue
                try:
                    usage = shutil.disk_usage(child)
                except OSError:
                    continue
                recommended = str(child / "ZhilingModels" / "builtin-asr")
                drives.append({
                    "id": f"vol-{child.name}",
                    "rootPath": str(child),
                    "label": f"卷宗 {child.name}",
                    "recommendedDir": recommended,
                    "freeBytes": usage.free,
                    "totalBytes": usage.total,
                    "isDefault": False,
                })
    return drives


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _first_match(root: Path, patterns: tuple[str, ...]) -> Path | None:
    for pattern in patterns:
        direct = root / pattern
        if direct.is_file():
            return direct
    for pattern in patterns:
        matches = sorted(root.rglob(pattern))
        for match in matches:
            if match.is_file():
                return match
    return None


def _resolve_sensevoice_files(model_dir: Path) -> dict[str, Path] | None:
    model = _first_match(model_dir, ("model.int8.onnx", "model.onnx", "*.onnx"))
    tokens = _first_match(model_dir, ("tokens.txt",))
    if model and tokens:
        return {"model": model, "tokens": tokens}
    return None


def _resolve_firered_ctc_files(model_dir: Path) -> dict[str, Path] | None:
    model = _first_match(model_dir, ("model.int8.onnx", "model.onnx", "*.onnx"))
    tokens = _first_match(model_dir, ("tokens.txt",))
    if model and tokens:
        return {"model": model, "tokens": tokens}
    return None


def _resolve_qwen3_files(model_dir: Path) -> dict[str, Path] | None:
    conv = _first_match(model_dir, ("conv_frontend.onnx", "conv_frontend*.onnx"))
    encoder = _first_match(model_dir, ("encoder.int8.onnx", "encoder.onnx", "*encoder*.onnx"))
    decoder = _first_match(model_dir, ("decoder.int8.onnx", "decoder.onnx", "*decoder*.onnx"))
    vocab = _first_match(model_dir, ("vocab.json", "tokenizer.json"))
    if conv and encoder and decoder and vocab:
        return {
            "conv_frontend": conv,
            "encoder": encoder,
            "decoder": decoder,
            "tokenizer": vocab.parent,
        }
    return None


def _resolve_funasr_nano_files(model_dir: Path) -> dict[str, Path] | None:
    encoder_adaptor = _first_match(
        model_dir, ("encoder_adaptor.int8.onnx", "encoder_adaptor.onnx", "*encoder_adaptor*.onnx")
    )
    llm = _first_match(model_dir, ("llm.int8.onnx", "llm.onnx", "llm_prefill*.onnx"))
    embedding = _first_match(model_dir, ("embedding.int8.onnx", "embedding.onnx", "*embedding*.onnx"))
    vocab = _first_match(model_dir, ("vocab.json", "tokenizer.json", "tokenizer_config.json"))
    if encoder_adaptor and llm and embedding and vocab:
        return {
            "encoder_adaptor": encoder_adaptor,
            "llm": llm,
            "embedding": embedding,
            "tokenizer": vocab.parent,
        }
    return None


def _resolve_addon_file(spec: LocalAsrModelSpec, model_dir: Path) -> dict[str, Path] | None:
    if spec.single_filename:
        candidate = model_dir / spec.single_filename
        if candidate.is_file() and candidate.stat().st_size > 0:
            return {"model": candidate}
    match = _first_match(model_dir, ("*.onnx",))
    if match and match.stat().st_size > 0:
        return {"model": match}
    return None


def _resolve_spec_files(spec: LocalAsrModelSpec, model_dir: Path) -> dict[str, Path] | None:
    if spec.engine_type == "sense_voice":
        return _resolve_sensevoice_files(model_dir)
    if spec.engine_type == "fire_red_ctc":
        return _resolve_firered_ctc_files(model_dir)
    if spec.engine_type == "qwen3_asr":
        return _resolve_qwen3_files(model_dir)
    if spec.engine_type == "funasr_nano":
        return _resolve_funasr_nano_files(model_dir)
    return _resolve_addon_file(spec, model_dir)


def _safe_extract_tar_bz2(archive_path: Path, target_dir: Path) -> None:
    """安全解压 tar.bz2，拦截路径穿越，并在仅有一个顶层包装目录时自动剥离该前缀。"""
    with tarfile.open(archive_path, "r:bz2") as tf:
        members = tf.getmembers()
        top_names = {
            Path(m.name).parts[0]
            for m in members
            if m.name and not m.name.startswith("/") and Path(m.name).parts
        }
        strip_prefix = len(top_names) == 1
        target_resolved = target_dir.resolve()
        for member in members:
            if not (member.isfile() or member.isdir()):
                continue
            parts = Path(member.name).parts
            if strip_prefix and len(parts) > 1:
                rel_parts = parts[1:]
            elif strip_prefix and member.isdir():
                continue
            else:
                rel_parts = parts
            if not rel_parts:
                continue
            if any(part in ("..", "") for part in rel_parts):
                raise ValueError(f"Unsafe tar entry: {member.name}")
            dest = (target_dir.joinpath(*rel_parts)).resolve()
            if dest != target_resolved and not dest.is_relative_to(target_resolved):
                raise ValueError(f"Tar entry escapes target dir: {member.name}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            with src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=CHUNK_BYTES)


class LocalSpeakerTracker:
    """基于 sherpa-onnx SpeakerEmbeddingExtractor + SpeakerEmbeddingManager 的在线声纹聚类。"""

    def __init__(
        self,
        model_path: Path,
        *,
        expected_mode: str = "auto",
        threshold: float = 0.56,
        prefer_gpu: bool = True,
    ):
        import sherpa_onnx  # type: ignore

        cpu_threads = min(4, max(1, (os.cpu_count() or 2) // 2 or 1))
        provider = "cpu"
        num_threads = cpu_threads
        if prefer_gpu:
            if sys.platform == "win32":
                cuda_runtime.register_cuda_dll_dirs((model_path.parent.parent,))
                if cuda_runtime.is_cuda_runtime_ready((model_path.parent.parent,)):
                    provider = "cuda"
                    num_threads = 2
            elif sys.platform == "darwin" and cuda_runtime.is_coreml_available():
                provider = "coreml"
                num_threads = 2
        try:
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(model_path),
                num_threads=num_threads,
                debug=False,
                provider=provider,
            )
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        except Exception as exc:
            if provider != "cpu":
                logger.warning("%s speaker extractor init failed (%s); falling back to CPU", provider, exc)
                config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(model_path),
                    num_threads=cpu_threads,
                    debug=False,
                    provider="cpu",
                )
                self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            else:
                raise
        self._manager = sherpa_onnx.SpeakerEmbeddingManager(self._extractor.dim)
        self._threshold = threshold
        self._max_speakers = 2 if expected_mode == "dual" else 8
        self._next_idx = 1
        self._last_speaker: str | None = None
        self._lock = threading.Lock()

    def identify(self, samples, sample_rate: int = 16000) -> str | None:
        n = len(samples)
        if n < int(sample_rate * 0.55):
            return self._last_speaker
        with self._lock:
            stream = self._extractor.create_stream()
            try:
                stream.accept_waveform(sample_rate, samples)
                stream.input_finished()
                if not self._extractor.is_ready(stream):
                    return self._last_speaker
                emb = self._extractor.compute(stream)
            finally:
                del stream

            matched = self._manager.search(emb, self._threshold)
            if matched:
                self._last_speaker = matched
                return matched

            if self._manager.num_speakers < self._max_speakers:
                spk_name = f"local_spk_{self._next_idx}"
                self._next_idx += 1
                self._manager.add(spk_name, emb)
                self._last_speaker = spk_name
                return spk_name

            fallback = self._manager.search(emb, 0.25)
            if fallback:
                self._last_speaker = fallback
                return fallback
            return self._last_speaker or "local_spk_1"


class BuiltinAsrRuntime:
    def __init__(
        self,
        root: Path,
        *,
        mirrors: tuple[str, ...] | None = None,
        verify_sha256: bool = True,
        idle_unload_seconds: float = 90.0,
    ):
        global _ACTIVE_RUNTIME
        self.root = root
        self.model_dir = root / MODEL_DIRNAME
        self.mirrors = mirrors or MODEL_MIRRORS
        self.verify_sha256 = verify_sha256
        self._idle_unload_seconds = max(0.0, float(idle_unload_seconds))
        self._last_used_at = 0.0
        self._idle_timer: threading.Timer | None = None
        self._install_lock = asyncio.Lock()
        self._recognizer_lock = threading.Lock()
        self._recognizers: dict[str, object] = {}
        self._active_providers: dict[str, str] = {}
        self._prefer_gpu = True
        self._gpu_fallback_reason: str | None = None
        self._manifest_path = root / MANIFEST_FILENAME
        cuda_runtime.register_cuda_dll_dirs(self._cuda_search_roots())
        _ACTIVE_RUNTIME = self

    @property
    def model_path(self) -> Path:
        return self.model_dir / MODEL_FILENAME

    @property
    def tokens_path(self) -> Path:
        return self.model_dir / TOKENS_FILENAME

    @property
    def ready_marker(self) -> Path:
        return self.model_dir / READY_MARKER

    def _read_manifest(self) -> dict:
        if not self._manifest_path.is_file():
            return {"models": {}, "preferredBaseDir": str(self.root)}
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("models", {})
                data.setdefault("preferredBaseDir", str(self.root))
                return data
        except (OSError, ValueError):
            pass
        return {"models": {}, "preferredBaseDir": str(self.root)}

    def _write_manifest(self, data: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp_path = self._manifest_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self._manifest_path)

    def _spec_mirrors(self, spec: LocalAsrModelSpec) -> tuple[str, ...]:
        if spec.id == DEFAULT_MODEL_ID and self.mirrors:
            return self.mirrors
        return spec.mirrors

    def get_model_dir(self, model_id: str) -> Path:
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")
        manifest = self._read_manifest()
        entry = (manifest.get("models") or {}).get(model_id)
        if isinstance(entry, dict) and isinstance(entry.get("dir"), str) and entry["dir"].strip():
            candidate = Path(entry["dir"].strip())
            if candidate.exists():
                return candidate
        if model_id == DEFAULT_MODEL_ID:
            return self.model_dir
        preferred = Path(manifest.get("preferredBaseDir") or self.root)
        default_cand = self.root / spec.dirname
        if default_cand.exists():
            return default_cand
        return preferred / spec.dirname

    def is_model_ready(self, model_id: str) -> bool:
        if not _sherpa_available():
            return False
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            return False
        model_dir = self.get_model_dir(model_id)
        try:
            marker = model_dir / READY_MARKER
            if not marker.is_file():
                return False
            resolved = _resolve_spec_files(spec, model_dir)
            if not resolved:
                return False
            return all(path.exists() for path in resolved.values())
        except OSError:
            return False

    def ready(self, model_id: str = DEFAULT_MODEL_ID) -> bool:
        return self.is_model_ready(model_id)

    def require(self, model_id: str = DEFAULT_MODEL_ID) -> None:
        if not _sherpa_available():
            raise AppError(
                503,
                "ASR_DEPENDENCY_UNAVAILABLE",
                "当前运行环境缺少本地语音推理引擎 sherpa-onnx，请重新安装桌面应用",
            )
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")
        is_ready = self.ready() if model_id == DEFAULT_MODEL_ID else self.is_model_ready(model_id)
        if not is_ready:
            raise AppError(409, "ASR_ADDON_REQUIRED", f"请先下载本地语音识别模型（{spec.name}）")

    def list_storage_drives(self) -> list[dict]:
        return list_storage_drives(self.root)

    def set_preferred_base_dir(self, base_dir: Path) -> None:
        manifest = self._read_manifest()
        manifest["preferredBaseDir"] = str(base_dir)
        self._write_manifest(manifest)

    def _cuda_search_roots(self) -> tuple[Path, ...]:
        roots: list[Path] = [self.root]
        manifest = self._read_manifest()
        preferred = str(manifest.get("preferredBaseDir") or "").strip()
        if preferred:
            p = Path(preferred)
            if p not in roots:
                roots.append(p)
        return tuple(roots)

    def set_prefer_gpu(self, enabled: bool) -> None:
        next_val = bool(enabled)
        if next_val == self._prefer_gpu:
            return
        self._prefer_gpu = next_val
        self.unload()

    def resolve_execution_provider(self, *, prefer_gpu: bool | None = None) -> str:
        want_gpu = self._prefer_gpu if prefer_gpu is None else bool(prefer_gpu)
        if not want_gpu:
            return "cpu"
        if sys.platform == "win32":
            if cuda_runtime.is_cuda_runtime_ready(self._cuda_search_roots()):
                return "cuda"
            det, _name, _vram, _vendor = cuda_runtime.probe_any_gpu()
            if det and cuda_runtime.is_directml_available():
                return "directml"
            return "cpu"
        if sys.platform == "darwin":
            return "coreml" if cuda_runtime.is_coreml_available() else "cpu"
        if cuda_runtime.is_cuda_runtime_ready(self._cuda_search_roots()):
            return "cuda"
        return "cpu"

    def active_device_label(self) -> str:
        prov = self.resolve_execution_provider()
        if prov == "cpu":
            return "CPU"
        _det, name, _vram, _vendor = cuda_runtime.probe_any_gpu()
        short_name = (
            name.replace("NVIDIA GeForce ", "")
            .replace("AMD Radeon(TM) ", "")
            .replace("AMD Radeon ", "")
            .replace("Intel(R) ", "")
            .strip()
        )
        if prov == "cuda":
            return f"GPU ({short_name or 'CUDA'})"
        if prov == "directml":
            return f"GPU · DirectML ({short_name or 'DX12'})"
        if prov == "coreml":
            return f"Apple CoreML ({short_name or 'macOS'})"
        return "CPU"

    def catalog_status(self) -> dict:
        manifest = self._read_manifest()
        preferred = str(manifest.get("preferredBaseDir") or self.root)
        drives = self.list_storage_drives()
        models = []
        for spec in LOCAL_ASR_MODELS:
            installed = self.is_model_ready(spec.id)
            model_dir = self.get_model_dir(spec.id)
            size_bytes = _dir_size_bytes(model_dir) if installed else 0
            models.append({
                "id": spec.id,
                "providerId": spec.provider_id,
                "kind": spec.kind,
                "engineType": spec.engine_type,
                "name": spec.name,
                "vendor": spec.vendor,
                "description": spec.description,
                "tags": list(spec.tags),
                "expectedBytes": spec.expected_bytes,
                "installed": installed,
                "installDir": str(model_dir) if installed else "",
                "installedSizeBytes": size_bytes,
                "supportsHotwords": spec.supports_hotwords,
            })
        addons = []
        for spec in LOCAL_ENHANCEMENT_ADDONS:
            installed = self.is_model_ready(spec.id)
            model_dir = self.get_model_dir(spec.id)
            size_bytes = _dir_size_bytes(model_dir) if installed else 0
            addons.append({
                "id": spec.id,
                "providerId": spec.provider_id,
                "kind": spec.kind,
                "engineType": spec.engine_type,
                "name": spec.name,
                "vendor": spec.vendor,
                "description": spec.description,
                "tags": list(spec.tags),
                "expectedBytes": spec.expected_bytes,
                "installed": installed,
                "installDir": str(model_dir) if installed else "",
                "installedSizeBytes": size_bytes,
                "supportsHotwords": False,
            })
        gpu = cuda_runtime.gpu_status(
            self._cuda_search_roots(),
            active_provider=self.resolve_execution_provider(),
            gpu_enabled=self._prefer_gpu,
        )
        return {
            "sherpaAvailable": _sherpa_available(),
            "preferredBaseDir": preferred,
            "drives": drives,
            "models": models,
            "addons": addons,
            "gpu": gpu,
        }

    def _schedule_idle_unload_locked(self, delay: float | None = None) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if self._idle_unload_seconds <= 0 or not self._recognizers:
            return
        wait_s = self._idle_unload_seconds if delay is None else max(0.02, float(delay))
        timer = threading.Timer(wait_s, self._on_idle_unload_timer)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    @staticmethod
    def _release_memory_to_os() -> None:
        gc.collect()
        if sys.platform == "win32":
            try:
                handle = ctypes.windll.kernel32.GetCurrentProcess()
                ctypes.windll.kernel32.SetProcessWorkingSetSize(
                    handle, ctypes.c_size_t(-1), ctypes.c_size_t(-1)
                )
            except Exception:
                pass

    def _on_idle_unload_timer(self) -> None:
        should_release = False
        with self._recognizer_lock:
            self._idle_timer = None
            if not self._recognizers:
                return
            elapsed = time.monotonic() - self._last_used_at
            if elapsed < self._idle_unload_seconds:
                self._schedule_idle_unload_locked(self._idle_unload_seconds - elapsed)
                return
            self._recognizers.clear()
            should_release = True
        if should_release:
            self._release_memory_to_os()
            logger.info(
                "Unloaded idle local ASR ONNX recognizer after %.1fs inactivity",
                self._idle_unload_seconds,
            )

    def unload(self) -> int:
        with self._recognizer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            count = len(self._recognizers)
            self._recognizers.clear()
        if count > 0:
            self._release_memory_to_os()
        return count

    def _prepare_files_for_provider(
        self, spec: LocalAsrModelSpec, model_dir: Path, files: dict[str, Path], provider: str,
    ) -> dict[str, Path]:
        if provider not in ("cuda", "directml", "coreml"):
            return files
        cache_dir = model_dir / ".cuda_fp16"
        converted = dict(files)
        if spec.engine_type in ("sense_voice", "fire_red_ctc"):
            converted["model"] = ensure_cuda_fp16_onnx(files["model"], cache_dir)
        elif spec.engine_type == "qwen3_asr":
            converted["encoder"] = ensure_cuda_fp16_onnx(files["encoder"], cache_dir)
            converted["decoder"] = ensure_cuda_fp16_onnx(files["decoder"], cache_dir)
        elif spec.engine_type == "funasr_nano":
            converted["encoder_adaptor"] = ensure_cuda_fp16_onnx(files["encoder_adaptor"], cache_dir)
            converted["llm"] = ensure_cuda_fp16_onnx(files["llm"], cache_dir)
        return converted

    def _create_recognizer_instance(
        self, spec: LocalAsrModelSpec, files: dict[str, Path], lang_key: str, *, provider: str, num_threads: int,
    ):
        import sherpa_onnx  # type: ignore

        if spec.engine_type == "sense_voice":
            return sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(files["model"]),
                tokens=str(files["tokens"]),
                num_threads=num_threads,
                sample_rate=16000,
                use_itn=True,
                language=lang_key,
                provider=provider,
                debug=False,
            )
        if spec.engine_type == "fire_red_ctc":
            return sherpa_onnx.OfflineRecognizer.from_fire_red_asr_ctc(
                model=str(files["model"]),
                tokens=str(files["tokens"]),
                num_threads=num_threads,
                decoding_method="greedy_search",
                provider=provider,
                debug=False,
            )
        if spec.engine_type == "qwen3_asr":
            return sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=str(files["conv_frontend"]),
                encoder=str(files["encoder"]),
                decoder=str(files["decoder"]),
                tokenizer=str(files["tokenizer"]),
                num_threads=num_threads,
                sample_rate=16000,
                feature_dim=128,
                max_total_len=512,
                max_new_tokens=160,
                provider=provider,
                debug=False,
            )
        if spec.engine_type == "funasr_nano":
            return sherpa_onnx.OfflineRecognizer.from_funasr_nano(
                encoder_adaptor=str(files["encoder_adaptor"]),
                llm=str(files["llm"]),
                embedding=str(files["embedding"]),
                tokenizer=str(files["tokenizer"]),
                num_threads=num_threads,
                sample_rate=16000,
                feature_dim=80,
                language=_normalize_funasr_language(lang_key),
                itn=True,
                provider=provider,
                debug=False,
            )
        raise AppError(400, "ASR_UNSUPPORTED_MODEL", f"不支持的本地模型引擎类型：{spec.engine_type}")

    def _build_directml_recognizer(
        self, spec: LocalAsrModelSpec, files: dict[str, Path], lang_key: str,
    ):
        from .directml_asr import DirectMLOfflineRecognizer

        return DirectMLOfflineRecognizer(
            engine_type=spec.engine_type,
            model_path=files["model"],
            tokens_path=files["tokens"],
            language=lang_key,
            use_itn=True,
        )

    def _build_recognizer(self, spec: LocalAsrModelSpec, lang_key: str, *, prefer_gpu: bool | None = None):
        model_dir = self.get_model_dir(spec.id)
        files = _resolve_spec_files(spec, model_dir)
        if not files:
            raise AppError(409, "ASR_ADDON_REQUIRED", f"模型文件不完整，请重新下载（{spec.name}）")
        cpu_threads = min(8, max(2, (os.cpu_count() or 4) // 2))
        provider = self.resolve_execution_provider(prefer_gpu=prefer_gpu)
        if provider == "cuda":
            try:
                gpu_files = self._prepare_files_for_provider(spec, model_dir, files, "cuda")
                recognizer = self._create_recognizer_instance(
                    spec, gpu_files, lang_key, provider="cuda", num_threads=2
                )
                self._gpu_fallback_reason = None
                logger.info("Initialized local ASR recognizer %s on CUDA GPU (FP16)", spec.id)
                return recognizer
            except Exception as exc:
                self._gpu_fallback_reason = str(exc)
                logger.warning("CUDA GPU initialization failed for %s (%s); falling back", spec.id, exc)
                if spec.engine_type in ("fire_red_ctc", "sense_voice") and cuda_runtime.is_directml_available():
                    try:
                        dml_files = self._prepare_files_for_provider(spec, model_dir, files, "directml")
                        rec = self._build_directml_recognizer(spec, dml_files, lang_key)
                        logger.info("Initialized local ASR recognizer %s on DirectML GPU (FP16)", spec.id)
                        return rec
                    except Exception as dml_exc:
                        logger.warning("DirectML fallback failed for %s (%s)", spec.id, dml_exc)
        elif provider == "directml":
            if spec.engine_type in ("fire_red_ctc", "sense_voice"):
                try:
                    dml_files = self._prepare_files_for_provider(spec, model_dir, files, "directml")
                    rec = self._build_directml_recognizer(spec, dml_files, lang_key)
                    self._gpu_fallback_reason = None
                    logger.info("Initialized local ASR recognizer %s on DirectML GPU (FP16)", spec.id)
                    return rec
                except Exception as exc:
                    self._gpu_fallback_reason = str(exc)
                    logger.warning("DirectML GPU initialization failed for %s (%s); falling back to CPU", spec.id, exc)
        elif provider == "coreml":
            try:
                coreml_files = self._prepare_files_for_provider(spec, model_dir, files, "coreml")
                rec = self._create_recognizer_instance(
                    spec, coreml_files, lang_key, provider="coreml", num_threads=2
                )
                self._gpu_fallback_reason = None
                logger.info("Initialized local ASR recognizer %s on Apple CoreML (FP16)", spec.id)
                return rec
            except Exception as exc:
                self._gpu_fallback_reason = str(exc)
                logger.warning("CoreML initialization failed for %s (%s); falling back to CPU", spec.id, exc)
        return self._create_recognizer_instance(
            spec, files, lang_key, provider="cpu", num_threads=cpu_threads
        )

    def get_recognizer(self, language: str = "auto", *, model_id: str = DEFAULT_MODEL_ID):
        self.require(model_id)
        spec = ALL_LOCAL_SPECS[model_id]
        lang_key = _normalize_sensevoice_language(language)
        cache_key = lang_key if model_id == DEFAULT_MODEL_ID else f"{model_id}:{lang_key}"
        with self._recognizer_lock:
            self._last_used_at = time.monotonic()
            cached = self._recognizers.get(cache_key)
            if cached is not None:
                self._schedule_idle_unload_locked()
                return cached
            if self._recognizers:
                # 仅保留单个模型识别会话，切换模型/语言前先释放旧模型内存
                self._recognizers.clear()
                self._release_memory_to_os()
            recognizer = self._build_recognizer(spec, lang_key)
            self._recognizers[cache_key] = recognizer
            self._schedule_idle_unload_locked()
            return recognizer

    def decode_floats(
        self,
        floats,
        language: str = "auto",
        *,
        model_id: str = DEFAULT_MODEL_ID,
        hotwords: Sequence[str] = (),
    ) -> str:
        if len(floats) == 0:
            return ""
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")
        recognizer = self.get_recognizer(language, model_id=model_id)
        hotwords_str = format_hotwords_option(hotwords) if spec.supports_hotwords else ""
        with self._recognizer_lock:
            stream = recognizer.create_stream()
            try:
                if hotwords_str and hasattr(stream, "set_option"):
                    try:
                        stream.set_option("hotwords", hotwords_str)
                    except Exception:
                        pass
                stream.accept_waveform(16000, floats)
                recognizer.decode_stream(stream)
                raw_text = getattr(stream.result, "text", "") or ""
            finally:
                del stream
            self._last_used_at = time.monotonic()
            self._schedule_idle_unload_locked()
        return clean_sensevoice_text(raw_text)

    def decode_floats_batch(
        self,
        floats_list: Sequence,
        language: str = "auto",
        *,
        model_id: str = DEFAULT_MODEL_ID,
        hotwords: Sequence[str] = (),
    ) -> list[str]:
        if not floats_list:
            return []
        # 兼容单元测试中对 runtime.decode_floats 的实例级 patch/mock
        if "decode_floats" in self.__dict__:
            return [
                self.decode_floats(fl, language, model_id=model_id, hotwords=hotwords)
                for fl in floats_list
            ]
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")
        recognizer = self.get_recognizer(language, model_id=model_id)
        hotwords_str = format_hotwords_option(hotwords) if spec.supports_hotwords else ""
        results = [""] * len(floats_list)
        non_empty_indices: list[int] = []
        streams: list[object] = []
        with self._recognizer_lock:
            try:
                for idx, fl in enumerate(floats_list):
                    if fl is None or len(fl) == 0:
                        continue
                    stream = recognizer.create_stream()
                    if hotwords_str and hasattr(stream, "set_option"):
                        try:
                            stream.set_option("hotwords", hotwords_str)
                        except Exception:
                            pass
                    stream.accept_waveform(16000, fl)
                    non_empty_indices.append(idx)
                    streams.append(stream)
                if streams:
                    if hasattr(recognizer, "decode_streams"):
                        recognizer.decode_streams(streams)
                    else:
                        for stream in streams:
                            recognizer.decode_stream(stream)
                    for idx, stream in zip(non_empty_indices, streams):
                        raw_text = getattr(getattr(stream, "result", None), "text", "") or ""
                        results[idx] = clean_sensevoice_text(raw_text)
            finally:
                streams.clear()
            self._last_used_at = time.monotonic()
            self._schedule_idle_unload_locked()
        return results

    async def download_cuda_runtime_stream(
        self,
        client: httpx.AsyncClient,
        target_base_dir: str | None = None,
    ) -> AsyncIterator[dict]:
        base_dir = self._validate_target_base_dir(target_base_dir)
        if target_base_dir and target_base_dir.strip():
            self.set_preferred_base_dir(base_dir)
        dest_dir = base_dir / cuda_runtime.CUDA_ADDON_DIRNAME
        async with self._install_lock:
            if cuda_runtime.is_cuda_runtime_ready((base_dir, self.root)):
                yield {
                    "type": "progress",
                    "stage": "ready",
                    "downloadedBytes": 1,
                    "totalBytes": 1,
                    "percent": 100,
                }
                yield {"type": "done", "data": True}
                return
            try:
                async for evt in cuda_runtime.download_cuda_runtime_stream(client, dest_dir):
                    yield evt
            except Exception as exc:
                logger.warning("CUDA runtime download failed: %s", exc)
                raise AppError(
                    502,
                    "ASR_ADDON_DOWNLOAD_FAILED",
                    f"CUDA 12 运行库下载或安装失败：{exc}",
                ) from exc

    def decode_pcm(
        self,
        pcm: bytes,
        language: str = "auto",
        *,
        model_id: str = DEFAULT_MODEL_ID,
        hotwords: Sequence[str] = (),
    ) -> str:
        floats = pcm16le_to_floats(pcm)
        return self.decode_floats(floats, language, model_id=model_id, hotwords=hotwords)

    def create_vad(self, sample_rate: int = 16000):
        if not self.is_model_ready("silero-vad"):
            return None
        spec = ALL_LOCAL_SPECS["silero-vad"]
        files = _resolve_addon_file(spec, self.get_model_dir("silero-vad"))
        if not files:
            return None
        import sherpa_onnx  # type: ignore

        silero_cfg = sherpa_onnx.SileroVadModelConfig(
            model=str(files["model"]),
            threshold=0.45,
            min_silence_duration=0.65,
            min_speech_duration=0.25,
            window_size=512,
            max_speech_duration=12.0,
        )
        vad_cfg = sherpa_onnx.VadModelConfig(
            silero_vad=silero_cfg,
            sample_rate=sample_rate,
            num_threads=1,
            provider="cpu",
            debug=False,
        )
        return sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=60)

    def create_speaker_tracker(self, expected_mode: str = "auto") -> LocalSpeakerTracker | None:
        if not self.is_model_ready("speaker-3dspeaker"):
            return None
        spec = ALL_LOCAL_SPECS["speaker-3dspeaker"]
        files = _resolve_addon_file(spec, self.get_model_dir("speaker-3dspeaker"))
        if not files:
            return None
        return LocalSpeakerTracker(
            files["model"],
            expected_mode=expected_mode,
            prefer_gpu=self._prefer_gpu,
        )

    def _warmup(self, model_id: str = DEFAULT_MODEL_ID) -> None:
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            return
        if spec.kind == "asr":
            self.get_recognizer("auto", model_id=model_id)
        elif spec.id == "silero-vad":
            self.create_vad()
        elif spec.id == "speaker-3dspeaker":
            self.create_speaker_tracker()

    def _validate_target_base_dir(self, target_base_dir: str | None) -> Path:
        if not target_base_dir or not target_base_dir.strip():
            manifest = self._read_manifest()
            preferred = str(manifest.get("preferredBaseDir") or "").strip()
            return Path(preferred) if preferred else self.root
        candidate = Path(target_base_dir.strip()).expanduser()
        if not candidate.is_absolute():
            raise AppError(400, "ASR_INVALID_STORAGE_PATH", "存储路径必须是绝对路径")
        anchor = Path(candidate.anchor)
        if anchor and not anchor.exists():
            raise AppError(400, "ASR_INVALID_STORAGE_PATH", f"目标磁盘不存在或未就绪：{anchor}")
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate

    def delete_model(self, model_id: str) -> dict:
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")

        with self._recognizer_lock:
            keys_to_drop = [
                key
                for key in list(self._recognizers.keys())
                if (model_id == DEFAULT_MODEL_ID and ":" not in key) or key.startswith(f"{model_id}:")
            ]
            for key in keys_to_drop:
                self._recognizers.pop(key, None)
            if not self._recognizers and self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
        if keys_to_drop:
            self._release_memory_to_os()

        model_dir = self.get_model_dir(model_id)
        if model_dir.exists() and model_dir.name == spec.dirname:
            try:
                shutil.rmtree(model_dir)
            except OSError as exc:
                raise AppError(500, "ASR_MODEL_DELETE_FAILED", f"删除模型文件失败：{exc}") from exc

        manifest = self._read_manifest()
        models_map = manifest.get("models")
        if isinstance(models_map, dict) and model_id in models_map:
            models_map.pop(model_id, None)
            self._write_manifest(manifest)

        return self.catalog_status()

    async def download_model_stream(
        self,
        client: httpx.AsyncClient,
        model_id: str = DEFAULT_MODEL_ID,
        target_base_dir: str | None = None,
    ) -> AsyncIterator[dict]:
        if not _sherpa_available():
            raise AppError(
                503,
                "ASR_DEPENDENCY_UNAVAILABLE",
                "当前运行环境缺少本地语音推理引擎 sherpa-onnx，请重新安装桌面应用",
            )
        spec = ALL_LOCAL_SPECS.get(model_id)
        if spec is None:
            raise AppError(404, "ASR_MODEL_NOT_FOUND", f"未知的本地模型：{model_id}")

        base_dir = self._validate_target_base_dir(target_base_dir)
        if target_base_dir and target_base_dir.strip():
            self.set_preferred_base_dir(base_dir)

        async with self._install_lock:
            if self.is_model_ready(model_id):
                existing_dir = self.get_model_dir(model_id)
                size = _dir_size_bytes(existing_dir) or spec.expected_bytes
                yield {
                    "type": "progress",
                    "stage": "ready",
                    "downloadedBytes": size,
                    "totalBytes": size,
                    "percent": 100,
                }
                yield {"type": "done", "data": True}
                return

            if model_id == DEFAULT_MODEL_ID and not target_base_dir and base_dir == self.root:
                dest_dir = self.model_dir
            else:
                dest_dir = base_dir / spec.dirname
            dest_dir.mkdir(parents=True, exist_ok=True)

            if spec.package_format == "sensevoice_pair":
                async for evt in self._download_sensevoice_pair(client, spec, dest_dir):
                    yield evt
                return

            yield {
                "type": "progress",
                "stage": "connecting",
                "downloadedBytes": 0,
                "totalBytes": spec.expected_bytes,
                "percent": 0,
            }

            archive_or_onnx = dest_dir / (
                spec.single_filename if spec.package_format == "single_onnx" else f"{spec.id}.tar.bz2"
            )
            part_file = dest_dir / f"{archive_or_onnx.name}.part"
            last_error: Exception | None = None
            downloaded_ok = False
            downloaded_format = spec.package_format
            final_total = spec.expected_bytes

            for url in self._spec_mirrors(spec):
                is_bundle = bool(spec.bundle_files) and not url.endswith(".tar.bz2")
                if is_bundle:
                    bundle_parts: list[tuple[Path, Path]] = []
                    try:
                        bytes_got = 0
                        expected_total = max(1, spec.expected_bytes)
                        last_emit = 0.0
                        last_percent = -1
                        timeout = httpx.Timeout(
                            connect=20.0, read=CHUNK_TIMEOUT_SECONDS, write=20.0, pool=20.0
                        )
                        base_url = url.rstrip("/")
                        for rel_path in spec.bundle_files:
                            target_path = (dest_dir / rel_path).resolve()
                            if not target_path.is_relative_to(dest_dir.resolve()):
                                raise ValueError(f"Unsafe bundle file path: {rel_path}")
                            target_path.parent.mkdir(parents=True, exist_ok=True)
                            part_path = target_path.with_name(f"{target_path.name}.part")
                            part_path.unlink(missing_ok=True)
                            bundle_parts.append((part_path, target_path))
                            file_bytes = 0
                            async with client.stream(
                                "GET",
                                f"{base_url}/{rel_path}",
                                follow_redirects=True,
                                timeout=timeout,
                            ) as response:
                                response.raise_for_status()
                                content_length = response.headers.get("content-length")
                                with part_path.open("wb") as fh:
                                    async for chunk in response.aiter_bytes(CHUNK_BYTES):
                                        if not chunk:
                                            continue
                                        fh.write(chunk)
                                        file_bytes += len(chunk)
                                        bytes_got += len(chunk)
                                        expected_total = max(expected_total, bytes_got)
                                        percent = min(98, int(bytes_got * 100 / expected_total))
                                        now = time.monotonic()
                                        if (now - last_emit) >= PROGRESS_INTERVAL_SECONDS or percent > last_percent:
                                            last_emit = now
                                            last_percent = percent
                                            yield {
                                                "type": "progress",
                                                "stage": "downloading",
                                                "downloadedBytes": bytes_got,
                                                "totalBytes": expected_total,
                                                "percent": percent,
                                            }
                            if file_bytes <= 0:
                                raise ValueError(f"downloaded bundle file is empty: {rel_path}")
                            if content_length and content_length.isdigit() and file_bytes != int(content_length):
                                raise ValueError(
                                    f"incomplete bundle file {rel_path}: got {file_bytes}, expected {content_length}"
                                )
                        for part_path, target_path in bundle_parts:
                            part_path.replace(target_path)
                        final_total = bytes_got
                        downloaded_format = "file_bundle"
                        downloaded_ok = True
                        logger.info("Downloaded %s bundle (%d bytes) from %s", model_id, bytes_got, url)
                        break
                    except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
                        last_error = exc
                        logger.warning("%s bundle download failed from %s: %s", model_id, url, exc)
                        for part_path, _target_path in bundle_parts:
                            part_path.unlink(missing_ok=True)
                    continue

                part_file.unlink(missing_ok=True)
                try:
                    bytes_got = 0
                    expected_total = spec.expected_bytes
                    last_emit = 0.0
                    last_percent = -1
                    timeout = httpx.Timeout(connect=20.0, read=CHUNK_TIMEOUT_SECONDS, write=20.0, pool=20.0)
                    async with client.stream("GET", url, follow_redirects=True, timeout=timeout) as response:
                        response.raise_for_status()
                        content_length = response.headers.get("content-length")
                        if content_length and content_length.isdigit() and int(content_length) > 0:
                            expected_total = int(content_length)
                        with part_file.open("wb") as fh:
                            async for chunk in response.aiter_bytes(CHUNK_BYTES):
                                if not chunk:
                                    continue
                                fh.write(chunk)
                                bytes_got += len(chunk)
                                percent = min(98, int(bytes_got * 100 / max(1, expected_total)))
                                now = time.monotonic()
                                if (now - last_emit) >= PROGRESS_INTERVAL_SECONDS or percent > last_percent:
                                    last_emit = now
                                    last_percent = percent
                                    yield {
                                        "type": "progress",
                                        "stage": "downloading",
                                        "downloadedBytes": bytes_got,
                                        "totalBytes": expected_total,
                                        "percent": percent,
                                    }
                    if bytes_got <= 0:
                        raise ValueError("downloaded file is empty")
                    if content_length and content_length.isdigit() and bytes_got != int(content_length):
                        raise ValueError(
                            f"incomplete download: got {bytes_got}, expected {content_length}"
                        )
                    final_total = bytes_got
                    downloaded_format = "tar_bz2" if url.endswith(".tar.bz2") else spec.package_format
                    downloaded_ok = True
                    logger.info("Downloaded %s (%d bytes) from %s", model_id, bytes_got, url)
                    break
                except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
                    last_error = exc
                    logger.warning("%s download failed from %s: %s", model_id, url, exc)
                    part_file.unlink(missing_ok=True)

            if not downloaded_ok:
                raise AppError(
                    502,
                    "ASR_ADDON_DOWNLOAD_FAILED",
                    f"模型「{spec.name}」下载失败，请检查网络连接或更换磁盘重试",
                ) from last_error

            yield {
                "type": "progress",
                "stage": "verifying",
                "downloadedBytes": final_total,
                "totalBytes": final_total,
                "percent": 99,
            }

            try:
                if downloaded_format == "tar_bz2":
                    part_file.replace(archive_or_onnx)
                    await asyncio.to_thread(_safe_extract_tar_bz2, archive_or_onnx, dest_dir)
                    archive_or_onnx.unlink(missing_ok=True)
                elif downloaded_format != "file_bundle":
                    part_file.replace(archive_or_onnx)
                if not _resolve_spec_files(spec, dest_dir):
                    raise ValueError("downloaded files missing required ONNX/tokenizer files")
            except Exception as exc:
                part_file.unlink(missing_ok=True)
                archive_or_onnx.unlink(missing_ok=True)
                raise AppError(
                    500,
                    "ASR_MODEL_LOAD_FAILED",
                    f"模型「{spec.name}」校验或解压失败，请重新下载",
                ) from exc

            (dest_dir / READY_MARKER).write_text(f"{spec.id}\n", encoding="utf-8")
            manifest = self._read_manifest()
            models_map = manifest.setdefault("models", {})
            models_map[spec.id] = {
                "dir": str(dest_dir),
                "sizeBytes": _dir_size_bytes(dest_dir),
                "updatedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }
            self._write_manifest(manifest)

            yield {
                "type": "progress",
                "stage": "starting",
                "downloadedBytes": final_total,
                "totalBytes": final_total,
                "percent": 100,
            }

            try:
                await asyncio.to_thread(self._warmup, spec.id)
            except Exception as exc:
                (dest_dir / READY_MARKER).unlink(missing_ok=True)
                logger.warning("%s warmup failed: %s", spec.id, exc)
                raise AppError(
                    500,
                    "ASR_MODEL_LOAD_FAILED",
                    f"模型「{spec.name}」初始化加载失败，请删除后重新下载",
                ) from exc

            yield {
                "type": "progress",
                "stage": "ready",
                "downloadedBytes": final_total,
                "totalBytes": final_total,
                "percent": 100,
            }
            yield {"type": "done", "data": True}

    async def _download_sensevoice_pair(
        self,
        client: httpx.AsyncClient,
        spec: LocalAsrModelSpec,
        dest_dir: Path,
    ) -> AsyncIterator[dict]:
        tokens_part = dest_dir / f"{TOKENS_FILENAME}.part"
        model_part = dest_dir / f"{MODEL_FILENAME}.part"
        tokens_target = dest_dir / TOKENS_FILENAME
        model_target = dest_dir / MODEL_FILENAME
        marker_target = dest_dir / READY_MARKER

        yield {
            "type": "progress",
            "stage": "connecting",
            "downloadedBytes": 0,
            "totalBytes": MODEL_EXPECTED_BYTES,
            "percent": 0,
        }

        last_error: Exception | None = None
        downloaded_ok = False
        final_total = MODEL_EXPECTED_BYTES

        for mirror in self._spec_mirrors(spec):
            base = mirror.rstrip("/")
            tokens_part.unlink(missing_ok=True)
            model_part.unlink(missing_ok=True)
            try:
                tokens_bytes, tokens_digest = await self._download_small_file(
                    client, f"{base}/{TOKENS_FILENAME}", tokens_part
                )
                decoded_tokens = tokens_part.read_text(encoding="utf-8")
                if not decoded_tokens.strip():
                    raise ValueError("tokens.txt is empty")
                if self.verify_sha256 and tokens_digest != TOKENS_SHA256:
                    raise ValueError(f"tokens.txt checksum mismatch: {tokens_digest}")

                model_bytes = 0
                model_hasher = hashlib.sha256()
                expected_model_bytes = MODEL_EXPECTED_BYTES
                last_emit = 0.0
                last_percent = -1

                timeout = httpx.Timeout(connect=20.0, read=CHUNK_TIMEOUT_SECONDS, write=20.0, pool=20.0)
                async with client.stream(
                    "GET",
                    f"{base}/{MODEL_FILENAME}",
                    follow_redirects=True,
                    timeout=timeout,
                ) as response:
                    response.raise_for_status()
                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit() and int(content_length) > 0:
                        expected_model_bytes = int(content_length)
                    final_total = tokens_bytes + expected_model_bytes

                    with model_part.open("wb") as fh:
                        async for chunk in response.aiter_bytes(CHUNK_BYTES):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            model_hasher.update(chunk)
                            model_bytes += len(chunk)
                            combined = tokens_bytes + model_bytes
                            percent = min(99, int(combined * 100 / max(1, final_total)))
                            now = time.monotonic()
                            if (now - last_emit) >= PROGRESS_INTERVAL_SECONDS or percent > last_percent:
                                last_emit = now
                                last_percent = percent
                                yield {
                                    "type": "progress",
                                    "stage": "downloading",
                                    "downloadedBytes": combined,
                                    "totalBytes": final_total,
                                    "percent": percent,
                                }

                if model_bytes <= 0:
                    raise ValueError("downloaded model file is empty")
                if content_length and content_length.isdigit() and model_bytes != int(content_length):
                    raise ValueError(
                        f"incomplete model download: got {model_bytes}, expected {content_length}"
                    )
                model_digest = model_hasher.hexdigest()
                if self.verify_sha256 and model_digest != MODEL_SHA256:
                    raise ValueError(f"model.int8.onnx checksum mismatch: {model_digest}")

                final_total = tokens_bytes + model_bytes
                downloaded_ok = True
                logger.info("Downloaded SenseVoice model (%d bytes) from %s", model_bytes, base)
                break
            except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
                last_error = exc
                logger.warning("SenseVoice download failed from %s: %s", base, exc)
                tokens_part.unlink(missing_ok=True)
                model_part.unlink(missing_ok=True)

        if not downloaded_ok:
            raise AppError(
                502,
                "ASR_ADDON_DOWNLOAD_FAILED",
                "本地语音模型下载失败，请检查网络连接后重试",
            ) from last_error

        yield {
            "type": "progress",
            "stage": "verifying",
            "downloadedBytes": final_total,
            "totalBytes": final_total,
            "percent": 99,
        }

        tokens_part.replace(tokens_target)
        model_part.replace(model_target)
        marker_target.write_text("sense-voice-small-int8\n", encoding="utf-8")

        manifest = self._read_manifest()
        models_map = manifest.setdefault("models", {})
        models_map[DEFAULT_MODEL_ID] = {
            "dir": str(dest_dir),
            "sizeBytes": _dir_size_bytes(dest_dir),
            "updatedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        self._write_manifest(manifest)

        with self._recognizer_lock:
            self._recognizers.clear()

        yield {
            "type": "progress",
            "stage": "starting",
            "downloadedBytes": final_total,
            "totalBytes": final_total,
            "percent": 100,
        }

        try:
            await asyncio.to_thread(self._warmup, DEFAULT_MODEL_ID)
        except Exception as exc:
            marker_target.unlink(missing_ok=True)
            model_target.unlink(missing_ok=True)
            tokens_target.unlink(missing_ok=True)
            logger.warning("SenseVoice warmup failed: %s", exc)
            raise AppError(
                500,
                "ASR_MODEL_LOAD_FAILED",
                "本地语音模型加载失败，文件可能已损坏，请重新下载",
            ) from exc

        yield {
            "type": "progress",
            "stage": "ready",
            "downloadedBytes": final_total,
            "totalBytes": final_total,
            "percent": 100,
        }
        yield {"type": "done", "data": True}

    async def download_stream(
        self,
        client: httpx.AsyncClient,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        target_base_dir: str | None = None,
    ) -> AsyncIterator[dict]:
        async for evt in self.download_model_stream(
            client, model_id=model_id, target_base_dir=target_base_dir
        ):
            yield evt

    async def _download_small_file(
        self, client: httpx.AsyncClient, url: str, target: Path
    ) -> tuple[int, str]:
        total = 0
        hasher = hashlib.sha256()
        timeout = httpx.Timeout(connect=20.0, read=CHUNK_TIMEOUT_SECONDS, write=20.0, pool=20.0)
        async with client.stream("GET", url, follow_redirects=True, timeout=timeout) as response:
            response.raise_for_status()
            with target.open("wb") as fh:
                async for chunk in response.aiter_bytes(65_536):
                    if chunk:
                        fh.write(chunk)
                        hasher.update(chunk)
                        total += len(chunk)
        return total, hasher.hexdigest()

    async def install(
        self,
        client: httpx.AsyncClient,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        target_base_dir: str | None = None,
    ) -> None:
        async for _event in self.download_model_stream(
            client, model_id=model_id, target_base_dir=target_base_dir
        ):
            pass
