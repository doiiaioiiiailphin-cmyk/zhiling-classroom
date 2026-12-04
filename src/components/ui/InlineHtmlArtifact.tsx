import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  Check,
  Code2,
  Copy,
  Download,
  Eye,
  Maximize2,
  ShieldAlert,
} from 'lucide-react';
import { copyTextToClipboard, saveBlobToDevice } from '../../utils/fileDownload';
import { Modal } from './Modal';

export interface InlineHtmlArtifactProps {
  html: string;
  title?: string;
  fileName?: string;
  isStreaming?: boolean;
  defaultExpanded?: boolean;
}

const MAX_INLINE_HTML_BYTES = 512 * 1024;
const MIN_IFRAME_HEIGHT = 120;
const MAX_IFRAME_HEIGHT = 760;

const INTERACTIVE_CSP = [
  "default-src 'none'",
  "script-src 'unsafe-inline'",
  "style-src 'unsafe-inline'",
  "img-src data: blob:",
  "font-src data:",
  "media-src 'none'",
  "connect-src 'none'",
  "frame-src 'none'",
  "child-src 'none'",
  "object-src 'none'",
  "form-action 'none'",
  "base-uri 'none'",
].join('; ');

const META_CSP_OR_REFRESH_RE =
  /<meta\b[^>]*http-equiv\s*=\s*(['"]?)(?:content-security-policy|refresh)\1[^>]*>/gi;
const BASE_TAG_RE = /<base\b[^>]*>/gi;

function buildSandboxedSrcDoc(rawHtml: string, token: string): string {
  const stripped = rawHtml.replace(META_CSP_OR_REFRESH_RE, '').replace(BASE_TAG_RE, '');
  const looksLikeFullDoc = /<(?:!doctype|html|head|body)\b/i.test(stripped);
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${INTERACTIVE_CSP}">`;

  const resizeScript = `<script>
(function(){
  var tok=${JSON.stringify(token)};
  var last=0;
  function send(){
    try{
      var b=document.body;
      if(!b)return;
      var rectH=Math.ceil(b.getBoundingClientRect().height);
      var h=b.scrollHeight>b.clientHeight+1?Math.ceil(b.scrollHeight):rectH;
      if(h>0 && Math.abs(h-last)>=2){
        last=h;
        parent.postMessage({type:'zhiling-html-height',token:tok,height:h},'*');
      }
    }catch(_){}
  }
  if(typeof ResizeObserver!=='undefined' && document.body){
    new ResizeObserver(send).observe(document.body);
  }
  window.addEventListener('load',send);
  setTimeout(send,60);
  setTimeout(send,300);
})();
</script>`;

  const baseStyle = `<style>html,body{margin:0;padding:0;box-sizing:border-box;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}</style>`;
  const autoHeightStyle = `<style data-zhiling-autoheight="1">html,body{height:auto!important;min-height:0!important;}body{display:flow-root;}</style>`;

  if (/<head\b[^>]*>/i.test(stripped)) {
    let doc = stripped.replace(/<head\b[^>]*>/i, (m) => `${m}\n${cspMeta}\n${baseStyle}`);
    if (/<\/body>/i.test(doc)) {
      doc = doc.replace(/<\/body>/i, `${autoHeightStyle}\n${resizeScript}\n</body>`);
    } else {
      doc += `${autoHeightStyle}\n${resizeScript}`;
    }
    return doc;
  }

  if (looksLikeFullDoc) {
    return `<!doctype html><html><head><meta charset="utf-8">${cspMeta}${baseStyle}</head><body>${stripped}${autoHeightStyle}${resizeScript}</body></html>`;
  }

  return `<!doctype html><html><head><meta charset="utf-8">${cspMeta}${baseStyle}</head><body style="padding:14px;background:#ffffff;color:#1F2329;">${stripped}${autoHeightStyle}${resizeScript}</body></html>`;
}

export const InlineHtmlArtifact: React.FC<InlineHtmlArtifactProps> = React.memo(
  ({
    html,
    title = 'HTML 预览',
    fileName = 'interactive_preview.html',
    isStreaming = false,
    defaultExpanded = true,
  }) => {
    const token = useId();
    const byteSize = useMemo(() => new Blob([html]).size, [html]);
    const isOversize = byteSize > MAX_INLINE_HTML_BYTES;

    const [expanded, setExpanded] = useState<boolean>(defaultExpanded);
    const [viewMode, setViewMode] = useState<'preview' | 'source'>(
      isOversize ? 'source' : 'preview'
    );
    const [iframeHeight, setIframeHeight] = useState<number>(320);
    const [copied, setCopied] = useState(false);
    const [fullscreenOpen, setFullscreenOpen] = useState(false);
    const iframeRef = useRef<HTMLIFrameElement | null>(null);

    useEffect(() => {
      if (isOversize && viewMode !== 'source') {
        setViewMode('source');
      }
    }, [isOversize, viewMode]);

    useEffect(() => {
      const handleMessage = (event: MessageEvent) => {
        const data = event.data as { type?: unknown; token?: unknown; height?: unknown } | null;
        if (!data || data.type !== 'zhiling-html-height' || data.token !== token) return;
        if (iframeRef.current && event.source !== iframeRef.current.contentWindow) return;
        const rawHeight = Number(data.height);
        if (!Number.isFinite(rawHeight) || rawHeight <= 0) return;
        const clamped = Math.max(MIN_IFRAME_HEIGHT, Math.min(MAX_IFRAME_HEIGHT, Math.ceil(rawHeight)));
        setIframeHeight((prev) => (Math.abs(prev - clamped) >= 2 ? clamped : prev));
      };
      window.addEventListener('message', handleMessage);
      return () => window.removeEventListener('message', handleMessage);
    }, [token]);

    const srcDoc = useMemo(() => {
      if (isStreaming || isOversize || viewMode === 'source' || !expanded) return '';
      return buildSandboxedSrcDoc(html, token);
    }, [html, token, viewMode, isStreaming, isOversize, expanded]);

    const handleCopy = async () => {
      const ok = await copyTextToClipboard(html);
      if (ok) {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1600);
      }
    };

    const handleDownload = async () => {
      const blob = new Blob([html], { type: 'text/html; charset=utf-8' });
      await saveBlobToDevice(blob, fileName);
    };

    return (
      <>
        <div
          className="my-2.5 rounded-xl border border-[#E5E6EB] bg-white overflow-hidden"
          data-inline-html-card="true"
        >
          {/* 简洁代码块工具条：与 CodeBlockCard 风格一致，默认展示预览，一键切回源码 */}
          <div className="px-3 py-1.5 bg-[#F7F8FA] border-b border-[#ECEEF2] flex items-center justify-between gap-2">
            <span className="text-[13px] font-mono font-medium text-[#4E5969] lowercase">
              html
            </span>

            <div className="flex items-center gap-1.5 shrink-0">
              {!isStreaming && !isOversize && (
                <div className="inline-flex rounded-lg border border-[#DEE0E3] bg-white p-0.5 text-[13px]">
                  <button
                    type="button"
                    onClick={() => {
                      setExpanded(true);
                      setViewMode('preview');
                    }}
                    className={`px-2.5 py-0.5 rounded-md inline-flex items-center gap-1 transition-colors cursor-pointer ${
                      expanded && viewMode === 'preview'
                        ? 'bg-[#EBF2FF] text-[#1456F0] font-medium'
                        : 'text-[#646A73] hover:text-[#1F2329]'
                    }`}
                  >
                    <Eye className="w-3.5 h-3.5" strokeWidth={1.85} />
                    <span>预览</span>
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setExpanded(true);
                      setViewMode('source');
                    }}
                    className={`px-2.5 py-0.5 rounded-md inline-flex items-center gap-1 transition-colors cursor-pointer ${
                      expanded && viewMode === 'source'
                        ? 'bg-[#EBF2FF] text-[#1456F0] font-medium'
                        : 'text-[#646A73] hover:text-[#1F2329]'
                    }`}
                  >
                    <Code2 className="w-3.5 h-3.5" strokeWidth={1.85} />
                    <span>源码</span>
                  </button>
                </div>
              )}

              <button
                type="button"
                onClick={() => void handleCopy()}
                title="复制 HTML 源码"
                className="h-7 px-2 rounded-lg border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[13px] text-[#4E5969] inline-flex items-center gap-1 transition-colors cursor-pointer"
              >
                {copied ? <Check className="w-3.5 h-3.5 text-[#00A854]" /> : <Copy className="w-3.5 h-3.5" />}
                <span>{copied ? '已复制' : '复制'}</span>
              </button>

              <button
                type="button"
                onClick={() => void handleDownload()}
                title="下载为 .html 文件"
                className="h-7 w-7 rounded-lg border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[#4E5969] inline-flex items-center justify-center transition-colors cursor-pointer"
              >
                <Download className="w-3.5 h-3.5" />
              </button>

              {!isStreaming && !isOversize && (
                <button
                  type="button"
                  onClick={() => {
                    setExpanded(true);
                    setFullscreenOpen(true);
                  }}
                  title="全屏预览"
                  className="h-7 w-7 rounded-lg border border-[#DEE0E3] bg-white hover:bg-[#F2F3F5] text-[#4E5969] inline-flex items-center justify-center transition-colors cursor-pointer"
                >
                  <Maximize2 className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          </div>

          {isStreaming ? (
            <div className="p-3 bg-[#F9FAFB] space-y-2">
              <div className="text-[14px] font-medium text-[#1456F0] thinking-shimmer">
                预览生成中...
              </div>
              <pre className="max-h-48 overflow-auto rounded-lg border border-[#ECEEF2] bg-white p-2.5 text-[13px] font-mono text-[#4E5969]">
                <code>{html}</code>
              </pre>
            </div>
          ) : isOversize ? (
            <div className="p-3 space-y-2 bg-[#FFFDF2]">
              <div className="flex items-center gap-2 text-[14px] text-[#B26A00]">
                <ShieldAlert className="w-4 h-4 shrink-0" />
                <span>HTML 体积超出内联渲染限制，已切换为源码视图。</span>
              </div>
              <pre className="max-h-64 overflow-auto rounded-lg border border-[#ECEEF2] bg-white p-3 text-[13px] font-mono text-[#1F2329]">
                <code>{html}</code>
              </pre>
            </div>
          ) : !expanded ? (
            <div className="px-4 py-3 flex items-center justify-end bg-[#F9FAFB]">
              <button
                type="button"
                onClick={() => setExpanded(true)}
                className="px-3.5 py-1.5 rounded-lg bg-[#EBF2FF] hover:bg-[#DCE8FF] border border-[#BEDAFF] text-[14px] font-medium text-[#1456F0] transition-colors cursor-pointer"
              >
                点击展开预览
              </button>
            </div>
          ) : viewMode === 'source' ? (
            <pre className="max-h-96 overflow-auto bg-[#F8F9FA] p-3.5 text-[13px] leading-relaxed font-mono text-[#1F2329]">
              <code>{html}</code>
            </pre>
          ) : (
            <iframe
              ref={iframeRef}
              title={title}
              sandbox="allow-scripts"
              referrerPolicy="no-referrer"
              srcDoc={srcDoc}
              style={{ height: `${iframeHeight}px` }}
              className="w-full border-0 block bg-white"
            />
          )}
        </div>

        <Modal
          open={fullscreenOpen}
          onClose={() => setFullscreenOpen(false)}
          title="HTML 预览"
          widthClass="max-w-5xl"
        >
          <div className="p-3 bg-[#F5F6F7]">
            <iframe
              title={`${title}-fullscreen`}
              sandbox="allow-scripts"
              referrerPolicy="no-referrer"
              srcDoc={fullscreenOpen && !isOversize ? buildSandboxedSrcDoc(html, `${token}-fs`) : ''}
              className="w-full h-[75vh] rounded-lg border border-[#DEE0E3] bg-white"
            />
          </div>
        </Modal>
      </>
    );
  }
);

InlineHtmlArtifact.displayName = 'InlineHtmlArtifact';
export const HtmlCodeBlockCard = InlineHtmlArtifact;
