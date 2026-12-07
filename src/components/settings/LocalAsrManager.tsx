import React, { useState } from 'react';
import { Check, Cpu, Download, HardDrive, Loader2, Trash2, Zap } from 'lucide-react';
import { api } from '../../services/api';
import { useAppStore } from '../../store/useAppStore';
import type {
  LocalAsrCatalogStatus,
  LocalAsrModelStatus,
  OpenCodeDownloadProgress,
} from '../../types/domain';
import { ProviderIcon } from '../icons/ProviderIcons';
import { Switch } from '../ui/Switch';

interface LocalAsrManagerProps {
  selectedProviderId: string;
  catalog: LocalAsrCatalogStatus | null;
  selectedDriveDir: string;
  onChangeDriveDir: (dir: string) => void;
  onSelectProvider: (providerId: string) => void;
  onCatalogChange: (catalog: LocalAsrCatalogStatus) => void;
  enablePostSegmentRefinement: boolean;
  onTogglePostSegmentRefinement: (enabled: boolean) => void;
}

function formatSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 MB';
  if (bytes >= 1_000_000_000) return `${(bytes / 1_000_000_000).toFixed(2)} GB`;
  if (bytes >= 1_000_000) return `${Math.round(bytes / 1_000_000)} MB`;
  return `${Math.max(1, Math.round(bytes / 1_000))} KB`;
}

