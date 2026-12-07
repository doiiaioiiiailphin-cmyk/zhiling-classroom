import { ArrayBufferTarget, Muxer } from 'mp4-muxer';
import type { SessionWorkspacePayload, VideoExportOptions } from '../types/domain';
import { parseWavBuffer } from './audioEncoders';
import {
  buildVideoTimeline,
  drawVideoFrame,
  resolveVideoDimensions,
  type VideoTimelinePlan,
} from './videoSceneRenderer';

export interface VideoRenderProgress {
  stage: 'preparing' | 'rendering' | 'muxing';
  percent: number;
  currentFrame: number;
  totalFrames: number;
}

export interface VideoRenderResult {
  blob: Blob;
  extension: 'mp4' | 'webm';
  mimeType: string;
  durationMs: number;
}

async function loadImages(urls: Array<{ id: string; url: string }>): Promise<Map<string, HTMLImageElement>> {
  const map = new Map<string, HTMLImageElement>();
  await Promise.all(
    urls.map(
      ({ id, url }) =>
        new Promise<void>((resolve) => {
          const img = new Image();
          img.crossOrigin = 'anonymous';
          img.onload = () => {
            map.set(id, img);
            resolve();
          };
          img.onerror = () => resolve();
          img.src = url;
        })
    )
  );
  return map;
}

async function pickSupportedAvcConfig(
  width: number,
  height: number,
  fps: number,
  bitrate: number
): Promise<VideoEncoderConfig | null> {
  if (typeof VideoEncoder === 'undefined') return null;
  const codecs = [
    width * height > 1280 * 720 ? 'avc1.64002a' : 'avc1.42001f',
    'avc1.4d002a',
    'avc1.42E01E',
  ];
  for (const codec of codecs) {
    const cfg: VideoEncoderConfig = {
      codec,
      width,
      height,
      bitrate,
      framerate: fps,
      hardwareAcceleration: 'prefer-hardware',
    };
    try {
      const support = await VideoEncoder.isConfigSupported(cfg);
      if (support.supported) return cfg;
    } catch {
      // try next profile
    }
  }
  return null;
}

function yieldTick(): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, 0));
}

