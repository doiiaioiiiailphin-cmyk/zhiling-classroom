import React, { useEffect, useRef, useState } from 'react';
import { FileAudio, Loader2, Upload } from 'lucide-react';
import { useAppStore } from '../../store/useAppStore';
import type { AudioImportProgress } from '../../types/domain';
import { getDesktopBridge } from '../../utils/desktopBridge';
import { formatEtaSeconds } from '../../utils/formatEta';
import { Modal } from '../ui/Modal';

interface SelectedLocalMedia {
  path: string;
  name: string;
  size: number;
}

function describeStage(stage?: AudioImportProgress['stage']): string {
  switch (stage) {
    case 'decoding':
      return '正在提取并重采样课堂音轨...';
    case 'transcribing':
      return '正在流式语音转写并记录时间轴...';
    case 'refining':
      return '正在执行顺句清洗、知识分段与重点词标注...';
    default:
      return '准备处理音视频文件...';
  }
}

export const ImportAudioModal: React.FC = () => {
  const open = useAppStore((s) => s.importAudioModalOpen);
  const setImportAudioModalOpen = useAppStore((s) => s.setImportAudioModalOpen);
  const audioImportState = useAppStore((s) => s.audioImportState);
  const startBackgroundAudioImport = useAppStore((s) => s.startBackgroundAudioImport);
  const startBackgroundAudioPathImport = useAppStore((s) => s.startBackgroundAudioPathImport);
  const cancelAudioImport = useAppStore((s) => s.cancelAudioImport);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [selectedLocalFile, setSelectedLocalFile] = useState<SelectedLocalMedia | null>(null);
  const [titleDraft, setTitleDraft] = useState('');
  const [stopBtnHovered, setStopBtnHovered] = useState(false);
  const [confirmStopOpen, setConfirmStopOpen] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const importing = audioImportState.running;
  const progress = audioImportState.progress;
  const etaText = formatEtaSeconds(progress?.etaSeconds);
  const activeSelection = selectedLocalFile ?? selectedFile;

  useEffect(() => {
    if (!importing) {
      setStopBtnHovered(false);
      setConfirmStopOpen(false);
    }
  }, [importing]);

  const handlePickFile = (file: File | undefined | null) => {
    if (!file) return;
    setSelectedLocalFile(null);
    setSelectedFile(file);
    if (!titleDraft.trim()) {
      setTitleDraft(file.name.replace(/\.[^.]+$/, ''));
    }
  };

  const handleOpenPicker = async () => {
    if (importing) return;
    const bridge = getDesktopBridge();
    if (bridge?.pick_local_media_file) {
      try {
        const picked = await bridge.pick_local_media_file();
        if (picked) {
          if (picked.cancelled) return;
          if (picked.path && picked.name) {
            setSelectedFile(null);
            setSelectedLocalFile({
              path: picked.path,
              name: picked.name,
              size: Number(picked.size ?? 0),
            });
            if (!titleDraft.trim()) {
              setTitleDraft(picked.name.replace(/\.[^.]+$/, ''));
            }
            return;
          }
        }
      } catch {
        // 原生选择器异常时回退到标准浏览器文件选择
      }
    }
    inputRef.current?.click();
  };

  const handleStartImport = async () => {
    if (!activeSelection || importing) return;
    const finalTitle =
      titleDraft.trim() || activeSelection.name.replace(/\.[^.]+$/, '');
    if (selectedLocalFile) {
      const localToImport = selectedLocalFile;
      setSelectedLocalFile(null);
      setSelectedFile(null);
      setTitleDraft('');
      await startBackgroundAudioPathImport(localToImport, finalTitle);
      return;
    }
    if (selectedFile) {
      const fileToImport = selectedFile;
      setSelectedFile(null);
      setTitleDraft('');
      await startBackgroundAudioImport(fileToImport, finalTitle);
    }
  };

  return (
    <Modal
      open={open}
      onClose={() => setImportAudioModalOpen(false)}
      closable={true}
      title="导入本地音视频创建课堂"
      widthClass="max-w-lg"
    >
      <div className="p-4 sm:p-6 space-y-4 sm:space-y-5">
        <input
          ref={inputRef}
          type="file"
          accept=".wav,.mp3,.m4a,.aac,.ogg,.flac,.webm,.mp4,.mkv,audio/*,video/*"
          className="hidden"
          onChange={(e) => {
            handlePickFile(e.target.files?.[0]);
            e.currentTarget.value = '';
          }}
        />

        <div
          role="button"
          tabIndex={0}
          onClick={() => void handleOpenPicker()}
          onKeyDown={(e) => {
            if ((e.key === 'Enter' || e.key === ' ') && !importing) {
              e.preventDefault();
              void handleOpenPicker();
            }
          }}
          onDragOver={(e) => e.preventDefault()}
          onDrop={(e) => {
            e.preventDefault();
            if (!importing) {
              handlePickFile(e.dataTransfer.files?.[0]);
            }
          }}
          className="rounded-2xl border-2 border-dashed border-[#BEDAFF] bg-[#F8FAFF] hover:bg-[#EBF2FF]/60 p-6 text-center space-y-2.5 transition-colors cursor-pointer"
        >
          <div className="w-11 h-11 rounded-xl bg-[#1456F0] text-white flex items-center justify-center mx-auto">
            {activeSelection || importing ? (
              <FileAudio className="w-5 h-5" />
            ) : (
              <Upload className="w-5 h-5" />
            )}
          </div>
          {importing ? (
            <div className="space-y-1">
              <p className="text-[15px] font-semibold text-[#1F2329] break-all">
                {audioImportState.fileName || audioImportState.title}
              </p>
              <p className="text-[14px] text-[#646A73]">
                可点击「后台处理」继续其他操作，完成后将在右下角提醒
              </p>
            </div>
          ) : activeSelection ? (
            <div className="space-y-1">
              <p className="text-[15px] font-semibold text-[#1F2329] break-all">
                {activeSelection.name}
              </p>
              <p className="text-[14px] text-[#646A73] tabular-nums">
                大小：{(activeSelection.size / (1024 * 1024)).toFixed(2)} MB（点击可重新选择文件）
              </p>
            </div>
          ) : (
            <div className="space-y-1">
              <p className="text-[15px] font-semibold text-[#1F2329]">
                点击选择或将录播音视频拖入此处
              </p>
              <p className="text-[14px] text-[#646A73]">
                支持 WAV / MP3 / M4A / MP4 / WebM / OGG 等大体积课堂录音与网课回放
              </p>
            </div>
          )}
        </div>

        {!importing && (
          <div className="space-y-2">
            <label className="block text-[14px] font-medium text-[#1F2329]">
              新课堂标题
            </label>
            <input
              type="text"
              value={titleDraft}
              onChange={(e) => setTitleDraft(e.target.value)}
              placeholder="例如：11月16日 图论与强连通分量录播"
              className="w-full h-10 rounded-lg border border-[#DEE0E3] bg-white px-3 text-[15px] text-[#1F2329] focus:outline-none focus:border-[#1456F0]"
            />
          </div>
        )}

        {importing && (
          <div className="rounded-xl border border-[#BEDAFF] bg-white p-4 space-y-2">
            <div className="flex items-center justify-between gap-2 text-[14px]">
              <span className="font-medium text-[#1456F0] inline-flex items-center gap-2 min-w-0">
                <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                <span className="truncate">{progress?.detail || describeStage(progress?.stage)}</span>
              </span>
              <span className="font-semibold text-[#1F2329] tabular-nums shrink-0">
                {progress?.percent ?? 5}%
              </span>
            </div>
            <div className="h-2 w-full rounded-full bg-[#EBEDF0] overflow-hidden">
              <div
                className="h-full rounded-full bg-[#1456F0] transition-[width] duration-200 ease-out"
                style={{ width: `${Math.min(100, Math.max(5, progress?.percent ?? 5))}%` }}
              />
            </div>
            {etaText && (
              <div className="flex items-center justify-end text-[12px] text-[#646A73] tabular-nums">
                <span>{etaText}</span>
              </div>
            )}
          </div>
        )}

        <div className="flex flex-col-reverse sm:flex-row sm:items-center sm:justify-end gap-2.5 sm:gap-3 pt-1">
          <button
            type="button"
            onClick={() => setImportAudioModalOpen(false)}
            className="min-h-10 py-2 px-4 w-full sm:w-auto rounded-lg border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[14px] font-medium text-[#1F2329] inline-flex items-center justify-center whitespace-nowrap cursor-pointer"
          >
            {importing ? '后台处理' : '取消'}
          </button>
          {importing ? (
            <button
              type="button"
              onMouseEnter={() => setStopBtnHovered(true)}
              onMouseLeave={() => setStopBtnHovered(false)}
              onClick={() => setConfirmStopOpen(true)}
              className={`min-h-10 py-2 px-4 w-full sm:w-[176px] rounded-lg text-white text-[14px] font-medium inline-flex items-center justify-center gap-2 text-center whitespace-nowrap transition-colors cursor-pointer ${
                stopBtnHovered ? 'bg-[#D83931] hover:bg-[#C22B24]' : 'bg-[#1456F0]'
              }`}
            >
              {stopBtnHovered ? (
                <span>停止任务</span>
              ) : (
                <>
                  <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                  <span>正在转写导入...</span>
                </>
              )}
            </button>
          ) : (
            <button
              type="button"
              disabled={!activeSelection}
              onClick={() => void handleStartImport()}
              className="min-h-10 py-2 px-4 w-full sm:w-[176px] rounded-lg bg-[#1456F0] hover:bg-[#3370FF] disabled:opacity-50 text-white text-[14px] font-medium inline-flex items-center justify-center gap-2 text-center whitespace-nowrap cursor-pointer"
            >
              <span>开始导入并生成课堂</span>
            </button>
          )}
        </div>
      </div>

      <Modal
        open={confirmStopOpen && importing}
        onClose={() => setConfirmStopOpen(false)}
        title="停止转写任务"
        widthClass="max-w-sm"
      >
        <div className="p-5 space-y-4">
          <p className="text-[14px] text-[#4E5969] leading-relaxed">
            确定要停止当前转写导入任务吗？已转写完成的内容和课堂记录会保留，不会丢失。
          </p>
          <div className="flex items-center justify-end gap-2.5">
            <button
              type="button"
              onClick={() => setConfirmStopOpen(false)}
              className="min-h-9 px-4 rounded-lg border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[14px] font-medium text-[#1F2329] cursor-pointer"
            >
              继续运行
            </button>
            <button
              type="button"
              onClick={() => {
                setConfirmStopOpen(false);
                setStopBtnHovered(false);
                cancelAudioImport();
              }}
              className="min-h-9 px-4 rounded-lg bg-[#D83931] hover:bg-[#C22B24] text-white text-[14px] font-medium cursor-pointer"
            >
              确认停止
            </button>
          </div>
        </div>
      </Modal>
    </Modal>
  );
};
