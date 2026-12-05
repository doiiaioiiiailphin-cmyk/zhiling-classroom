import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import DOMPurify from 'dompurify';
import type { Mermaid } from 'mermaid';
import { GENUI_TOKENS } from './tokens';

export interface GenDiagramProps {
  code: string;
  title?: string;
  isStreaming?: boolean;
}

const MAX_CACHE_ENTRIES = 100;
const svgCache = new Map<string, string>();
let mermaidLoader: Promise<Mermaid> | null = null;
let renderCounter = 0;

function getMermaid(): Promise<Mermaid> {
  if (!mermaidLoader) {
    mermaidLoader = import('mermaid').then((mod) => {
      const mermaid = mod.default;
      mermaid.initialize({
        startOnLoad: false,
        securityLevel: 'strict',
        suppressErrorRendering: true,
        htmlLabels: false,
        theme: 'base',
        flowchart: {
          htmlLabels: false,
          curve: 'basis',
          nodeSpacing: 28,
          rankSpacing: 34,
          padding: 12,
          useMaxWidth: true,
          wrappingWidth: 220,
        },
        sequence: {
          useMaxWidth: true,
          diagramMarginX: 16,
          diagramMarginY: 12,
          boxMargin: 10,
          messageMargin: 32,
        },
        state: {
          dividerMargin: 10,
          sizeUnit: 5,
          padding: 12,
        },
        themeVariables: {
          fontFamily:
            '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
          fontSize: '14px',
          background: 'transparent',
          primaryColor: GENUI_TOKENS.accentSoft,
          primaryTextColor: GENUI_TOKENS.ink,
          primaryBorderColor: '#93C5FD',
          secondaryColor: GENUI_TOKENS.mutedSurface,
          secondaryTextColor: GENUI_TOKENS.ink,
          secondaryBorderColor: '#D1D5DB',
          tertiaryColor: GENUI_TOKENS.subtleSurface,
          tertiaryTextColor: GENUI_TOKENS.secondaryInk,
          tertiaryBorderColor: GENUI_TOKENS.border,
          lineColor: '#64748B',
          textColor: GENUI_TOKENS.ink,
          mainBkg: GENUI_TOKENS.surface,
          nodeBorder: '#CBD5E1',
          clusterBkg: GENUI_TOKENS.subtleSurface,
          clusterBorder: GENUI_TOKENS.border,
          edgeLabelBackground: GENUI_TOKENS.surface,
          actorBkg: GENUI_TOKENS.accentSoft,
          actorBorder: '#93C5FD',
          actorTextColor: GENUI_TOKENS.ink,
          actorLineColor: '#CBD5E1',
          signalColor: '#475569',
          signalTextColor: GENUI_TOKENS.ink,
          noteBkgColor: GENUI_TOKENS.accentSoft,
          noteBorderColor: '#BFDBFE',
          noteTextColor: '#1E3A8A',
          stateBkg: GENUI_TOKENS.accentSoft,
          stateLabelColor: GENUI_TOKENS.ink,
          transitionColor: '#64748B',
          transitionLabelColor: GENUI_TOKENS.secondaryInk,
        },
        themeCSS: [
          '.node rect, .node polygon, .node circle { rx: 10px; ry: 10px; stroke-width: 1.5px; }',
          '.cluster rect { rx: 14px; ry: 14px; stroke-width: 1.2px; }',
          '.edgePath .path { stroke-width: 1.7px; }',
          '.arrowheadPath { fill: #64748B; stroke: #64748B; }',
          '.edgeLabel rect { fill: #FFFFFF; opacity: 1; stroke: none; rx: 4px; ry: 4px; }',
          '.edgeLabel text, .edgeLabel tspan { fill: #4B5563; font-size: 13px; font-weight: 500; }',
          '.label text, .nodeLabel { font-weight: 500; }',
        ].join('\n'),
      });
      return mermaid;
    });
  }
  return mermaidLoader;
}