async function renderViaWebCodecs(
  wavBuffer: ArrayBuffer,
  options: VideoExportOptions,
  timeline: VideoTimelinePlan,
  imageMap: Map<string, HTMLImageElement>,
  onProgress?: (p: VideoRenderProgress) => void,
  signal?: AbortSignal
): Promise<VideoRenderResult> {
  const { width, height } = resolveVideoDimensions(options.aspectRatio, options.resolution);
  const fps = options.fps;
  const bitrate = options.resolution === '1080p' ? 5_500_000 : 3_000_000;
  const videoCfg = await pickSupportedAvcConfig(width, height, fps, bitrate);
  if (!videoCfg) {
    throw new Error('WEBCODECS_UNSUPPORTED');
  }

  const parsedAudio = parseWavBuffer(wavBuffer);
  const aacSupported =
    typeof AudioEncoder !== 'undefined' &&
    typeof AudioData !== 'undefined' &&
    (await AudioEncoder.isConfigSupported({
      codec: 'mp4a.40.2',
      numberOfChannels: 1,
      sampleRate: parsedAudio.sampleRate,
      bitrate: 128_000,
    })
      .then((s) => Boolean(s.supported))
      .catch(() => false));

  const target = new ArrayBufferTarget();
  const muxer = new Muxer({
    target,
    video: {
      codec: 'avc',
      width,
      height,
      frameRate: fps,
    },
    ...(aacSupported
      ? {
          audio: {
            codec: 'aac',
            numberOfChannels: 1,
            sampleRate: parsedAudio.sampleRate,
          },
        }
      : {}),
    fastStart: 'in-memory',
  });

  let fatalError: unknown = null;
  const videoEncoder = new VideoEncoder({
    output: (chunk, meta) => muxer.addVideoChunk(chunk, meta),
    error: (err) => {
      fatalError = err;
    },
  });
  videoEncoder.configure(videoCfg);

  let audioEncoder: AudioEncoder | null = null;
  if (aacSupported) {
    audioEncoder = new AudioEncoder({
      output: (chunk, meta) => muxer.addAudioChunk(chunk, meta),
      error: (err) => {
        fatalError = err;
      },
    });
    audioEncoder.configure({
      codec: 'mp4a.40.2',
      numberOfChannels: 1,
      sampleRate: parsedAudio.sampleRate,
      bitrate: 128_000,
    });
  }

  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d', { alpha: false })!;
  const stickyCardCache = new Map<string, HTMLCanvasElement>();

  const totalFrames = Math.max(1, Math.ceil((timeline.durationMs / 1000) * fps));
  const frameDurationUs = Math.round(1_000_000 / fps);
  const audioChunkSamples = Math.max(1024, Math.floor(parsedAudio.sampleRate * 0.5));
  let audioCursor = 0;

  try {
    for (let f = 0; f < totalFrames; f += 1) {
      if (signal?.aborted) {
        throw new DOMException('已取消视频导出', 'AbortError');
      }
      if (fatalError) throw fatalError;

      const timeMs = (f * 1000) / fps;
      drawVideoFrame(
        ctx,
        width,
        height,
        timeMs,
        timeline,
        options,
        imageMap,
        stickyCardCache
      );

      const frame = new VideoFrame(canvas, {
        timestamp: f * frameDurationUs,
        duration: frameDurationUs,
      });
      const isKeyFrame = f % (fps * 2) === 0;
      videoEncoder.encode(frame, { keyFrame: isKeyFrame });
      frame.close();

      // 交替推送音频块防止内存堆积
      if (audioEncoder && audioCursor < parsedAudio.pcmFloat32.length) {
        const targetSample = Math.min(
          parsedAudio.pcmFloat32.length,
          Math.floor(((timeMs + 500) / 1000) * parsedAudio.sampleRate)
        );
        while (audioCursor < targetSample) {
          const len = Math.min(audioChunkSamples, parsedAudio.pcmFloat32.length - audioCursor);
          const slice = parsedAudio.pcmFloat32.subarray(audioCursor, audioCursor + len);
          const ad = new AudioData({
            format: 'f32',
            sampleRate: parsedAudio.sampleRate,
            numberOfFrames: len,
            numberOfChannels: 1,
            timestamp: Math.round((audioCursor * 1_000_000) / parsedAudio.sampleRate),
            data: new Float32Array(slice),
          });
          audioEncoder.encode(ad);
          ad.close();
          audioCursor += len;
        }
      }

      if (videoEncoder.encodeQueueSize > 10 || f % 12 === 0) {
        onProgress?.({
          stage: 'rendering',
          percent: Math.min(95, Math.round((f * 92) / totalFrames) + 2),
          currentFrame: f + 1,
          totalFrames,
        });
        while (videoEncoder.encodeQueueSize > 8 && !signal?.aborted && !fatalError) {
          await yieldTick();
        }
        if (f % 12 === 0) await yieldTick();
      }
    }

    if (audioEncoder && audioCursor < parsedAudio.pcmFloat32.length) {
      while (audioCursor < parsedAudio.pcmFloat32.length) {
        const len = Math.min(audioChunkSamples, parsedAudio.pcmFloat32.length - audioCursor);
        const slice = parsedAudio.pcmFloat32.subarray(audioCursor, audioCursor + len);
        const ad = new AudioData({
          format: 'f32',
          sampleRate: parsedAudio.sampleRate,
          numberOfFrames: len,
          numberOfChannels: 1,
          timestamp: Math.round((audioCursor * 1_000_000) / parsedAudio.sampleRate),
          data: new Float32Array(slice),
        });
        audioEncoder.encode(ad);
        ad.close();
        audioCursor += len;
      }
    }

    onProgress?.({
      stage: 'muxing',
      percent: 97,
      currentFrame: totalFrames,
      totalFrames,
    });

    await videoEncoder.flush();
    if (audioEncoder) await audioEncoder.flush();
    if (fatalError) throw fatalError;
    muxer.finalize();

    const blob = new Blob([target.buffer], { type: 'video/mp4' });
    onProgress?.({
      stage: 'muxing',
      percent: 100,
      currentFrame: totalFrames,
      totalFrames,
    });
    return {
      blob,
      extension: 'mp4',
      mimeType: 'video/mp4',
      durationMs: timeline.durationMs,
    };
  } finally {
    try {
      videoEncoder.close();
    } catch {
      // ignore
    }
    try {
      audioEncoder?.close();
    } catch {
      // ignore
    }
  }
}

