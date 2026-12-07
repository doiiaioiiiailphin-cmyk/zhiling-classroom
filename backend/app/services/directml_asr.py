"""Cross-vendor Windows DirectML (DirectX 12) ONNX ASR recognizer for AMD / Intel / NVIDIA GPUs."""
from __future__ import annotations

from functools import lru_cache
import logging
from pathlib import Path
import re
from types import SimpleNamespace

import numpy as np

logger = logging.getLogger(__name__)

_TAG_CLEAN_RE = re.compile(r"<\|[^|>]+\|>|<\s*(?:sil|blank|sos|eos|unk)\s*>", re.IGNORECASE)


def _clean_text(text: str) -> str:
    cleaned = _TAG_CLEAN_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _load_tokens_table(tokens_path: Path) -> list[str]:
    """Load sherpa-onnx `tokens.txt` mapping integer token IDs to pieces."""
    pairs: list[tuple[int, str]] = []
    max_id = -1
    for line in tokens_path.read_text(encoding="utf-8").splitlines():
        if not line:
            continue
        # Format: "<token> <id>" (spaces can occur only before trailing id, or token may be whitespace-like)
        parts = line.rsplit(" ", 1)
        if len(parts) != 2:
            continue
        tok, id_str = parts
        try:
            idx = int(id_str.strip())
        except ValueError:
            continue
        if idx > max_id:
            max_id = idx
        pairs.append((idx, tok))
    table = [""] * (max_id + 1)
    for idx, tok in pairs:
        if 0 <= idx < len(table):
            table[idx] = tok
    return table


def _decode_ctc_greedy(token_ids: np.ndarray, tokens_table: list[str], *, blank_id: int = 0) -> str:
    pieces: list[str] = []
    prev = -1
    n_tok = len(tokens_table)
    for raw_id in token_ids.tolist():
        tid = int(raw_id)
        if tid != prev and tid != blank_id and 0 <= tid < n_tok:
            pieces.append(tokens_table[tid])
        prev = tid
    if not pieces:
        return ""
    joined = "".join(pieces).replace("\u2581", " ")
    return _clean_text(joined)


def _hz_to_mel(hz: float) -> float:
    return 1127.0 * float(np.log(1.0 + hz / 700.0))


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (np.exp(mel / 1127.0) - 1.0)


@lru_cache(maxsize=8)
def _kaldi_mel_filterbank(
    sample_rate: int = 16000,
    n_fft: int = 512,
    num_mel_bins: int = 80,
    low_freq: float = 20.0,
    high_freq: float = 8000.0,
) -> np.ndarray:
    """Build Kaldi-compatible `[num_fft//2 + 1, num_mel_bins]` triangular mel filterbank matrix."""
    nyquist = 0.5 * sample_rate
    hi = high_freq if high_freq > 0 else nyquist + high_freq
    num_bins = n_fft // 2
    fft_bin_width = sample_rate / float(n_fft)
    mel_low = _hz_to_mel(low_freq)
    mel_high = _hz_to_mel(hi)
    mel_delta = (mel_high - mel_low) / float(num_mel_bins + 1)

    bins = np.zeros((num_mel_bins, num_bins + 1), dtype=np.float32)
    freqs = np.arange(num_bins, dtype=np.float32) * fft_bin_width
    bin_mels = 1127.0 * np.log(1.0 + freqs / 700.0)

    for b in range(num_mel_bins):
        left_mel = mel_low + b * mel_delta
        center_mel = mel_low + (b + 1) * mel_delta
        right_mel = mel_low + (b + 2) * mel_delta
        up_slope = (bin_mels - left_mel) / (center_mel - left_mel)
        down_slope = (right_mel - bin_mels) / (right_mel - center_mel)
        weights = np.maximum(0.0, np.minimum(up_slope, down_slope)).astype(np.float32)
        bins[b, :num_bins] = weights

    return np.ascontiguousarray(bins.T)  # (257, 80)


@lru_cache(maxsize=4)
def _window_vector(frame_len: int, window_type: str) -> np.ndarray:
    idx = np.arange(frame_len, dtype=np.float64)
    a = 2.0 * np.pi / float(frame_len - 1) if frame_len > 1 else 0.0
    if window_type == "hamming":
        w = 0.54 - 0.46 * np.cos(a * idx)
    elif window_type == "hanning":
        w = 0.5 - 0.5 * np.cos(a * idx)
    else:
        # Kaldi default "povey" window
        w = np.power(0.5 - 0.5 * np.cos(a * idx), 0.85)
    return w.astype(np.float32)


