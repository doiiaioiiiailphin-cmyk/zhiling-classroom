import React, { useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Code2,
  FileText,
  FolderOpen,
  Loader2,
  PackageCheck,
  Terminal,
  Wrench,
} from 'lucide-react';
import type { ChatWorkflowStep } from '../../types/domain';

interface WorkflowStepsDisclosureProps {
  steps?: ChatWorkflowStep[];
  isStreaming?: boolean;
}

function toolIcon(toolName: string) {
  switch (toolName) {
    case 'run_python':
      return Code2;
    case 'run_command':
      return Terminal;
    case 'read_file':
    case 'write_file':
      return FileText;
    case 'list_files':
      return FolderOpen;
    case 'publish_artifact':
      return PackageCheck;
    default:
      return Wrench;
  }
}

export const WorkflowStepsDisclosure: React.FC<WorkflowStepsDisclosureProps> = React.memo(
  ({ steps = [], isStreaming = false }) => {
    const [expanded, setExpanded] = useState(false);
    const [openDetailIds, setOpenDetailIds] = useState<Record<string, boolean>>({});

    if (steps.length === 0) return null;

    const runningStep = [...steps].reverse().find((s) => s.status === 'running');
    const errorCount = steps.filter((s) => s.status === 'error').length;
    const totalMs = steps.reduce((acc, s) => acc + (s.durationMs ?? 0), 0);

    const headerLabel = runningStep
      ? `正在处理 · ${runningStep.title}`
      : isStreaming
        ? `已处理 ${steps.length} 步，继续中...`
        : totalMs > 0
          ? `已完成 ${steps.length} 个步骤（${(totalMs / 1000).toFixed(1)}s${errorCount > 0 ? ` · ${errorCount} 次重试` : ''}）`
          : `已完成 ${steps.length} 个步骤`;

    return (
      <div className="relative z-10 pb-1 select-text">
        <button
          type="button"
          onClick={() => setExpanded((prev) => !prev)}
          className="group inline-flex items-center gap-1.5 py-0.5 text-[14px] text-[#646A73] hover:text-[#1F2329] transition-colors cursor-pointer focus:outline-none"
        >
          {runningStep ? (
            <Loader2 className="w-[15px] h-[15px] shrink-0 text-[#1456F0] animate-spin" strokeWidth={1.9} />
          ) : (
            <Terminal className="w-[15px] h-[15px] shrink-0 text-[#1456F0]" strokeWidth={1.9} />
          )}
          <span className={runningStep ? 'thinking-shimmer font-medium' : 'font-medium'}>
            {headerLabel}
          </span>
          <ChevronRight
            className={`w-4 h-4 shrink-0 text-[#86909C] group-hover:text-[#1F2329] transition-transform duration-200 ${
              expanded ? 'rotate-90' : 'rotate-0'
            }`}
            strokeWidth={1.9}
          />
        </button>

        {expanded && (
          <div className="mt-2 ml-[7px] border-l-2 border-[#D6E4FF] pl-3.5 space-y-2">
            {steps.map((step) => {
              const Icon = toolIcon(step.toolName);
              const hasDetails = Boolean(step.commandPreview || step.outputPreview);
              const detailOpen = Boolean(openDetailIds[step.id]);
              return (
                <div
                  key={step.id}
                  className="rounded-lg border border-[#ECEEF2] bg-[#F8F9FA] px-3 py-2 text-[14px]"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      {step.status === 'running' ? (
                        <Loader2 className="w-3.5 h-3.5 text-[#1456F0] animate-spin shrink-0" />
                      ) : step.status === 'error' ? (
                        <AlertCircle className="w-3.5 h-3.5 text-[#D83931] shrink-0" />
                      ) : (
                        <CheckCircle2 className="w-3.5 h-3.5 text-[#00A854] shrink-0" />
                      )}
                      <Icon className="w-3.5 h-3.5 text-[#4E5969] shrink-0" />
                      <span className="font-medium text-[#1F2329] truncate">
                        {step.index}. {step.title}
                      </span>
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      {step.durationMs !== undefined && (
                        <span className="text-[13px] text-[#86909C] tabular-nums">
                          {step.durationMs}ms
                        </span>
                      )}
                      {hasDetails && (
                        <button
                          type="button"
                          onClick={() =>
                            setOpenDetailIds((prev) => ({
                              ...prev,
                              [step.id]: !prev[step.id],
                            }))
                          }
                          className="text-[13px] text-[#1456F0] hover:underline inline-flex items-center gap-0.5 cursor-pointer"
                        >
                          <span>{detailOpen ? '收起' : '日志'}</span>
                          <ChevronDown
                            className={`w-3.5 h-3.5 transition-transform ${
                              detailOpen ? 'rotate-180' : ''
                            }`}
                            strokeWidth={1.9}
                          />
                        </button>
                      )}
                    </div>
                  </div>

                  {detailOpen && hasDetails && (
                    <div className="mt-2 space-y-1.5 border-t border-[#E5E6EB] pt-2">
                      {step.commandPreview && (
                        <pre className="max-h-40 overflow-auto rounded-md bg-white border border-[#ECEEF2] p-2 text-[13px] font-mono text-[#1F2329] whitespace-pre-wrap break-all">
                          {step.commandPreview}
                        </pre>
                      )}
                      {step.outputPreview && (
                        <pre
                          className={`max-h-44 overflow-auto rounded-md border p-2 text-[13px] font-mono whitespace-pre-wrap break-all ${
                            step.status === 'error'
                              ? 'bg-[#FFF5F5] border-[#FCD4D2] text-[#B42318]'
                              : 'bg-white border-[#ECEEF2] text-[#4E5969]'
                          }`}
                        >
                          {step.outputPreview}
                        </pre>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    );
  }
);

WorkflowStepsDisclosure.displayName = 'WorkflowStepsDisclosure';