function normalizeMermaidCode(raw: string): string {
  let cleaned = (raw || '')
    .replace(/^\uFEFF/, '')
    .replace(/\r\n?/g, '\n')
    .trim();

  const fenced = cleaned.match(/^```(?:mermaid)?\s*\n([\s\S]*?)\n```$/i);
  if (fenced) {
    cleaned = fenced[1].trim();
  }

  // htmlLabels: false renders multiline SVG tspans on newlines, whereas raw <br> may leak or misalign.
  cleaned = cleaned.replace(/<br\s*\/?>/gi, '\n');
  return cleaned;
}

function autoQuoteProblematicLabels(code: string): string {
  const skipLineRe = /^\s*(?:%%|style\s+|classDef\s+|linkStyle\s+|click\s+|subgraph\b|class\s+)/i;
  return code
    .split('\n')
    .map((line) => {
      if (skipLineRe.test(line)) return line;
      return line.replace(
        /\b([A-Za-z0-9_-]+)\[(?!["([\\\/])([^\]\n"]+)\]/g,
        (full, id: string, label: string) => {
          if (!/[()：:/“”+→|]/.test(label)) return full;
          return `${id}["${label.replace(/"/g, "'")}"]`;
        }
      );
    })
    .join('\n');
}

function sanitizeMermaidSvg(rawSvg: string): string {
  const purified = DOMPurify.sanitize(rawSvg, {
    USE_PROFILES: { svg: true, svgFilters: true },
    ADD_TAGS: ['style'],
    FORBID_TAGS: [
      'script',
      'iframe',
      'object',
      'embed',
      'foreignObject',
      'link',
      'animate',
      'set',
    ],
    FORBID_ATTR: [
      'onload',
      'onerror',
      'onclick',
      'onmouseover',
      'onmouseenter',
      'onfocus',
      'onblur',
    ],
  });
  if (!purified) return '';

  try {
    const parser = new DOMParser();
    const doc = parser.parseFromString(purified, 'image/svg+xml');
    if (doc.querySelector('parsererror')) {
      return purified;
    }

    doc.querySelectorAll('style').forEach((styleEl) => {
      const cssText = styleEl.textContent || '';
      styleEl.textContent = cssText
        .replace(/@import[^;]*;?/gi, '')
        .replace(/url\(\s*(?!['"]?#)[^)]*\)/gi, 'none');
    });

    doc.querySelectorAll('[href], [xlink\\:href]').forEach((el) => {
      for (const attrName of ['href', 'xlink:href']) {
        const val = el.getAttribute(attrName);
        if (val !== null && !val.trim().startsWith('#')) {
          el.removeAttribute(attrName);
        }
      }
    });

    const svgRoot = doc.documentElement;
    if (svgRoot && svgRoot.nodeName.toLowerCase() === 'svg') {
      const vb = svgRoot
        .getAttribute('viewBox')
        ?.trim()
        .split(/[\s,]+/)
        .map(Number);
      if (vb && vb.length === 4 && Number.isFinite(vb[2]) && vb[2] > 0) {
        const w = vb[2];
        if (w > 720) {
          svgRoot.setAttribute(
            'style',
            `min-width: ${Math.min(Math.round(w * 0.72), 900)}px; max-width: ${Math.round(w)}px; width: 100%; height: auto;`
          );
        } else {
          svgRoot.setAttribute(
            'style',
            `max-width: ${Math.round(w)}px; width: 100%; height: auto;`
          );
        }
      }
      return new XMLSerializer().serializeToString(svgRoot);
    }
  } catch {
    // Fall back to DOMPurify output if XML serialization fails
  }

  return purified;
}

function setCachedSvg(key: string, svg: string): void {
  if (svgCache.has(key)) {
    svgCache.delete(key);
  }
  svgCache.set(key, svg);
  if (svgCache.size > MAX_CACHE_ENTRIES) {
    const oldestKey = svgCache.keys().next().value;
    if (oldestKey !== undefined) {
      svgCache.delete(oldestKey);
    }
  }
}

async function renderDiagramWithRetry(renderId: string, source: string): Promise<string> {
  const mermaid = await getMermaid();
  const tryRender = async (id: string, text: string): Promise<string> => {
    try {
      const res = await mermaid.render(id, text);
      return res.svg;
    } finally {
      document.getElementById(`d${id}`)?.remove();
    }
  };

  try {
    return await tryRender(renderId, source);
  } catch (firstErr) {
    const repaired = autoQuoteProblematicLabels(source);
    if (repaired !== source) {
      return await tryRender(`${renderId}-r`, repaired);
    }
    throw firstErr;
  }
}

export const GenDiagram: React.FC<GenDiagramProps> = React.memo(
  ({ code, title, isStreaming = false }) => {
    const instanceId = useId().replace(/[^a-zA-Z0-9_-]/g, '');
    const normalizedCode = useMemo(() => normalizeMermaidCode(code), [code]);
    const cachedSvg = normalizedCode ? svgCache.get(normalizedCode) : undefined;

    const [renderedSvg, setRenderedSvg] = useState<string>(() => cachedSvg ?? '');
    const [renderFailed, setRenderFailed] = useState<boolean>(false);
    const activeSvgRef = useRef<string>(cachedSvg ?? '');

    useEffect(() => {
      if (isStreaming) return;

      if (!normalizedCode) {
        activeSvgRef.current = '';
        setRenderedSvg('');
        setRenderFailed(false);
        return;
      }

      const hit = svgCache.get(normalizedCode);
      if (hit) {
        activeSvgRef.current = hit;
        setRenderedSvg(hit);
        setRenderFailed(false);
        return;
      }

      let cancelled = false;
      renderCounter += 1;
      const renderId = `mermaid-${instanceId || 'diagram'}-${renderCounter}`;

      void (async () => {
        try {
          const rawSvg = await renderDiagramWithRetry(renderId, normalizedCode);
          if (cancelled) return;
          const safeSvg = sanitizeMermaidSvg(rawSvg);
          if (!safeSvg) {
            setRenderFailed(true);
            return;
          }
          setCachedSvg(normalizedCode, safeSvg);
          activeSvgRef.current = safeSvg;
          setRenderedSvg(safeSvg);
          setRenderFailed(false);
        } catch {
          if (cancelled) return;
          if (!activeSvgRef.current) {
            setRenderedSvg('');
          }
          setRenderFailed(true);
        }
      })();

      return () => {
        cancelled = true;
      };
    }, [instanceId, isStreaming, normalizedCode]);

    if (isStreaming) {
      return (
        <div
          className="my-2.5 h-28 w-full rounded-2xl border border-[#E5E7EB] bg-[#F7F8FA] animate-pulse"
          data-genui-diagram-streaming="true"
        />
      );
    }

    if (renderFailed && !renderedSvg) {
      return (
        <pre className="my-2 overflow-x-auto rounded-xl border border-[#E5E7EB] bg-[#F7F8FA] p-3 text-[13px] font-mono text-[#374151]">
          <code>{normalizedCode || code}</code>
        </pre>
      );
    }

    if (!renderedSvg) {
      return (
        <div
          className="my-2.5 h-24 w-full rounded-2xl border border-[#E5E7EB] bg-[#F7F8FA] animate-pulse"
          data-genui-diagram-loading="true"
        />
      );
    }

    return (
      <div className="my-3 w-full min-w-0 bg-transparent" data-genui-diagram="true">
        {title && (
          <div className="text-[14px] font-medium text-[#374151] mb-2.5">{title}</div>
        )}
        <div
          className="w-full overflow-x-auto [&_svg]:mx-auto [&_svg]:block [&_svg]:h-auto select-none"
          dangerouslySetInnerHTML={{ __html: renderedSvg }}
        />
      </div>
    );
  }
);

GenDiagram.displayName = 'GenDiagram';
