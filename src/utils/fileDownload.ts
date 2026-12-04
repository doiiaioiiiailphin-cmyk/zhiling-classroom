import { getAndroidBridge, getDesktopBridge } from './desktopBridge';

export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fallback below for restricted WebView or non-HTTPS origins
    }
  }
  if (typeof document === 'undefined') return false;
  try {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', 'true');
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '-9999px';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    const ok = document.execCommand('copy');
    textarea.remove();
    return ok;
  } catch {
    return false;
  }
}

export function stripMarkdownToPlainText(markdown: string): string {
  if (!markdown) return '';
  return markdown
    .replace(/```[\w+-]*\n?([\s\S]*?)```/g, (_, body: string) => `\n${body.trim()}\n`)
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, (_, alt: string) => (alt ? `[图片: ${alt}]` : '[图片]'))
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/^\s*>\s?/gm, '')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/__([^_]+)__/g, '$1')
    .replace(/`([^`\n]+)`/g, '$1')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export async function blobToBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export async function saveBlobToDevice(
  blob: Blob,
  filename: string
): Promise<'saved' | 'cancelled'> {
  const safeName = filename.trim() || 'download.bin';
  const androidBridge = getAndroidBridge();
  if (androidBridge?.shareExportedFile) {
    const b64 = await blobToBase64(blob);
    if (androidBridge.shareExportedFile(safeName, blob.type || 'application/octet-stream', b64)) {
      return 'saved';
    }
  }

  const desktopBridge = getDesktopBridge();
  if (desktopBridge?.save_exported_file) {
    const b64 = await blobToBase64(blob);
    const savedPath = await desktopBridge.save_exported_file(safeName, b64);
    if (savedPath === '') {
      return 'cancelled';
    }
    if (savedPath) {
      return 'saved';
    }
  }

  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  link.download = safeName;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 4000);
  return 'saved';
}

export async function downloadArtifactFile(artifact: {
  url: string;
  downloadUrl?: string;
  fileName: string;
  htmlContent?: string;
  mimeType?: string;
}): Promise<'saved' | 'cancelled'> {
  const targetUrl = artifact.downloadUrl || artifact.url;

  if (artifact.htmlContent && (!targetUrl || targetUrl.startsWith('mock:'))) {
    const blob = new Blob([artifact.htmlContent], {
      type: artifact.mimeType || 'text/html; charset=utf-8',
    });
    return saveBlobToDevice(blob, artifact.fileName);
  }

  if (targetUrl.startsWith('mock://file/')) {
    const payload = [
      `知聆课堂演示导出文件：${artifact.fileName}`,
      `生成时间：${new Date().toISOString()}`,
      '',
      '当前运行在前端演示模式（VITE_USE_MOCK=true）。',
      '连接真实后端并配置大模型后，此处将直接下载由 Python 沙盒生成的真实 PPTX/DOCX/XLSX/PDF/图表文件。',
    ].join('\n');
    const blob = new Blob([payload], { type: artifact.mimeType || 'text/plain; charset=utf-8' });
    return saveBlobToDevice(blob, artifact.fileName);
  }

  const response = await fetch(targetUrl);
  if (!response.ok) {
    throw new Error(`下载文件失败 (HTTP ${response.status})`);
  }
  const blob = await response.blob();
  return saveBlobToDevice(blob, artifact.fileName);
}
