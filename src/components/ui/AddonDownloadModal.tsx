import { useEffect, useState } from 'react';
import { Check, Download, HardDrive, Loader2 } from 'lucide-react';
import { api, IS_MOCK_MODE } from '../../services/api';
import { useAppStore } from '../../store/useAppStore';
import type { LocalAsrDriveInfo, OpenCodeDownloadProgress } from '../../types/domain';
import { ProviderIcon } from '../icons/ProviderIcons';
import { Modal } from './Modal';

function formatBytes(bytes: number): string {
  if (bytes <= 0) return '0 B';
  if (bytes >= 1_000_000_000) {
    return `${(bytes / 1_000_000_000).toFixed(2)} GB`;
  }
  if (bytes >= 1_000_000) {
    return `${(bytes / 1_000_000).toFixed(1)} MB`;
  }
  return `${Math.max(1, Math.round(bytes / 1_000))} KB`;
}

const MODEL_COPY_BY_PROVIDER: Record<string, { title: string; sizeText: string }> = {
  'builtin-free-asr': { title: 'SenseVoice-Small 本地模型', sizeText: '约 239 MB' },
  'local-qwen3-asr': { title: 'Qwen3-ASR 0.6B（本地旗舰）', sizeText: '约 838 MB' },
  'local-funasr-nano': { title: 'Fun-ASR-Nano（本地抗噪/方言）', sizeText: '约 803 MB' },
  'local-firered-asr2': { title: 'FireRedASR2-CTC（本地高速）', sizeText: '约 496 MB' },
};

function describeStage(stage: OpenCodeDownloadProgress['stage'] | undefined): string {
  switch (stage) {
    case 'connecting':
      return '正在连接国内高速镜像与模型源...';
    case 'downloading':
      return '正在下载本地语音模型...';
    case 'verifying':
      return '正在校验并解压模型文件...';
    case 'starting':
      return '正在初始化本地语音识别引擎...';
    case 'ready':
      return '本地语音模型已就绪，正在继续...';
    default:
      return '正在准备下载本地语音模型...';
  }
}

