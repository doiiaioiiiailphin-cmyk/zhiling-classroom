import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowUp,
  BookmarkCheck,
  Check,
  Clock,
  Code2,
  Copy,
  Download,
  FileText,
  Loader2,
  MessageSquareText,
  Paperclip,
  Square,
  X,
} from 'lucide-react';
import { useOverscrollSpring } from '../../hooks/useOverscrollSpring';
import { useSmoothStream } from '../../hooks/useSmoothStream';
import { useVirtualList } from '../../hooks/useVirtualList';
import { useAppStore } from '../../store/useAppStore';
import type { ChatMessage, SessionAttachmentItem } from '../../types/domain';
import {
  loadPanelScroll,
  savePanelScroll,
  type PanelScrollSnapshot,
} from '../../utils/classroomScrollMemory';
import {
  getPasteShortcutLabel,
  isAndroidPlatform,
  useViewportLayout,
} from '../../utils/desktopBridge';
import {
  copyTextToClipboard,
  downloadArtifactFile,
  stripMarkdownToPlainText,
} from '../../utils/fileDownload';
import { ChromelessWidgetFrame } from '../genui';
import { IconButton } from '../ui/IconButton';
import { InlineHtmlArtifact } from '../ui/InlineHtmlArtifact';
import { MarkdownRenderer } from '../ui/MarkdownRenderer';
import { Modal } from '../ui/Modal';
import { QaFileArtifactCard, QaImageArtifactCard } from '../ui/QaArtifactCard';
import { ThinkingDisclosure } from '../ui/ThinkingDisclosure';
import { WorkflowStepsDisclosure } from '../ui/WorkflowStepsDisclosure';

const BOTTOM_SNAP_THRESHOLD_PX = 32;

function checkIsAtBottom(el: HTMLDivElement): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_SNAP_THRESHOLD_PX;
}

type LightboxPreview = {
  url: string;
  fileName: string;
  downloadUrl?: string;
};

