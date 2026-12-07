import { Mp3Encoder } from '@breezystack/lamejs';
import { ArrayBufferTarget, Muxer } from 'mp4-muxer';

export interface ParsedWavAudio {
  pcmInt16: Int16Array;
  pcmFloat32: Float32Array;
  sampleRate: number;
  channels: number;
  durationMs: number;
}

export function parseWavBuffer(
  buffer: ArrayBuffer,
  opts?: { needInt16?: boolean; needFloat32?: boolean }
): ParsedWavAudio {
  const view = new DataView(buffer);
  if (buffer.byteLength < 44) {
    throw new Error('音频文件为空或 WAV 头不完整');
  }

  let offset = 12;
  let sampleRate = 16000;
  let channels = 1;
  let bitsPerSample = 16;
  let dataOffset = 44;
  let dataLength = Math.max(0, buffer.byteLength - 44);

  while (offset + 8 <= buffer.byteLength) {
    const chunkId = String.fromCharCode(
      view.getUint8(offset),
      view.getUint8(offset + 1),
      view.getUint8(offset + 2),
      view.getUint8(offset + 3)
    );
    const chunkSize = view.getUint32(offset + 4, true);
    if (chunkId === 'fmt ' && offset + 24 <= buffer.byteLength) {
      channels = Math.max(1, view.getUint16(offset + 10, true));
      sampleRate = Math.max(8000, view.getUint32(offset + 12, true));
      bitsPerSample = view.getUint16(offset + 22, true) || 16;
    } else if (chunkId === 'data') {
      dataOffset = offset + 8;
      dataLength = Math.min(chunkSize, Math.max(0, buffer.byteLength - dataOffset));
      break;
    }
    offset += 8 + chunkSize + (chunkSize % 2);
  }

  if (bitsPerSample !== 16) {
    throw new Error(`暂不支持 ${bitsPerSample}-bit 非标准录音格式`);
  }

  const needInt16 = opts?.needInt16 !== false;
  const needFloat32 = opts?.needFloat32 !== false;
  const totalFrames = Math.floor(dataLength / (2 * channels));
  const pcmInt16 = needInt16 ? new Int16Array(totalFrames) : new Int16Array(0);
  const pcmFloat32 = needFloat32 ? new Float32Array(totalFrames) : new Float32Array(0);

  if (needInt16 || needFloat32) {
    for (let i = 0; i < totalFrames; i += 1) {
      let acc = 0;
      for (let ch = 0; ch < channels; ch += 1) {
        const sample = view.getInt16(dataOffset + (i * channels + ch) * 2, true);
        acc += sample;
      }
      const mono = Math.max(-32768, Math.min(32767, Math.round(acc / channels)));
      if (needInt16) pcmInt16[i] = mono;
      if (needFloat32) pcmFloat32[i] = mono / 32768;
    }
  }

  return {
    pcmInt16,
    pcmFloat32,
    sampleRate,
    channels: 1,
    durationMs: Math.round((totalFrames * 1000) / sampleRate),
  };
}

function yieldToMainThread(): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, 0);
  });
}

export async function encodePcmToMp3Blob(
  pcmInt16: Int16Array,
  sampleRate: number,
  kbps = 128,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal
): Promise<Blob> {
  const encoder = new Mp3Encoder(1, sampleRate, kbps);
  const blockSize = 1152;
  const mp3Chunks: Uint8Array[] = [];
  let frameIdx = 0;

  for (let i = 0; i < pcmInt16.length; i += blockSize) {
    if (signal?.aborted) {
      throw new DOMException('已取消导出', 'AbortError');
    }
    const slice = pcmInt16.subarray(i, Math.min(i + blockSize, pcmInt16.length));
    const encoded = encoder.encodeBuffer(slice);
    if (encoded.length > 0) {
      mp3Chunks.push(new Uint8Array(encoded));
    }
    frameIdx += 1;
    if (frameIdx % 120 === 0) {
      onProgress?.(Math.min(96, Math.round(((i + slice.length) * 100) / pcmInt16.length)));
      await yieldToMainThread();
    }
  }

  const tail = encoder.flush();
  if (tail.length > 0) {
    mp3Chunks.push(new Uint8Array(tail));
  }
  onProgress?.(100);
  return new Blob(mp3Chunks as BlobPart[], { type: 'audio/mpeg' });
}

