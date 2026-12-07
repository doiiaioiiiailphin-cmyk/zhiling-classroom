import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AudioLines,
  Clapperboard,
  Download,
  Film,
  Image as ImageIcon,
  Loader2,
  Pause,
  Play,
  Sparkles,
  StickyNote,
  Subtitles,
} from 'lucide-react';
import { useAppStore } from '../../store/useAppStore';
import type {
  AudioExportFormat,
  SessionWorkspacePayload,
  StickyNoteItem,
  VideoAspectRatio,
  VideoExportOptions,
  VideoResolutionPreset,
  VideoStickyPosition,
  VideoSubtitleStyle,
} from '../../types/domain';
import { Switch } from '../ui/Switch';
import {
  VIDEO_BACKGROUND_PRESETS,
  buildVideoTimeline,
  drawVideoFrame,
  resolveVideoDimensions,
} from '../../utils/videoSceneRenderer';

interface MediaExportPanelProps {
  sessionId: string;
  sessionTitle: string;
  workspace: SessionWorkspacePayload | null;
  hasAudio: boolean;
  audioDurationMs: number;
  onBackgroundClose?: () => void;
}

const DEFAULT_VIDEO_OPTIONS: VideoExportOptions = {
  aspectRatio: '16:9',
  resolution: '1080p',
  fps: 30,
  denoiseAudio: true,
  showScreenshots: true,
  screenshotFit: 'contain',
  crossfadeMs: 650,
  backgroundPreset: 'black',
  customBackgroundColor: '#111827',
  showStickyNotes: true,
  stickyPosition: 'top-right',
  stickyDurationSec: 10,
  includeUnanchoredStickyNotes: true,
  showSubtitles: true,
  subtitleStyle: 'outline',
  showSpeakerInSubtitles: true,
  subtitleFontScale: 'md',
};

const ASPECT_OPTIONS: Array<{ value: VideoAspectRatio; label: string; hint: string }> = [
  { value: '16:9', label: '16:9', hint: '横屏课程' },
  { value: '9:16', label: '9:16', hint: '竖屏短视频' },
  { value: '4:3', label: '4:3', hint: 'PPT 经典' },
  { value: '1:1', label: '1:1', hint: '方形分享' },
  { value: '21:9', label: '21:9', hint: '宽银幕' },
];

const AUDIO_FORMAT_OPTIONS: Array<{
  value: AudioExportFormat;
  title: string;
  desc: string;
  badge?: string;
}> = [
  { value: 'mp3', title: 'MP3 (.mp3)', desc: '128 kbps 通用小体积，全设备/微信直接播放', badge: '推荐' },
  { value: 'wav', title: 'WAV (.wav)', desc: '16kHz 无损 PCM 原声，适合专业剪辑软件' },
  { value: 'm4a', title: 'M4A (.m4a)', desc: 'AAC 硬件编码封装，音质与体积均衡' },
];