def extract_kaldi_fbank(
    samples,
    *,
    sample_rate: int = 16000,
    num_mel_bins: int = 80,
    window_type: str = "povey",
    scale_32768: bool = True,
    low_freq: float = 20.0,
    high_freq: float = 8000.0,
) -> np.ndarray:
    """Vectorized NumPy Kaldi-compatible log-Mel filterbank feature extractor (`[T, 80]`)."""
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    if wav.size == 0:
        return np.zeros((0, num_mel_bins), dtype=np.float32)

    if scale_32768:
        wav = wav * np.float32(32768.0)

    frame_len = int(round(0.025 * sample_rate))  # 400
    frame_shift = int(round(0.010 * sample_rate))  # 160
    n_fft = 512

    if wav.size < frame_len:
        wav = np.pad(wav, (0, frame_len - wav.size), mode="constant")

    num_frames = 1 + (wav.size - frame_len) // frame_shift
    # Zero-copy strided framing view
    s_stride = wav.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        wav,
        shape=(num_frames, frame_len),
        strides=(frame_shift * s_stride, s_stride),
    ).copy()

    # Remove DC offset + apply preemphasis 0.97 + window
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] = frames[:, 1:] - np.float32(0.97) * frames[:, :-1]
    frames[:, 0] = frames[:, 0] * np.float32(1.0 - 0.97)
    frames *= _window_vector(frame_len, window_type)[None, :]

    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)

    fb = _kaldi_mel_filterbank(sample_rate, n_fft, num_mel_bins, low_freq, high_freq)
    mel_energy = np.maximum(power @ fb, np.float32(1e-10))
    return np.log(mel_energy).astype(np.float32)


def _apply_lfr(feats: np.ndarray, window_size: int = 7, window_shift: int = 6) -> np.ndarray:
    """Apply Low Frame Rate (LFR) stacking matching FunASR / SenseVoice."""
    t_len, dim = feats.shape
    if t_len == 0:
        return np.zeros((0, dim * window_size), dtype=np.float32)
    t_lfr = int(np.ceil(t_len / float(window_shift)))
    left_pad = (window_size - 1) // 2
    padded = np.concatenate(
        [np.repeat(feats[:1], left_pad, axis=0), feats],
        axis=0,
    )
    need_len = (t_lfr - 1) * window_shift + window_size
    if padded.shape[0] < need_len:
        padded = np.concatenate(
            [padded, np.repeat(feats[-1:], need_len - padded.shape[0], axis=0)],
            axis=0,
        )
    padded = np.ascontiguousarray(padded, dtype=np.float32)
    s0, s1 = padded.strides
    view = np.lib.stride_tricks.as_strided(
        padded,
        shape=(t_lfr, window_size, dim),
        strides=(window_shift * s0, s0, s1),
    )
    return np.ascontiguousarray(view.reshape(t_lfr, window_size * dim), dtype=np.float32)


class DirectMLStream:
    def __init__(self) -> None:
        self.samples = np.zeros((0,), dtype=np.float32)
        self.sample_rate = 16000
        self.options: dict[str, str] = {}
        self.result = SimpleNamespace(text="")

    def set_option(self, key: str, value: str) -> None:
        self.options[str(key)] = str(value)

    def accept_waveform(self, sample_rate: int, samples) -> None:
        self.sample_rate = int(sample_rate)
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if self.samples.size == 0:
            self.samples = arr.copy()
        else:
            self.samples = np.concatenate([self.samples, arr])


