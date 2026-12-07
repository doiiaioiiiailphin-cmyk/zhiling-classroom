import { isDesktopShell } from './desktopBridge';

const AUDIO_PASSTHROUGH_BYTES = 15 * 1024 * 1024;
const VIDEO_PASSTHROUGH_BYTES = 10 * 1024 * 1024;
const DESKTOP_PASSTHROUGH_BYTES = 10 * 1024 * 1024;
const DECODE_TIMEOUT_MS = 20_000;
const VIDEO_CONTAINER_RE = /\.(mp4|mkv|mov|avi|webm|flv|ts|m4v)$/i;

function isWavHeader(buf: ArrayBuffer): boolean {
  if (buf.byteLength < 12) return false;
  const view = new DataView(buf);
  return (
    view.getUint8(0) === 0x52 && // R
    view.getUint8(1) === 0x49 && // I
    view.getUint8(2) === 0x46 && // F
    view.getUint8(3) === 0x46 && // F
    view.getUint8(8) === 0x57 && // W
    view.getUint8(9) === 0x41 && // A
    view.getUint8(10) === 0x56 && // V
    view.getUint8(11) === 0x45 // E
  );
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, label: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => {
      reject(new Error(`${label} timeout`));
    }, timeoutMs);
    promise.then(
      (val) => {
        window.clearTimeout(timer);
        resolve(val);
      },
      (err) => {
        window.clearTimeout(timer);
        reject(err);
      }
    );
  });
}

async function resampleAudioBufferTo16kWav(decoded: AudioBuffer): Promise<Blob> {
  const targetRate = 16000;
  const srcRate = Math.max(1, decoded.sampleRate);
  const srcLen = decoded.length;
  const chCount = Math.max(1, decoded.numberOfChannels);
  const channels = Array.from({ length: chCount }, (_, c) => decoded.getChannelData(c));

  const outLen = Math.max(1, Math.round((srcLen * targetRate) / srcRate));
  const buffer = new ArrayBuffer(44 + outLen * 2);
  const view = new DataView(buffer);

  const writeAscii = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + outLen * 2, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, targetRate, true);
  view.setUint32(28, targetRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, 'data');
  view.setUint32(40, outLen * 2, true);

  const ratio = srcRate / targetRate;
  const maxIdx = Math.max(0, srcLen - 1);
  const chunkSamples = 200_000;

  for (let start = 0; start < outLen; start += chunkSamples) {
    const end = Math.min(outLen, start + chunkSamples);
    let byteOffset = 44 + start * 2;
    for (let i = start; i < end; i += 1) {
      let mixed = 0;
      if (srcRate === targetRate) {
        const idx = Math.min(maxIdx, i);
        for (let c = 0; c < chCount; c += 1) {
          mixed += channels[c][idx] ?? 0;
        }
      } else {
        const pos = i * ratio;
        const i0 = Math.min(maxIdx, Math.floor(pos));
        const i1 = Math.min(maxIdx, i0 + 1);
        const frac = pos - i0;
        for (let c = 0; c < chCount; c += 1) {
          const ch = channels[c];
          const s0 = ch[i0] ?? 0;
          const s1 = ch[i1] ?? s0;
          mixed += s0 + (s1 - s0) * frac;
        }
      }
      const s = Math.max(-1, Math.min(1, mixed / chCount));
      view.setInt16(byteOffset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      byteOffset += 2;
    }
    if (end < outLen) {
      await new Promise<void>((resolve) => window.setTimeout(resolve, 0));
    }
  }

  return new Blob([buffer], { type: 'audio/wav' });
}

export async function transcodeTo16kWavInBrowser(
  file: File
): Promise<{ blob: Blob; name: string }> {
  const lowerName = file.name.toLowerCase();
  const isVideo = VIDEO_CONTAINER_RE.test(lowerName) || file.type.startsWith('video/');
  const maxBytes = isVideo ? VIDEO_PASSTHROUGH_BYTES : AUDIO_PASSTHROUGH_BYTES;

  // WAV 文件及较大音视频直接交由后端流式处理；桌面壳内大于 10MB 也直接跳过 WebAudio，避免渲染/GPU 内存暴涨
  if (
    lowerName.endsWith('.wav') ||
    file.type === 'audio/wav' ||
    file.type === 'audio/x-wav' ||
    file.size > maxBytes ||
    (isDesktopShell() && file.size > DESKTOP_PASSTHROUGH_BYTES) ||
    typeof AudioContext === 'undefined'
  ) {
    return { blob: file, name: file.name };
  }

  try {
    const headerBuf = await file.slice(0, 12).arrayBuffer();
    if (isWavHeader(headerBuf)) {
      return { blob: file, name: file.name };
    }
  } catch {
    return { blob: file, name: file.name };
  }

  const ctx = new AudioContext();
  try {
    const rawBuf = await file.arrayBuffer();
    const decoded = await withTimeout(
      ctx.decodeAudioData(rawBuf),
      DECODE_TIMEOUT_MS,
      'decodeAudioData'
    );
    const wavBlob = await resampleAudioBufferTo16kWav(decoded);
    const stem = file.name.replace(/\.[^.]+$/, '') || 'imported_audio';
    return { blob: wavBlob, name: `${stem}.wav` };
  } catch {
    return { blob: file, name: file.name };
  } finally {
    void ctx.close().catch(() => {});
  }
}
