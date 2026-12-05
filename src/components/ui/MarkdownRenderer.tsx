import React, { useCallback, useMemo, useRef, useState } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';
import { Highlight, themes } from 'prism-react-renderer';
import {
  Check,
  Copy,
  Download,
  ExternalLink,
  ShieldAlert,
  WrapText,
  ZoomIn,
} from 'lucide-react';
import { copyTextToClipboard, downloadArtifactFile } from '../../utils/fileDownload';
import { ChromelessWidgetFrame, GenDiagram, GenUiRenderer } from '../genui';
import { InlineHtmlArtifact } from './InlineHtmlArtifact';

interface MarkdownRendererProps {
  content: string;
  variant?: 'default' | 'compact' | 'thinking';
  isStreaming?: boolean;
  className?: string;
  enableInlineHtml?: boolean;
  enableGenerativeUi?: boolean;
  autoExpandHtml?: boolean;
  onTimestampClick?: (ms: number, label: string) => void;
  onImageClick?: (info: { url: string; alt: string; fileName: string }) => void;
  onSendPrompt?: (prompt: string) => void;
}

const CODE_SEGMENT_REGEX = /(```[\s\S]*?```|`[^`\n]+`)/g;
const TIMESTAMP_TOKEN_RE = /^\[?(?:(\d{1,2}):)?(\d{1,3}):(\d{2})\]?$/;

function parseTimestampMs(raw: string): number | null {
  const m = raw.trim().match(TIMESTAMP_TOKEN_RE);
  if (!m) return null;
  const hrs = m[1] ? Number(m[1]) : 0;
  const mins = Number(m[2]);
  const secs = Number(m[3]);
  if (secs >= 60) return null;
  return (hrs * 3600 + mins * 60 + secs) * 1000;
}

export function normalizeLatexDelimiters(
  source: string,
  wrapBareTimestamps = false
): string {
  if (!source) return '';
  return source
    .split(CODE_SEGMENT_REGEX)
    .map((segment) => {
      if (segment.startsWith('```') || segment.startsWith('`')) {
        return segment;
      }
      let out = segment
        .replace(/\\\[([\s\S]*?)\\\]/g, (_, expr: string) => `\n\n$$\n${expr.trim()}\n$$\n\n`)
        .replace(/\\\(([\s\S]*?)\\\)/g, (_, expr: string) => `$${expr.trim()}$`)
        .replace(
          /^([ \t]*)\$\$([^\n]+?)\$\$[ \t]*$/gm,
          (_, indent: string, expr: string) => `${indent}$$\n${indent}${expr.trim()}\n${indent}$$`
        );
      if (wrapBareTimestamps) {
        out = out.replace(/\[(\d{1,3}:\d{2}(?::\d{2})?)\](?!\()/g, '`[$1]`');
      }
      return out;
    })
    .join('');
}

function safeUrlTransform(url: string, key: string): string {
  const trimmed = (url || '').trim();
  if (!trimmed) return '';
  if (key === 'src') {
    if (
      trimmed.startsWith('/api/v1/sessions/') ||
      trimmed.startsWith('blob:') ||
      /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i.test(trimmed) ||
      /^https?:\/\//i.test(trimmed)
    ) {
      return trimmed;
    }
    return '';
  }
  if (
    trimmed.startsWith('/api/v1/sessions/') ||
    trimmed.startsWith('#') ||
    /^https?:\/\//i.test(trimmed) ||
    /^mailto:/i.test(trimmed)
  ) {
    return trimmed;
  }
  return '';
}

function extractNodeText(node: React.ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(extractNodeText).join('');
  if (React.isValidElement<{ children?: React.ReactNode }>(node)) {
    return extractNodeText(node.props.children);
  }
  return '';
}

function looksRenderableHtml(code: string): boolean {
  const sample = code.trim();
  if (!sample) return false;
  return /<(?:!doctype|html|head|body|div|section|main|article|table|svg|canvas|style|form|button)\b/i.test(
    sample
  );
}

function hasTrailingUnclosedVisualFence(source: string, allowGenUi = true): boolean {
  const matches = source.match(/^```/gm);
  if (!matches || matches.length % 2 === 0) return false;
  const lastIdx = source.lastIndexOf('```');
  const tail = source.slice(lastIdx + 3, lastIdx + 36).toLowerCase();
  return allowGenUi
    ? /^(?:genui-html|genui|ui|widget|mermaid|html-preview|html|htm)\b/.test(tail.trimStart())
    : /^(?:html-preview|html|htm)\b/.test(tail.trimStart());
}

