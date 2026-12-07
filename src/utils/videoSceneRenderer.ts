import type {
  PaperColor,
  SessionAttachmentItem,
  SessionWorkspacePayload,
  StickyNoteItem,
  VideoAspectRatio,
  VideoBackgroundPreset,
  VideoExportOptions,
  VideoResolutionPreset,
} from '../types/domain';

export interface ScreenshotCue {
  id: string;
  url: string;
  startMs: number;
  endMs: number;
  caption: string;
}

export interface StickyCue {
  id: string;
  note: StickyNoteItem;
  startMs: number;
  inEndMs: number;
  outStartMs: number;
  endMs: number;
}

export interface SubtitleCue {
  id: string;
  startMs: number;
  endMs: number;
  speakerLabel: string;
  text: string;
}

export interface VideoTimelinePlan {
  durationMs: number;
  screenshots: ScreenshotCue[];
  stickies: StickyCue[];
  subtitles: SubtitleCue[];
}

export interface VideoTimelineCursor {
  screenshotIdx: number;
  stickyStartIdx: number;
  subtitleIdx: number;
  lastTimeMs: number;
}

export function createVideoTimelineCursor(): VideoTimelineCursor {
  return {
    screenshotIdx: 0,
    stickyStartIdx: 0,
    subtitleIdx: 0,
    lastTimeMs: -1,
  };
}

function advanceCursorIfNeeded(timeMs: number, cursor: VideoTimelineCursor): void {
  if (timeMs < cursor.lastTimeMs) {
    cursor.screenshotIdx = 0;
    cursor.stickyStartIdx = 0;
    cursor.subtitleIdx = 0;
  }
  cursor.lastTimeMs = timeMs;
}

function findActiveScreenshotIndex(
  screenshots: ScreenshotCue[],
  timeMs: number,
  cursor: VideoTimelineCursor
): number {
  let idx = cursor.screenshotIdx;
  while (idx < screenshots.length && screenshots[idx].endMs < timeMs) {
    idx += 1;
  }
  cursor.screenshotIdx = idx;
  if (idx < screenshots.length && timeMs >= screenshots[idx].startMs && timeMs <= screenshots[idx].endMs) {
    return idx;
  }
  return -1;
}

function findActiveStickiesAt(
  stickies: StickyCue[],
  timeMs: number,
  cursor: VideoTimelineCursor
): StickyCue[] {
  let start = cursor.stickyStartIdx;
  while (start < stickies.length && stickies[start].endMs < timeMs) {
    start += 1;
  }
  cursor.stickyStartIdx = start;
  const active: StickyCue[] = [];
  for (let i = start; i < stickies.length; i += 1) {
    const st = stickies[i];
    if (st.startMs > timeMs) break;
    if (timeMs <= st.endMs) {
      active.push(st);
    }
  }
  return active;
}

function findActiveSubtitleCue(
  subtitles: SubtitleCue[],
  timeMs: number,
  cursor: VideoTimelineCursor
): SubtitleCue | null {
  let idx = cursor.subtitleIdx;
  while (idx < subtitles.length && subtitles[idx].endMs < timeMs) {
    idx += 1;
  }
  cursor.subtitleIdx = idx;
  if (idx < subtitles.length && timeMs >= subtitles[idx].startMs && timeMs <= subtitles[idx].endMs) {
    return subtitles[idx];
  }
  return null;
}

const BREATH_ZOOM_STEPS = 160;

export const VIDEO_BACKGROUND_PRESETS: Array<{
  id: VideoBackgroundPreset;
  label: string;
  color: string;
  chroma?: boolean;
}> = [
  { id: 'black', label: '纯黑底幕', color: '#000000' },
  { id: 'chroma-green', label: '标准绿幕', color: '#00B140', chroma: true },
  { id: 'bright-green', label: '高亮绿幕', color: '#00FF00', chroma: true },
  { id: 'chroma-blue', label: '标准蓝幕', color: '#0047BB', chroma: true },
  { id: 'white', label: '纯白净面', color: '#FFFFFF' },
  { id: 'canvas', label: '知聆浅灰', color: '#F5F6F7' },
  { id: 'custom', label: '自定义底色', color: '#111827' },
];

const PAPER_PALETTE: Record<
  PaperColor,
  { bg: string; backBg: string; border: string; line: string; accent: string; ink: string; tape: string }
> = {
  cream: {
    bg: '#FFFDF7',
    backBg: '#F4EFE4',
    border: '#E5DEC9',
    line: 'rgba(205, 194, 170, 0.45)',
    accent: '#9A6E1C',
    ink: '#1F2329',
    tape: 'rgba(245, 224, 150, 0.72)',
  },
  butter: {
    bg: '#FFF9D8',
    backBg: '#EFE5BA',
    border: '#E8D998',
    line: 'rgba(218, 198, 120, 0.45)',
    accent: '#8D5B0C',
    ink: '#1F2329',
    tape: 'rgba(255, 255, 255, 0.64)',
  },
  sage: {
    bg: '#EDF8EF',
    backBg: '#D8EAD9',
    border: '#C2DEC8',
    line: 'rgba(155, 196, 166, 0.42)',
    accent: '#1E6B3A',
    ink: '#1F2329',
    tape: 'rgba(220, 240, 225, 0.75)',
  },
  blush: {
    bg: '#FFF2F4',
    backBg: '#F2DCE0',
    border: '#EEC8CE',
    line: 'rgba(225, 168, 178, 0.42)',
    accent: '#A9314A',
    ink: '#1F2329',
    tape: 'rgba(255, 232, 236, 0.78)',
  },
};

