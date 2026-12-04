import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { GENUI_IFRAME_ICON_SCRIPT } from './iconRegistry';
import { GENUI_IFRAME_DESIGN_CSS } from './tokens';

export interface ChromelessWidgetFrameProps {
  html: string;
  isStreaming?: boolean;
}

const MAX_WIDGET_BYTES = 512 * 1024;
const MIN_WIDGET_HEIGHT = 80;
const MAX_WIDGET_HEIGHT = 760;

const WIDGET_CSP = [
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

function buildChromelessSrcDoc(rawHtml: string, token: string): string {
  const stripped = rawHtml.replace(META_CSP_OR_REFRESH_RE, '').replace(BASE_TAG_RE, '');
  const cspMeta = `<meta http-equiv="Content-Security-Policy" content="${WIDGET_CSP}">`;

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
        parent.postMessage({type:'zhiling-genui-height',token:tok,height:h},'*');
      }
    }catch(_){}
  }
  if(typeof ResizeObserver!=='undefined' && document.body){
    new ResizeObserver(send).observe(document.body);
  }
  window.addEventListener('load',send);
  setTimeout(send,40);
  setTimeout(send,220);
  setTimeout(send,600);
})();
</script>`;

  const headInject = `${cspMeta}\n${GENUI_IFRAME_DESIGN_CSS}\n${GENUI_IFRAME_ICON_SCRIPT}`;
  const autoHeightStyle = `<style data-zhiling-autoheight="1">html,body{height:auto!important;min-height:0!important;}body{display:flow-root;}</style>`;

  if (/<head\b[^>]*>/i.test(stripped)) {
    let doc = stripped.replace(/<head\b[^>]*>/i, (m) => `${m}\n${headInject}`);
    if (/<\/body>/i.test(doc)) {
      doc = doc.replace(/<\/body>/i, `${autoHeightStyle}\n${resizeScript}\n</body>`);
    } else {
      doc += `${autoHeightStyle}\n${resizeScript}`;
    }
    return doc;
  }

  return `<!doctype html><html><head><meta charset="utf-8">${headInject}</head><body>${stripped}${autoHeightStyle}${resizeScript}</body></html>`;
}

/**
 * Chromeless escape-hatch renderer for freeform Generative UI (`genui-html` / `widget`).
 * Security isolation remains identical to strict sandboxing (Opaque Origin, no network,
 * stripped CSP/base), while visual presentation has zero wrapper chrome or status labels.
 */
export const ChromelessWidgetFrame: React.FC<ChromelessWidgetFrameProps> = React.memo(
  ({ html, isStreaming = false }) => {
    const token = useId();
    const iframeRef = useRef<HTMLIFrameElement | null>(null);
    const [height, setHeight] = useState<number>(220);

    const byteSize = useMemo(() => new Blob([html]).size, [html]);
    const isOversize = byteSize > MAX_WIDGET_BYTES;

    useEffect(() => {
      const handleMessage = (event: MessageEvent) => {
        const data = event.data as { type?: unknown; token?: unknown; height?: unknown } | null;
        if (!data || data.type !== 'zhiling-genui-height' || data.token !== token) return;
        if (iframeRef.current && event.source !== iframeRef.current.contentWindow) return;
        const raw = Number(data.height);
        if (!Number.isFinite(raw) || raw <= 0) return;
        const clamped = Math.max(MIN_WIDGET_HEIGHT, Math.min(MAX_WIDGET_HEIGHT, Math.ceil(raw)));
        setHeight((prev) => (Math.abs(prev - clamped) >= 2 ? clamped : prev));
      };
      window.addEventListener('message', handleMessage);
      return () => window.removeEventListener('message', handleMessage);
    }, [token]);

    const srcDoc = useMemo(() => {
      if (isStreaming || isOversize) return '';
      return buildChromelessSrcDoc(html, token);
    }, [html, token, isStreaming, isOversize]);

    if (isStreaming) {
      return (
        <div
          className="my-2.5 h-28 w-full rounded-2xl border border-[#E5E7EB] bg-[#F7F8FA] animate-pulse"
          data-genui-streaming="true"
        />
      );
    }

    if (isOversize) {
      return (
        <div className="my-2.5 rounded-2xl border border-[#E5E7EB] bg-[#F9FAFB] px-4 py-3 text-[14px] text-[#6B7280]">
          交互视图体积过大，无法内联渲染。
        </div>
      );
    }

    return (
      <div className="my-2.5 w-full overflow-hidden bg-transparent" data-genui-widget="true">
        <iframe
          ref={iframeRef}
          title="interactive-widget"
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          srcDoc={srcDoc}
          style={{ height: `${height}px` }}
          className="w-full border-0 block bg-transparent"
        />
      </div>
    );
  }
);

ChromelessWidgetFrame.displayName = 'ChromelessWidgetFrame';