const PRISM_LANG_ALIASES: Record<string, string> = {
  py: 'python',
  js: 'javascript',
  ts: 'typescript',
  sh: 'bash',
  shell: 'bash',
  zsh: 'bash',
  yml: 'yaml',
  'html-preview': 'markup',
  html: 'markup',
  xml: 'markup',
  svg: 'markup',
  md: 'markdown',
};

interface CodeBlockCardProps {
  language: string;
  code: string;
}

const CodeBlockCard: React.FC<CodeBlockCardProps> = React.memo(({ language, code }) => {
  const [copied, setCopied] = useState(false);
  const [wrapLines, setWrapLines] = useState(false);

  const normalizedLang = (language || 'text').toLowerCase();
  const prismLang = PRISM_LANG_ALIASES[normalizedLang] ?? normalizedLang;
  const trimmedCode = code.replace(/\n$/, '');

  const handleCopy = async () => {
    const ok = await copyTextToClipboard(trimmedCode);
    if (ok) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    }
  };

  return (
    <div className="my-2.5 rounded-xl border border-[#E5E6EB] bg-[#F7F8FA] overflow-hidden">
      <div className="px-3 py-1.5 bg-[#EFEFF2] border-b border-[#E5E6EB] flex items-center justify-between gap-2">
        <span className="text-[13px] font-mono font-medium text-[#4E5969] lowercase">
          {normalizedLang}
        </span>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setWrapLines((w) => !w)}
            title={wrapLines ? '取消自动换行' : '开启自动换行'}
            className={`h-6 px-2 rounded-md text-[13px] inline-flex items-center gap-1 transition-colors cursor-pointer ${
              wrapLines
                ? 'bg-[#EBF2FF] text-[#1456F0]'
                : 'text-[#646A73] hover:bg-[#E4E6EB] hover:text-[#1F2329]'
            }`}
          >
            <WrapText className="w-3.5 h-3.5" />
            <span>换行</span>
          </button>
          <button
            type="button"
            onClick={() => void handleCopy()}
            className="h-6 px-2 rounded-md text-[13px] text-[#4E5969] hover:bg-[#E4E6EB] hover:text-[#1F2329] inline-flex items-center gap-1 transition-colors cursor-pointer"
          >
            {copied ? (
              <>
                <Check className="w-3.5 h-3.5 text-[#00A854]" />
                <span className="text-[#00A854] font-medium">已复制</span>
              </>
            ) : (
              <>
                <Copy className="w-3.5 h-3.5" />
                <span>复制</span>
              </>
            )}
          </button>
        </div>
      </div>

      <Highlight theme={themes.github} code={trimmedCode} language={prismLang}>
        {({ className, style, tokens, getLineProps, getTokenProps }) => (
          <pre
            className={`${className} p-3.5 text-[13px] leading-relaxed font-mono overflow-x-auto m-0 ${
              wrapLines ? 'whitespace-pre-wrap break-all' : 'whitespace-pre'
            }`}
            style={{ ...style, backgroundColor: 'transparent' }}
          >
            {tokens.map((line, i) => {
              const lineProps = getLineProps({ line });
              return (
                <div key={i} {...lineProps}>
                  {line.map((token, key) => {
                    const tokenProps = getTokenProps({ token });
                    return <span key={key} {...tokenProps} />;
                  })}
                </div>
              );
            })}
          </pre>
        )}
      </Highlight>
    </div>
  );
});