export function isChromaBackground(preset: VideoBackgroundPreset): boolean {
  return preset === 'chroma-green' || preset === 'bright-green' || preset === 'chroma-blue';
}

export function resolveBackgroundColor(
  preset: VideoBackgroundPreset,
  customColor: string
): string {
  if (preset === 'custom') {
    return /^#[0-9a-fA-F]{6}$/.test(customColor.trim()) ? customColor.trim() : '#111827';
  }
  return VIDEO_BACKGROUND_PRESETS.find((p) => p.id === preset)?.color ?? '#000000';
}

export function resolveVideoDimensions(
  aspectRatio: VideoAspectRatio,
  resolution: VideoResolutionPreset
): { width: number; height: number } {
  const shortSide = resolution === '1080p' ? 1080 : 720;
  let rawW = 1920;
  let rawH = 1080;
  switch (aspectRatio) {
    case '16:9':
      rawH = shortSide;
      rawW = Math.round((shortSide * 16) / 9);
      break;
    case '9:16':
      rawW = shortSide;
      rawH = Math.round((shortSide * 16) / 9);
      break;
    case '4:3':
      rawH = shortSide;
      rawW = Math.round((shortSide * 4) / 3);
      break;
    case '1:1':
      rawW = shortSide;
      rawH = shortSide;
      break;
    case '21:9':
      rawW = resolution === '1080p' ? 1920 : 1280;
      rawH = Math.round((rawW * 9) / 21);
      break;
  }
  // H.264 编码要求宽高必须为偶数
  return {
    width: rawW + (rawW % 2),
    height: rawH + (rawH % 2),
  };
}

function easeOutCubic(t: number): number {
  const x = Math.min(1, Math.max(0, t));
  return 1 - (1 - x) ** 3;
}

function easeInOutCubic(t: number): number {
  const x = Math.min(1, Math.max(0, t));
  return x < 0.5 ? 4 * x * x * x : 1 - ((-2 * x + 2) ** 3) / 2;
}

function easeOutBack(t: number): number {
  const x = Math.min(1, Math.max(0, t));
  const c1 = 1.45;
  const c3 = c1 + 1;
  return 1 + c3 * ((x - 1) ** 3) + c1 * ((x - 1) ** 2);
}

export const STICK_IN_MS = 560;
export const PEEL_OUT_MS = 620;

export function buildVideoTimeline(
  workspace: Pick<SessionWorkspacePayload, 'attachments' | 'stickyNotes' | 'segments' | 'audioDurationMs'>,
  options: VideoExportOptions,
  totalDurationMs?: number
): VideoTimelinePlan {
  const subtitles: SubtitleCue[] = [];
  for (const seg of workspace.segments) {
    for (const u of seg.utterances) {
      const txt = (u.refinedText || u.rawText).trim();
      if (!txt) continue;
      const startMs = Math.max(0, u.startTimeMs);
      const endMs = Math.max(startMs + 800, u.endTimeMs);
      subtitles.push({
        id: u.id,
        startMs,
        endMs,
        speakerLabel: u.speakerLabel || '主讲人',
        text: txt,
      });
    }
  }
  subtitles.sort((a, b) => a.startMs - b.startMs);

  const lastSubEnd = subtitles.length > 0 ? subtitles[subtitles.length - 1].endMs : 0;
  const durationMs = Math.max(
    1000,
    totalDurationMs ?? workspace.audioDurationMs ?? lastSubEnd ?? 12_000
  );

  // 1. 课堂截图底图时间轴（按时间戳排序，每张持续到下一张出现为止）
  const imageAttachments = (workspace.attachments ?? [])
    .filter((a: SessionAttachmentItem) => a.kind === 'screenshot' || a.kind === 'image')
    .map((a) => ({
      id: a.id,
      url: a.url,
      caption: a.caption || a.fileName || '',
      ts: Math.max(0, a.timestampMs ?? 0),
    }))
    .sort((a, b) => a.ts - b.ts);

  const screenshots: ScreenshotCue[] = [];
  for (let i = 0; i < imageAttachments.length; i += 1) {
    const cur = imageAttachments[i];
    const startMs = i === 0 && cur.ts < 2000 ? 0 : Math.min(cur.ts, Math.max(0, durationMs - 800));
    const nextStart =
      i + 1 < imageAttachments.length
        ? Math.max(startMs + 800, Math.min(imageAttachments[i + 1].ts, durationMs))
        : durationMs;
    screenshots.push({
      id: cur.id,
      url: cur.url,
      startMs,
      endMs: nextStart,
      caption: cur.caption,
    });
  }

  // 2. 便签条触发时间轴
  interface RawStickyTrigger {
    note: StickyNoteItem;
    startMs: number;
  }
  const triggers: RawStickyTrigger[] = [];
  const holdMs = Math.max(3000, Math.round(options.stickyDurationSec * 1000));

  for (const note of workspace.stickyNotes ?? []) {
    if (!note.content.trim() && !note.title.trim()) continue;
    const validTs = (note.timestamps ?? [])
      .filter((t) => Number.isFinite(t.timestampSec) && t.timestampSec >= 0)
      .sort((a, b) => a.timestampSec - b.timestampSec);
    if (validTs.length > 0) {
      // 同一条便签的第一个时间锚点作为主要贴入时刻，间隔超 25s 的其他锚点也可再次贴出提示
      let lastTrigger = -30_000;
      for (const anchor of validTs) {
        const ms = Math.round(anchor.timestampSec * 1000);
        if (ms - lastTrigger >= 25_000 && ms < durationMs - 600) {
          triggers.push({ note, startMs: ms });
          lastTrigger = ms;
        }
      }
    } else if (options.includeUnanchoredStickyNotes) {
      triggers.push({ note, startMs: Math.min(1200 + triggers.length * (holdMs + 600), Math.max(0, durationMs - 2500)) });
    }
  }
  triggers.sort((a, b) => a.startMs - b.startMs);

  const stickies: StickyCue[] = [];
  for (let i = 0; i < triggers.length; i += 1) {
    const trig = triggers[i];
    const startMs = Math.max(0, Math.min(trig.startMs, Math.max(0, durationMs - 1400)));
    const nextTriggerStart = i + 1 < triggers.length ? triggers[i + 1].startMs : durationMs;
    const desiredEnd = Math.min(durationMs, startMs + holdMs, Math.max(startMs + 1800, nextTriggerStart - 120));
    const inEndMs = Math.min(desiredEnd - PEEL_OUT_MS, startMs + STICK_IN_MS);
    const outStartMs = Math.max(inEndMs + 200, desiredEnd - PEEL_OUT_MS);
    stickies.push({
      id: `${trig.note.id}-${i}`,
      note: trig.note,
      startMs,
      inEndMs,
      outStartMs,
      endMs: desiredEnd,
    });
  }
  stickies.sort((a, b) => a.startMs - b.startMs);

  return {
    durationMs,
    screenshots,
    stickies,
    subtitles,
  };
}