function messageHasInlineHtml(msg: ChatMessage): boolean {
  if (
    msg.artifacts?.some(
      (a) => (a.kind === 'html' || a.kind === 'widget') && Boolean(a.htmlContent)
    )
  ) {
    return true;
  }
  return /```(?:html|html-preview|htm|genui-html|widget)\b/i.test(msg.content);
}

interface ChatMessageRowProps {
  message: ChatMessage;
  autoExpandHtml: boolean;
  enableGenerativeUi: boolean;
  onTimestampClick: (ms: number) => void;
  onPreviewImage: (preview: LightboxPreview) => void;
  onSendPrompt: (prompt: string) => void;
}

const ChatMessageRow: React.FC<ChatMessageRowProps> = React.memo(
  ({
    message,
    autoExpandHtml,
    enableGenerativeUi,
    onTimestampClick,
    onPreviewImage,
    onSendPrompt,
  }) => {
    const [copiedKind, setCopiedKind] = useState<'md' | 'plain' | null>(null);
    const isUser = message.role === 'user';
    const isLiveMessage = Boolean(message.isStreaming);
    const isActivelyStreamingContent = Boolean(message.isStreaming && !message.isThinking);

    const { text: smoothContent, isAnimating: isContentAnimating } = useSmoothStream(
      message.content,
      isUser ? false : isLiveMessage
    );

    const handleMarkdownImageClick = useCallback(
      (info: { url: string; alt: string; fileName: string }) => {
        onPreviewImage({
          url: info.url,
          fileName: info.fileName,
          downloadUrl: info.url.startsWith('/api/v1/sessions/')
            ? `${info.url}?download=1`
            : info.url,
        });
      },
      [onPreviewImage]
    );

    const handleCopy = async (kind: 'md' | 'plain') => {
      const target =
        kind === 'md' ? message.content : stripMarkdownToPlainText(message.content);
      const ok = await copyTextToClipboard(target);
      if (ok) {
        setCopiedKind(kind);
        window.setTimeout(() => setCopiedKind(null), 1600);
      }
    };

    if (isUser) {
      return (
        <div className="group flex flex-col items-end gap-2">
          {message.attachments && message.attachments.length > 0 && (
            <div className="flex flex-wrap justify-end gap-2 max-w-[82%]">
              {message.attachments.map((att) =>
                att.kind === 'material' ? (
                  <div
                    key={att.id}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-[#BEDAFF] bg-[#F0F4FF] px-3 py-1.5 text-[14px] text-[#1456F0]"
                  >
                    <FileText className="w-4 h-4 shrink-0" />
                    <span className="truncate max-w-48">{att.fileName}</span>
                  </div>
                ) : (
                  <button
                    key={att.id}
                    type="button"
                    onClick={() =>
                      onPreviewImage({
                        url: att.url,
                        fileName: att.fileName,
                        downloadUrl: att.url,
                      })
                    }
                    className="rounded-xl overflow-hidden border border-[#DEE0E3] bg-[#F8F9FA] hover:border-[#1456F0] transition-colors cursor-pointer"
                  >
                    <img
                      src={att.url}
                      alt={att.fileName}
                      className="max-h-36 max-w-56 object-cover block"
                    />
                  </button>
                )
              )}
            </div>
          )}
          <div className="max-w-[82%] rounded-2xl rounded-tr-sm bg-[#EBF2FF] px-4 py-2.5 text-[15px] leading-relaxed text-[#1F2329] whitespace-pre-wrap break-words select-text-force">
            {message.content}
          </div>
          {message.content.trim() && (
            <button
              type="button"
              onClick={() => void handleCopy('md')}
              className="opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity px-1.5 py-0.5 rounded text-[13px] text-[#646A73] hover:text-[#1F2329] inline-flex items-center gap-1 cursor-pointer"
            >
              {copiedKind === 'md' ? (
                <>
                  <Check className="w-3 h-3 text-[#00A854]" />
                  <span className="text-[#00A854]">已复制</span>
                </>
              ) : (
                <>
                  <Copy className="w-3 h-3" />
                  <span>复制</span>
                </>
              )}
            </button>
          )}
        </div>
      );
    }

    const hasThinking =
      Boolean(message.thinking && message.thinking.trim().length > 0) ||
      Boolean(message.isThinking);
    const hasWorkflowSteps = Boolean(message.workflowSteps && message.workflowSteps.length > 0);
    const hasVisibleContent = smoothContent.length > 0;
    const artifacts = message.artifacts ?? [];
    // Skip duplicate gallery rendering for images already embedded inline in Markdown content
    const unreferencedImages = artifacts.filter(
      (a) => a.kind === 'image' && !message.content.includes(a.url)
    );
    const standaloneHtmlArtifacts = artifacts.filter(
      (a) => a.kind === 'html' && Boolean(a.htmlContent)
    );
    const standaloneWidgetArtifacts = artifacts.filter(
      (a) => a.kind === 'widget' && Boolean(a.htmlContent)
    );
    const fileArtifacts = artifacts.filter((a) => a.kind === 'file');

    return (
      <div className={`w-full py-1 space-y-2.5 select-text-force ${isLiveMessage ? 'animate-stream-block' : ''}`}>
        {hasThinking && (
          <ThinkingDisclosure
            thinking={message.thinking}
            isThinking={Boolean(message.isThinking)}
            thinkingSeconds={message.thinkingSeconds}
          />
        )}

        {hasWorkflowSteps && (
          <WorkflowStepsDisclosure
            steps={message.workflowSteps}
            isStreaming={isLiveMessage}
          />
        )}

        {hasVisibleContent ? (
          <MarkdownRenderer
            content={smoothContent}
            isStreaming={isActivelyStreamingContent || isContentAnimating}
            enableInlineHtml
            enableGenerativeUi={enableGenerativeUi}
            autoExpandHtml={autoExpandHtml}
            onTimestampClick={onTimestampClick}
            onSendPrompt={onSendPrompt}
            onImageClick={handleMarkdownImageClick}
          />
        ) : message.isStreaming && !message.isThinking && !hasWorkflowSteps ? (
          <div className="py-0.5 text-[14px] font-medium thinking-shimmer inline-block">
            正在生成回答...
          </div>
        ) : null}

        {unreferencedImages.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 pt-1">
            {unreferencedImages.map((art) => (
              <QaImageArtifactCard
                key={art.id}
                artifact={art}
                onPreview={(info) =>
                  onPreviewImage({
                    url: info.url,
                    fileName: info.fileName,
                    downloadUrl: art.downloadUrl,
                  })
                }
              />
            ))}
          </div>
        )}

        {enableGenerativeUi &&
          standaloneWidgetArtifacts.map((art) => (
            <ChromelessWidgetFrame key={art.id} html={art.htmlContent ?? ''} />
          ))}

        {standaloneHtmlArtifacts.map((art) => (
          <InlineHtmlArtifact
            key={art.id}
            html={art.htmlContent ?? ''}
            title={art.title || art.fileName}
            fileName={art.fileName}
            defaultExpanded={autoExpandHtml}
          />
        ))}

        {fileArtifacts.length > 0 && (
          <div className="space-y-2 pt-1">
            {fileArtifacts.map((art) => (
              <QaFileArtifactCard key={art.id} artifact={art} />
            ))}
          </div>
        )}

        {!isLiveMessage && message.content.trim().length > 0 && (
          <div
            className="pt-0.5 flex items-center gap-1.5 flex-wrap text-[13px] text-[#646A73]"
            data-chat-actions={message.id}
          >
            <button
              type="button"
              onClick={() => void handleCopy('md')}
              className="h-7 px-2 rounded-lg hover:bg-[#F2F3F5] hover:text-[#1F2329] inline-flex items-center gap-1 transition-colors cursor-pointer"
            >
              {copiedKind === 'md' ? (
                <>
                  <Check className="w-3.5 h-3.5 text-[#00A854]" />
                  <span className="text-[#00A854] font-medium">已复制</span>
                </>
              ) : (
                <>
                  <Copy className="w-3.5 h-3.5" />
                  <span>复制回答</span>
                </>
              )}
            </button>
            <button
              type="button"
              onClick={() => void handleCopy('plain')}
              className="h-7 px-2 rounded-lg hover:bg-[#F2F3F5] hover:text-[#1F2329] inline-flex items-center gap-1 transition-colors cursor-pointer"
            >
              {copiedKind === 'plain' ? (
                <>
                  <Check className="w-3.5 h-3.5 text-[#00A854]" />
                  <span className="text-[#00A854] font-medium">已复制纯文本</span>
                </>
              ) : (
                <span>复制纯文本</span>
              )}
            </button>
          </div>
        )}
      </div>
    );
  }
);

ChatMessageRow.displayName = 'ChatMessageRow';

interface ChatComposerProps {
  isSendingChat: boolean;
  onSend: (text: string, attachments?: SessionAttachmentItem[]) => Promise<void>;
  onStop: () => void;
  mobileDockMode?: boolean;
  mobileDockVisible?: boolean;
}

const ChatComposer: React.FC<ChatComposerProps> = React.memo(
  ({ isSendingChat, onSend, onStop, mobileDockMode = false, mobileDockVisible = true }) => {
  const prefill = useAppStore((s) => s.chatDraftPrefill);
  const clearChatDraftPrefill = useAppStore((s) => s.clearChatDraftPrefill);
  const uploadSessionAttachment = useAppStore((s) => s.uploadSessionAttachment);
  const segments = useAppStore((s) => s.segments);

  const [input, setInput] = useState('');
  const [pendingAttachments, setPendingAttachments] = useState<SessionAttachmentItem[]>([]);
  const [uploadingCount, setUploadingCount] = useState(0);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const handledPrefillSeqRef = useRef<number>(0);

  useEffect(() => {
    if (!prefill) return;
    if (prefill.seq <= handledPrefillSeqRef.current) return;
    handledPrefillSeqRef.current = prefill.seq;
    clearChatDraftPrefill();
    setInput(prefill.text);
    if (prefill.attachments && prefill.attachments.length > 0) {
      setPendingAttachments((prev) => {
        const existingIds = new Set(prev.map((p) => p.id));
        const merged = [...prev];
        for (const item of prefill.attachments ?? []) {
          if (!existingIds.has(item.id)) merged.push(item);
        }
        return merged.slice(0, 6);
      });
    }
    window.requestAnimationFrame(() => {
      textareaRef.current?.focus();
    });
  }, [prefill, clearChatDraftPrefill]);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    if (!input) {
      el.style.height = '36px';
      return;
    }
    const maxH = mobileDockMode ? 112 : 144;
    el.style.height = '36px';
    el.style.height = `${Math.min(el.scrollHeight, maxH)}px`;
  }, [input, mobileDockMode]);

  const handleFilesUpload = async (files: FileList | File[]) => {
    const list = Array.from(files).slice(0, 4);
    if (list.length === 0) return;
    setUploadingCount((c) => c + list.length);
    try {
      for (const file of list) {
        const isImg = file.type.startsWith('image/');
        const uploaded = await uploadSessionAttachment(file, {
          fileName: file.name || `paste_${Date.now()}.png`,
          kind: isImg ? 'image' : 'material',
        });
        if (uploaded) {
          setPendingAttachments((prev) => [...prev.slice(-5), uploaded]);
        }
      }
    } finally {
      setUploadingCount((c) => Math.max(0, c - list.length));
    }
  };

  const handleSubmit = async (overridePrompt?: string) => {
    const text = (overridePrompt ?? input).trim();
    if (!text || isSendingChat || uploadingCount > 0) return;
    const atts = pendingAttachments.length > 0 ? [...pendingAttachments] : undefined;
    if (!overridePrompt) {
      setInput('');
      setPendingAttachments([]);
    }
    try {
      await onSend(text, atts);
    } catch {
      if (!overridePrompt) {
        setInput(text);
        if (atts) setPendingAttachments(atts);
      }
    }
  };

  const confusedCount = segments.reduce(
    (acc, seg) =>
      acc +
      seg.utterances.filter((u) => u.isBookmarked && u.bookmarkKind === 'confused').length,
    0
  );

  return (
    <div
      className={
        mobileDockMode
          ? `@container px-3 pt-2 pb-[calc(12px+env(safe-area-inset-bottom,0px))] border-t border-[#ECEEF2] bg-white/95 backdrop-blur-md shadow-[0_-6px_22px_rgba(31,35,41,0.05)] shrink-0 space-y-2 ${
              mobileDockVisible ? '' : 'pointer-events-none'
            }`
          : '@container px-4 pt-2.5 pb-4 border-t border-[#ECEEF2] bg-white shrink-0 space-y-2.5'
      }
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault();
        if (e.dataTransfer.files?.length) {
          void handleFilesUpload(e.dataTransfer.files);
        }
      }}
    >
      {/* 防走神快捷指令胶囊栏：容器宽度 < 460px（手机/平板竖屏左栏/窄分栏）自动三等分无裁切，宽栏展示完整文案 */}
      <div className="grid grid-cols-3 gap-1.5 @[460px]:flex @[460px]:items-center @[460px]:gap-2 @[460px]:overflow-x-auto no-scrollbar @[460px]:pb-0.5">
        <button
          type="button"
          disabled={isSendingChat || segments.length === 0}
          onClick={() =>
            void handleSubmit(
              '我刚才走神了几分钟，请结合最近几分钟的最新课堂转写，用精炼要点帮我快速补上刚才讲的核心逻辑与结论，并附带 `[MM:SS]` 时间戳。'
            )
          }
          className="h-8 px-1.5 @[460px]:px-3 rounded-lg border border-[#DEE0E3] bg-[#F8F9FA] hover:border-[#BEDAFF] hover:bg-[#EBF2FF] hover:text-[#1456F0] active:border-[#BEDAFF] active:bg-[#EBF2FF] active:text-[#1456F0] disabled:opacity-45 text-[14px] text-[#4E5969] inline-flex items-center justify-center gap-1 @[460px]:gap-1.5 min-w-0 @[460px]:shrink-0 whitespace-nowrap transition-colors cursor-pointer"
        >
          <Clock className="w-3.5 h-3.5 text-[#1456F0] shrink-0" />
          <span className="truncate @[460px]:hidden">速览3分钟</span>
          <span className="hidden @[460px]:inline">速览最近 3 分钟</span>
        </button>

        <button
          type="button"
          disabled={isSendingChat || segments.length === 0}
          onClick={() =>
            void handleSubmit(
              confusedCount > 0
                ? '请逐一针对我在本堂课标记的所有「待搞懂」难点书签，结合前后上下文深入浅出地串讲清楚，并标注对应 `[MM:SS]` 时间点。'
                : '请帮我排查本堂课目前已讲内容中最容易混淆或出错的难点，并结合 `[MM:SS]` 时间点做通俗拆解。'
            )
          }
          className="h-8 px-1.5 @[460px]:px-3 rounded-lg border border-[#DEE0E3] bg-[#F8F9FA] hover:border-[#BEDAFF] hover:bg-[#EBF2FF] hover:text-[#1456F0] active:border-[#BEDAFF] active:bg-[#EBF2FF] active:text-[#1456F0] disabled:opacity-45 text-[14px] text-[#4E5969] inline-flex items-center justify-center gap-1 @[460px]:gap-1.5 min-w-0 @[460px]:shrink-0 whitespace-nowrap transition-colors cursor-pointer"
        >
          <BookmarkCheck className="w-3.5 h-3.5 text-[#1456F0] shrink-0" />
          <span className="truncate @[460px]:hidden">
            {confusedCount > 0 ? `不懂点(${confusedCount})` : '易错难点'}
          </span>
          <span className="hidden @[460px]:inline">
            {confusedCount > 0 ? `串讲我的不懂点 (${confusedCount})` : '拆解本课易错难点'}
          </span>
        </button>

        <button
          type="button"
          disabled={isSendingChat || segments.length === 0}
          onClick={() =>
            void handleSubmit(
              '请完整提炼并规范排版最近讲解涉及的核心数学公式、状态转移方程或算法伪代码，说明每个符号的含义。'
            )
          }
          className="h-8 px-1.5 @[460px]:px-3 rounded-lg border border-[#DEE0E3] bg-[#F8F9FA] hover:border-[#BEDAFF] hover:bg-[#EBF2FF] hover:text-[#1456F0] active:border-[#BEDAFF] active:bg-[#EBF2FF] active:text-[#1456F0] disabled:opacity-45 text-[14px] text-[#4E5969] inline-flex items-center justify-center gap-1 @[460px]:gap-1.5 min-w-0 @[460px]:shrink-0 whitespace-nowrap transition-colors cursor-pointer"
        >
          <Code2 className="w-3.5 h-3.5 text-[#1456F0] shrink-0" />
          <span className="truncate @[460px]:hidden">公式代码</span>
          <span className="hidden @[460px]:inline">提炼公式与代码</span>
        </button>
      </div>

      {/* 待发送图片/讲义附件预览栏 */}
      {(pendingAttachments.length > 0 || uploadingCount > 0) && (
        <div className="flex items-center gap-2 flex-wrap">
          {pendingAttachments.map((att) => (
            <div
              key={att.id}
              className="relative group inline-flex items-center gap-2 rounded-lg border border-[#BEDAFF] bg-[#F0F4FF] px-2.5 py-1.5 text-[14px] text-[#1456F0]"
            >
              {att.kind !== 'material' ? (
                <img
                  src={att.url}
                  alt={att.fileName}
                  className="w-8 h-8 rounded object-cover border border-white"
                />
              ) : (
                <FileText className="w-4 h-4 shrink-0" />
              )}
              <span className="truncate max-w-36">{att.fileName}</span>
              <button
                type="button"
                onClick={() =>
                  setPendingAttachments((prev) => prev.filter((item) => item.id !== att.id))
                }
                className="w-5 h-5 rounded-full hover:bg-[#DCE8FF] flex items-center justify-center cursor-pointer"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          ))}
          {uploadingCount > 0 && (
            <div className="inline-flex items-center gap-1.5 text-[14px] text-[#646A73] px-2">
              <Loader2 className="w-4 h-4 animate-spin text-[#1456F0]" />
              <span>正在上传附件...</span>
            </div>
          )}
        </div>
      )}

      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept="image/png,image/jpeg,image/webp,image/gif,.pptx,.docx,.xlsx,.pdf,.csv,.tsv,.json,.html,.htm,.svg,.xml,.yaml,.yml,.md,.txt,.py,.cpp,.c,.java,.ts,.js,.zip"
        className="hidden"
        onChange={(e) => {
          if (e.target.files?.length) {
            void handleFilesUpload(e.target.files);
            e.target.value = '';
          }
        }}
      />

      <div className={mobileDockMode ? 'flex items-end gap-2' : ''}>
        <div
          className={
            mobileDockMode
              ? 'flex-1 min-w-0 min-h-[46px] rounded-2xl border border-[#DEE0E3] bg-[#F7F8FA] focus-within:bg-white px-1.5 py-1 focus-within:border-[#1456F0] focus-within:ring-2 focus-within:ring-[#1456F0]/15 transition-all flex items-end gap-1'
              : 'rounded-xl border border-[#DEE0E3] bg-white px-3 py-2 focus-within:border-[#1456F0] focus-within:ring-2 focus-within:ring-[#1456F0]/15 transition-all flex items-end gap-2'
          }
        >
          <IconButton
            icon={Paperclip}
            size="md"
            variant="ghost"
            tooltip={
              mobileDockMode
                ? '添加图片或讲义'
                : `上传截图或参考讲义（支持直接 ${getPasteShortcutLabel()} 粘贴截图）`
            }
            onClick={() => fileInputRef.current?.click()}
          />

          <textarea
            ref={textareaRef}
            rows={1}
            value={input}
            onChange={(e) => {
              const nextVal = e.target.value;
              setInput(nextVal);
              const el = e.currentTarget;
              if (!nextVal) {
                el.style.height = '36px';
                return;
              }
              const maxH = mobileDockMode ? 112 : 144;
              el.style.height = '36px';
              el.style.height = `${Math.min(el.scrollHeight, maxH)}px`;
            }}
            onPaste={(e) => {
              const files: File[] = [];
              for (const item of Array.from(e.clipboardData.items)) {
                if (item.kind === 'file') {
                  const f = item.getAsFile();
                  if (f) files.push(f);
                }
              }
              if (files.length > 0) {
                e.preventDefault();
                void handleFilesUpload(files);
              }
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void handleSubmit();
              }
            }}
            placeholder={
              mobileDockMode || isAndroidPlatform()
                ? '询问本堂课要点或让 AI 生成文档/图表...'
                : `询问课堂要点、上传 PPT/Word 编辑，或 ${getPasteShortcutLabel()} 粘贴截图...`
            }
            className={
              mobileDockMode
                ? 'flex-1 min-w-0 min-h-[36px] max-h-28 py-[6px] resize-none bg-transparent text-[15px] leading-[24px] text-[#1F2329] placeholder-[#646A73] focus:outline-none overflow-y-auto'
                : 'flex-1 min-h-[36px] max-h-36 py-[6px] resize-none bg-transparent text-[15px] leading-[24px] text-[#1F2329] placeholder-[#646A73] focus:outline-none'
            }
          />

          {isSendingChat ? (
            <IconButton
              icon={Square}
              size="md"
              variant="danger"
              className={mobileDockMode ? 'rounded-xl' : ''}
              tooltip="停止生成"
              onClick={onStop}
            />
          ) : (
            <IconButton
              icon={ArrowUp}
              size="md"
              variant="primary"
              className={mobileDockMode ? 'rounded-xl' : ''}
              tooltip="发送提问"
              disabled={!input.trim() || uploadingCount > 0}
              onClick={() => void handleSubmit()}
            />
          )}
        </div>

        {/* 移动端底栏右下角预留与持久变形切换按钮像素对齐的槽位 */}
        {mobileDockMode && (
          <div className="w-[46px] h-[46px] shrink-0 pointer-events-none" aria-hidden="true" />
        )}
      </div>
    </div>
  );
});

ChatComposer.displayName = 'ChatComposer';

export interface ChatPanelProps {
  mobileDockMode?: boolean;
  mobileDockVisible?: boolean;
}

export const ChatPanel: React.FC<ChatPanelProps> = React.memo(
  ({ mobileDockMode = false, mobileDockVisible = true }) => {
  const sessionId = useAppStore((s) => s.activeSession?.id ?? null);
  const messages = useAppStore((s) => s.messages);
  const isSendingChat = useAppStore((s) => s.isSendingChat);
  const aiAdvancedEnabled = useAppStore((s) => s.settings?.qaSandbox?.enabled ?? true);
  const isSendingChatRef = useRef(isSendingChat);
  isSendingChatRef.current = isSendingChat;
  const sendChatQuestion = useAppStore((s) => s.sendChatQuestion);
  const stopChatGeneration = useAppStore((s) => s.stopChatGeneration);
  const jumpToTranscript = useAppStore((s) => s.jumpToTranscript);

  const [previewImage, setPreviewImage] = useState<LightboxPreview | null>(null);

  const autoExpandHtmlKeys = useMemo(() => {
    const htmlMsgKeys = messages
      .filter((m) => m.role === 'assistant' && messageHasInlineHtml(m))
      .map((m) => m.clientKey ?? m.id);
    return new Set(htmlMsgKeys.slice(-3));
  }, [messages]);

  const contentWrapperRef = useRef<HTMLDivElement | null>(null);
  const isAtBottomRef = useRef<boolean>(true);
  const lastScrollTopRef = useRef<number>(0);
  const programmaticTargetTopRef = useRef<number | null>(null);
  const touchStartYRef = useRef<number | null>(null);
  const restoredSessionIdRef = useRef<string | null>(null);
  const restoreRefineRafRef = useRef<number | null>(null);
  const restoreRefineRaf2Ref = useRef<number | null>(null);
  const isRestoringScrollRef = useRef<boolean>(false);
  const saveScrollTimerRef = useRef<number | null>(null);
  const latestScrollSnapshotRef = useRef<{
    sessionId: string;
    snapshot: PanelScrollSnapshot;
  } | null>(null);

  const handleTimestampJump = useCallback(
    (ms: number) => {
      jumpToTranscript({ timestampMs: ms });
    },
    [jumpToTranscript]
  );

  const getItemKey = useCallback(
    (index: number) => {
      const msg = messages[index];
      return msg ? (msg.clientKey ?? msg.id) : String(index);
    },
    [messages]
  );

  const estimateSize = useCallback(
    (index: number) => {
      const msg = messages[index];
      if (!msg) return 120;
      if (msg.role === 'user') {
        const imgExtra = msg.attachments?.length ? 148 : 0;
        return Math.max(52, Math.min(340, Math.ceil(msg.content.length / 26) * 26 + 28 + imgExtra));
      }
      return Math.max(120, Math.min(960, Math.ceil(msg.content.length * 0.42) + 76));
    },
    [messages]
  );

  const {
    scrollRef,
    measureElement,
    notifyScroll,
    scrollToIndexInstant,
    scrollToOffsetInstant,
    getAnchorAtScrollTop,
    range,
  } = useVirtualList({
    count: messages.length,
    getItemKey,
    estimateSize,
    gap: 24,
    overscanPx: 800,
  });

  const { isMobileTouchLayout } = useViewportLayout();
  const chatOverscroll = useOverscrollSpring({
    enabled: isMobileTouchLayout,
    scrollRef,
  });

  const cancelPendingRestore = useCallback(() => {
    if (restoreRefineRafRef.current !== null) {
      window.cancelAnimationFrame(restoreRefineRafRef.current);
      restoreRefineRafRef.current = null;
    }
    if (restoreRefineRaf2Ref.current !== null) {
      window.cancelAnimationFrame(restoreRefineRaf2Ref.current);
      restoreRefineRaf2Ref.current = null;
    }
    isRestoringScrollRef.current = false;
  }, []);

  const flushSavedChatScroll = useCallback(() => {
    if (saveScrollTimerRef.current !== null) {
      window.clearTimeout(saveScrollTimerRef.current);
      saveScrollTimerRef.current = null;
    }
    const pending = latestScrollSnapshotRef.current;
    if (pending) {
      savePanelScroll(pending.sessionId, 'chat', pending.snapshot);
    }
  }, []);

  const captureCurrentChatScroll = useCallback(() => {
    if (!sessionId || messages.length === 0) return;
    if (restoredSessionIdRef.current !== sessionId || isRestoringScrollRef.current) return;
    const container = scrollRef.current;
    if (!container) return;

    const scrollTop = Math.max(0, Math.round(container.scrollTop));
    const maxScrollTop = Math.max(0, container.scrollHeight - container.clientHeight);
    const atBottom = maxScrollTop > 40 && maxScrollTop - scrollTop <= 36;

    const anchor = getAnchorAtScrollTop(scrollTop);
    const msg = anchor ? messages[anchor.index] : undefined;
    const anchorKey = msg ? msg.id : undefined;
    const domKey = msg ? (msg.clientKey ?? msg.id) : undefined;
    let anchorOffsetPx = anchor ? Math.round(anchor.offsetPx) : 0;

    if (domKey) {
      const anchorEl = container.querySelector<HTMLElement>(
        `[data-virtual-key="${CSS.escape(domKey)}"]`
      );
      if (anchorEl) {
        anchorOffsetPx = Math.round(
          container.getBoundingClientRect().top - anchorEl.getBoundingClientRect().top
        );
      }
    }

    latestScrollSnapshotRef.current = {
      sessionId,
      snapshot: {
        anchorKey,
        anchorOffsetPx,
        scrollTop,
        atBottom,
        updatedAt: Date.now(),
      },
    };

    if (saveScrollTimerRef.current !== null) {
      window.clearTimeout(saveScrollTimerRef.current);
    }
    saveScrollTimerRef.current = window.setTimeout(() => {
      flushSavedChatScroll();
    }, 180);
  }, [sessionId, messages, scrollRef, getAnchorAtScrollTop, flushSavedChatScroll]);

  useEffect(() => {
    const handlePageHide = () => flushSavedChatScroll();
    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('beforeunload', handlePageHide);
    return () => {
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('beforeunload', handlePageHide);
      flushSavedChatScroll();
      cancelPendingRestore();
    };
  }, [sessionId, flushSavedChatScroll, cancelPendingRestore]);

  // 打开历史课堂时恢复左侧对话列表上一次拖动到的位置
  useEffect(() => {
    if (!sessionId || messages.length === 0) return;
    if (restoredSessionIdRef.current === sessionId) return;

    restoredSessionIdRef.current = sessionId;
    latestScrollSnapshotRef.current = null;

    const saved = loadPanelScroll(sessionId, 'chat');
    if (!saved) return;

    cancelPendingRestore();

    if (saved.atBottom) {
      isAtBottomRef.current = true;
      isRestoringScrollRef.current = true;
      scrollToIndexInstant(messages.length - 1, 0);
      restoreRefineRafRef.current = window.requestAnimationFrame(() => {
        restoreRefineRafRef.current = null;
        restoreRefineRaf2Ref.current = window.requestAnimationFrame(() => {
          restoreRefineRaf2Ref.current = null;
          const container = scrollRef.current;
          if (container) {
            const bottomTop = Math.max(0, container.scrollHeight - container.clientHeight);
            programmaticTargetTopRef.current = bottomTop;
            container.scrollTop = bottomTop;
            lastScrollTopRef.current = container.scrollTop;
            notifyScroll();
          }
          isRestoringScrollRef.current = false;
        });
      });
      return;
    }

    isAtBottomRef.current = false;
    const anchorIndex = saved.anchorKey
      ? messages.findIndex((m) => m.id === saved.anchorKey || m.clientKey === saved.anchorKey)
      : -1;

    if (anchorIndex >= 0) {
      isRestoringScrollRef.current = true;
      const targetMsg = messages[anchorIndex];
      const domKeyToLock = targetMsg.clientKey ?? targetMsg.id;
      const desiredOffsetPx = saved.anchorOffsetPx;
      const coarseTop = scrollToIndexInstant(anchorIndex, Math.max(0, desiredOffsetPx));
      if (coarseTop !== null) {
        programmaticTargetTopRef.current = coarseTop;
        lastScrollTopRef.current = coarseTop;
      }
      restoreRefineRafRef.current = window.requestAnimationFrame(() => {
        restoreRefineRafRef.current = null;
        restoreRefineRaf2Ref.current = window.requestAnimationFrame(() => {
          restoreRefineRaf2Ref.current = null;
          const container = scrollRef.current;
          if (container) {
            const anchorEl = container.querySelector<HTMLElement>(
              `[data-virtual-key="${CSS.escape(domKeyToLock)}"]`
            );
            if (anchorEl) {
              const delta =
                anchorEl.getBoundingClientRect().top -
                container.getBoundingClientRect().top +
                desiredOffsetPx;
              if (Math.abs(delta) >= 2) {
                const refinedTop = Math.max(0, container.scrollTop + delta);
                programmaticTargetTopRef.current = refinedTop;
                container.scrollTop = refinedTop;
                lastScrollTopRef.current = container.scrollTop;
                notifyScroll();
              }
            }
          }
          isRestoringScrollRef.current = false;
        });
      });
    } else if (saved.scrollTop > 0) {
      programmaticTargetTopRef.current = saved.scrollTop;
      scrollToOffsetInstant(saved.scrollTop);
      lastScrollTopRef.current = saved.scrollTop;
    }
  }, [
    sessionId,
    messages,
    cancelPendingRestore,
    scrollToIndexInstant,
    scrollToOffsetInstant,
    scrollRef,
    notifyScroll,
  ]);

  const followBottomIfAlreadyAtBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el || !isAtBottomRef.current) return;
    const targetTop = Math.max(0, el.scrollHeight - el.clientHeight);
    if (Math.abs(el.scrollTop - targetTop) < 1) return;
    programmaticTargetTopRef.current = targetTop;
    el.scrollTop = targetTop;
    lastScrollTopRef.current = el.scrollTop;
    notifyScroll();
  }, [notifyScroll, scrollRef]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el || isRestoringScrollRef.current) return;
    isAtBottomRef.current = checkIsAtBottom(el);
    lastScrollTopRef.current = el.scrollTop;
  }, [scrollRef]);

  useEffect(() => {
    const wrapper = contentWrapperRef.current;
    if (!wrapper) return;

    const observer = new ResizeObserver(() => {
      if (isSendingChatRef.current && isAtBottomRef.current && !isRestoringScrollRef.current) {
        followBottomIfAlreadyAtBottom();
      }
    });
    observer.observe(wrapper);

    return () => {
      observer.disconnect();
    };
  }, [followBottomIfAlreadyAtBottom, messages.length === 0]);

  const handleScroll = () => {
    notifyScroll();
    const el = scrollRef.current;
    if (!el) return;
    const currentTop = el.scrollTop;

    if (
      programmaticTargetTopRef.current !== null &&
      Math.abs(currentTop - programmaticTargetTopRef.current) <= 2
    ) {
      programmaticTargetTopRef.current = null;
      lastScrollTopRef.current = currentTop;
      return;
    }
    programmaticTargetTopRef.current = null;

    if (currentTop < lastScrollTopRef.current - 1) {
      isAtBottomRef.current = false;
    } else {
      isAtBottomRef.current = checkIsAtBottom(el);
    }
    lastScrollTopRef.current = currentTop;
    captureCurrentChatScroll();
  };

  const handleWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    cancelPendingRestore();
    if (e.deltaY < 0) {
      isAtBottomRef.current = false;
      programmaticTargetTopRef.current = null;
    }
  };

  const handleTouchStart = (e: React.TouchEvent<HTMLDivElement>) => {
    cancelPendingRestore();
    if (e.touches.length > 0) {
      touchStartYRef.current = e.touches[0].clientY;
    }
  };

  const handleTouchMove = (e: React.TouchEvent<HTMLDivElement>) => {
    if (e.touches.length > 0 && touchStartYRef.current !== null) {
      const deltaY = e.touches[0].clientY - touchStartYRef.current;
      if (deltaY > 4) {
        isAtBottomRef.current = false;
        programmaticTargetTopRef.current = null;
      }
    }
  };

  const handleSend = useCallback(
    async (text: string, attachments?: SessionAttachmentItem[]) => {
      const el = scrollRef.current;
      if (el) {
        isAtBottomRef.current = checkIsAtBottom(el);
      }
      await sendChatQuestion(text, attachments);
    },
    [scrollRef, sendChatQuestion]
  );

  const handleSendPrompt = useCallback(
    (prompt: string) => {
      void handleSend(prompt);
    },
    [handleSend]
  );

  const visibleMessages =
    range.endIndex >= range.startIndex
      ? messages.slice(range.startIndex, range.endIndex + 1)
      : [];

  return (
    <section className="h-full flex flex-col bg-white">
      <div className="h-11 sm:h-12 px-3.5 sm:px-5 border-b border-[#ECEEF2] flex items-center justify-between gap-2 shrink-0">
        <div className="flex items-center gap-2 text-[15px] font-semibold text-[#1F2329] shrink-0">
          <MessageSquareText
            className="w-[18px] h-[18px] text-[#1456F0] shrink-0"
            strokeWidth={1.85}
          />
          <span>课堂实时问答</span>
        </div>
      </div>

      <div
        ref={scrollRef}
        onScroll={handleScroll}
        onWheel={handleWheel}
        onPointerDown={cancelPendingRestore}
        onTouchStart={handleTouchStart}
        onTouchMove={handleTouchMove}
        style={{ overflowAnchor: 'none' }}
        className={`flex-1 overflow-y-auto overscroll-contain-y ${mobileDockMode ? 'px-4 py-4' : 'px-6 py-5'}`}
      >
        <div ref={chatOverscroll.contentRef} className="min-h-full flex flex-col">
          {messages.length === 0 ? (
            <div className="flex-1 flex flex-col items-center justify-center text-center px-6 space-y-2.5">
              <div className="w-12 h-12 rounded-2xl bg-[#EBF2FF] text-[#1456F0] flex items-center justify-center">
                <MessageSquareText className="w-6 h-6" strokeWidth={1.8} />
              </div>
              <div className="text-[16px] font-semibold text-[#1F2329]">
                课堂 AI 助教
              </div>
              <p className="max-w-xs text-[14px] leading-relaxed text-[#646A73]">
                基于本堂课转写与讲义随时提问，支持截图与文档分析。
              </p>
            </div>
          ) : (
            <div
              ref={contentWrapperRef}
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: '24px',
                paddingTop: `${range.topSpacerPx}px`,
                paddingBottom: `${range.bottomSpacerPx + 8}px`,
              }}
            >
              {visibleMessages.map((msg) => {
                const itemKey = msg.clientKey ?? msg.id;
                return (
                  <div key={itemKey} data-virtual-key={itemKey} ref={measureElement}>
                    <ChatMessageRow
                      message={msg}
                      autoExpandHtml={autoExpandHtmlKeys.has(itemKey)}
                      enableGenerativeUi={aiAdvancedEnabled}
                      onTimestampClick={handleTimestampJump}
                      onPreviewImage={setPreviewImage}
                      onSendPrompt={handleSendPrompt}
                    />
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <ChatComposer
        isSendingChat={isSendingChat}
        onSend={handleSend}
        onStop={stopChatGeneration}
        mobileDockMode={mobileDockMode}
        mobileDockVisible={mobileDockVisible}
      />

      <Modal
        open={Boolean(previewImage)}
        onClose={() => setPreviewImage(null)}
        title={previewImage?.fileName ?? '课堂图片预览'}
        widthClass="max-w-4xl"
      >
        {previewImage && (
          <div className="bg-[#F5F6F7] flex flex-col">
            <div className="p-4 flex items-center justify-center max-h-[75vh] overflow-auto">
              <img
                src={previewImage.url}
                alt={previewImage.fileName}
                className="max-w-full max-h-[70vh] rounded-lg object-contain"
              />
            </div>
            <div className="px-4 py-2.5 bg-white border-t border-[#ECEEF2] flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() =>
                  void downloadArtifactFile({
                    url: previewImage.url,
                    downloadUrl: previewImage.downloadUrl ?? previewImage.url,
                    fileName: previewImage.fileName,
                  })
                }
                className="h-8 px-3 rounded-lg bg-[#EBF2FF] hover:bg-[#DCE8FF] border border-[#BEDAFF] text-[14px] font-medium text-[#1456F0] inline-flex items-center gap-1.5 transition-colors cursor-pointer"
              >
                <Download className="w-3.5 h-3.5" />
                <span>保存图片</span>
              </button>
            </div>
          </div>
        )}
      </Modal>
    </section>
  );
});

ChatPanel.displayName = 'ChatPanel';
