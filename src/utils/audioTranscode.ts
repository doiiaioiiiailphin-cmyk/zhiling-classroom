function encodeFloat32ToWav16kMono(samples: Float32Array): Blob {
  const sampleRate = 16000;
  const byteLength = 44 + samples.length * 2;
  const buffer = new ArrayBuffer(byteLength);
  const view = new DataView(buffer);

  const writeAscii = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i += 1) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + samples.length * 2, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, 'data');
  view.setUint32(40, samples.length * 2, true);

  let offset = 44;
  for (let i = 0; i < samples.length; i += 1) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }

  return new Blob([buffer], { type: 'audio/wav' });
}

export async function transcodeTo16kWavInBrowser(
  file: File
): Promise<{ blob: Blob; name: string }> {
  // Small/medium files decode directly via WebAudio so Windows machines without FFmpeg still work
  if (file.size > 140 * 1024 * 1024 || typeof AudioContext === 'undefined') {
    return { blob: file, name: file.name };
  }
  const ctx = new AudioContext();
  try {
    const rawBuf = await file.arrayBuffer();
    const decoded = await ctx.decodeAudioData(rawBuf.slice(0));
    const targetLength = Math.max(1, Math.ceil(decoded.duration * 16000));
    const offline = new OfflineAudioContext(1, targetLength, 16000);
    const source = offline.createBufferSource();
    source.buffer = decoded;
    source.connect(offline.destination);
    source.start(0);
    const rendered = await offline.startRendering();
    const wavBlob = encodeFloat32ToWav16kMono(rendered.getChannelData(0));
    const stem = file.name.replace(/\.[^.]+$/, '') || 'imported_audio';
    return { blob: wavBlob, name: `${stem}.wav` };
  } catch {
    return { blob: file, name: file.name };
  } finally {
    void ctx.close().catch(() => {});
  }
}