CodeBlockCard.displayName = 'CodeBlockCard';

interface SafeMarkdownImageProps {
  src: string;
  alt: string;
  onImageClick?: (info: { url: string; alt: string; fileName: string }) => void;
}

const SafeMarkdownImage: React.FC<SafeMarkdownImageProps> = React.memo(
  ({ src, alt, onImageClick }) => {
    const isTrustedLocal =
      src.startsWith('/api/v1/sessions/') ||
      src.startsWith('blob:') ||
      /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i.test(src);

    const [externalApproved, setExternalApproved] = useState(false);
    const [loadError, setLoadError] = useState(false);

    const hostLabel = useMemo(() => {
      if (isTrustedLocal) return '';
      try {
        return new URL(src).hostname;
      } catch {
        return '外部链接';
      }
    }, [src, isTrustedLocal]);

    const fileName = useMemo(() => {
      if (src.startsWith('data:')) return (alt || 'chart') + '.png';
      try {
        const clean = src.split('?')[0];
        const seg = clean.split('/').pop();
        return seg && seg.includes('.') ? seg : `${alt || 'image'}.png`;
      } catch {
        return 'image.png';
      }
    }, [src, alt]);

    if (!isTrustedLocal && !externalApproved) {
      return (
        <span
          className="my-2 rounded-xl border border-[#F6DF9B] bg-[#FFFDF2] px-3 py-2 flex items-center justify-between gap-2.5 text-[13px] text-[#7A4F01]"
          data-external-image-shield={hostLabel}
        >
          <span className="inline-flex items-center gap-2 min-w-0">
            <ShieldAlert className="w-4 h-4 text-[#B26A00] shrink-0" />
            <span className="truncate">外部图片已隐藏（{hostLabel}）</span>
          </span>
          <button
            type="button"
            onClick={() => setExternalApproved(true)}
            className="px-2.5 py-1 rounded-lg border border-[#E5C16C] bg-white hover:bg-[#FFF8E6] text-[13px] font-medium text-[#7A4F01] shrink-0 cursor-pointer"
          >
            加载
          </button>
        </span>
      );
    }

    if (loadError) {
      return (
        <span className="my-2 rounded-xl border border-[#ECEEF2] bg-[#F7F8FA] px-3 py-2 text-[13px] text-[#646A73] block">
          图片加载失败：{alt || fileName}
        </span>
      );
    }

    return (
      <span className="group relative my-2.5 rounded-xl border border-[#DEE0E3] bg-[#F8F9FA] overflow-hidden block max-w-full">
        <button
          type="button"
          onClick={() => onImageClick?.({ url: src, alt: alt || fileName, fileName })}
          className="block w-full bg-white cursor-pointer focus:outline-none"
        >
          <img
            src={src}
            alt={alt}
            onError={() => setLoadError(true)}
            className="max-h-80 w-auto max-w-full mx-auto object-contain block"
          />
        </button>
        <span className="px-3 py-1.5 bg-[#F8F9FA] border-t border-[#ECEEF2] flex items-center justify-between gap-2 text-[13px] text-[#646A73]">
          <span className="truncate">{alt || fileName}</span>
          <span className="inline-flex items-center gap-1 shrink-0">
            {onImageClick && (
              <button
                type="button"
                onClick={() => onImageClick({ url: src, alt: alt || fileName, fileName })}
                title="放大预览"
                className="p-1 rounded hover:bg-[#E5E6EB] text-[#4E5969] cursor-pointer"
              >
                <ZoomIn className="w-3.5 h-3.5" />
              </button>
            )}
            <button
              type="button"
              onClick={() =>
                void downloadArtifactFile({
                  url: src,
                  downloadUrl: src.startsWith('/api/v1/sessions/') ? `${src}?download=1` : src,
                  fileName,
                })
              }
              title="下载图片"
              className="p-1 rounded hover:bg-[#E5E6EB] text-[#1456F0] cursor-pointer"
            >
              <Download className="w-3.5 h-3.5" />
            </button>
          </span>
        </span>
      </span>
    );
  }
);