function wrapTextLines(
  ctx: CanvasRenderingContext2D,
  text: string,
  maxWidth: number,
  maxLines: number
): string[] {
  const paragraphs = text.replace(/\r/g, '').split('\n');
  const lines: string[] = [];

  for (const para of paragraphs) {
    const trimmed = para.trim();
    if (!trimmed) continue;
    let current = '';
    for (const ch of trimmed) {
      const candidate = current + ch;
      if (ctx.measureText(candidate).width > maxWidth && current.length > 0) {
        lines.push(current);
        current = ch;
        if (lines.length >= maxLines) break;
      } else {
        current = candidate;
      }
    }
    if (lines.length >= maxLines) break;
    if (current) lines.push(current);
    if (lines.length >= maxLines) break;
  }

  if (lines.length > maxLines) {
    lines.length = maxLines;
  }
  if (lines.length === maxLines && paragraphs.join('').length > lines.join('').length + 2) {
    const last = lines[maxLines - 1];
    lines[maxLines - 1] = last.length > 2 ? `${last.slice(0, -1)}…` : `${last}…`;
  }
  return lines;
}

export function prepareStickyNoteCardCanvas(
  note: StickyNoteItem,
  cardWidth: number,
  cardHeight: number
): HTMLCanvasElement {
  const palette = PAPER_PALETTE[note.paperColor] ?? PAPER_PALETTE.cream;
  const canvas = document.createElement('canvas');
  canvas.width = Math.max(240, Math.round(cardWidth));
  canvas.height = Math.max(180, Math.round(cardHeight));
  const ctx = canvas.getContext('2d')!;
  const w = canvas.width;
  const h = canvas.height;
  const padX = Math.round(w * 0.08);
  const topOffset = Math.round(h * 0.06);

  // 1. 顶部半透明和纸胶带条（保留真实便签贴纸细节）
  const tapeW = Math.round(w * 0.34);
  const tapeH = Math.round(topOffset * 1.45);
  ctx.save();
  ctx.translate(w / 2, tapeH / 2 + 2);
  ctx.rotate(-0.025);
  ctx.fillStyle = palette.tape;
  ctx.fillRect(-tapeW / 2, -tapeH / 2, tapeW, tapeH);
  ctx.strokeStyle = 'rgba(0,0,0,0.06)';
  ctx.lineWidth = 1;
  ctx.strokeRect(-tapeW / 2, -tapeH / 2, tapeW, tapeH);
  ctx.restore();

  // 2. 便签纸主体圆角矩形
  const bodyY = topOffset;
  const bodyH = h - topOffset - 2;
  const radius = Math.max(12, Math.round(w * 0.045));
  ctx.beginPath();
  ctx.roundRect(2, bodyY, w - 4, bodyH, radius);
  ctx.fillStyle = palette.bg;
  ctx.fill();
  ctx.lineWidth = 2;
  ctx.strokeStyle = palette.border;
  ctx.stroke();

  // 3. 微妙纸张横线纹理
  ctx.save();
  ctx.beginPath();
  ctx.roundRect(2, bodyY, w - 4, bodyH, radius);
  ctx.clip();
  const headerH = Math.round(bodyH * 0.22);
  const lineGap = Math.max(24, Math.round(w * 0.092));
  ctx.strokeStyle = palette.line;
  ctx.lineWidth = 1;
  for (let y = bodyY + headerH + lineGap; y < h - 16; y += lineGap) {
    ctx.beginPath();
    ctx.moveTo(padX, y);
    ctx.lineTo(w - padX, y);
    ctx.stroke();
  }

  // 4. 顶部标题与时间戳徽标
  const titleFontSize = Math.max(17, Math.round(w * 0.056));
  ctx.font = `700 ${titleFontSize}px -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`;
  ctx.fillStyle = palette.accent;
  ctx.textBaseline = 'middle';
  const titleText = (note.title || '课堂便签').trim();
  ctx.fillText(titleText, padX, bodyY + Math.round(headerH * 0.56), w - padX * 2 - 64);

  const firstTs = note.timestamps?.[0]?.timestampText;
  if (firstTs) {
    ctx.font = `600 ${Math.max(12, Math.round(w * 0.038))}px "Segoe UI", sans-serif`;
    const badgeW = ctx.measureText(firstTs).width + 16;
    const badgeH = Math.round(titleFontSize * 1.18);
    const badgeX = w - padX - badgeW;
    const badgeY = bodyY + Math.round(headerH * 0.56 - badgeH / 2);
    ctx.beginPath();
    ctx.roundRect(badgeX, badgeY, badgeW, badgeH, 6);
    ctx.fillStyle = 'rgba(20, 86, 240, 0.1)';
    ctx.fill();
    ctx.fillStyle = '#1456F0';
    ctx.textAlign = 'center';
    ctx.fillText(firstTs, badgeX + badgeW / 2, badgeY + badgeH / 2 + 1);
    ctx.textAlign = 'left';
  }

  // 5. 正文多行排版
  const bodyFontSize = Math.max(16, Math.round(w * 0.052));
  ctx.font = `500 ${bodyFontSize}px -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`;
  ctx.fillStyle = palette.ink;
  ctx.textBaseline = 'top';
  const lines = wrapTextLines(ctx, note.content || '', w - padX * 2, 5);
  let textY = bodyY + headerH + Math.round(lineGap * 0.28);
  for (const line of lines) {
    ctx.fillText(line, padX, textY);
    textY += lineGap;
  }
  ctx.restore();

  return canvas;
}

