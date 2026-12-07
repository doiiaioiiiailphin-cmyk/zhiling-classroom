import React, { useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Loader2,
  X,
} from 'lucide-react';
import { useAppStore } from '../../store/useAppStore';
import type { BackgroundTaskItem } from '../../types/domain';
import { useViewportLayout } from '../../utils/desktopBridge';

function renderStatusIcon(status: BackgroundTaskItem['status'], sizeClass = 'w-4 h-4') {
  if (status === 'completed') {
    return <CheckCircle2 className={`${sizeClass} text-[#15803D] shrink-0`} />;
  }
  if (status === 'error') {
    return <AlertCircle className={`${sizeClass} text-[#D83931] shrink-0`} />;
  }
  return <Loader2 className={`${sizeClass} text-[#1456F0] animate-spin shrink-0`} />;
}

export const BackgroundTaskDock: React.FC = () => {
  const backgroundTasks = useAppStore((s) => s.backgroundTasks);
  const appUpdate = useAppStore((s) => s.appUpdate);
  const dismissBackgroundTask = useAppStore((s) => s.dismissBackgroundTask);
  const cancelBackgroundTask = useAppStore((s) => s.cancelBackgroundTask);
  const clearFinishedBackgroundTasks = useAppStore((s) => s.clearFinishedBackgroundTasks);
  const openBackgroundTaskTarget = useAppStore((s) => s.openBackgroundTaskTarget);
  const { isCompactPhoneLayout } = useViewportLayout();
  const [expanded, setExpanded] = useState(false);

  const updatePopupVisible = Boolean(
    appUpdate.popupVisible &&
      appUpdate.status !== 'idle' &&
      appUpdate.status !== 'checking' &&
      appUpdate.status !== 'up-to-date'
  );

  const visibleTasks = useMemo(
    () =>
      backgroundTasks.filter((t) => !(t.kind === 'app-update' && updatePopupVisible)),
    [backgroundTasks, updatePopupVisible]
  );

  if (visibleTasks.length === 0) return null;

  const runningCount = visibleTasks.filter((t) => t.status === 'running').length;
  const finishedCount = visibleTasks.length - runningCount;
  const primaryTask = visibleTasks[0];
  const hasMultiple = visibleTasks.length > 1;
  const showExpandedCard = expanded && hasMultiple;

  const dockContent = !showExpandedCard ? (
    <div
      className="rounded-xl border border-[#DCE4F7] bg-white/98 backdrop-blur-md shadow-[0_12px_32px_rgba(20,86,240,0.14),0_2px_8px_rgba(31,35,41,0.08)] overflow-hidden"
      role="status"
      aria-live="polite"
    >
      <div className="px-3.5 py-2.5 flex items-center gap-2.5">
        {renderStatusIcon(primaryTask.status)}
        <button
          type="button"
          onClick={() => {
            if (hasMultiple) {
              setExpanded(true);
            } else {
              openBackgroundTaskTarget(primaryTask);
            }
          }}
          className="flex-1 min-w-0 text-left cursor-pointer"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-[13px] font-medium text-[#1F2329] truncate">
              {hasMultiple && runningCount > 0
                ? `${runningCount} 项任务后台进行中`
                : primaryTask.title}
            </span>
            {typeof primaryTask.percent === 'number' && primaryTask.status === 'running' && (
              <span className="text-[12px] font-semibold text-[#1456F0] tabular-nums shrink-0">
                {Math.min(100, Math.max(0, primaryTask.percent))}%
              </span>
            )}
          </div>
          <div className="text-[12px] text-[#646A73] truncate">{primaryTask.detail}</div>
        </button>

        {!hasMultiple && (
          <button
            type="button"
            onClick={() => openBackgroundTaskTarget(primaryTask)}
            className="h-7 px-2.5 rounded-lg bg-[#EBF2FF] hover:bg-[#DCE8FF] text-[#1456F0] text-[12px] font-medium inline-flex items-center gap-1 shrink-0 transition-colors cursor-pointer"
          >
            <span>
              {primaryTask.kind === 'audio-import' && primaryTask.status === 'completed'
                ? '进入课堂'
                : primaryTask.status === 'completed' && primaryTask.mediaJobId
                  ? '保存'
                  : '查看'}
            </span>
          </button>
        )}

        {hasMultiple ? (
          <button
            type="button"
            onClick={() => setExpanded(true)}
            aria-label="展开全部后台任务"
            className="w-7 h-7 rounded-lg flex items-center justify-center text-[#646A73] hover:text-[#1F2329] hover:bg-[#F2F3F5] shrink-0 transition-colors cursor-pointer"
          >
            <ChevronUp className="w-4 h-4" />
          </button>
        ) : primaryTask.status !== 'running' ? (
          <button
            type="button"
            onClick={() => dismissBackgroundTask(primaryTask.id)}
            aria-label="关闭任务提示"
            className="w-7 h-7 rounded-lg flex items-center justify-center text-[#8F959E] hover:text-[#1F2329] hover:bg-[#F2F3F5] shrink-0 transition-colors cursor-pointer"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        ) : primaryTask.kind === 'audio-export' || primaryTask.kind === 'video-export' ? (
          <button
            type="button"
            onClick={() => cancelBackgroundTask(primaryTask.id)}
            aria-label="取消后台导出"
            title="取消后台导出"
            className="w-7 h-7 rounded-lg flex items-center justify-center text-[#8F959E] hover:text-[#D83931] hover:bg-[#FEECEC] shrink-0 transition-colors cursor-pointer"
          >
            <X className="w-3.5 h-3.5" />
          </button>
        ) : null}
      </div>

      {primaryTask.status === 'running' && typeof primaryTask.percent === 'number' && (
        <div className="h-[2.5px] w-full bg-[#E8EEF8] overflow-hidden">
          <div
            className="h-full bg-[#1456F0] transition-[width] duration-200 ease-out"
            style={{ width: `${Math.min(100, Math.max(2, primaryTask.percent))}%` }}
          />
        </div>
      )}
    </div>
  ) : (
    <div className="rounded-[14px] border border-[#DCE4F7] bg-white/98 backdrop-blur-md shadow-[0_14px_38px_rgba(20,86,240,0.16),0_2px_10px_rgba(31,35,41,0.08)] overflow-hidden flex flex-col max-h-[320px]">
      <div className="px-3.5 py-2.5 border-b border-[#ECEEF2] bg-[#F8FAFF] flex items-center justify-between gap-2 shrink-0">
        <span className="text-[13px] font-semibold text-[#1F2329]">
          后台任务（{visibleTasks.length}）
        </span>
        <div className="flex items-center gap-1.5">
          {finishedCount > 0 && (
            <button
              type="button"
              onClick={clearFinishedBackgroundTasks}
              className="text-[12px] text-[#646A73] hover:text-[#1F2329] px-1.5 py-0.5 rounded hover:bg-[#ECEEF2] transition-colors cursor-pointer"
            >
              清除已完成
            </button>
          )}
          <button
            type="button"
            onClick={() => setExpanded(false)}
            aria-label="收起后台任务列表"
            className="w-6 h-6 rounded-md flex items-center justify-center text-[#646A73] hover:text-[#1F2329] hover:bg-[#ECEEF2] transition-colors cursor-pointer"
          >
            <ChevronDown className="w-4 h-4" />
          </button>
        </div>
      </div>

      <div className="divide-y divide-[#F0F2F5] overflow-y-auto">
        {visibleTasks.map((task) => {
          const pct =
            typeof task.percent === 'number' ? Math.min(100, Math.max(0, task.percent)) : null;
          return (
            <div key={task.id} className="px-3.5 py-2.5 space-y-1.5">
              <div className="flex items-start justify-between gap-2">
                <div className="flex items-start gap-2 min-w-0 flex-1">
                  <div className="mt-0.5">{renderStatusIcon(task.status, 'w-3.5 h-3.5')}</div>
                  <div className="min-w-0 flex-1">
                    <div className="text-[13px] font-medium text-[#1F2329] truncate">
                      {task.title}
                    </div>
                    <div className="text-[12px] text-[#646A73] truncate">{task.detail}</div>
                  </div>
                </div>
                <div className="flex items-center gap-1 shrink-0">
                  <button
                    type="button"
                    onClick={() => openBackgroundTaskTarget(task)}
                    className="h-6 px-2 rounded-md bg-[#EBF2FF] hover:bg-[#DCE8FF] text-[#1456F0] text-[12px] font-medium inline-flex items-center gap-1 transition-colors cursor-pointer"
                  >
                    <span>
                      {task.kind === 'audio-import' && task.status === 'completed'
                        ? '进入'
                        : task.status === 'completed' && task.mediaJobId
                          ? '保存'
                          : '查看'}
                    </span>
                    <ExternalLink className="w-3 h-3" />
                  </button>
                  {task.status !== 'running' ? (
                    <button
                      type="button"
                      onClick={() => dismissBackgroundTask(task.id)}
                      aria-label={`移除 ${task.title}`}
                      className="w-6 h-6 rounded-md flex items-center justify-center text-[#8F959E] hover:text-[#1F2329] hover:bg-[#F2F3F5] transition-colors cursor-pointer"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  ) : (task.kind === 'audio-export' || task.kind === 'video-export') ? (
                    <button
                      type="button"
                      onClick={() => cancelBackgroundTask(task.id)}
                      aria-label={`取消 ${task.title}`}
                      className="w-6 h-6 rounded-md flex items-center justify-center text-[#8F959E] hover:text-[#D83931] hover:bg-[#FEECEC] transition-colors cursor-pointer"
                    >
                      <X className="w-3.5 h-3.5" />
                    </button>
                  ) : null}
                </div>
              </div>
              {task.status === 'running' && pct !== null && (
                <div className="flex items-center gap-2">
                  <div className="flex-1 h-1.5 rounded-full bg-[#DCE8FF] overflow-hidden">
                    <div
                      className="h-full rounded-full bg-[#1456F0] transition-[width] duration-200 ease-out"
                      style={{ width: `${Math.max(2, pct)}%` }}
                    />
                  </div>
                  <span className="text-[11px] font-semibold text-[#1456F0] tabular-nums w-8 text-right">
                    {pct}%
                  </span>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );

  const wrapperNode = (
    <div
      style={{
        bottom: 'calc(18px + var(--android-safe-bottom, 0px))',
      }}
      className={
        isCompactPhoneLayout
          ? 'fixed left-3 right-3 z-[75]'
          : `fixed z-[75] w-[340px] max-w-[calc(100vw-32px)] transition-[right] duration-200 ${
              updatePopupVisible ? 'right-[412px]' : 'right-5'
            }`
      }
    >
      {dockContent}
    </div>
  );

  if (typeof document !== 'undefined') {
    return createPortal(wrapperNode, document.body);
  }
  return wrapperNode;
};