export function AddonDownloadModal() {
  const { stage } = useAppStore((s) => s.addonDownload);
  const progress = useAppStore((s) => s.addonDownloadProgress);
  const selectedProviderId = useAppStore(
    (s) => s.settings?.selectedAsrProviderId ?? 'builtin-free-asr'
  );
  const close = useAppStore((s) => s.closeAddonDownload);
  const download = useAppStore((s) => s.confirmAddonDownload);
  const downloading = stage === 'downloading';
  const percent = progress ? Math.min(100, Math.max(0, progress.percent)) : 0;
  const transfer = progress?.stage === 'downloading' && progress.totalBytes > 0 ? progress : null;

  const [drives, setDrives] = useState<LocalAsrDriveInfo[]>([]);
  const [selectedDriveDir, setSelectedDriveDir] = useState<string>('');

  useEffect(() => {
    if (stage === 'closed' || IS_MOCK_MODE) return;
    let active = true;
    void api
      .getLocalAsrDrives()
      .then((list) => {
        if (!active) return;
        setDrives(list);
        setSelectedDriveDir((prev) => prev || list[0]?.recommendedDir || '');
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [stage]);

  const copy = MODEL_COPY_BY_PROVIDER[selectedProviderId] ?? MODEL_COPY_BY_PROVIDER['builtin-free-asr'];

  return (
    <Modal
      open={stage !== 'closed'}
      onClose={close}
      closable={!downloading}
      title="下载本地语音识别模型"
      widthClass="max-w-md"
      layerClass="z-[80]"
    >
      <div className="space-y-4 sm:space-y-5 p-4 sm:p-6">
        <div className="flex items-start gap-3">
          <div className="w-10 h-10 rounded-xl bg-[#F5F7FA] border border-[#EAEDF1] flex items-center justify-center shrink-0">
            <ProviderIcon providerId={selectedProviderId} className="w-6 h-6" />
          </div>
          <p className="text-[15px] leading-relaxed text-[#1F2329]">
            首次使用「{copy.title}」需要下载 {copy.sizeText} 模型文件，下载完成后即可完全离线识别，无需联网或 API Key。
          </p>
        </div>

        {drives.length > 0 && !downloading && (
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-[14px] font-medium text-[#1F2329]">
              <HardDrive className="w-4 h-4 text-[#1456F0]" />
              <span>选择模型存储磁盘</span>
            </div>
            <div className="grid grid-cols-1 gap-1.5 max-h-40 overflow-y-auto">
              {drives.map((drive) => {
                const active = selectedDriveDir === drive.recommendedDir;
                return (
                  <button
                    key={drive.id}
                    type="button"
                    onClick={() => setSelectedDriveDir(drive.recommendedDir)}
                    className={`px-3 py-2 rounded-lg border text-left flex items-center justify-between gap-2 transition-colors cursor-pointer ${
                      active
                        ? 'border-[#1456F0] bg-[#F0F5FF] text-[#1456F0]'
                        : 'border-[#DEE0E3] bg-white hover:border-[#B8C4D4] text-[#1F2329]'
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="text-[13px] font-medium truncate">{drive.label}</div>
                      <div className="text-[12px] text-[#646A73] truncate">
                        可用 {formatBytes(drive.freeBytes)} · {drive.recommendedDir}
                      </div>
                    </div>
                    {active && <Check className="w-4 h-4 text-[#1456F0] shrink-0" />}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {downloading && (
          <div className="space-y-2 rounded-xl border border-[#BEDAFF] bg-[#F5F8FF] p-4">
            <div className="flex items-center justify-between gap-2 text-[14px]">
              <span className="font-medium text-[#1456F0] flex items-center gap-2 min-w-0">
                <Loader2 className="w-4 h-4 animate-spin shrink-0" />
                <span className="truncate">{describeStage(progress?.stage)}</span>
              </span>
              {transfer && (
                <span className="font-semibold text-[#1F2329] tabular-nums shrink-0">
                  {percent}%
                </span>
              )}
            </div>
            {transfer && (
              <>
                <div className="h-2 w-full rounded-full bg-[#DCE8FF] overflow-hidden">
                  <div
                    className="h-full rounded-full bg-[#1456F0] transition-[width] duration-200 ease-out"
                    style={{ width: `${percent}%` }}
                  />
                </div>
                <div className="text-[14px] text-[#4E5969] text-right tabular-nums">
                  {formatBytes(transfer.downloadedBytes)} / {formatBytes(transfer.totalBytes)}
                </div>
              </>
            )}
          </div>
        )}

        <div className="flex flex-col-reverse sm:flex-row sm:items-center sm:justify-end gap-2.5 sm:gap-3">
          <button
            type="button"
            disabled={downloading}
            onClick={close}
            className="min-h-10 py-2 px-4 w-full sm:w-auto rounded-lg border border-[#DEE0E3] bg-white text-[14px] font-medium text-[#1F2329] hover:bg-[#F2F3F5] disabled:opacity-50 disabled:cursor-not-allowed inline-flex items-center justify-center whitespace-nowrap transition-colors cursor-pointer"
          >
            取消
          </button>
          <button
            type="button"
            disabled={downloading}
            onClick={() => void download(selectedDriveDir || undefined)}
            className="min-h-10 py-2 px-4 w-full sm:w-auto rounded-lg bg-[#1456F0] text-white text-[14px] font-medium hover:bg-[#3370FF] disabled:opacity-60 disabled:cursor-not-allowed inline-flex items-center justify-center gap-2 whitespace-nowrap transition-colors cursor-pointer"
          >
            {downloading ? (
              <Loader2 className="w-4 h-4 animate-spin shrink-0" />
            ) : (
              <Download className="w-4 h-4 shrink-0" />
            )}
            <span>{downloading ? '正在下载…' : '下载并继续'}</span>
          </button>
        </div>
      </div>
    </Modal>
  );
}