SafeMarkdownImage.displayName = 'SafeMarkdownImage';

const REMARK_PLUGINS = [remarkGfm, remarkMath];
const REHYPE_PLUGINS: NonNullable<React.ComponentProps<typeof ReactMarkdown>['rehypePlugins']> = [
  [rehypeKatex, { throwOnError: false, strict: false, errorColor: '#646A73' }],
];

export const MarkdownRenderer: React.FC<MarkdownRendererProps> = React.memo(
  ({
    content,
    variant = 'default',
    isStreaming = false,
    className = '',
    enableInlineHtml = false,
    enableGenerativeUi = true,
    autoExpandHtml = true,
    onTimestampClick,
    onImageClick,
    onSendPrompt,
  }) => {
    const normalized = useMemo(
      () => normalizeLatexDelimiters(content, Boolean(onTimestampClick)),
      [content, onTimestampClick]
    );
    const allowGenUi = enableInlineHtml && enableGenerativeUi;
    const trailingOpenVisual = useMemo(
      () => (isStreaming ? hasTrailingUnclosedVisualFence(normalized, allowGenUi) : false),
      [isStreaming, normalized, allowGenUi]
    );
    const isThinking = variant === 'thinking';
    const isCompact = variant === 'compact' || isThinking;

    // Keep callback and normalized-content refs stable so `components.pre` identity
    // never churns across parent re-renders or scroll updates (prevents iframe/chart remounts).
    const onTimestampClickRef = useRef(onTimestampClick);
    onTimestampClickRef.current = onTimestampClick;
    const onImageClickRef = useRef(onImageClick);
    onImageClickRef.current = onImageClick;
    const onSendPromptRef = useRef(onSendPrompt);
    onSendPromptRef.current = onSendPrompt;
    const normalizedRef = useRef(normalized);
    normalizedRef.current = normalized;

    const stableImageClick = useCallback(
      (info: { url: string; alt: string; fileName: string }) => {
        onImageClickRef.current?.(info);
      },
      []
    );
    const stableSendPrompt = useCallback((prompt: string) => {
      onSendPromptRef.current?.(prompt);
    }, []);

    const components = useMemo<Components>(
      () => ({
        h1: ({ children }) => (
          <h1
            className={`${
              isCompact ? 'text-[15px] mt-2 mb-1' : 'text-[17px] mt-4 mb-2'
            } font-semibold ${
              isThinking ? 'text-[#4E5969]' : 'text-[#1F2329]'
            } leading-snug first:mt-0`}
          >
            {children}
          </h1>
        ),
        h2: ({ children }) => (
          <h2
            className={`${
              isCompact ? 'text-[15px] mt-2 mb-1' : 'text-[16px] mt-3.5 mb-1.5'
            } font-semibold ${
              isThinking ? 'text-[#4E5969]' : 'text-[#1F2329]'
            } leading-snug first:mt-0`}
          >
            {children}
          </h2>
        ),
        h3: ({ children }) => (
          <h3
            className={`${
              isCompact ? 'text-[14px] mt-2 mb-1' : 'text-[15px] mt-3 mb-1'
            } font-semibold ${
              isThinking ? 'text-[#4E5969]' : 'text-[#1F2329]'
            } leading-snug first:mt-0`}
          >
            {children}
          </h3>
        ),
        p: ({ children }) => (
          <p className={`${isCompact ? 'my-1.5' : 'my-2.5'} first:mt-0 last:mb-0 break-words`}>
            {children}
          </p>
        ),
        ul: ({ children }) => (
          <ul
            className={`${
              isCompact ? 'my-1.5 space-y-1' : 'my-2.5 space-y-1.5'
            } list-disc pl-5 first:mt-0 last:mb-0`}
          >
            {children}
          </ul>
        ),
        ol: ({ children }) => (
          <ol
            className={`${
              isCompact ? 'my-1.5 space-y-1' : 'my-2.5 space-y-1.5'
            } list-decimal pl-5 first:mt-0 last:mb-0`}
          >
            {children}
          </ol>
        ),
        li: ({ children }) => <li className="leading-relaxed break-words">{children}</li>,
        strong: ({ children }) => (
          <strong className={`font-semibold ${isThinking ? 'text-[#4E5969]' : 'text-[#1F2329]'}`}>
            {children}
          </strong>
        ),
        blockquote: ({ children }) => (
          <blockquote
            className={`my-2.5 border-l-[3px] ${
              isThinking
                ? 'border-[#D0D3D6] pl-3 text-[#646A73]'
                : 'border-[#3370FF] bg-[#EBF2FF]/45 px-3.5 py-2 rounded-r-lg text-[#4E5969]'
            }`}
          >
            {children}
          </blockquote>
        ),
        code: ({ className: codeClass, children, ...rest }) => {
          const isBlock = Boolean(codeClass && codeClass.includes('language-'));
          if (isBlock) {
            return (
              <code className={`${codeClass ?? ''} text-[14px] font-mono`} {...rest}>
                {children}
              </code>
            );
          }
          if (onTimestampClickRef.current && typeof children === 'string') {
            const parsedMs = parseTimestampMs(children);
            if (parsedMs !== null) {
              return (
                <button
                  type="button"
                  title="点击定位到右侧对应课堂转写位置"
                  onClick={() => onTimestampClickRef.current?.(parsedMs, children)}
                  className="inline-flex items-center rounded-md px-1.5 py-0.5 text-[14px] font-mono font-medium bg-[#EBF2FF] hover:bg-[#DCE8FF] border border-[#BEDAFF] text-[#1456F0] transition-colors cursor-pointer mx-0.5 tabular-nums"
                >
                  {children}
                </button>
              );
            }
          }
          return (
            <code
              className={`rounded-md px-1.5 py-0.5 text-[14px] font-mono break-words ${
                isThinking
                  ? 'bg-[#F2F3F5] text-[#4E5969]'
                  : 'bg-[#EBF2FF]/75 border border-[#D6E4FF] text-[#1456F0]'
              }`}
              {...rest}
            >
              {children}
            </code>
          );
        },
        pre: ({ children }) => {
          const childEl = React.isValidElement<{ className?: string; children?: React.ReactNode }>(
            children
          )
            ? children
            : null;
          const codeClass = childEl?.props?.className ?? '';
          const langMatch = codeClass.match(/language-([^\s]+)/);
          const lang = (langMatch?.[1] ?? 'text').toLowerCase();
          const rawCode = childEl ? extractNodeText(childEl.props.children) : extractNodeText(children);
          const isTrailingFence =
            trailingOpenVisual && normalizedRef.current.trimEnd().endsWith(rawCode.trimEnd());

          if (allowGenUi && !isCompact && (lang === 'genui' || lang === 'ui')) {
            return (
              <GenUiRenderer
                specJson={rawCode}
                isStreaming={isTrailingFence}
                onSendPrompt={stableSendPrompt}
                onImageClick={stableImageClick}
              />
            );
          }

          if (allowGenUi && !isCompact && (lang === 'genui-html' || lang === 'widget')) {
            return <ChromelessWidgetFrame html={rawCode} isStreaming={isTrailingFence} />;
          }

          if (allowGenUi && !isCompact && lang === 'mermaid') {
            return <GenDiagram code={rawCode} isStreaming={isTrailingFence} />;
          }

          if (
            enableInlineHtml &&
            !isCompact &&
            (lang === 'html-preview' || ((lang === 'html' || lang === 'htm') && looksRenderableHtml(rawCode)))
          ) {
            return (
              <InlineHtmlArtifact
                html={rawCode}
                isStreaming={isTrailingFence}
                defaultExpanded={autoExpandHtml}
              />
            );
          }

          if (isCompact) {
            return (
              <pre className="my-2 overflow-x-auto rounded-xl border border-[#E5E6EB] bg-[#F7F8FA] p-3 text-[13px] leading-relaxed text-[#1F2329]">
                {children}
              </pre>
            );
          }

          return <CodeBlockCard language={lang} code={rawCode} />;
        },
        img: ({ src, alt }) => {
          if (!src) return null;
          return (
            <SafeMarkdownImage
              src={src}
              alt={alt || ''}
              onImageClick={stableImageClick}
            />
          );
        },
        table: ({ children }) => (
          <div className="my-2.5 overflow-x-auto rounded-xl border border-[#DEE0E3]">
            <table className="w-full border-collapse text-[14px]">{children}</table>
          </div>
        ),
        thead: ({ children }) => <thead className="bg-[#F5F8FF]">{children}</thead>,
        th: ({ children }) => (
          <th className="border-b border-[#DEE0E3] px-3 py-2 text-left font-semibold text-[#1F2329]">
            {children}
          </th>
        ),
        td: ({ children }) => (
          <td className="border-b border-[#ECEEF2] px-3 py-2 text-[#1F2329]">{children}</td>
        ),
        a: ({ href, children }) => {
          const safeHref = href ? safeUrlTransform(href, 'href') : '';
          if (!safeHref) {
            return (
              <span className="text-[#86909C] underline decoration-dotted" title="已阻止不安全链接协议">
                {children}
              </span>
            );
          }
          const isSessionDownload =
            safeHref.includes('/qa-artifacts/') || safeHref.startsWith('mock://file/');
          if (isSessionDownload) {
            const label = extractNodeText(children) || '下载文件';
            return (
              <button
                type="button"
                onClick={() =>
                  void downloadArtifactFile({
                    url: safeHref,
                    downloadUrl: safeHref,
                    fileName: label.includes('.') ? label : 'download.bin',
                  })
                }
                className="inline-flex items-center gap-1 rounded-md border border-[#BEDAFF] bg-[#EBF2FF] hover:bg-[#DCE8FF] px-2 py-0.5 text-[14px] font-medium text-[#1456F0] transition-colors cursor-pointer mx-0.5"
              >
                <Download className="w-3.5 h-3.5 shrink-0" />
                <span>{children}</span>
              </button>
            );
          }
          return (
            <a
              href={safeHref}
              target="_blank"
              rel="noopener noreferrer nofollow"
              className="inline-flex items-center gap-0.5 text-[#1456F0] underline decoration-[#1456F0]/40 hover:decoration-[#1456F0]"
            >
              <span>{children}</span>
              <ExternalLink className="w-3 h-3 inline shrink-0 opacity-75" />
            </a>
          );
        },
        hr: () => <hr className="my-3 border-[#ECEEF2]" />,
      }),
      [
        allowGenUi,
        autoExpandHtml,
        enableInlineHtml,
        isCompact,
        isThinking,
        trailingOpenVisual,
      ]
    );

    const typographyClass = isThinking
      ? 'text-[14px] leading-[1.7] text-[#646A73]'
      : isCompact
        ? 'text-[14px] leading-[1.7]'
        : 'text-[15px] leading-[1.78] text-[#1F2329]';

    return (
      <div
        className={`${typographyClass} ${
          isStreaming ? 'streaming-markdown' : ''
        } ${className}`}
      >
        <ReactMarkdown
          remarkPlugins={REMARK_PLUGINS}
          rehypePlugins={REHYPE_PLUGINS}
          urlTransform={safeUrlTransform}
          components={components}
        >
          {normalized}
        </ReactMarkdown>
      </div>
    );
  }
);

MarkdownRenderer.displayName = 'MarkdownRenderer';