class DirectMLOfflineRecognizer:
    """Drop-in DirectML ONNX Runtime recognizer supporting FireRedASR2-CTC & SenseVoice-Small."""

    def __init__(
        self,
        *,
        engine_type: str,
        model_path: Path,
        tokens_path: Path,
        language: str = "auto",
        use_itn: bool = True,
    ) -> None:
        import onnxruntime as ort  # type: ignore

        if engine_type not in ("fire_red_ctc", "sense_voice"):
            raise ValueError(f"DirectML recognizer does not support engine_type={engine_type}")

        avail = ort.get_available_providers() or []
        if "DmlExecutionProvider" not in avail:
            raise RuntimeError("DmlExecutionProvider is unavailable")

        opts = ort.SessionOptions()
        # DirectML requires disabled memory pattern for dynamic tensor shapes across batches
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

        self.engine_type = engine_type
        self.tokens_table = _load_tokens_table(tokens_path)
        self.language = (language or "auto").strip().lower() or "auto"
        self.use_itn = bool(use_itn)
        self._sess = ort.InferenceSession(
            str(model_path),
            sess_options=opts,
            providers=["DmlExecutionProvider", "CPUExecutionProvider"],
        )
        if "DmlExecutionProvider" not in (self._sess.get_providers() or []):
            raise RuntimeError("Session failed to attach DmlExecutionProvider")

        meta = self._sess.get_modelmeta().custom_metadata_map or {}
        if engine_type == "fire_red_ctc":
            self._cmvn_mean = np.fromstring(meta["cmvn_mean"], sep=",", dtype=np.float32)
            self._cmvn_inv = np.fromstring(meta["cmvn_inv_stddev"], sep=",", dtype=np.float32)
        else:
            self._neg_mean = np.fromstring(meta["neg_mean"], sep=",", dtype=np.float32)
            self._inv_std = np.fromstring(meta["inv_stddev"], sep=",", dtype=np.float32)
            self._lfr_m = int(meta.get("lfr_window_size", 7))
            self._lfr_n = int(meta.get("lfr_window_shift", 6))
            self._norm_samples = int(meta.get("normalize_samples", 0))
            self._lang_map = {
                "auto": int(meta.get("lang_auto", 0)),
                "zh": int(meta.get("lang_zh", 3)),
                "en": int(meta.get("lang_en", 4)),
                "yue": int(meta.get("lang_yue", 7)),
                "ja": int(meta.get("lang_ja", 11)),
                "ko": int(meta.get("lang_ko", 12)),
            }
            self._itn_id = int(meta.get("with_itn", 14) if use_itn else meta.get("without_itn", 15))

    def create_stream(self) -> DirectMLStream:
        return DirectMLStream()

    def decode_stream(self, stream: DirectMLStream) -> None:
        self.decode_streams([stream])

    def decode_streams(self, streams: list[DirectMLStream]) -> None:
        if not streams:
            return
        if self.engine_type == "fire_red_ctc":
            self._decode_firered_batch(streams)
        else:
            self._decode_sensevoice_batch(streams)

    def _decode_firered_batch(self, streams: list[DirectMLStream]) -> None:
        feats_list: list[np.ndarray] = []
        lengths: list[int] = []
        active_indices: list[int] = []
        for idx, st in enumerate(streams):
            if st.samples.size == 0:
                st.result = SimpleNamespace(text="")
                continue
            fb = extract_kaldi_fbank(
                st.samples,
                sample_rate=st.sample_rate,
                num_mel_bins=80,
                window_type="povey",
                scale_32768=True,
                low_freq=20.0,
                high_freq=8000.0,
            )
            if fb.shape[0] == 0:
                st.result = SimpleNamespace(text="")
                continue
            normed = (fb - self._cmvn_mean[None, :]) * self._cmvn_inv[None, :]
            feats_list.append(normed)
            lengths.append(int(normed.shape[0]))
            active_indices.append(idx)

        if not feats_list:
            return

        bsz = len(feats_list)
        max_t = max(lengths)
        x = np.zeros((bsz, max_t, 80), dtype=np.float32)
        for i, feat in enumerate(feats_list):
            x[i, : feat.shape[0], :] = feat
        x_lens = np.asarray(lengths, dtype=np.int64)

        log_probs, out_lens = self._sess.run(
            ["log_probs", "log_probs_len"],
            {"x": x, "x_lens": x_lens},
        )
        argmax_ids = np.argmax(log_probs, axis=-1)
        for batch_i, st_idx in enumerate(active_indices):
            t_out = min(int(out_lens[batch_i]), argmax_ids.shape[1])
            text = _decode_ctc_greedy(argmax_ids[batch_i, :t_out], self.tokens_table, blank_id=0)
            streams[st_idx].result = SimpleNamespace(text=text)

    def _decode_sensevoice_batch(self, streams: list[DirectMLStream]) -> None:
        feats_list: list[np.ndarray] = []
        lengths: list[int] = []
        active_indices: list[int] = []
        for idx, st in enumerate(streams):
            if st.samples.size == 0:
                st.result = SimpleNamespace(text="")
                continue
            fb = extract_kaldi_fbank(
                st.samples,
                sample_rate=st.sample_rate,
                num_mel_bins=80,
                window_type="hamming",
                scale_32768=not bool(self._norm_samples),
                low_freq=20.0,
                high_freq=8000.0,
            )
            if fb.shape[0] == 0:
                st.result = SimpleNamespace(text="")
                continue
            lfr = _apply_lfr(fb, window_size=self._lfr_m, window_shift=self._lfr_n)
            normed = (lfr + self._neg_mean[None, :]) * self._inv_std[None, :]
            feats_list.append(normed)
            lengths.append(int(normed.shape[0]))
            active_indices.append(idx)

        if not feats_list:
            return

        bsz = len(feats_list)
        max_t = max(lengths)
        feat_dim = feats_list[0].shape[1]
        x = np.zeros((bsz, max_t, feat_dim), dtype=np.float32)
        for i, feat in enumerate(feats_list):
            x[i, : feat.shape[0], :] = feat
        x_length = np.asarray(lengths, dtype=np.int32)
        lang_id = self._lang_map.get(self.language, self._lang_map["auto"])
        lang_arr = np.full((bsz,), lang_id, dtype=np.int32)
        norm_arr = np.full((bsz,), self._itn_id, dtype=np.int32)

        (logits,) = self._sess.run(
            ["logits"],
            {
                "x": x,
                "x_length": x_length,
                "language": lang_arr,
                "text_norm": norm_arr,
            },
        )
        argmax_ids = np.argmax(logits, axis=-1)
        for batch_i, st_idx in enumerate(active_indices):
            valid_t = min(lengths[batch_i] + 4, argmax_ids.shape[1])
            text = _decode_ctc_greedy(argmax_ids[batch_i, :valid_t], self.tokens_table, blank_id=0)
            streams[st_idx].result = SimpleNamespace(text=text)
