import React, { useMemo, useRef, useState } from 'react';
import * as RadixCheckbox from '@radix-ui/react-checkbox';
import * as RadixSelect from '@radix-ui/react-select';
import * as RadixSlider from '@radix-ui/react-slider';
import * as RadixSwitch from '@radix-ui/react-switch';
import * as RadixTabs from '@radix-ui/react-tabs';
import DOMPurify from 'dompurify';
import katex from 'katex';
import { Calendar, Check, ChevronDown, ChevronLeft, ChevronRight } from 'lucide-react';
import { CustomSvg } from './CustomSvg';
import { interpolateString, type GenUiScalar, type GenUiStateMap } from './expression';
import { GenChart } from './GenChart';
import { GenDiagram } from './GenDiagram';
import { GenIcon } from './iconRegistry';
import type { GenUiAction, GenUiNode } from './schema';

export interface GenUiRenderContext {
  instanceId: string;
  state: GenUiStateMap;
  setStateValue: (key: string, value: GenUiScalar) => void;
  dispatchAction: (action?: GenUiAction) => void;
  onImageClick?: (info: { url: string; alt: string; fileName: string }) => void;
}

const GAP_CLASS: Record<'sm' | 'md' | 'lg', string> = {
  sm: 'gap-2.5',
  md: 'gap-4',
  lg: 'gap-6',
};

const PADDING_CLASS: Record<'sm' | 'md' | 'lg', string> = {
  sm: 'p-4',
  md: 'p-5',
  lg: 'p-6',
};

const ALIGN_CLASS: Record<'start' | 'center' | 'end' | 'stretch', string> = {
  start: 'items-start',
  center: 'items-center',
  end: 'items-end',
  stretch: 'items-stretch',
};

const JUSTIFY_CLASS: Record<'start' | 'center' | 'end' | 'between', string> = {
  start: 'justify-start',
  center: 'justify-center',
  end: 'justify-end',
  between: 'justify-between',
};

const TEXT_ALIGN_CLASS: Record<'left' | 'center' | 'right', string> = {
  left: 'text-left',
  center: 'text-center',
  right: 'text-right',
};

const GRID_COL_CLASS: Record<number, string> = {
  1: 'grid-cols-1',
  2: 'grid-cols-1 sm:grid-cols-2',
  3: 'grid-cols-1 sm:grid-cols-3',
  4: 'grid-cols-2 sm:grid-cols-4',
  5: 'grid-cols-2 sm:grid-cols-5',
};

function isSafeMediaSrc(raw: string): boolean {
  const trimmed = (raw || '').trim();
  return (
    trimmed.startsWith('/api/v1/sessions/') ||
    trimmed.startsWith('blob:') ||
    /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,/i.test(trimmed)
  );
}

const GenDatePickerField: React.FC<{
  label?: string;
  placeholder?: string;
  value: string;
  onChange: (next: string) => void;
}> = ({ label, placeholder = '选择日期', value, onChange }) => {
  const nativeInputRef = useRef<HTMLInputElement | null>(null);

  const openPicker = () => {
    const el = nativeInputRef.current;
    if (!el) return;
    if (typeof (el as HTMLInputElement & { showPicker?: () => void }).showPicker === 'function') {
      try {
        (el as HTMLInputElement & { showPicker: () => void }).showPicker();
        return;
      } catch {
        // Fallback to focus/click below
      }
    }
    el.focus();
    el.click();
  };

  return (
    <div className="space-y-2">
      {label && <div className="text-[14px] font-medium text-[#374151]">{label}</div>}
      <div className="relative">
        <button
          type="button"
          onClick={openPicker}
          className="h-11 w-full rounded-full border border-[#E5E7EB] bg-white hover:border-[#D1D5DB] focus:outline-none focus:border-[#3B82F6] focus:ring-2 focus:ring-[#3B82F6]/15 px-4 flex items-center justify-between gap-2 text-[14px] transition-colors cursor-pointer"
        >
          <span className="inline-flex items-center gap-2.5 min-w-0">
            <Calendar className="w-4 h-4 text-[#6B7280] shrink-0" strokeWidth={1.8} />
            <span className={value ? 'text-[#111827] truncate' : 'text-[#9CA3AF] truncate'}>
              {value || placeholder}
            </span>
          </span>
          <ChevronDown className="w-4 h-4 text-[#6B7280] shrink-0" strokeWidth={1.9} />
        </button>
        <input
          ref={nativeInputRef}
          type="date"
          value={value}
          onChange={(e) => onChange(e.target.value)}
          tabIndex={-1}
          aria-hidden="true"
          className="sr-only"
        />
      </div>
    </div>
  );
};