/**
 * 绘制真正具备 3D 透视贴合 & 卷曲撕下物理质感的便签条动画。
 * - phase === 'in': 顶部胶带先着纸、纸身由上而下带透视俯仰角压平贴合，伴随阴影收缩与弹性微震。
 * - phase === 'out': 24 段 3D Page-Curl 柱面卷曲网格，下缘先掀起露出纸背与折痕高光并滑离画面。
 */
export function drawStickyNote3D(
  ctx: CanvasRenderingContext2D,
  cardCanvas: HTMLCanvasElement,
  paperColor: PaperColor,
  x: number,
  y: number,
  w: number,
  h: number,
  phase: 'in' | 'hold' | 'out',
  rawProgress: number,
  chromaSafe: boolean
): void {
  const palette = PAPER_PALETTE[paperColor] ?? PAPER_PALETTE.cream;
  const p = Math.min(1, Math.max(0, rawProgress));
  const baseTilt = -0.022;

  ctx.save();

  if (phase === 'hold') {
    ctx.translate(x + w / 2, y + h / 2);
    ctx.rotate(baseTilt);
    if (!chromaSafe) {
      ctx.shadowColor = 'rgba(18, 24, 36, 0.24)';
      ctx.shadowBlur = 24;
      ctx.shadowOffsetX = 4;
      ctx.shadowOffsetY = 12;
    }
    ctx.drawImage(cardCanvas, -w / 2, -h / 2, w, h);
    ctx.restore();
    return;
  }

  if (phase === 'in') {
    // 贴入动画：从上方微落 + 顶部胶带锚点贴壁后自上而下逐行压平（带轻量弹性回弹）
    const spring = easeOutBack(p);
    const fold = 1 - easeOutCubic(p); // 1 -> 0
    const alpha = Math.min(1, p * 2.6);
    const dropY = (1 - easeOutCubic(p)) * -h * 0.24;
    const pivotTilt = baseTilt + fold * -0.075;

    ctx.globalAlpha = alpha;
    ctx.translate(x + w / 2, y + h * 0.08 + dropY);
    ctx.rotate(pivotTilt);

    // 贴近墙面时投影从大范围虚化收缩为紧贴细阴影
    if (!chromaSafe) {
      ctx.save();
      ctx.fillStyle = `rgba(15, 22, 34, ${(0.08 + 0.14 * (1 - fold)).toFixed(3)})`;
      ctx.filter = `blur(${Math.round(8 + fold * 18)}px)`;
      const shadowScaleY = 0.92 + 0.08 * spring;
      ctx.fillRect(-w * 0.48, h * 0.04, w * 0.96, h * 0.88 * shadowScaleY);
      ctx.restore();
    }

    // 20 切片透视压平（顶部贴住，底部逐渐落平贴壁，末段带有轻弹性微压）
    const strips = 20;
    const srcStripH = cardCanvas.height / strips;
    const baseStripH = h / strips;
    let curY = -h * 0.08;

    for (let i = 0; i < strips; i += 1) {
      const frac = i / strips; // 0=top, 1=bottom
      const hinge = Math.max(0, Math.min(1, (p * 1.25 - frac * 0.38) / 0.85));
      const angle = (1 - easeOutCubic(hinge)) * 0.92; // radians lifting out of screen
      const cosA = Math.max(0.32, Math.cos(angle));
      const sinA = Math.sin(angle);
      const scaleW = 1 + sinA * 0.035 * frac;
      const drawW = w * scaleW;
      const drawH = baseStripH * cosA;

      ctx.drawImage(
        cardCanvas,
        0,
        i * srcStripH,
        cardCanvas.width,
        srcStripH,
        -drawW / 2,
        curY,
        drawW,
        drawH + 0.6
      );

      // 未贴合前的轻微纸面受光高光
      if (sinA > 0.05) {
        ctx.fillStyle = `rgba(255, 255, 255, ${(sinA * 0.16).toFixed(3)})`;
        ctx.fillRect(-drawW / 2, curY, drawW, drawH + 0.6);
      }
      curY += drawH;
    }

    ctx.restore();
    return;
  }

  // phase === 'out': 3D 纸张卷曲撕下（Page-Curl Peel-off）
  const curlT = easeInOutCubic(p); // 0 -> 1
  const flyY = p > 0.55 ? -Math.pow((p - 0.55) / 0.45, 2) * h * 0.72 : 0;
  const flyX = p > 0.55 ? Math.pow((p - 0.55) / 0.45, 2) * w * 0.25 : 0;
  const peelTilt = baseTilt + curlT * 0.14;
  const fadeAlpha = p > 0.68 ? Math.max(0, 1 - (p - 0.68) / 0.32) : 1;

  ctx.globalAlpha = fadeAlpha;
  ctx.translate(x + w / 2 + flyX, y + h / 2 + flyY);
  ctx.rotate(peelTilt);

  // 动态撕下投影（随着掀开向右下倾斜拉长）
  if (!chromaSafe) {
    ctx.save();
    ctx.fillStyle = `rgba(15, 22, 34, ${(0.2 * (1 - curlT * 0.75)).toFixed(3)})`;
    ctx.filter = `blur(${Math.round(14 + curlT * 16)}px)`;
    ctx.fillRect(-w / 2 + 6 + curlT * 14, -h / 2 + 12 + curlT * 24, w * 0.94, h * (1 - curlT * 0.28));
    ctx.restore();
  }

  const strips = 24;
  const srcStripH = cardCanvas.height / strips;
  const baseStripH = h / strips;
  // 卷曲波前从底部 (1.0) 向上扫向顶部 (0.0)
  const peelWaveFront = 1.05 - curlT * 1.15;
  const curlRadius = h * 0.17;

  // 分两趟绘制：先画还贴在墙上的上半部，再画掀起来弯曲在前景的卷曲舌片
  interface StripDraw {
    index: number;
    drawX: number;
    drawY: number;
    drawW: number;
    drawH: number;
    isBackface: boolean;
    shade: number;
    zOffset: number;
  }
  const frontQueue: StripDraw[] = [];
  const curledQueue: StripDraw[] = [];

  for (let i = 0; i < strips; i += 1) {
    const frac = i / strips; // 0=top .. 1=bottom
    const distPastFront = frac - peelWaveFront;

    if (distPastFront <= 0) {
      frontQueue.push({
        index: i,
        drawX: -w / 2,
        drawY: -h / 2 + i * baseStripH,
        drawW: w,
        drawH: baseStripH + 0.7,
        isBackface: false,
        shade: 0,
        zOffset: 0,
      });
    } else {
      // 沿柱面卷曲：角度 θ 从 0 弯曲到 π 附近（翻转露纸背）
      const theta = Math.min(Math.PI * 1.05, (distPastFront * h) / Math.max(1, curlRadius));
      const frontY = -h / 2 + Math.max(0, peelWaveFront) * h;
      const dy = Math.sin(theta) * curlRadius * 0.78 - (1 - Math.cos(theta)) * curlRadius * 0.35;
      const zRaise = 1 - Math.cos(theta);
      // 下边缘顺便带一点右向斜卷角（斜向撕纸自然感）
      const diagonalSkew = distPastFront * curlT * w * 0.14;
      const drawW = w * (1 + zRaise * 0.045);
      const isBack = Math.cos(theta) < 0;
      const drawH = Math.max(baseStripH * 0.38, Math.abs(Math.cos(theta)) * baseStripH + 0.8);

      curledQueue.push({
        index: i,
        drawX: -drawW / 2 - diagonalSkew * 0.35,
        drawY: frontY + dy - (isBack ? zRaise * 8 : 0),
        drawW,
        drawH,
        isBackface: isBack,
        shade: Math.sin(theta) * 0.24,
        zOffset: zRaise,
      });
    }
  }

  for (const s of frontQueue) {
    ctx.drawImage(
      cardCanvas,
      0,
      s.index * srcStripH,
      cardCanvas.width,
      srcStripH,
      s.drawX,
      s.drawY,
      s.drawW,
      s.drawH
    );
  }

  // 折痕处投在下方未揭起区域的深色窄压影
  if (frontQueue.length > 0 && curledQueue.length > 0) {
    const creaseY = -h / 2 + Math.max(0, peelWaveFront) * h;
    const creaseGrad = ctx.createLinearGradient(0, creaseY - 22, 0, creaseY + 12);
    creaseGrad.addColorStop(0, 'rgba(0,0,0,0)');
    creaseGrad.addColorStop(0.65, `rgba(15, 22, 34, ${(0.18 * Math.min(1, curlT * 2.5)).toFixed(3)})`);
    creaseGrad.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = creaseGrad;
    ctx.fillRect(-w / 2, creaseY - 22, w, 34);
  }

  for (const s of curledQueue) {
    if (s.isBackface) {
      // 翻卷露出的浅色纸背 + 折痕高光梯度
      ctx.fillStyle = palette.backBg;
      ctx.fillRect(s.drawX, s.drawY, s.drawW, s.drawH);
      ctx.fillStyle = `rgba(255, 255, 255, ${(0.28 * (1 - s.shade)).toFixed(3)})`;
      ctx.fillRect(s.drawX, s.drawY, s.drawW, s.drawH);
      ctx.strokeStyle = palette.border;
      ctx.lineWidth = 1;
      ctx.strokeRect(s.drawX, s.drawY, s.drawW, s.drawH);
    } else {
      ctx.drawImage(
        cardCanvas,
        0,
        s.index * srcStripH,
        cardCanvas.width,
        srcStripH,
        s.drawX,
        s.drawY,
        s.drawW,
        s.drawH
      );
      if (s.shade > 0.02) {
        ctx.fillStyle = `rgba(255, 255, 255, ${(s.shade * 0.45).toFixed(3)})`;
        ctx.fillRect(s.drawX, s.drawY, s.drawW, s.drawH);
      }
    }
  }

  ctx.restore();
}

