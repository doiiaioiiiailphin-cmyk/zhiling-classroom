import React, { useState } from 'react';
import {
  Check,
  Download,
  FileArchive,
  FileCode2,
  FileSpreadsheet,
  FileText,
  Loader2,
  Presentation,
  ZoomIn,
} from 'lucide-react';
import type { ChatArtifactItem } from '../../types/domain';
import { downloadArtifactFile, formatBytes } from '../../utils/fileDownload';

function resolveFileVisual(fileName: string) {
  const lower = fileName.toLowerCase();
  if (lower.endsWith('.pptx') || lower.endsWith('.ppt')) {
    return {
      icon: Presentation,
      label: 'PPT 演示文稿',
      badgeClass: 'bg-[#FFF3E8] text-[#D95B00] border-[#FFD9BA]',
    };
  }
  if (lower.endsWith('.docx') || lower.endsWith('.doc')) {
    return {
      icon: FileText,
      label: 'Word 文档',
      badgeClass: 'bg-[#EBF2FF] text-[#1456F0] border-[#BEDAFF]',
    };
  }
  if (lower.endsWith('.xlsx') || lower.endsWith('.xls') || lower.endsWith('.csv')) {
    return {
      icon: FileSpreadsheet,
      label: '数据表格',
      badgeClass: 'bg-[#EBF9F1] text-[#008744] border-[#B7EBCD]',
    };
  }
  if (lower.endsWith('.pdf')) {
    return {
      icon: FileText,
      label: 'PDF 文档',
      badgeClass: 'bg-[#FFF0F0] text-[#D83931] border-[#FCC7C3]',
    };
  }
  if (lower.endsWith('.zip') || lower.endsWith('.tar.gz')) {
    return {
      icon: FileArchive,
      label: '压缩包',
      badgeClass: 'bg-[#FFF8E6] text-[#B26A00] border-[#F6DF9B]',
    };
  }
  if (lower.endsWith('.py') || lower.endsWith('.json') || lower.endsWith('.md')) {
    return {
      icon: FileCode2,
      label: '文本 / 代码',
      badgeClass: 'bg-[#F2F3F5] text-[#4E5969] border-[#DEE0E3]',
    };
  }
  return {
    icon: FileText,
    label: '生成文件',
    badgeClass: 'bg-[#F2F3F5] text-[#4E5969] border-[#DEE0E3]',
  };
}

interface QaFileArtifactCardProps {
  artifact: ChatArtifactItem;
}

export const QaFileArtifactCard: React.FC<QaFileArtifactCardProps> = React.memo(({ artifact }) => {
  const [downloading, setDownloading] = useState(false);
  const [downloaded, setDownloaded] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const visual = resolveFileVisual(artifact.fileName);
  const Icon = visual.icon;

  const handleDownload = async () => {
    if (downloading) return;
    setDownloading(true);
    setErrorMsg(null);
    try {
      const outcome = await downloadArtifactFile(artifact);
      if (outcome === 'saved') {
        setDownloaded(true);
        window.setTimeout(() => setDownloaded(false), 2000);
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : '下载失败');
    } finally {
      setDownloading(false);
    }
  };

  return (
    <div
      className="rounded-xl border border-[#DEE0E3] bg-[#F8F9FA] hover:bg-white hover:border-[#BEDAFF] px-3.5 py-2.5 flex items-center justify-between gap-3 transition-colors"
      data-qa-file-card={artifact.fileName}
    >
      <div className="flex items-center gap-3 min-w-0">
        <div
          className={`w-10 h-10 rounded-lg border flex items-center justify-center shrink-0 ${visual.badgeClass}`}
        >
          <Icon className="w-5 h-5" strokeWidth={1.85} />
        </div>
        <div className="min-w-0">
          <div className="text-[14px] font-medium text-[#1F2329] truncate">
            {artifact.title && artifact.title !== artifact.fileName
              ? `${artifact.title} (${artifact.fileName})`
              : artifact.fileName}
          </div>
          <div className="text-[13px] text-[#646A73] flex items-center gap-2">
            <span>{visual.label}</span>
            <span>·</span>
            <span className="tabular-nums">{formatBytes(artifact.sizeBytes)}</span>
            {errorMsg && <span className="text-[#D83931]">{errorMsg}</span>}
          </div>
        </div>
      </div>

      <button
        type="button"
        onClick={() => void handleDownload()}
        disabled={downloading}
        className="h-8 px-3 rounded-lg border border-[#BEDAFF] bg-[#EBF2FF] hover:bg-[#DCE8FF] text-[14px] font-medium text-[#1456F0] inline-flex items-center gap-1.5 shrink-0 disabled:opacity-60 transition-colors cursor-pointer"
      >
        {downloading ? (
          <Loader2 className="w-3.5 h-3.5 animate-spin" />
        ) : downloaded ? (
          <Check className="w-3.5 h-3.5 text-[#00A854]" />
        ) : (
          <Download className="w-3.5 h-3.5" />
        )}
        <span>{downloading ? '保存中' : downloaded ? '已下载' : '下载'}</span>
      </button>
    </div>
  );
});

QaFileArtifactCard.displayName = 'QaFileArtifactCard';

interface QaImageArtifactCardProps {
  artifact: ChatArtifactItem;
  onPreview: (info: { url: string; alt: string; fileName: string }) => void;
}

export const QaImageArtifactCard: React.FC<QaImageArtifactCardProps> = React.memo(
  ({ artifact, onPreview }) => {
    const [downloading, setDownloading] = useState(false);

    const handleDownload = async (e: React.MouseEvent) => {
      e.stopPropagation();
      if (downloading) return;
      setDownloading(true);
      try {
        await downloadArtifactFile(artifact);
      } finally {
        setDownloading(false);
      }
    };

    return (
      <div className="group relative rounded-xl border border-[#DEE0E3] bg-[#F8F9FA] overflow-hidden hover:border-[#1456F0] transition-colors">
        <button
          type="button"
          onClick={() =>
            onPreview({
              url: artifact.url,
              alt: artifact.title || artifact.fileName,
              fileName: artifact.fileName,
            })
          }
          className="block w-full cursor-pointer focus:outline-none"
        >
          <img
            src={artifact.url}
            alt={artifact.title || artifact.fileName}
            className="w-full max-h-64 object-contain bg-white block"
          />
        </button>

        <div className="px-3 py-1.5 bg-[#F8F9FA] border-t border-[#ECEEF2] flex items-center justify-between gap-2 text-[13px] text-[#4E5969]">
          <span className="truncate">{artifact.fileName}</span>
          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={() =>
                onPreview({
                  url: artifact.url,
                  alt: artifact.title || artifact.fileName,
                  fileName: artifact.fileName,
                })
              }
              title="点击放大"
              className="p-1 rounded hover:bg-[#E5E6EB] text-[#4E5969] cursor-pointer"
            >
              <ZoomIn className="w-3.5 h-3.5" />
            </button>
            <button
              type="button"
              onClick={(e) => void handleDownload(e)}
              title="下载图片"
              className="p-1 rounded hover:bg-[#E5E6EB] text-[#1456F0] cursor-pointer"
            >
              {downloading ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <Download className="w-3.5 h-3.5" />
              )}
            </button>
          </div>
        </div>
      </div>
    );
  }
);

QaImageArtifactCard.displayName = 'QaImageArtifactCard';
