import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';

export interface QuickSegmentItem {
  segmentId: string;
  orderIndex: number;
  topicTitle: string;
  previewText: string;
  firstTimestampText?: string;
  firstChunkIndex: number;
  hasBookmark: boolean;
}

interface SegmentQuickScrollbarProps {
  items: QuickSegmentItem[];
  activeSegmentId: string | null;
  hidden?: boolean;
  onJumpToSegment: (item: QuickSegmentItem) => void;
}

export const SegmentQuickScrollbar: React.FC<SegmentQuickScrollbarProps> = React.memo(
  ({ items, activeSegmentId, hidden = false, onJumpToSegment }) => {
    const containerRef = useRef<HTMLDivElement | null>(null);
    const railRef = useRef<HTMLDivElement | null>(null);
    const popoverRef = useRef<HTMLDivElement | null>(null);
    const rowRefs = useRef<Array<HTMLButtonElement | null>>([]);
    const isDraggingRef = useRef(false);
    const lastScrubbedIdRef = useRef<string | null>(null);

    const [hoveredIndex, setHoveredIndex] = useState<number | null>(null);
    const [isDragging, setIsDragging] = useState(false);
    const [popoverTopPx, setPopoverTopPx] = useState<number | null>(null);

    const activeIndexRaw = activeSegmentId
      ? items.findIndex((it) => it.segmentId === activeSegmentId)
      : 0;
    const activeIndex = activeIndexRaw >= 0 ? activeIndexRaw : 0;
    const focusIndex = hoveredIndex !== null ? hoveredIndex : activeIndex;

    const resolveIndexFromClientY = useCallback(
      (clientY: number): number => {
        if (items.length <= 1) return 0;
        let bestIdx = 0;
        let bestDist = Number.POSITIVE_INFINITY;
        for (let i = 0; i < items.length; i += 1) {
          const btn = rowRefs.current[i];
          if (!btn) continue;
          const rect = btn.getBoundingClientRect();
          const mid = rect.top + rect.height / 2;
          const dist = Math.abs(clientY - mid);
          if (dist < bestDist) {
            bestDist = dist;
            bestIdx = i;
          }
        }
        return bestIdx;
      },
      [items.length]
    );

    const updatePopoverPosition = useCallback((idx: number | null) => {
      if (idx === null) {
        setPopoverTopPx(null);
        return;
      }
      const wrapperEl = containerRef.current;
      const btnEl = rowRefs.current[idx];
      if (!wrapperEl || !btnEl) return;
      const wrapperRect = wrapperEl.getBoundingClientRect();
      const btnRect = btnEl.getBoundingClientRect();
      const popH = popoverRef.current?.offsetHeight || 72;
      const centerRelative = btnRect.top - wrapperRect.top + btnRect.height / 2;
      const rawTop = centerRelative - popH / 2;
      const maxTop = Math.max(8, wrapperRect.height - popH - 8);
      setPopoverTopPx(Math.max(8, Math.min(maxTop, rawTop)));
    }, []);

    useLayoutEffect(() => {
      if (hoveredIndex !== null) {
        updatePopoverPosition(hoveredIndex);
      } else {
        setPopoverTopPx(null);
      }
    }, [hoveredIndex, items.length, updatePopoverPosition]);

    useEffect(() => {
      if (hoveredIndex !== null && hoveredIndex >= items.length) {
        setHoveredIndex(null);
      }
    }, [hoveredIndex, items.length]);

    const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      e.preventDefault();
      e.stopPropagation();
      isDraggingRef.current = true;
      setIsDragging(true);
      try {
        e.currentTarget.setPointerCapture(e.pointerId);
      } catch {
        // Ignore if pointer capture is unavailable
      }
      const idx = resolveIndexFromClientY(e.clientY);
      setHoveredIndex(idx);
      const item = items[idx];
      if (item) {
        lastScrubbedIdRef.current = item.segmentId;
        onJumpToSegment(item);
      }
    };

    const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
      const idx = resolveIndexFromClientY(e.clientY);
      setHoveredIndex(idx);
      if (isDraggingRef.current) {
        const item = items[idx];
        if (item && lastScrubbedIdRef.current !== item.segmentId) {
          lastScrubbedIdRef.current = item.segmentId;
          onJumpToSegment(item);
        }
      }
    };

    const endDrag = (e?: React.PointerEvent<HTMLDivElement>, clearHover = false) => {
      if (e && isDraggingRef.current) {
        try {
          if (e.currentTarget.hasPointerCapture(e.pointerId)) {
            e.currentTarget.releasePointerCapture(e.pointerId);
          }
        } catch {
          // Ignore
        }
      }
      isDraggingRef.current = false;
      lastScrubbedIdRef.current = null;
      setIsDragging(false);
      if (clearHover) {
        setHoveredIndex(null);
      }
    };

    if (hidden || items.length === 0) return null;

    const previewItem =
      hoveredIndex !== null ? items[Math.max(0, Math.min(items.length - 1, hoveredIndex))] : null;

    return (
      <div
        ref={containerRef}
        data-segment-quick-scrollbar="true"
        className="pointer-events-none absolute inset-y-2 right-1.5 z-20 flex items-center justify-end select-none"
      >
        {/* 左侧悬浮摘要卡片（对齐当前悬停/拖动横杠，展示知识点名称与首句摘要） */}
        {previewItem && (
          <div
            ref={popoverRef}
            data-segment-quick-popover="true"
            style={{
              top: popoverTopPx !== null ? `${popoverTopPx}px` : '50%',
              transform: popoverTopPx !== null ? undefined : 'translateY(-50%)',
            }}
            className="pointer-events-none absolute right-9 w-[240px] sm:w-[296px] max-w-[calc(100vw-68px)] rounded-2xl border border-[#E5E6EB] bg-white/98 backdrop-blur-sm px-4 py-3 shadow-[0_10px_28px_rgba(31,35,41,0.12)] transition-[top] duration-75 ease-out"
          >
            <div className="flex items-center justify-between gap-2 min-w-0">
              <div className="text-[14px] font-semibold text-[#1F2329] truncate">
                {previewItem.topicTitle || `第 ${previewItem.orderIndex} 段`}
              </div>
              {previewItem.firstTimestampText && (
                <span className="text-[13px] font-mono text-[#86909C] tabular-nums shrink-0">
                  {previewItem.firstTimestampText}
                </span>
              )}
            </div>
            {previewItem.previewText && (
              <p className="mt-1 text-[13px] leading-relaxed text-[#646A73] line-clamp-2">
                {previewItem.previewText}
              </p>
            )}
          </div>
        )}

        {/* 右侧竖向横杠导航轨：距离焦点的远近形成丝滑波浪宽度变化 */}
        <div
          ref={railRef}
          role="navigation"
          aria-label="知识点快速跳转"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={(e) => endDrag(e, e.pointerType !== 'mouse')}
          onPointerCancel={(e) => endDrag(e, true)}
          onPointerLeave={() => {
            if (!isDraggingRef.current) {
              setHoveredIndex(null);
            }
          }}
          className="pointer-events-auto max-h-[82%] overflow-y-auto no-scrollbar py-2 pl-4 pr-1 flex flex-col items-end touch-none cursor-pointer"
        >
          {items.map((item, idx) => {
            const dist = Math.abs(idx - focusIndex);
            const isHovered = hoveredIndex === idx;
            const isActive = idx === activeIndex;

            const widthPx = dist === 0 ? 20 : dist === 1 ? 14 : dist === 2 ? 10 : 8;
            const heightPx = dist === 0 ? 2.5 : 2;
            const barColor =
              isHovered || (dist === 0 && (isDragging || isActive))
                ? '#1456F0'
                : dist === 1
                  ? '#86909C'
                  : dist === 2
                    ? '#BFC4CC'
                    : item.hasBookmark
                      ? '#93B4F7'
                      : '#D6D9DE';

            return (
              <button
                key={item.segmentId}
                ref={(el) => {
                  rowRefs.current[idx] = el;
                }}
                type="button"
                aria-label={`跳转到知识点：${item.topicTitle}`}
                data-quick-dash-index={idx}
                onClick={(e) => {
                  e.stopPropagation();
                  onJumpToSegment(item);
                }}
                className="w-7 py-[5px] flex items-center justify-end cursor-pointer focus:outline-none"
              >
                <span
                  style={{
                    width: `${widthPx}px`,
                    height: `${heightPx}px`,
                    backgroundColor: barColor,
                  }}
                  className="block rounded-full transition-[width,height,background-color] duration-150 ease-out"
                />
              </button>
            );
          })}
        </div>
      </div>
    );
  }
);

SegmentQuickScrollbar.displayName = 'SegmentQuickScrollbar';