function drawFittedImage(
  ctx: CanvasRenderingContext2D,
  img: HTMLImageElement,
  canvasW: number,
  canvasH: number,
  fit: 'contain' | 'cover',
  scaleBoost: number,
  alpha: number
) {
  if (!img.naturalWidth || !img.naturalHeight || alpha <= 0.005) return;
  const imgRatio = img.naturalWidth / img.naturalHeight;
  const boxRatio = canvasW / canvasH;
  let drawW = canvasW;
  let drawH = canvasH;

  if (fit === 'contain') {
    if (imgRatio > boxRatio) {
      drawW = canvasW * 0.94;
      drawH = drawW / imgRatio;
    } else {
      drawH = canvasH * 0.94;
      drawW = drawH * imgRatio;
    }
  } else {
    if (imgRatio > boxRatio) {
      drawH = canvasH;
      drawW = drawH * imgRatio;
    } else {
      drawW = canvasW;
      drawH = drawW / imgRatio;
    }
  }

  drawW *= scaleBoost;
  drawH *= scaleBoost;
  const dx = (canvasW - drawW) / 2;
  const dy = (canvasH - drawH) / 2;

  ctx.save();
  ctx.globalAlpha = alpha;
  if (fit === 'contain') {
    ctx.beginPath();
    ctx.roundRect(dx, dy, drawW, drawH, Math.min(18, Math.round(canvasW * 0.012)));
    ctx.clip();
  }
  ctx.drawImage(img, dx, dy, drawW, drawH);
  ctx.restore();
}