function formatDurationMs(ms: number): string {
  const sec = Math.max(0, Math.round(ms / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

export const MediaExportPanel: React.FC<MediaExportPanelProps> = ({
  sessionId,
  sessionTitle,
  workspace,
  hasAudio,
  audioDurationMs,
  onBackgroundClose,
}) => {
  const backgroundTasks = useAppStore((s) => s.backgroundTasks);
  const startBackgroundAudioExport = useAppStore((s) => s.startBackgroundAudioExport);
  const startBackgroundVideoExport = useAppStore((s) => s.startBackgroundVideoExport);
  const cancelBackgroundTask = useAppStore((s) => s.cancelBackgroundTask);
  const showNotice = useAppStore((s) => s.showNotice);

  const [subMode, setSubMode] = useState<'audio' | 'video'>('audio');
  const [audioFormat, setAudioFormat] = useState<AudioExportFormat>('mp3');
  const [audioDenoise, setAudioDenoise] = useState(true);
  const [videoOptions, setVideoOptions] = useState<VideoExportOptions>(DEFAULT_VIDEO_OPTIONS);

  // 实时预览画布控制
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [previewPlaying, setPreviewPlaying] = useState(false);
  const [previewTimeMs, setPreviewTimeMs] = useState(0);
  const [previewBurst, setPreviewBurst] = useState<
    null | { kind: 'sticky-in' | 'sticky-out' | 'xfade'; startedAt: number }
  >(null);
  const loadedImagesRef = useRef<Map<string, HTMLImageElement>>(new Map());
  const stickyCardCacheRef = useRef<Map<string, HTMLCanvasElement>>(new Map());
  const [imagesEpoch, setImagesEpoch] = useState(0);

  const runningAudioTask = backgroundTasks.find(
    (t) => t.id === `audio-export:${sessionId}` && t.status === 'running'
  );
  const runningVideoTask = backgroundTasks.find(
    (t) => t.id === `video-export:${sessionId}` && t.status === 'running'
  );

  // 为实时预览准备带示例兜底的工作区（若当前课堂暂无便签，试播动效时提供真实纸张示例便签）
  const previewWorkspace = useMemo(() => {
    const base = workspace ?? {
      session: {
        id: sessionId,
        folderId: null,
        title: sessionTitle,
        status: 'ready' as const,
        durationSeconds: Math.round(audioDurationMs / 1000),
        speakerCount: 1,
        segmentCount: 1,
        createdAt: '',
        updatedAt: '',
      },
      speakers: [],
      segments: [],
      messages: [],
      attachments: [],
      stickyNotes: [],
      audioDurationMs,
    };

    if (previewBurst && (previewBurst.kind === 'sticky-in' || previewBurst.kind === 'sticky-out')) {
      const sampleNote: StickyNoteItem = base.stickyNotes?.[0] ?? {
        id: 'preview-demo-note',
        sessionId,
        title: '课堂核心公式',
        content: '注意此处梯度反向传播链式法则推导，考试大题高频考点！',
        paperColor: 'butter',
        posX: 0,
        posY: 0,
        width: 300,
        height: 240,
        isOpen: true,
        zOrder: 1,
        isTranslucent: false,
        timestamps: [{ id: 't0', noteId: 'preview-demo-note', timestampSec: 1, timestampText: '00:01', charOffset: 0, createdAt: '' }],
        conflicts: [],
        createdAt: '',
        updatedAt: '',
      };
      return {
        ...base,
        stickyNotes: [
          {
            ...sampleNote,
            timestamps: [{ id: 't0', noteId: sampleNote.id, timestampSec: 0, timestampText: sampleNote.timestamps?.[0]?.timestampText || '00:01', charOffset: 0, createdAt: '' }],
          },
        ],
      };
    }
    return base;
  }, [workspace, sessionId, sessionTitle, audioDurationMs, previewBurst]);

  const timeline = useMemo(
    () =>
      buildVideoTimeline(
        previewWorkspace,
        previewBurst ? { ...videoOptions, showStickyNotes: true, includeUnanchoredStickyNotes: true } : videoOptions,
        audioDurationMs > 0 ? audioDurationMs : undefined
      ),
    [previewWorkspace, videoOptions, audioDurationMs, previewBurst]
  );

  // 加载预览底图
  useEffect(() => {
    const urls = (workspace?.attachments ?? []).filter(
      (a) => a.kind === 'screenshot' || a.kind === 'image'
    );
    let cancelled = false;
    for (const att of urls) {
      if (loadedImagesRef.current.has(att.id)) continue;
      const img = new Image();
      img.crossOrigin = 'anonymous';
      img.onload = () => {
        if (!cancelled) {
          loadedImagesRef.current.set(att.id, img);
          setImagesEpoch((e) => e + 1);
        }
      };
      img.src = att.url;
    }
    return () => {
      cancelled = true;
    };
  }, [workspace?.attachments]);

  // 选项变化时清便签贴图缓存（如尺寸改变）
  useEffect(() => {
    stickyCardCacheRef.current.clear();
  }, [videoOptions.aspectRatio, videoOptions.resolution, previewWorkspace.stickyNotes]);

  // 预览播放 / 试播动效 rAF 循环
  useEffect(() => {
    if (subMode !== 'video' || (!previewPlaying && !previewBurst)) return;
    let raf = 0;
    let lastTs = performance.now();

    const tick = (now: number) => {
      const dt = now - lastTs;
      lastTs = now;

      if (previewBurst) {
        const elapsed = now - previewBurst.startedAt;
        const stickCue = timeline.stickies[0];
        if (previewBurst.kind === 'sticky-in' && stickCue) {
          if (elapsed > 1400) {
            setPreviewBurst(null);
          } else {
            setPreviewTimeMs(stickCue.startMs + Math.min(elapsed, 1100));
          }
        } else if (previewBurst.kind === 'sticky-out' && stickCue) {
          if (elapsed > 950) {
            setPreviewBurst(null);
          } else {
            setPreviewTimeMs(stickCue.outStartMs + Math.min(elapsed, 820));
          }
        } else if (previewBurst.kind === 'xfade') {
          const target = timeline.screenshots[1]?.startMs ?? 0;
          if (elapsed > 1100) {
            setPreviewBurst(null);
          } else {
            setPreviewTimeMs(target + elapsed);
          }
        }
      } else if (previewPlaying) {
        setPreviewTimeMs((prev) => {
          const next = prev + dt;
          return next >= timeline.durationMs ? 0 : next;
        });
      }
      raf = window.requestAnimationFrame(tick);
    };

    raf = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(raf);
  }, [subMode, previewPlaying, previewBurst, timeline]);

  // 绘制当前预览帧
  useEffect(() => {
    if (subMode !== 'video') return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dims = resolveVideoDimensions(videoOptions.aspectRatio, '720p');
    // 预览分辨率适度缩放保证 60fps 交互丝滑
    const scale = Math.min(1, 720 / Math.max(dims.width, dims.height));
    const pw = Math.max(240, Math.round(dims.width * scale));
    const ph = Math.max(180, Math.round(dims.height * scale));
    if (canvas.width !== pw || canvas.height !== ph) {
      canvas.width = pw;
      canvas.height = ph;
      stickyCardCacheRef.current.clear();
    }
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const effectiveOpts =
      previewBurst && (previewBurst.kind === 'sticky-in' || previewBurst.kind === 'sticky-out')
        ? { ...videoOptions, showStickyNotes: true, includeUnanchoredStickyNotes: true }
        : videoOptions;

    drawVideoFrame(
      ctx,
      pw,
      ph,
      previewTimeMs,
      timeline,
      effectiveOpts,
      loadedImagesRef.current,
      stickyCardCacheRef.current
    );
  }, [subMode, previewTimeMs, videoOptions, timeline, imagesEpoch, previewBurst]);

  const handleStartAudio = async () => {
    if (!hasAudio) {
      showNotice('error', '该课堂暂无本地录音文件，请先录音或导入音视频后再导出');
      return;
    }
    await startBackgroundAudioExport(sessionId, {
      format: audioFormat,
      denoise: audioDenoise,
    });
  };

  const handleStartVideo = async () => {
    if (!hasAudio) {
      showNotice('error', '该课堂暂无本地录音文件，无法合成音画同步视频');
      return;
    }
    await startBackgroundVideoExport(sessionId, videoOptions);
  };

  const screenshotCount = (workspace?.attachments ?? []).filter(
    (a) => a.kind === 'screenshot' || a.kind === 'image'
  ).length;
  const stickyCount = (workspace?.stickyNotes ?? []).length;

  return (
    <div className="max-w-3xl mx-auto space-y-5">
      {/* 子模式切换栏 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-xl bg-[#EBEDF0] p-1 gap-1">
          <button
            type="button"
            onClick={() => setSubMode('audio')}
            className={`h-9 px-3.5 rounded-lg text-[14px] font-medium inline-flex items-center gap-1.5 transition-all cursor-pointer ${
              subMode === 'audio'
                ? 'bg-white text-[#1456F0] shadow-xs'
                : 'text-[#4E5969] hover:text-[#1F2329]'
            }`}
          >
            <AudioLines className="w-4 h-4 shrink-0" />
            <span>导出完整音频</span>
          </button>
          <button
            type="button"
            onClick={() => setSubMode('video')}
            className={`h-9 px-3.5 rounded-lg text-[14px] font-medium inline-flex items-center gap-1.5 transition-all cursor-pointer ${
              subMode === 'video'
                ? 'bg-white text-[#1456F0] shadow-xs'
                : 'text-[#4E5969] hover:text-[#1F2329]'
            }`}
          >
            <Clapperboard className="w-4 h-4 shrink-0" />
            <span>导出课堂视频</span>
          </button>
        </div>

        <span className="text-[13px] text-[#646A73] tabular-nums">
          {hasAudio
            ? `已录制完整音频 · ${formatDurationMs(audioDurationMs)}`
            : '当前课堂暂无本地录音'}
        </span>
      </div>

      {subMode === 'audio' ? (
        <div className="space-y-5">
          <div className="space-y-2.5">
            <h3 className="text-[15px] font-semibold text-[#1F2329]">选择音频导出格式</h3>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              {AUDIO_FORMAT_OPTIONS.map((opt) => {
                const active = audioFormat === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    data-audio-format={opt.value}
                    onClick={() => setAudioFormat(opt.value)}
                    className={`rounded-xl border p-4 text-left space-y-1.5 transition-all cursor-pointer ${
                      active
                        ? 'border-[#1456F0] bg-[#EBF2FF]/70 ring-2 ring-[#1456F0]/15'
                        : 'border-[#DEE0E3] bg-white hover:border-[#3370FF]/60'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[15px] font-semibold text-[#1F2329]">{opt.title}</span>
                      {opt.badge && (
                        <span className="px-1.5 py-0.5 rounded bg-[#1456F0] text-white text-[11px] font-medium">
                          {opt.badge}
                        </span>
                      )}
                    </div>
                    <p className="text-[13px] text-[#646A73] leading-snug">{opt.desc}</p>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="rounded-xl border border-[#EAEDF1] bg-[#F8F9FA] px-4 py-3.5 flex items-center justify-between gap-4">
            <div className="min-w-0 space-y-0.5">
              <div className="flex items-center gap-1.5 text-[15px] font-medium text-[#1F2329]">
                <Sparkles className="w-4 h-4 text-[#1456F0] shrink-0" />
                <span>人声智能降噪后再导出</span>
              </div>
              <p className="text-[13px] text-[#646A73]">
                {audioDenoise
                  ? '优先使用内置 GTCRN 神经网络降噪（自动消除教室空调/键盘底噪，无网自动切换频谱降噪）'
                  : '原汁原味直接封装输出原始录制音频，处理速度最快'}
              </p>
            </div>
            <Switch
              checked={audioDenoise}
              ariaLabel="是否降噪后导出音频"
              onChange={setAudioDenoise}
            />
          </div>

          {runningAudioTask && (
            <div className="rounded-xl border border-[#BEDAFF] bg-[#F5F8FF] p-4 space-y-2">
              <div className="flex items-center justify-between gap-2 text-[14px]">
                <span className="font-medium text-[#1456F0] flex items-center gap-2 min-w-0">
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span className="truncate">{runningAudioTask.detail}</span>
                </span>
                <span className="font-semibold text-[#1F2329] tabular-nums shrink-0">
                  {runningAudioTask.percent ?? 0}%
                </span>
              </div>
              <div className="h-2 rounded-full bg-[#DCE8FF] overflow-hidden">
                <div
                  className="h-full bg-[#1456F0] transition-[width] duration-200"
                  style={{ width: `${Math.max(4, runningAudioTask.percent ?? 0)}%` }}
                />
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2.5 pt-1">
            {runningAudioTask && (
              <>
                <button
                  type="button"
                  onClick={() => cancelBackgroundTask(runningAudioTask.id)}
                  className="h-10 px-4 rounded-xl border border-[#F5C2C0] bg-white hover:bg-[#FEECEC] text-[#D83931] text-[14px] font-medium cursor-pointer"
                >
                  取消导出
                </button>
                {onBackgroundClose && (
                  <button
                    type="button"
                    onClick={onBackgroundClose}
                    className="h-10 px-4 rounded-xl border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[#1F2329] text-[14px] font-medium cursor-pointer"
                  >
                    后台处理
                  </button>
                )}
              </>
            )}
            <button
              type="button"
              disabled={Boolean(runningAudioTask)}
              onClick={() => void handleStartAudio()}
              className="min-h-11 px-6 rounded-xl bg-[#1456F0] hover:bg-[#3370FF] disabled:opacity-55 text-white text-[15px] font-medium inline-flex items-center justify-center gap-2 cursor-pointer"
            >
              {runningAudioTask ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span>正在后台导出...</span>
                </>
              ) : (
                <>
                  <Download className="w-4 h-4 shrink-0" />
                  <span>
                    {audioDenoise ? `降噪并导出 ${audioFormat.toUpperCase()}` : `直接导出 ${audioFormat.toUpperCase()}`}
                  </span>
                </>
              )}
            </button>
          </div>
        </div>
      ) : (
        <div className="space-y-5">
          {/* 顶部所见即所得实时预览画布 */}
          <div className="rounded-2xl border border-[#DEE0E3] bg-[#14171F] p-3.5 space-y-3">
            <div className="w-full h-[210px] sm:h-[240px] flex items-center justify-center overflow-hidden rounded-xl bg-[#0B0D12]">
              <canvas
                ref={canvasRef}
                data-video-preview-canvas="true"
                className="max-w-full max-h-full rounded-md shadow-md"
              />
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 text-white/90">
              <div className="flex items-center gap-2 flex-1 min-w-[200px]">
                <button
                  type="button"
                  onClick={() => {
                    setPreviewBurst(null);
                    setPreviewPlaying((p) => !p);
                  }}
                  className="w-8 h-8 rounded-lg bg-white/12 hover:bg-white/22 flex items-center justify-center shrink-0 transition-colors cursor-pointer"
                  aria-label={previewPlaying ? '暂停预览' : '播放预览'}
                >
                  {previewPlaying ? <Pause className="w-4 h-4" /> : <Play className="w-4 h-4 ml-0.5" />}
                </button>
                <input
                  type="range"
                  min={0}
                  max={Math.max(1000, timeline.durationMs)}
                  value={Math.min(timeline.durationMs, previewTimeMs)}
                  onChange={(e) => {
                    setPreviewBurst(null);
                    setPreviewPlaying(false);
                    setPreviewTimeMs(Number(e.target.value));
                  }}
                  className="flex-1 accent-[#3370FF] cursor-pointer"
                />
                <span className="text-[12px] text-white/75 tabular-nums shrink-0">
                  {formatDurationMs(previewTimeMs)} / {formatDurationMs(timeline.durationMs)}
                </span>
              </div>

              <div className="flex items-center gap-1.5 flex-wrap">
                <button
                  type="button"
                  onClick={() => {
                    setPreviewPlaying(false);
                    setPreviewBurst({ kind: 'sticky-in', startedAt: performance.now() });
                  }}
                  className="h-7 px-2.5 rounded-lg bg-white/10 hover:bg-white/20 text-[12px] text-white/90 transition-colors cursor-pointer"
                >
                  试播便签贴入
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setPreviewPlaying(false);
                    setPreviewBurst({ kind: 'sticky-out', startedAt: performance.now() });
                  }}
                  className="h-7 px-2.5 rounded-lg bg-white/10 hover:bg-white/20 text-[12px] text-white/90 transition-colors cursor-pointer"
                >
                  试播3D撕下
                </button>
                {screenshotCount > 1 && (
                  <button
                    type="button"
                    onClick={() => {
                      setPreviewPlaying(false);
                      setPreviewBurst({ kind: 'xfade', startedAt: performance.now() });
                    }}
                    className="h-7 px-2.5 rounded-lg bg-white/10 hover:bg-white/20 text-[12px] text-white/90 transition-colors cursor-pointer"
                  >
                    试播底图淡变
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* 1. 长宽比 / 清晰度 / 降噪 */}
          <div className="rounded-xl border border-[#EAEDF1] bg-white p-4 space-y-3.5">
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-1.5 text-[14px] font-semibold text-[#1F2329]">
                <Film className="w-4 h-4 text-[#1456F0]" />
                <span>画幅比例与画质</span>
              </div>
              <div className="flex items-center gap-2">
                {(['1080p', '720p'] as VideoResolutionPreset[]).map((res) => (
                  <button
                    key={res}
                    type="button"
                    onClick={() => setVideoOptions((o) => ({ ...o, resolution: res }))}
                    className={`h-7 px-2.5 rounded-md text-[12px] font-medium cursor-pointer border ${
                      videoOptions.resolution === res
                        ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                        : 'border-[#DEE0E3] bg-white text-[#4E5969]'
                    }`}
                  >
                    {res}
                  </button>
                ))}
                {([30, 60] as const).map((fps) => (
                  <button
                    key={fps}
                    type="button"
                    onClick={() => setVideoOptions((o) => ({ ...o, fps }))}
                    className={`h-7 px-2.5 rounded-md text-[12px] font-medium cursor-pointer border ${
                      videoOptions.fps === fps
                        ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                        : 'border-[#DEE0E3] bg-white text-[#4E5969]'
                    }`}
                  >
                    {fps}fps
                  </button>
                ))}
              </div>
            </div>

            <div className="grid grid-cols-3 sm:grid-cols-5 gap-2">
              {ASPECT_OPTIONS.map((item) => {
                const active = videoOptions.aspectRatio === item.value;
                return (
                  <button
                    key={item.value}
                    type="button"
                    data-aspect-ratio={item.value}
                    onClick={() =>
                      setVideoOptions((o) => ({ ...o, aspectRatio: item.value }))
                    }
                    className={`rounded-lg border px-2.5 py-2 text-center transition-all cursor-pointer ${
                      active
                        ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                        : 'border-[#DEE0E3] bg-white hover:border-[#B8C4D4] text-[#1F2329]'
                    }`}
                  >
                    <div className="text-[14px] font-semibold tabular-nums">{item.label}</div>
                    <div className="text-[11px] text-[#646A73] mt-0.5">{item.hint}</div>
                  </button>
                );
              })}
            </div>

            <div className="flex items-center justify-between gap-3 pt-1 border-t border-[#F0F2F5]">
              <span className="text-[14px] text-[#1F2329]">视频配音先做人声智能降噪</span>
              <Switch
                checked={videoOptions.denoiseAudio}
                ariaLabel="视频音频降噪开关"
                onChange={(v) => setVideoOptions((o) => ({ ...o, denoiseAudio: v }))}
              />
            </div>
          </div>

          {/* 2. 背景底图（课堂截图淡入淡出）+ 抠图纯色底幕 */}
          <div className="rounded-xl border border-[#EAEDF1] bg-white p-4 space-y-3.5">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-1.5 text-[14px] font-semibold text-[#1F2329]">
                <ImageIcon className="w-4 h-4 text-[#1456F0]" />
                <span>显示课堂截图底图（平滑淡入淡出，当前 {screenshotCount} 张）</span>
              </div>
              <Switch
                checked={videoOptions.showScreenshots}
                ariaLabel="显示课堂截图底图"
                onChange={(v) => setVideoOptions((o) => ({ ...o, showScreenshots: v }))}
              />
            </div>

            {videoOptions.showScreenshots && (
              <div className="flex flex-wrap items-center gap-2 text-[13px]">
                <span className="text-[#646A73]">截图适配：</span>
                {(
                  [
                    { id: 'contain', label: '居中完整保留' },
                    { id: 'cover', label: '铺满裁剪' },
                  ] as const
                ).map((fit) => (
                  <button
                    key={fit.id}
                    type="button"
                    onClick={() => setVideoOptions((o) => ({ ...o, screenshotFit: fit.id }))}
                    className={`h-7 px-2.5 rounded-md border cursor-pointer ${
                      videoOptions.screenshotFit === fit.id
                        ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                        : 'border-[#DEE0E3] text-[#4E5969]'
                    }`}
                  >
                    {fit.label}
                  </button>
                ))}
              </div>
            )}

            <div className="space-y-2 pt-1 border-t border-[#F0F2F5]">
              <div className="text-[13px] text-[#4E5969]">
                无截图时段 / 纯背景底色（支持绿幕、蓝幕与纯黑等常用抠图色）
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {VIDEO_BACKGROUND_PRESETS.map((preset) => {
                  const active = videoOptions.backgroundPreset === preset.id;
                  return (
                    <button
                      key={preset.id}
                      type="button"
                      data-bg-preset={preset.id}
                      onClick={() =>
                        setVideoOptions((o) => ({ ...o, backgroundPreset: preset.id }))
                      }
                      className={`h-8 px-2.5 rounded-lg border inline-flex items-center gap-1.5 text-[12px] font-medium cursor-pointer transition-all ${
                        active
                          ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                          : 'border-[#DEE0E3] bg-white text-[#4E5969] hover:border-[#B8C4D4]'
                      }`}
                    >
                      <span
                        className="w-3.5 h-3.5 rounded-full border border-black/15 shrink-0"
                        style={{
                          backgroundColor:
                            preset.id === 'custom'
                              ? videoOptions.customBackgroundColor
                              : preset.color,
                        }}
                      />
                      <span>{preset.label}</span>
                    </button>
                  );
                })}
                {videoOptions.backgroundPreset === 'custom' && (
                  <input
                    type="color"
                    value={videoOptions.customBackgroundColor}
                    onChange={(e) =>
                      setVideoOptions((o) => ({
                        ...o,
                        customBackgroundColor: e.target.value,
                      }))
                    }
                    className="w-8 h-8 rounded cursor-pointer border border-[#DEE0E3]"
                    aria-label="选择自定义背景颜色"
                  />
                )}
              </div>
            </div>
          </div>

          {/* 3. 便签条 3D 动效与字幕 */}
          <div className="rounded-xl border border-[#EAEDF1] bg-white p-4 space-y-3.5">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-1.5 text-[14px] font-semibold text-[#1F2329]">
                <StickyNote className="w-4 h-4 text-[#1456F0]" />
                <span>显示便签条 3D 贴入与卷曲撕下动效（当前 {stickyCount} 张）</span>
              </div>
              <Switch
                checked={videoOptions.showStickyNotes}
                ariaLabel="显示便签条 3D 动效"
                onChange={(v) => setVideoOptions((o) => ({ ...o, showStickyNotes: v }))}
              />
            </div>

            {videoOptions.showStickyNotes && (
              <div className="flex flex-wrap items-center gap-3 text-[13px]">
                <div className="flex items-center gap-1.5">
                  <span className="text-[#646A73]">位置：</span>
                  {(
                    [
                      { id: 'top-right', label: '右上角' },
                      { id: 'top-left', label: '左上角' },
                      { id: 'bottom-right', label: '右下角' },
                    ] as Array<{ id: VideoStickyPosition; label: string }>
                  ).map((pos) => (
                    <button
                      key={pos.id}
                      type="button"
                      onClick={() =>
                        setVideoOptions((o) => ({ ...o, stickyPosition: pos.id }))
                      }
                      className={`h-7 px-2.5 rounded-md border cursor-pointer ${
                        videoOptions.stickyPosition === pos.id
                          ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                          : 'border-[#DEE0E3] text-[#4E5969]'
                      }`}
                    >
                      {pos.label}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="text-[#646A73]">停留：</span>
                  {[6, 10, 15].map((sec) => (
                    <button
                      key={sec}
                      type="button"
                      onClick={() =>
                        setVideoOptions((o) => ({ ...o, stickyDurationSec: sec }))
                      }
                      className={`h-7 px-2 rounded-md border cursor-pointer ${
                        videoOptions.stickyDurationSec === sec
                          ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                          : 'border-[#DEE0E3] text-[#4E5969]'
                      }`}
                    >
                      {sec}s
                    </button>
                  ))}
                </div>
              </div>
            )}

            <div className="flex items-center justify-between gap-3 pt-2 border-t border-[#F0F2F5]">
              <div className="flex items-center gap-1.5 text-[14px] font-semibold text-[#1F2329]">
                <Subtitles className="w-4 h-4 text-[#1456F0]" />
                <span>配精修逐字稿字幕</span>
              </div>
              <Switch
                checked={videoOptions.showSubtitles}
                ariaLabel="配字幕开关"
                onChange={(v) => setVideoOptions((o) => ({ ...o, showSubtitles: v }))}
              />
            </div>

            {videoOptions.showSubtitles && (
              <div className="flex flex-wrap items-center gap-3 text-[13px]">
                <div className="flex items-center gap-1.5">
                  <span className="text-[#646A73]">字幕样式：</span>
                  {(
                    [
                      { id: 'outline', label: '无框高清描边' },
                      { id: 'pill', label: '胶囊黑底' },
                      { id: 'chroma-sharp', label: '绿幕防溢色锐字' },
                    ] as Array<{ id: VideoSubtitleStyle; label: string }>
                  ).map((st) => (
                    <button
                      key={st.id}
                      type="button"
                      onClick={() =>
                        setVideoOptions((o) => ({ ...o, subtitleStyle: st.id }))
                      }
                      className={`h-7 px-2.5 rounded-md border cursor-pointer ${
                        videoOptions.subtitleStyle === st.id
                          ? 'border-[#1456F0] bg-[#EBF2FF] text-[#1456F0]'
                          : 'border-[#DEE0E3] text-[#4E5969]'
                      }`}
                    >
                      {st.label}
                    </button>
                  ))}
                </div>
                <label className="inline-flex items-center gap-1.5 cursor-pointer text-[#4E5969]">
                  <input
                    type="checkbox"
                    checked={videoOptions.showSpeakerInSubtitles}
                    onChange={(e) =>
                      setVideoOptions((o) => ({
                        ...o,
                        showSpeakerInSubtitles: e.target.checked,
                      }))
                    }
                    className="w-4 h-4 accent-[#1456F0] rounded"
                  />
                  <span>显示讲话人</span>
                </label>
              </div>
            )}
          </div>

          {runningVideoTask && (
            <div className="rounded-xl border border-[#BEDAFF] bg-[#F5F8FF] p-4 space-y-2">
              <div className="flex items-center justify-between gap-2 text-[14px]">
                <span className="font-medium text-[#1456F0] flex items-center gap-2 min-w-0">
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span className="truncate">{runningVideoTask.detail}</span>
                </span>
                <span className="font-semibold text-[#1F2329] tabular-nums shrink-0">
                  {runningVideoTask.percent ?? 0}%
                </span>
              </div>
              <div className="h-2 rounded-full bg-[#DCE8FF] overflow-hidden">
                <div
                  className="h-full bg-[#1456F0] transition-[width] duration-200"
                  style={{ width: `${Math.max(4, runningVideoTask.percent ?? 0)}%` }}
                />
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2.5 pt-1">
            {runningVideoTask && (
              <>
                <button
                  type="button"
                  onClick={() => cancelBackgroundTask(runningVideoTask.id)}
                  className="h-10 px-4 rounded-xl border border-[#F5C2C0] bg-white hover:bg-[#FEECEC] text-[#D83931] text-[14px] font-medium cursor-pointer"
                >
                  取消渲染
                </button>
                {onBackgroundClose && (
                  <button
                    type="button"
                    onClick={onBackgroundClose}
                    className="h-10 px-4 rounded-xl border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[#1F2329] text-[14px] font-medium cursor-pointer"
                  >
                    后台渲染
                  </button>
                )}
              </>
            )}
            <button
              type="button"
              disabled={Boolean(runningVideoTask)}
              onClick={() => void handleStartVideo()}
              className="min-h-11 px-6 rounded-xl bg-[#1456F0] hover:bg-[#3370FF] disabled:opacity-55 text-white text-[15px] font-medium inline-flex items-center justify-center gap-2 cursor-pointer"
            >
              {runningVideoTask ? (
                <>
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span>正在后台渲染...</span>
                </>
              ) : (
                <>
                  <Clapperboard className="w-4 h-4 shrink-0" />
                  <span>开始后台生成课堂视频 (MP4)</span>
                </>
              )}
            </button>
          </div>
        </div>
      )}
    </div>
  );
};