const GenCarousel: React.FC<{
  items: Array<{ title?: string; subtitle?: string; children?: GenUiNode[] }>;
  ctx: GenUiRenderContext;
}> = ({ items, ctx }) => {
  const [index, setIndex] = useState(0);
  if (!items || items.length === 0) return null;
  const safeIndex = Math.max(0, Math.min(items.length - 1, index));
  const current = items[safeIndex];

  return (
    <div className="space-y-3">
      <div className="rounded-2xl border border-[#E5E7EB] bg-white p-5 space-y-3">
        {(current.title || current.subtitle) && (
          <div className="flex items-start justify-between gap-3">
            <div className="min-w-0">
              {current.title && (
                <div className="text-[15px] font-semibold text-[#111827]">
                  {interpolateString(current.title, ctx.state)}
                </div>
              )}
              {current.subtitle && (
                <div className="text-[14px] text-[#6B7280] mt-0.5">
                  {interpolateString(current.subtitle, ctx.state)}
                </div>
              )}
            </div>
            <span className="text-[13px] font-medium text-[#6B7280] tabular-nums shrink-0">
              {safeIndex + 1} / {items.length}
            </span>
          </div>
        )}
        {current.children && current.children.length > 0 && (
          <div className="space-y-3">
            {current.children.map((child, idx) => (
              <GenUiNodeView key={idx} node={child} ctx={ctx} />
            ))}
          </div>
        )}
      </div>

      {items.length > 1 && (
        <div className="flex items-center justify-between px-1">
          <div className="flex items-center gap-1.5">
            {items.map((_, i) => (
              <button
                key={i}
                type="button"
                aria-label={`切换到第 ${i + 1} 项`}
                onClick={() => setIndex(i)}
                className={`h-2 rounded-full transition-all cursor-pointer ${
                  i === safeIndex ? 'w-5 bg-[#3B82F6]' : 'w-2 bg-[#D1D5DB] hover:bg-[#9CA3AF]'
                }`}
              />
            ))}
          </div>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              aria-label="上一项"
              onClick={() => setIndex((prev) => (prev - 1 + items.length) % items.length)}
              className="w-8 h-8 rounded-full border border-[#E5E7EB] bg-white hover:bg-[#F3F4F6] text-[#374151] flex items-center justify-center transition-colors cursor-pointer"
            >
              <ChevronLeft className="w-4 h-4" strokeWidth={1.9} />
            </button>
            <button
              type="button"
              aria-label="下一项"
              onClick={() => setIndex((prev) => (prev + 1) % items.length)}
              className="w-8 h-8 rounded-full border border-[#E5E7EB] bg-white hover:bg-[#F3F4F6] text-[#374151] flex items-center justify-center transition-colors cursor-pointer"
            >
              <ChevronRight className="w-4 h-4" strokeWidth={1.9} />
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export const GenUiNodeView: React.FC<{ node: GenUiNode; ctx: GenUiRenderContext }> = React.memo(
  ({ node, ctx }) => {
    const { state, setStateValue, dispatchAction, onImageClick } = ctx;

    const katexHtml = useMemo(() => {
      if (node.type !== 'math') return '';
      const raw = interpolateString(node.latex, state);
      const rendered = katex.renderToString(raw, {
        displayMode: Boolean(node.display),
        throwOnError: false,
        strict: false,
      });
      return DOMPurify.sanitize(rendered);
    }, [node, state]);

    switch (node.type) {
      case 'card':
        return (
          <div
            className={`rounded-2xl border border-[#E5E7EB] bg-white ${PADDING_CLASS[node.padding ?? 'md']} space-y-4`}
          >
            {node.children.map((child, idx) => (
              <GenUiNodeView key={idx} node={child} ctx={ctx} />
            ))}
          </div>
        );

      case 'stack': {
        const isRow = node.direction === 'horizontal';
        return (
          <div
            className={`flex ${isRow ? 'flex-row' : 'flex-col'} ${GAP_CLASS[node.gap ?? 'md']} ${
              ALIGN_CLASS[node.align ?? (isRow ? 'center' : 'stretch')]
            } ${JUSTIFY_CLASS[node.justify ?? 'start']} ${node.wrap ? 'flex-wrap' : ''}`}
          >
            {node.children.map((child, idx) => (
              <GenUiNodeView key={idx} node={child} ctx={ctx} />
            ))}
          </div>
        );
      }

      case 'grid':
        return (
          <div
            className={`grid ${GRID_COL_CLASS[node.columns ?? 2]} ${GAP_CLASS[node.gap ?? 'md']}`}
          >
            {node.children.map((child, idx) => (
              <GenUiNodeView key={idx} node={child} ctx={ctx} />
            ))}
          </div>
        );

      case 'divider':
        return <hr className="border-0 h-px bg-[#EFEFEF] my-1" />;

      case 'tabs': {
        const defaultTab = node.defaultValue || node.items[0]?.value || 'tab-0';
        const activeTab = node.bind ? String(state[node.bind] ?? defaultTab) : undefined;
        return (
          <RadixTabs.Root
            value={activeTab}
            defaultValue={activeTab === undefined ? defaultTab : undefined}
            onValueChange={(val) => {
              if (node.bind) setStateValue(node.bind, val);
            }}
            className="space-y-3"
          >
            <RadixTabs.List className="inline-flex items-center gap-1 flex-wrap">
              {node.items.map((item) => (
                <RadixTabs.Trigger
                  key={item.value}
                  value={item.value}
                  className="h-9 px-4 rounded-full text-[14px] font-medium text-[#6B7280] hover:text-[#111827] data-[state=active]:bg-[#EFF6FF] data-[state=active]:text-[#2563EB] transition-colors cursor-pointer focus:outline-none"
                >
                  {interpolateString(item.label, state)}
                </RadixTabs.Trigger>
              ))}
            </RadixTabs.List>
            {node.items.map((item) => (
              <RadixTabs.Content key={item.value} value={item.value} className="space-y-3 focus:outline-none">
                {item.children.map((child, idx) => (
                  <GenUiNodeView key={idx} node={child} ctx={ctx} />
                ))}
              </RadixTabs.Content>
            ))}
          </RadixTabs.Root>
        );
      }

      case 'carousel':
        return <GenCarousel items={node.items} ctx={ctx} />;

      case 'heading': {
        const text = interpolateString(node.text, state);
        if (node.level === 1) {
          return <h3 className="text-[18px] font-semibold text-[#111827] leading-snug m-0">{text}</h3>;
        }
        if (node.level === 3) {
          return <h5 className="text-[14px] font-semibold text-[#111827] leading-snug m-0">{text}</h5>;
        }
        return <h4 className="text-[16px] font-semibold text-[#111827] leading-snug m-0">{text}</h4>;
      }

      case 'text': {
        const sizeCls =
          node.size === 'lg' ? 'text-[16px]' : node.size === 'sm' ? 'text-[14px]' : 'text-[15px]';
        const weightCls =
          node.weight === 'semibold'
            ? 'font-semibold'
            : node.weight === 'medium'
              ? 'font-medium'
              : 'font-normal';
        const toneCls =
          node.tone === 'muted'
            ? 'text-[#6B7280]'
            : node.tone === 'accent'
              ? 'text-[#2563EB]'
              : 'text-[#111827]';
        return (
          <p className={`${sizeCls} ${weightCls} ${toneCls} leading-relaxed m-0`}>
            {interpolateString(node.text, state)}
          </p>
        );
      }

      case 'metric': {
        const valText = interpolateString(String(node.value), state);
        const unitText = node.unit ? interpolateString(node.unit, state) : '';
        const labelText = node.label ? interpolateString(node.label, state) : '';
        return (
          <div className={node.align === 'center' ? 'text-center' : 'text-left'}>
            {labelText && <div className="text-[14px] text-[#6B7280] mb-1">{labelText}</div>}
            <div className="text-[36px] sm:text-[42px] font-bold tracking-tight text-[#111827] leading-none tabular-nums">
              {valText}
            </div>
            {unitText && <div className="text-[14px] text-[#6B7280] mt-1.5">{unitText}</div>}
          </div>
        );
      }

      case 'badge': {
        const toneCls =
          node.tone === 'blue'
            ? 'bg-[#EFF6FF] text-[#2563EB] border-[#DBEAFE]'
            : node.tone === 'green'
              ? 'bg-[#ECFDF5] text-[#059669] border-[#D1FAE5]'
              : node.tone === 'amber'
                ? 'bg-[#FFFBEB] text-[#D97706] border-[#FDE68A]'
                : 'bg-[#F3F4F6] text-[#374151] border-[#E5E7EB]';
        return (
          <span
            className={`inline-flex items-center px-3 py-1 rounded-full border text-[13px] font-medium ${toneCls}`}
          >
            {interpolateString(node.text, state)}
          </span>
        );
      }

      case 'callout': {
        const isBlue = node.tone === 'blue';
        return (
          <div
            className={`rounded-2xl border px-4 py-3 flex items-start gap-3 ${
              isBlue ? 'border-[#DBEAFE] bg-[#EFF6FF]/70' : 'border-[#E5E7EB] bg-[#F9FAFB]'
            }`}
          >
            <GenIcon
              name={node.icon || 'lightbulb'}
              size={18}
              className={isBlue ? 'text-[#2563EB] mt-0.5' : 'text-[#4B5563] mt-0.5'}
            />
            <div className="min-w-0 space-y-0.5">
              {node.title && (
                <div className="text-[14px] font-semibold text-[#111827]">
                  {interpolateString(node.title, state)}
                </div>
              )}
              <div className="text-[14px] text-[#374151] leading-relaxed">
                {interpolateString(node.text, state)}
              </div>
            </div>
          </div>
        );
      }

      case 'icon':
        return (
          <div className="inline-flex flex-col items-center gap-1.5 text-[#111827]">
            <GenIcon name={node.name} size={node.size ?? 22} />
            {node.label && (
              <span className="text-[14px] text-[#6B7280]">{interpolateString(node.label, state)}</span>
            )}
          </div>
        );

      case 'icon-grid': {
        const colsCls =
          node.columns === 3
            ? 'grid-cols-3'
            : node.columns === 4
              ? 'grid-cols-2 sm:grid-cols-4'
              : 'grid-cols-3 sm:grid-cols-5';
        return (
          <div className={`grid ${colsCls} gap-x-4 gap-y-5 py-2`}>
            {node.items.map((item, idx) => (
              <div key={idx} className="flex flex-col items-center text-center gap-1.5 min-w-0">
                <GenIcon name={item.name} size={22} strokeWidth={1.75} className="text-[#111827]" />
                {item.label && (
                  <span className="text-[13px] text-[#6B7280] truncate max-w-full">
                    {interpolateString(item.label, state)}
                  </span>
                )}
              </div>
            ))}
          </div>
        );
      }

      case 'table':
        return (
          <div className="overflow-x-auto rounded-2xl border border-[#E5E7EB] bg-white">
            <table className="w-full border-collapse text-[14px]">
              <thead>
                <tr className="border-b border-[#E5E7EB] bg-[#F9FAFB]">
                  {node.columns.map((col) => (
                    <th
                      key={col.key}
                      className={`px-4 py-2.5 font-medium text-[#374151] ${
                        TEXT_ALIGN_CLASS[col.align ?? 'left']
                      }`}
                    >
                      {col.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {node.rows.map((row, rIdx) => (
                  <tr key={rIdx} className="border-b border-[#F3F4F6] last:border-b-0">
                    {node.columns.map((col) => (
                      <td
                        key={col.key}
                        className={`px-4 py-2.5 text-[#111827] ${
                          TEXT_ALIGN_CLASS[col.align ?? 'left']
                        }`}
                      >
                        {String(row[col.key] ?? '')}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );

      case 'image': {
        if (!isSafeMediaSrc(node.src)) return null;
        const altText = node.alt ? interpolateString(node.alt, state) : '可视化图片';
        return (
          <figure className="m-0 space-y-1.5">
            <button
              type="button"
              onClick={() =>
                onImageClick?.({ url: node.src, alt: altText, fileName: `${altText}.png` })
              }
              className="block w-full overflow-hidden rounded-2xl border border-[#E5E7EB] bg-white cursor-pointer focus:outline-none"
            >
              <img
                src={node.src}
                alt={altText}
                style={{ maxHeight: node.maxHeight ?? 320 }}
                className="w-auto max-w-full mx-auto object-contain block"
              />
            </button>
            {node.caption && (
              <figcaption className="text-[14px] text-[#6B7280] text-center">
                {interpolateString(node.caption, state)}
              </figcaption>
            )}
          </figure>
        );
      }

      case 'math':
        return (
          <div
            className={node.display ? 'py-1 overflow-x-auto text-center' : 'inline-block align-middle'}
            dangerouslySetInnerHTML={{ __html: katexHtml }}
          />
        );

      case 'button': {
        const variantCls =
          node.variant === 'accent'
            ? 'bg-[#3B82F6] hover:bg-[#2563EB] text-white border-transparent'
            : node.variant === 'secondary'
              ? 'bg-white hover:bg-[#F9FAFB] text-[#111827] border-[#E5E7EB]'
              : node.variant === 'ghost'
                ? 'bg-transparent hover:bg-[#F3F4F6] text-[#111827] border-transparent'
                : 'bg-[#111827] hover:bg-[#1F2937] text-white border-transparent';
        return (
          <button
            type="button"
            onClick={() => dispatchAction(node.action)}
            className={`h-10 px-5 rounded-full border text-[14px] font-medium inline-flex items-center justify-center gap-2 transition-colors active:scale-[0.98] cursor-pointer ${variantCls}`}
          >
            {node.icon && <GenIcon name={node.icon} size={16} />}
            <span>{interpolateString(node.label, state)}</span>
          </button>
        );
      }

      case 'input': {
        const val = String(state[node.bind] ?? '');
        return (
          <div className="space-y-2">
            {node.label && (
              <label className="block text-[14px] font-medium text-[#374151]">
                {interpolateString(node.label, state)}
              </label>
            )}
            <input
              type={node.inputType === 'number' ? 'number' : 'text'}
              value={val}
              placeholder={node.placeholder || '请输入内容...'}
              onChange={(e) => {
                if (node.inputType === 'number') {
                  const n = Number(e.target.value);
                  setStateValue(node.bind, Number.isFinite(n) ? n : 0);
                } else {
                  setStateValue(node.bind, e.target.value);
                }
              }}
              className="h-11 w-full rounded-full border border-[#E5E7EB] bg-white px-4 text-[14px] text-[#111827] placeholder-[#9CA3AF] focus:outline-none focus:border-[#3B82F6] focus:ring-2 focus:ring-[#3B82F6]/15 transition-colors"
            />
          </div>
        );
      }

      case 'segmented': {
        const current = String(state[node.bind] ?? node.options[0]?.value ?? '');
        return (
          <div className="space-y-2">
            {node.label && (
              <div className="text-[14px] font-medium text-[#374151]">
                {interpolateString(node.label, state)}
              </div>
            )}
            <div className="inline-flex items-center gap-1 flex-wrap">
              {node.options.map((opt) => {
                const active = opt.value === current;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    onClick={() => setStateValue(node.bind, opt.value)}
                    className={`h-9 px-4 rounded-full text-[14px] transition-colors cursor-pointer ${
                      active
                        ? 'bg-[#EFF6FF] text-[#2563EB] font-medium border border-[#DBEAFE]'
                        : 'text-[#6B7280] hover:text-[#111827] hover:bg-[#F3F4F6]/60 border border-transparent'
                    }`}
                  >
                    {interpolateString(opt.label, state)}
                  </button>
                );
              })}
            </div>
          </div>
        );
      }

      case 'slider': {
        const min = node.min ?? 0;
        const max = node.max ?? 100;
        const step = node.step ?? 1;
        const rawNum = Number(state[node.bind] ?? min);
        const current = Number.isFinite(rawNum) ? Math.min(max, Math.max(min, rawNum)) : min;
        const showVal = node.showValue !== false;
        const unit = node.unit ?? '';
        const label = node.label ? interpolateString(node.label, state) : '';
        return (
          <div className="space-y-2.5">
            {(label || showVal) && (
              <div className="text-[14px] font-medium text-[#374151] tabular-nums">
                {label}
                {label && showVal ? ' · ' : ''}
                {showVal ? `${current}${unit}` : ''}
              </div>
            )}
            <RadixSlider.Root
              min={min}
              max={max}
              step={step}
              value={[current]}
              onValueChange={([v]) => {
                if (typeof v === 'number') setStateValue(node.bind, v);
              }}
              className="relative flex items-center select-none touch-none w-full h-5 cursor-pointer"
            >
              <RadixSlider.Track className="relative grow rounded-full h-3.5 bg-[#F3F4F6] overflow-hidden">
                <RadixSlider.Range className="absolute h-full bg-[#4B9BFF]/85 rounded-full" />
              </RadixSlider.Track>
              <RadixSlider.Thumb
                aria-label={label || node.bind}
                className="flex items-center justify-center w-5 h-5 rounded-full bg-white border border-[#D1D5DB] shadow-[0_1px_4px_rgba(17,24,39,0.18)] focus:outline-none focus:ring-2 focus:ring-[#3B82F6]/35 cursor-grab active:cursor-grabbing"
              >
                <span className="w-2 h-2 rounded-full bg-[#3B82F6]" />
              </RadixSlider.Thumb>
            </RadixSlider.Root>
          </div>
        );
      }

      case 'checkbox': {
        const checked = Boolean(state[node.bind]);
        const id = `${ctx.instanceId}-cb-${node.bind}`;
        return (
          <div className="relative flex items-center gap-2.5">
            <RadixCheckbox.Root
              id={id}
              checked={checked}
              onCheckedChange={(next) => setStateValue(node.bind, Boolean(next))}
              className="w-5 h-5 rounded-full border border-[#D1D5DB] bg-white data-[state=checked]:bg-[#3B82F6] data-[state=checked]:border-[#3B82F6] flex items-center justify-center text-white transition-colors cursor-pointer focus:outline-none focus:ring-2 focus:ring-[#3B82F6]/30 shrink-0"
            >
              <RadixCheckbox.Indicator>
                <Check className="w-3.5 h-3.5" strokeWidth={2.4} />
              </RadixCheckbox.Indicator>
            </RadixCheckbox.Root>
            <label
              htmlFor={id}
              className="text-[14px] font-medium text-[#111827] cursor-pointer select-none"
            >
              {interpolateString(node.label, state)}
            </label>
          </div>
        );
      }

      case 'switch': {
        const checked = Boolean(state[node.bind]);
        const id = `${ctx.instanceId}-sw-${node.bind}`;
        return (
          <div className="relative flex items-center justify-between gap-3">
            <label
              htmlFor={id}
              className="text-[14px] font-medium text-[#111827] cursor-pointer select-none"
            >
              {interpolateString(node.label, state)}
            </label>
            <RadixSwitch.Root
              id={id}
              checked={checked}
              onCheckedChange={(next) => setStateValue(node.bind, Boolean(next))}
              className="w-11 h-6 rounded-full bg-[#E5E7EB] data-[state=checked]:bg-[#DBEAFE] p-0.5 transition-colors cursor-pointer focus:outline-none focus:ring-2 focus:ring-[#3B82F6]/30 shrink-0"
            >
              <RadixSwitch.Thumb className="block w-5 h-5 rounded-full bg-white data-[state=checked]:bg-[#3B82F6] shadow-xs transition-transform duration-150 translate-x-0 data-[state=checked]:translate-x-5" />
            </RadixSwitch.Root>
          </div>
        );
      }

      case 'select': {
        const value = String(state[node.bind] ?? '');
        return (
          <div className="space-y-2">
            {node.label && (
              <div className="text-[14px] font-medium text-[#374151]">
                {interpolateString(node.label, state)}
              </div>
            )}
            <RadixSelect.Root
              value={value}
              onValueChange={(next) => setStateValue(node.bind, next)}
            >
              <RadixSelect.Trigger className="h-11 w-full rounded-full border border-[#E5E7EB] bg-white hover:border-[#D1D5DB] focus:outline-none focus:border-[#3B82F6] focus:ring-2 focus:ring-[#3B82F6]/15 px-4 flex items-center justify-between gap-2 text-[14px] text-[#111827] transition-colors cursor-pointer">
                <RadixSelect.Value placeholder={node.placeholder || '请选择...'} />
                <RadixSelect.Icon>
                  <ChevronDown className="w-4 h-4 text-[#6B7280] shrink-0" strokeWidth={1.9} />
                </RadixSelect.Icon>
              </RadixSelect.Trigger>
              <RadixSelect.Portal>
                <RadixSelect.Content
                  position="popper"
                  sideOffset={6}
                  className="z-[90] min-w-[var(--radix-select-trigger-width)] overflow-hidden rounded-2xl border border-[#E5E7EB] bg-white p-1.5 shadow-[0_12px_32px_rgba(17,24,39,0.12)]"
                >
                  <RadixSelect.Viewport>
                    {node.options.map((opt) => (
                      <RadixSelect.Item
                        key={opt.value}
                        value={opt.value}
                        className="relative flex items-center justify-between rounded-xl px-3.5 py-2 text-[14px] text-[#111827] hover:bg-[#F3F4F6] data-[highlighted]:bg-[#EFF6FF] data-[highlighted]:text-[#2563EB] focus:outline-none cursor-pointer select-none"
                      >
                        <RadixSelect.ItemText>{interpolateString(opt.label, state)}</RadixSelect.ItemText>
                        <RadixSelect.ItemIndicator>
                          <Check className="w-4 h-4 text-[#3B82F6]" strokeWidth={2} />
                        </RadixSelect.ItemIndicator>
                      </RadixSelect.Item>
                    ))}
                  </RadixSelect.Viewport>
                </RadixSelect.Content>
              </RadixSelect.Portal>
            </RadixSelect.Root>
          </div>
        );
      }

      case 'date-picker': {
        const value = String(state[node.bind] ?? '');
        return (
          <GenDatePickerField
            label={node.label ? interpolateString(node.label, state) : undefined}
            placeholder={node.placeholder}
            value={value}
            onChange={(next) => setStateValue(node.bind, next)}
          />
        );
      }

      case 'chart':
        return <GenChart node={node} state={state} />;

      case 'diagram':
        return (
          <GenDiagram
            code={interpolateString(node.code, state)}
            title={node.title ? interpolateString(node.title, state) : undefined}
          />
        );

      case 'custom-svg':
        return (
          <CustomSvg
            svg={node.svg}
            state={state}
            viewBox={node.viewBox}
            width={node.width}
            height={node.height}
            ariaLabel={node.ariaLabel}
          />
        );

      default:
        return null;
    }
  }
);

GenUiNodeView.displayName = 'GenUiNodeView';