function drawSubtitleOverlay(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  cue: SubtitleCue,
  timeMs: number,
  options: VideoExportOptions,
  chromaSafe: boolean,
  subtitleLinesCache?: Map<string, string[]>
) {
  const relIn = Math.min(1, Math.max(0, (timeMs - cue.startMs) / 220));
  const relOut = Math.min(1, Math.max(0, (cue.endMs - timeMs) / 180));
  const alpha = Math.min(easeOutCubic(relIn), easeOutCubic(relOut));
  if (alpha <= 0.01) return;

  const minSide = Math.min(width, height);
  const scaleFactor =
    options.subtitleFontScale === 'sm' ? 0.86 : options.subtitleFontScale === 'lg' ? 1.18 : 1.0;
  const fontSize = Math.max(22, Math.round(minSide * 0.04 * scaleFactor));
  const lineHeight = Math.round(fontSize * 1.38);
  const maxTextWidth = Math.round(width * 0.84);
  const slideOffset = (1 - easeOutCubic(relIn)) * 10;

  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.font = `600 ${fontSize}px -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';

  let lines: string[] | undefined;
  if (subtitleLinesCache) {
    lines = subtitleLinesCache.get(cue.id);
    if (!lines) {
      lines = wrapTextLines(ctx, cue.text, maxTextWidth, 2);
      if (subtitleLinesCache.size > 256) {
        subtitleLinesCache.clear();
      }
      subtitleLinesCache.set(cue.id, lines);
    }
  } else {
    lines = wrapTextLines(ctx, cue.text, maxTextWidth, 2);
  }
  if (lines.length === 0) {
    ctx.restore();
    return;
  }

  const blockH = lines.length * lineHeight;
  const bottomPad = Math.max(34, Math.round(height * 0.068));
  const blockTopY = height - bottomPad - blockH + slideOffset;
  const useStyle = chromaSafe && options.subtitleStyle === 'outline' ? 'chroma-sharp' : options.subtitleStyle;

  // 胶囊半透明背景底框
  if (useStyle === 'pill') {
    const widest = Math.max(...lines.map((l) => ctx.measureText(l).width));
    const pillPadX = Math.round(fontSize * 0.85);
    const pillPadY = Math.round(fontSize * 0.42);
    const pillW = Math.min(width * 0.92, widest + pillPadX * 2);
    const pillH = blockH + pillPadY * 2;
    const pillX = (width - pillW) / 2;
    const pillY = blockTopY - pillPadY;
    ctx.beginPath();
    ctx.roundRect(pillX, pillY, pillW, pillH, Math.min(18, pillH / 2));
    ctx.fillStyle = 'rgba(17, 22, 32, 0.72)';
    ctx.fill();
  }

  // 可选讲话人小胶囊徽标
  if (options.showSpeakerInSubtitles && cue.speakerLabel) {
    const spFont = Math.max(15, Math.round(fontSize * 0.64));
    ctx.save();
    ctx.font = `600 ${spFont}px -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif`;
    const spText = cue.speakerLabel;
    const spW = ctx.measureText(spText).width + 20;
    const spH = Math.round(spFont * 1.55);
    const spX = (width - spW) / 2;
    const spY = blockTopY - spH - (useStyle === 'pill' ? 16 : 8);
    ctx.beginPath();
    ctx.roundRect(spX, spY, spW, spH, spH / 2);
    ctx.fillStyle = '#1456F0';
    ctx.fill();
    ctx.fillStyle = '#FFFFFF';
    ctx.fillText(spText, width / 2, spY + spH / 2 + 0.5);
    ctx.restore();
  }

  // 逐行绘制描边+白字
  for (let i = 0; i < lines.length; i += 1) {
    const ly = blockTopY + lineHeight * (i + 0.5);
    ctx.lineJoin = 'round';
    ctx.miterLimit = 2;
    if (useStyle === 'outline' || useStyle === 'chroma-sharp') {
      ctx.strokeStyle = useStyle === 'chroma-sharp' ? 'rgba(0, 0, 0, 0.98)' : 'rgba(12, 16, 24, 0.88)';
      ctx.lineWidth = Math.max(4, Math.round(fontSize * 0.16));
      if (!chromaSafe && useStyle === 'outline') {
        ctx.shadowColor = 'rgba(0, 0, 0, 0.45)';
        ctx.shadowBlur = 8;
        ctx.shadowOffsetY = 2;
      }
      ctx.strokeText(lines[i], width / 2, ly);
      ctx.shadowBlur = 0;
      ctx.shadowOffsetY = 0;
    }
    ctx.fillStyle = '#FFFFFF';
    ctx.fillText(lines[i], width / 2, ly);
  }

  ctx.restore();
}

export function computeVideoFrameStateKey(
  timeMs: number,
  timeline: VideoTimelinePlan,
  options: VideoExportOptions,
  cursor: VideoTimelineCursor
): string | null {
  advanceCursorIfNeeded(timeMs, cursor);
  const chromaSafe = isChromaBackground(options.backgroundPreset);

  let shotKey = 'none';
  if (options.showScreenshots && timeline.screenshots.length > 0) {
    const currentIdx = findActiveScreenshotIndex(timeline.screenshots, timeMs, cursor);
    if (currentIdx !== -1) {
      const cur = timeline.screenshots[currentIdx];
      const elapsed = timeMs - cur.startMs;
      const xfade = Math.max(150, Math.min(2000, options.crossfadeMs));
      if (elapsed < xfade && (currentIdx > 0 || cur.startMs === 0)) {
        return null;
      }
      const segLen = Math.max(1, cur.endMs - cur.startMs);
      const breathStep = chromaSafe ? 0 : Math.round(Math.min(1, elapsed / segLen) * BREATH_ZOOM_STEPS);
      shotKey = `${cur.id}:${breathStep}`;
    }
  }

  let stickyKey = 'none';
  if (options.showStickyNotes && timeline.stickies.length > 0) {
    const activeStickies = findActiveStickiesAt(timeline.stickies, timeMs, cursor);
    if (activeStickies.length > 0) {
      const visible = activeStickies.slice(0, 2);
      for (const cue of visible) {
        if (timeMs < cue.inEndMs || timeMs >= cue.outStartMs) {
          return null;
        }
      }
      stickyKey = visible.map((c) => c.id).join(',');
    }
  }

  let subKey = 'none';
  if (options.showSubtitles && timeline.subtitles.length > 0) {
    const activeSub = findActiveSubtitleCue(timeline.subtitles, timeMs, cursor);
    if (activeSub) {
      if (timeMs - activeSub.startMs < 220 || activeSub.endMs - timeMs < 180) {
        return null;
      }
      subKey = activeSub.id;
    }
  }

  return `${shotKey}|${stickyKey}|${subKey}`;
}

export function drawVideoFrame(
  ctx: CanvasRenderingContext2D,
  width: number,
  height: number,
  timeMs: number,
  timeline: VideoTimelinePlan,
  options: VideoExportOptions,
  imageMap: Map<string, HTMLImageElement>,
  stickyCardCache: Map<string, HTMLCanvasElement>,
  cursor?: VideoTimelineCursor,
  subtitleLinesCache?: Map<string, string[]>
): void {
  const activeCursor = cursor ?? createVideoTimelineCursor();
  advanceCursorIfNeeded(timeMs, activeCursor);

  const chromaSafe = isChromaBackground(options.backgroundPreset);
  const bgColor = resolveBackgroundColor(options.backgroundPreset, options.customBackgroundColor);

  // 1. 背景颜色填充（无底图或抠图幕布）
  ctx.fillStyle = bgColor;
  ctx.fillRect(0, 0, width, height);

  // 2. 课堂截图淡入淡出底图（交叉渐变）
  if (options.showScreenshots && timeline.screenshots.length > 0) {
    const xfade = Math.max(150, Math.min(2000, options.crossfadeMs));
    const currentIdx = findActiveScreenshotIndex(timeline.screenshots, timeMs, activeCursor);

    if (currentIdx !== -1) {
      const cur = timeline.screenshots[currentIdx];
      const curImg = imageMap.get(cur.id);
      const elapsed = timeMs - cur.startMs;
      const segLen = Math.max(1, cur.endMs - cur.startMs);
      const breathStep = chromaSafe ? 0 : Math.round(Math.min(1, elapsed / segLen) * BREATH_ZOOM_STEPS);
      const breathZoom = chromaSafe ? 1.0 : 1.0 + 0.025 * (breathStep / BREATH_ZOOM_STEPS);

      if (currentIdx > 0 && elapsed < xfade) {
        const prev = timeline.screenshots[currentIdx - 1];
        const prevImg = imageMap.get(prev.id);
        const fadeRatio = easeInOutCubic(elapsed / xfade);
        if (prevImg) {
          drawFittedImage(ctx, prevImg, width, height, options.screenshotFit, chromaSafe ? 1.0 : 1.025, 1 - fadeRatio);
        }
        if (curImg) {
          drawFittedImage(ctx, curImg, width, height, options.screenshotFit, breathZoom, fadeRatio);
        }
      } else if (curImg) {
        const introFade = currentIdx === 0 && cur.startMs === 0 && elapsed < xfade ? easeOutCubic(elapsed / xfade) : 1;
        drawFittedImage(ctx, curImg, width, height, options.screenshotFit, breathZoom, introFade);
      }
    }
  }

  // 3. 便签条 3D 贴入 / 撕下层
  if (options.showStickyNotes && timeline.stickies.length > 0) {
    const activeStickies = findActiveStickiesAt(timeline.stickies, timeMs, activeCursor);
    const isPortrait = height > width;
    const noteW = Math.round(isPortrait ? width * 0.56 : Math.min(width * 0.28, height * 0.44));
    const noteH = Math.round(noteW * 0.82);
    const margin = Math.max(24, Math.round(Math.min(width, height) * 0.036));
    const subtitleReserve = options.showSubtitles ? Math.round(height * 0.17) : 0;

    activeStickies.slice(0, 2).forEach((cue, idx) => {
      let card = stickyCardCache.get(cue.note.id);
      if (!card) {
        card = prepareStickyNoteCardCanvas(cue.note, noteW, noteH);
        stickyCardCache.set(cue.note.id, card);
      }

      let phase: 'in' | 'hold' | 'out' = 'hold';
      let prog = 1;
      if (timeMs < cue.inEndMs) {
        phase = 'in';
        prog = (timeMs - cue.startMs) / Math.max(1, cue.inEndMs - cue.startMs);
      } else if (timeMs >= cue.outStartMs) {
        phase = 'out';
        prog = (timeMs - cue.outStartMs) / Math.max(1, cue.endMs - cue.outStartMs);
      }

      const stackOffsetY = idx * (noteH + Math.round(margin * 0.55));
      let nx = width - noteW - margin;
      let ny = margin + stackOffsetY;
      if (options.stickyPosition === 'top-left') {
        nx = margin;
        ny = margin + stackOffsetY;
      } else if (options.stickyPosition === 'bottom-right') {
        nx = width - noteW - margin;
        ny = Math.max(margin, height - noteH - margin - subtitleReserve - stackOffsetY);
      }

      drawStickyNote3D(
        ctx,
        card,
        cue.note.paperColor,
        nx,
        ny,
        noteW,
        noteH,
        phase,
        prog,
        chromaSafe
      );
    });
  }

  // 4. 精修逐字稿字幕层
  if (options.showSubtitles && timeline.subtitles.length > 0) {
    const activeSub = findActiveSubtitleCue(timeline.subtitles, timeMs, activeCursor);
    if (activeSub) {
      drawSubtitleOverlay(
        ctx,
        width,
        height,
        activeSub,
        timeMs,
        options,
        chromaSafe,
        subtitleLinesCache
      );
    }
  }
}