async function renderViaMediaRecorderFallback(
  wavBuffer: ArrayBuffer,
  options: VideoExportOptions,
  timeline: VideoTimelinePlan,
  imageMap: Map<string, HTMLImageElement>,
  onProgress?: (p: VideoRenderProgress) => void,
  signal?: AbortSignal
): Promise<VideoRenderResult> {
  if (typeof MediaRecorder === 'undefined') {
    throw new Error('当前环境不支持浏览器视频渲染编码');
  }
  const { width, height } = resolveVideoDimensions(options.aspectRatio, options.resolution);
  const fps = Math.min(30, options.fps);
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d', { alpha: false })!;
  const stickyCardCache = new Map<string, HTMLCanvasElement>();

  const audioCtx = new AudioContext();
  const decoded = await audioCtx.decodeAudioData(wavBuffer.slice(0));
  const dest = audioCtx.createMediaStreamDestination();
  const src = audioCtx.createBufferSource();
  src.buffer = decoded;
  src.connect(dest);

  const canvasStream = canvas.captureStream(fps);
  const combined = new MediaStream([
    ...canvasStream.getVideoTracks(),
    ...dest.stream.getAudioTracks(),
  ]);

  const mimeType = MediaRecorder.isTypeSupported('video/webm;codecs=vp9,opus')
    ? 'video/webm;codecs=vp9,opus'
    : 'video/webm';
  const recorder = new MediaRecorder(combined, { mimeType, videoBitsPerSecond: 3_500_000 });
  const chunks: Blob[] = [];
  recorder.ondataavailable = (e) => {
    if (e.data.size > 0) chunks.push(e.data);
  };

  return new Promise<VideoRenderResult>((resolve, reject) => {
    const startTs = performance.now();
    let timer = 0;

    const cleanup = () => {
      window.clearInterval(timer);
      try {
        src.stop();
      } catch {
        // ignore
      }
      void audioCtx.close().catch(() => {});
    };

    if (signal) {
      signal.addEventListener(
        'abort',
        () => {
          cleanup();
          if (recorder.state !== 'inactive') recorder.stop();
          reject(new DOMException('已取消视频导出', 'AbortError'));
        },
        { once: true }
      );
    }

    recorder.onstop = () => {
      cleanup();
      if (signal?.aborted) return;
      resolve({
        blob: new Blob(chunks, { type: 'video/webm' }),
        extension: 'webm',
        mimeType: 'video/webm',
        durationMs: timeline.durationMs,
      });
    };

    recorder.onerror = () => {
      cleanup();
      reject(new Error('实时录制兜底渲染失败'));
    };

    recorder.start(500);
    src.start(0);

    timer = window.setInterval(() => {
      const elapsed = performance.now() - startTs;
      drawVideoFrame(
        ctx,
        width,
        height,
        Math.min(timeline.durationMs, elapsed),
        timeline,
        options,
        imageMap,
        stickyCardCache
      );
      const pct = Math.min(98, Math.round((elapsed * 100) / Math.max(1, timeline.durationMs)));
      onProgress?.({
        stage: 'rendering',
        percent: pct,
        currentFrame: Math.round((elapsed * fps) / 1000),
        totalFrames: Math.round((timeline.durationMs * fps) / 1000),
      });
      if (elapsed >= timeline.durationMs + 150) {
        if (recorder.state !== 'inactive') recorder.stop();
      }
    }, Math.round(1000 / fps));
  });
}

export async function renderClassroomVideo(params: {
  workspace: SessionWorkspacePayload;
  wavBuffer: ArrayBuffer;
  options: VideoExportOptions;
  onProgress?: (p: VideoRenderProgress) => void;
  signal?: AbortSignal;
}): Promise<VideoRenderResult> {
  const { workspace, wavBuffer, options, onProgress, signal } = params;
  const parsed = parseWavBuffer(wavBuffer);
  const timeline = buildVideoTimeline(workspace, options, parsed.durationMs);
  onProgress?.({ stage: 'preparing', percent: 2, currentFrame: 0, totalFrames: 1 });

  const imageMap = options.showScreenshots
    ? await loadImages(timeline.screenshots.map((s) => ({ id: s.id, url: s.url })))
    : new Map<string, HTMLImageElement>();

  try {
    return await renderViaWebCodecs(
      wavBuffer,
      options,
      timeline,
      imageMap,
      onProgress,
      signal
    );
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw err;
    }
    if (err instanceof Error && err.message === 'WEBCODECS_UNSUPPORTED') {
      return renderViaMediaRecorderFallback(
        wavBuffer,
        options,
        timeline,
        imageMap,
        onProgress,
        signal
      );
    }
    throw err;
  }
}