export const LocalAsrManager: React.FC<LocalAsrManagerProps> = ({
  selectedProviderId,
  catalog,
  selectedDriveDir,
  onChangeDriveDir,
  onSelectProvider,
  onCatalogChange,
  enablePostSegmentRefinement,
  onTogglePostSegmentRefinement,
}) => {
  const showNotice = useAppStore((s) => s.showNotice);
  const localAsrDownloads = useAppStore((s) => s.localAsrDownloads);
  const startLocalAsrModelDownload = useAppStore((s) => s.startLocalAsrModelDownload);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [cudaInstalling, setCudaInstalling] = useState(false);
  const [cudaProgress, setCudaProgress] = useState<OpenCodeDownloadProgress | null>(null);

  const handleInstallCuda = async () => {
    if (cudaInstalling) return;
    setCudaInstalling(true);
    setCudaProgress({ stage: 'connecting', downloadedBytes: 0, totalBytes: 420_000_000, percent: 0 });
    try {
      await api.streamInstallCudaRuntime(selectedDriveDir || undefined, (p) => {
        setCudaProgress(p);
      });
      const updated = await api.getLocalAsrCatalog();
      onCatalogChange(updated);
      showNotice('info', 'CUDA 12 GPU 加速库安装完成，本地语音模型已默认启用 GPU 加速');
    } catch (err) {
      showNotice('error', err instanceof Error ? err.message : '安装 CUDA 运行库失败');
    } finally {
      setCudaInstalling(false);
    }
  };

  const handleDownload = async (item: LocalAsrModelStatus) => {
    await startLocalAsrModelDownload(item, selectedDriveDir || undefined);
  };

  const handleDelete = async (item: LocalAsrModelStatus) => {
    if (deletingId || localAsrDownloads[item.id]) return;
    setDeletingId(item.id);
    try {
      const updated = await api.deleteLocalAsrModel(item.id);
      onCatalogChange(updated);
      showNotice('info', `已删除本地模型「${item.name}」并释放空间`);
    } catch (err) {
      showNotice('error', err instanceof Error ? err.message : `删除「${item.name}」失败`);
    } finally {
      setDeletingId(null);
    }
  };

  if (!catalog) {
    return (
      <div className="rounded-xl border border-[#EAEDF1] bg-white p-4 text-[14px] text-[#646A73] flex items-center gap-2">
        <Loader2 className="w-4 h-4 animate-spin text-[#1456F0]" />
        <span>正在读取本地语音模型与磁盘状态...</span>
      </div>
    );
  }

  const effectiveDir = selectedDriveDir || catalog.preferredBaseDir;
  const anyDownloading = Object.keys(localAsrDownloads).length > 0;

  const renderDownloadBar = (item: LocalAsrModelStatus) => {
    const progress = localAsrDownloads[item.id];
    if (!progress) return null;
    const pct = Math.min(100, Math.max(0, progress.percent));
    const stageText =
      progress.stage === 'verifying'
        ? '正在校验并解压模型...'
        : progress.stage === 'starting'
          ? '正在加载验证引擎...'
          : '正在后台下载...';
    return (
      <div className="mt-2.5 space-y-1.5 rounded-lg bg-[#F5F8FF] border border-[#D4E2FF] px-3 py-2">
        <div className="flex items-center justify-between text-[13px]">
          <span className="text-[#1456F0] font-medium flex items-center gap-1.5">
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
            <span>{stageText}</span>
          </span>
          <span className="text-[#1F2329] font-semibold tabular-nums">
            {pct}%
            {progress.totalBytes > 0
              ? ` · ${formatSize(progress.downloadedBytes)} / ${formatSize(progress.totalBytes)}`
              : ''}
          </span>
        </div>
        <div className="h-1.5 w-full rounded-full bg-[#DCE8FF] overflow-hidden">
          <div
            className="h-full rounded-full bg-[#1456F0] transition-[width] duration-200"
            style={{ width: `${pct}%` }}
          />
        </div>
        <div className="text-[12px] text-[#646A73]">
          关闭设置或切换页面将在后台继续下载，可在右下角查看进度
        </div>
      </div>
    );
  };

  return (
    <div className="space-y-5">
      {/* 0. CUDA GPU 硬件加速状态 */}
      {catalog.gpu && catalog.gpu.gpuDetected && (
        <div
          className={`rounded-xl border p-3.5 space-y-2 ${
            catalog.gpu.cudaRuntimeReady
              ? 'border-[#B7DFC6] bg-[#F2FBF5]'
              : 'border-[#BEDAFF] bg-[#F5F8FF]'
          }`}
        >
          <div className="flex items-center justify-between gap-3">
            <div className="flex items-start gap-2.5 min-w-0">
              <div
                className={`w-8 h-8 rounded-lg flex items-center justify-center shrink-0 mt-0.5 ${
                  catalog.gpu.cudaRuntimeReady
                    ? 'bg-[#16A34A] text-white'
                    : 'bg-[#1456F0] text-white'
                }`}
              >
                {catalog.gpu.cudaRuntimeReady ? (
                  <Zap className="w-4 h-4" />
                ) : (
                  <Cpu className="w-4 h-4" />
                )}
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-[14px] font-semibold text-[#1F2329]">
                    {catalog.gpu.cudaRuntimeReady
                      ? 'CUDA GPU 加速已默认开启'
                      : '检测到 NVIDIA 独立显卡'}
                  </span>
                  <span className="px-1.5 py-0.5 rounded bg-white/80 border border-black/10 text-[12px] font-medium text-[#1F2329]">
                    {catalog.gpu.gpuName}
                    {catalog.gpu.gpuVramMb > 0
                      ? ` (${Math.round(catalog.gpu.gpuVramMb / 1024)} GB)`
                      : ''}
                  </span>
                </div>
                <p className="text-[13px] text-[#4E5969] mt-0.5">
                  {catalog.gpu.cudaRuntimeReady
                    ? '所有本地语音模型（FireRedASR2 / SenseVoice / Qwen3-ASR / FunASR-Nano）自动以 Tensor Core FP16 运行在显卡上，最高提速 20x+。'
                    : catalog.gpu.cudaProviderCompiled
                      ? '安装轻量 CUDA 12 运行库后即可把本地语音模型自动切换至显卡 FP16 推理，无需重新下载模型。'
                      : '当前离线引擎安装包仅包含 CPU 后端，请升级包含 CUDA 支持的 Windows 客户端。'}
                </p>
              </div>
            </div>

            {!catalog.gpu.cudaRuntimeReady && catalog.gpu.cudaProviderCompiled && (
              <button
                type="button"
                disabled={cudaInstalling}
                onClick={() => void handleInstallCuda()}
                className="h-8 px-3 rounded-lg bg-[#1456F0] text-white text-[13px] font-medium hover:bg-[#3370FF] disabled:opacity-50 inline-flex items-center gap-1.5 shrink-0 transition-colors cursor-pointer"
              >
                {cudaInstalling ? (
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                ) : (
                  <Download className="w-3.5 h-3.5" />
                )}
                <span>{cudaInstalling ? '安装中' : '开启 GPU 加速'}</span>
              </button>
            )}
          </div>

          {cudaInstalling && cudaProgress && (
            <div className="space-y-1 pt-1">
              <div className="flex items-center justify-between text-[12px] text-[#1456F0] tabular-nums">
                <span>
                  {cudaProgress.stage === 'verifying'
                    ? '正在解压并验证 CUDA 12 / cuDNN 9 DLL...'
                    : '正在下载 CUDA 12 加速运行库...'}
                </span>
                <span>{cudaProgress.percent}%</span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-[#DCE8FF] overflow-hidden">
                <div
                  className="h-full rounded-full bg-[#1456F0] transition-[width] duration-200"
                  style={{ width: `${Math.min(100, Math.max(0, cudaProgress.percent))}%` }}
                />
              </div>
            </div>
          )}
        </div>
      )}

      {/* 1. 磁盘存储位置选择 */}
      <div className="space-y-2.5 pt-1">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-[15px] font-medium text-[#1F2329]">
            <HardDrive className="w-4 h-4 text-[#1456F0]" />
            <span>模型存储磁盘</span>
          </div>
          <span className="text-[13px] text-[#646A73] truncate max-w-[60%]" title={effectiveDir}>
            {effectiveDir}
          </span>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {catalog.drives.map((drive) => {
            const active = effectiveDir === drive.recommendedDir;
            return (
              <button
                key={drive.id}
                type="button"
                disabled={anyDownloading}
                onClick={() => onChangeDriveDir(drive.recommendedDir)}
                className={`px-3 py-2.5 rounded-xl border text-left transition-all cursor-pointer flex items-center justify-between gap-2 disabled:opacity-60 ${
                  active
                    ? 'border-[#1456F0] bg-[#F0F5FF] text-[#1456F0]'
                    : 'border-[#DEE0E3] bg-white hover:border-[#B8C4D4] text-[#1F2329]'
                }`}
              >
                <div className="min-w-0">
                  <div className="text-[14px] font-medium truncate">{drive.label}</div>
                  <div className="text-[12px] text-[#646A73] tabular-nums mt-0.5">
                    可用 {formatSize(drive.freeBytes)}
                  </div>
                </div>
                {active && <Check className="w-4 h-4 text-[#1456F0] shrink-0" />}
              </button>
            );
          })}
        </div>
      </div>

      {/* 2. 全部本地语音模型（单独选项 + 厂商 Logo + 可下载/切换/删除） */}
      <div className="space-y-2.5 pt-3 border-t border-[#ECEEF2]">
        <div className="flex items-center justify-between">
          <span className="text-[15px] font-medium text-[#1F2329]">本地离线识别模型</span>
          <span className="text-[13px] text-[#646A73]">可按需下载进阶大模型或随时删除释放空间</span>
        </div>

        <div className="space-y-2.5">
          {catalog.models.map((model) => {
            const isCurrent = model.providerId === selectedProviderId;
            const modelDownloading = Boolean(localAsrDownloads[model.id]);
            const busyThis = modelDownloading || deletingId === model.id;
            return (
              <div
                key={model.id}
                className={`rounded-xl border p-3.5 transition-colors ${
                  isCurrent
                    ? 'border-[#1456F0] bg-[#F6F9FF]'
                    : 'border-[#EAEDF1] bg-white'
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="flex items-start gap-3 min-w-0">
                    <div className="w-9 h-9 rounded-lg bg-white border border-[#ECEEF2] flex items-center justify-center shrink-0 mt-0.5">
                      <ProviderIcon providerId={model.providerId} className="w-6 h-6" />
                    </div>
                    <div className="min-w-0 space-y-1">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="text-[15px] font-semibold text-[#1F2329]">
                          {model.name}
                        </span>
                        <span className="px-1.5 py-0.5 rounded bg-[#F2F3F5] text-[12px] font-medium text-[#4E5969]">
                          {model.vendor}
                        </span>
                        {model.tags.map((tag) => (
                          <span
                            key={tag}
                            className={`px-1.5 py-0.5 rounded text-[12px] font-medium ${
                              tag.includes('热词') || tag.includes('旗舰')
                                ? 'bg-[#EBF2FF] text-[#1456F0]'
                                : 'bg-[#F5F6F7] text-[#646A73]'
                            }`}
                          >
                            {tag}
                          </span>
                        ))}
                      </div>
                      <p className="text-[13px] leading-snug text-[#4E5969]">
                        {model.description}
                      </p>
                      <div className="text-[12px] text-[#646A73] flex items-center gap-2 flex-wrap tabular-nums">
                        <span>
                          {model.installed
                            ? `已安装 · ${formatSize(model.installedSizeBytes || model.expectedBytes)}`
                            : `预计下载 ${formatSize(model.expectedBytes)}`}
                        </span>
                        {model.installed && model.installDir && (
                          <span className="truncate max-w-[320px]" title={model.installDir}>
                            路径：{model.installDir}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>

                  <div className="flex items-center gap-2 shrink-0">
                    {model.installed ? (
                      <>
                        {isCurrent ? (
                          <span className="px-2.5 py-1 rounded-lg bg-[#EBF2FF] text-[#1456F0] text-[13px] font-medium">
                            当前使用
                          </span>
                        ) : (
                          <button
                            type="button"
                            onClick={() => onSelectProvider(model.providerId)}
                            className="h-8 px-3 rounded-lg border border-[#1456F0] bg-white text-[#1456F0] text-[13px] font-medium hover:bg-[#F0F5FF] transition-colors cursor-pointer"
                          >
                            设为当前
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={busyThis}
                          onClick={() => void handleDelete(model)}
                          title={`删除「${model.name}」释放磁盘空间`}
                          className="h-8 px-2.5 rounded-lg border border-[#F5C2C0] bg-white text-[#D83931] text-[13px] font-medium hover:bg-[#FEECEC] disabled:opacity-50 inline-flex items-center gap-1 transition-colors cursor-pointer"
                        >
                          {deletingId === model.id ? (
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                          ) : (
                            <Trash2 className="w-3.5 h-3.5" />
                          )}
                          <span>删除</span>
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        disabled={modelDownloading}
                        onClick={() => void handleDownload(model)}
                        className="h-8 px-3 rounded-lg bg-[#1456F0] text-white text-[13px] font-medium hover:bg-[#3370FF] disabled:opacity-50 inline-flex items-center gap-1.5 transition-colors cursor-pointer"
                      >
                        {modelDownloading ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Download className="w-3.5 h-3.5" />
                        )}
                        <span>{modelDownloading ? '下载中' : '下载'}</span>
                      </button>
                    )}
                  </div>
                </div>

                {renderDownloadBar(model)}
              </div>
            );
          })}
        </div>
      </div>

      {/* 3. 本地精准断句 + 说话人识别增强组件 + 分段后纠错开关 */}
      <div className="space-y-3 pt-3 border-t border-[#ECEEF2]">
        <span className="block text-[15px] font-medium text-[#1F2329]">
          精度与说话人增强
        </span>

        {catalog.addons.map((addon) => (
          <div
            key={addon.id}
            className="rounded-xl border border-[#EAEDF1] bg-white px-3.5 py-3 space-y-2"
          >
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-[14px] font-medium text-[#1F2329]">
                    {addon.name}
                  </span>
                  <span
                    className={`px-1.5 py-0.5 rounded text-[12px] font-medium ${
                      addon.installed
                        ? 'bg-[#E8F8F0] text-[#15803D]'
                        : 'bg-[#F2F3F5] text-[#646A73]'
                    }`}
                  >
                    {addon.installed
                      ? `已启用 (${formatSize(addon.installedSizeBytes || addon.expectedBytes)})`
                      : `未下载 (${formatSize(addon.expectedBytes)})`}
                  </span>
                </div>
                <p className="text-[13px] text-[#646A73] mt-0.5">{addon.description}</p>
              </div>

              {addon.installed ? (
                <button
                  type="button"
                  disabled={Boolean(localAsrDownloads[addon.id]) || deletingId === addon.id}
                  onClick={() => void handleDelete(addon)}
                  className="h-8 px-2.5 rounded-lg border border-[#F5C2C0] bg-white text-[#D83931] text-[13px] font-medium hover:bg-[#FEECEC] disabled:opacity-50 inline-flex items-center gap-1 shrink-0 transition-colors cursor-pointer"
                >
                  {deletingId === addon.id ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Trash2 className="w-3.5 h-3.5" />
                  )}
                  <span>删除</span>
                </button>
              ) : (
                <button
                  type="button"
                  disabled={Boolean(localAsrDownloads[addon.id])}
                  onClick={() => void handleDownload(addon)}
                  className="h-8 px-3 rounded-lg border border-[#1456F0] bg-white text-[#1456F0] text-[13px] font-medium hover:bg-[#F0F5FF] disabled:opacity-50 inline-flex items-center gap-1.5 shrink-0 transition-colors cursor-pointer"
                >
                  {localAsrDownloads[addon.id] ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Download className="w-3.5 h-3.5" />
                  )}
                  <span>{localAsrDownloads[addon.id] ? '下载中' : '下载启用'}</span>
                </button>
              )}
            </div>
            {renderDownloadBar(addon)}
          </div>
        ))}

        <div className="flex items-center justify-between gap-4 py-1.5">
          <div className="min-w-0">
            <div className="text-[15px] font-medium text-[#1F2329]">
              分段后语境术语纠偏
            </div>
            <div className="text-[13px] text-[#646A73] mt-0.5">
              知识点分段完成后，结合前文术语表与文件夹热词微调同音错别字（不改变原句语序与完整度）
            </div>
          </div>
          <Switch
            checked={enablePostSegmentRefinement}
            ariaLabel="开启或关闭分段后语境术语纠偏"
            onChange={onTogglePostSegmentRefinement}
          />
        </div>
      </div>
    </div>
  );
};