export function resampleFloat32Mono(
  input: Float32Array,
  fromRate: number,
  toRate: number
): Float32Array {
  if (fromRate === toRate || input.length <= 1) {
    return input;
  }
  const ratio = toRate / Math.max(1, fromRate);
  const outLen = Math.max(1, Math.round(input.length * ratio));
  const out = new Float32Array(outLen);
  const step = (input.length - 1) / Math.max(1, outLen - 1);
  for (let i = 0; i < outLen; i += 1) {
    const pos = i * step;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const a = input[idx] ?? 0;
    const b = input[Math.min(input.length - 1, idx + 1)] ?? a;
    out[i] = a + (b - a) * frac;
  }
  return out;
}

export async function pickSupportedAacSampleRate(sourceRate: number): Promise<number | null> {
  if (typeof AudioEncoder === 'undefined' || typeof AudioData === 'undefined') {
    return null;
  }
  const candidates = Array.from(new Set([48000, 44100, sourceRate].filter((r) => r >= 8000)));
  for (const rate of candidates) {
    try {
      const support = await AudioEncoder.isConfigSupported({
        codec: 'mp4a.40.2',
        numberOfChannels: 1,
        sampleRate: rate,
        bitrate: 128_000,
      });
      if (support.supported) {
        return rate;
      }
    } catch {
      // try next sample rate
    }
  }
  return null;
}

export async function encodePcmToM4aBlob(
  pcmFloat32: Float32Array,
  sampleRate: number,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal
): Promise<Blob> {
  const targetRate = await pickSupportedAacSampleRate(sampleRate);
  if (!targetRate) {
    throw new Error('当前运行环境不支持 AAC 编码，请改用 MP3 或 WAV 导出');
  }
  const samples = resampleFloat32Mono(pcmFloat32, sampleRate, targetRate);

  const target = new ArrayBufferTarget();
  const muxer = new Muxer({
    target,
    audio: {
      codec: 'aac',
      numberOfChannels: 1,
      sampleRate: targetRate,
    },
    fastStart: 'in-memory',
  });

  let encodeError: unknown = null;
  const encoder = new AudioEncoder({
    output: (chunk, meta) => muxer.addAudioChunk(chunk, meta),
    error: (err) => {
      encodeError = err;
    },
  });

  encoder.configure({
    codec: 'mp4a.40.2',
    numberOfChannels: 1,
    sampleRate: targetRate,
    bitrate: 128_000,
  });

  const chunkSamples = Math.max(1024, Math.floor(targetRate * 0.5));
  for (let offset = 0; offset < samples.length; offset += chunkSamples) {
    if (signal?.aborted) {
      encoder.close();
      throw new DOMException('已取消导出', 'AbortError');
    }
    if (encodeError) throw encodeError;
    const len = Math.min(chunkSamples, samples.length - offset);
    const slice = samples.subarray(offset, offset + len);
    const audioData = new AudioData({
      format: 'f32',
      sampleRate: targetRate,
      numberOfFrames: len,
      numberOfChannels: 1,
      timestamp: Math.round((offset * 1_000_000) / targetRate),
      data: new Float32Array(slice),
    });
    encoder.encode(audioData);
    audioData.close();
    if (encoder.encodeQueueSize > 8) {
      await yieldToMainThread();
    }
    onProgress?.(Math.min(96, Math.round(((offset + len) * 100) / samples.length)));
  }

  await encoder.flush();
  encoder.close();
  if (encodeError) throw encodeError;
  muxer.finalize();
  onProgress?.(100);
  return new Blob([target.buffer], { type: 'audio/mp4' });
}
