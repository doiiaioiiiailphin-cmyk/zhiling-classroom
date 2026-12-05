import { z } from 'zod';
import type { GenUiScalar, GenUiStateMap } from './expression';

export type GenUiAction =
  | { type: 'setState'; key: string; value: GenUiScalar }
  | { type: 'toggle'; key: string }
  | { type: 'increment'; key: string; delta?: number; min?: number; max?: number }
  | { type: 'reset' }
  | { type: 'sendPrompt'; prompt: string };

export interface GenUiCardNode {
  type: 'card';
  padding?: 'sm' | 'md' | 'lg';
  children: GenUiNode[];
}

export interface GenUiStackNode {
  type: 'stack';
  direction?: 'vertical' | 'horizontal';
  gap?: 'sm' | 'md' | 'lg';
  align?: 'start' | 'center' | 'end' | 'stretch';
  justify?: 'start' | 'center' | 'end' | 'between';
  wrap?: boolean;
  children: GenUiNode[];
}

export interface GenUiGridNode {
  type: 'grid';
  columns?: 1 | 2 | 3 | 4 | 5;
  gap?: 'sm' | 'md' | 'lg';
  children: GenUiNode[];
}

export interface GenUiDividerNode {
  type: 'divider';
}

export interface GenUiTabsNode {
  type: 'tabs';
  bind?: string;
  defaultValue?: string;
  items: Array<{ value: string; label: string; children: GenUiNode[] }>;
}

export interface GenUiCarouselNode {
  type: 'carousel';
  items: Array<{ title?: string; subtitle?: string; children?: GenUiNode[] }>;
}

export interface GenUiHeadingNode {
  type: 'heading';
  text: string;
  level?: 1 | 2 | 3;
}

export interface GenUiTextNode {
  type: 'text';
  text: string;
  tone?: 'default' | 'muted' | 'accent';
  size?: 'sm' | 'md' | 'lg';
  weight?: 'normal' | 'medium' | 'semibold';
}

export interface GenUiMetricNode {
  type: 'metric';
  value: string | number;
  unit?: string;
  label?: string;
  align?: 'left' | 'center';
}

export interface GenUiBadgeNode {
  type: 'badge';
  text: string;
  tone?: 'neutral' | 'blue' | 'green' | 'amber';
}

export interface GenUiCalloutNode {
  type: 'callout';
  title?: string;
  text: string;
  icon?: string;
  tone?: 'neutral' | 'blue';
}

export interface GenUiIconNode {
  type: 'icon';
  name: string;
  size?: number;
  label?: string;
}

export interface GenUiIconGridNode {
  type: 'icon-grid';
  columns?: 3 | 4 | 5;
  items: Array<{ name: string; label?: string }>;
}

export interface GenUiTableNode {
  type: 'table';
  columns: Array<{ key: string; label: string; align?: 'left' | 'center' | 'right' }>;
  rows: Array<Record<string, string | number | boolean | null>>;
}

export interface GenUiImageNode {
  type: 'image';
  src: string;
  alt?: string;
  caption?: string;
  maxHeight?: number;
}

export interface GenUiMathNode {
  type: 'math';
  latex: string;
  display?: boolean;
}

export interface GenUiButtonNode {
  type: 'button';
  label: string;
  variant?: 'primary' | 'accent' | 'secondary' | 'ghost';
  icon?: string;
  action?: GenUiAction;
}

export interface GenUiInputNode {
  type: 'input';
  label?: string;
  placeholder?: string;
  bind: string;
  inputType?: 'text' | 'number';
}

export interface GenUiSegmentedNode {
  type: 'segmented';
  label?: string;
  bind: string;
  options: Array<{ value: string; label: string }>;
}

export interface GenUiSliderNode {
  type: 'slider';
  label?: string;
  bind: string;
  min?: number;
  max?: number;
  step?: number;
  unit?: string;
  showValue?: boolean;
}

export interface GenUiCheckboxNode {
  type: 'checkbox';
  label: string;
  bind: string;
}

export interface GenUiSwitchNode {
  type: 'switch';
  label: string;
  bind: string;
}

export interface GenUiSelectNode {
  type: 'select';
  label?: string;
  placeholder?: string;
  bind: string;
  options: Array<{ value: string; label: string }>;
}

export interface GenUiDatePickerNode {
  type: 'date-picker';
  label?: string;
  placeholder?: string;
  bind: string;
}

export interface GenUiChartNode {
  type: 'chart';
  chartType: 'line' | 'bar' | 'area' | 'pie' | 'scatter' | 'radar';
  title?: string;
  height?: number;
  xKey?: string;
  data: Array<Record<string, string | number>>;
  series: Array<{ key: string; label?: string; color?: string }>;
  showLegend?: boolean;
}

export interface GenUiDiagramNode {
  type: 'diagram';
  title?: string;
  code: string;
}

export interface GenUiCustomSvgNode {
  type: 'custom-svg';
  viewBox?: string;
  width?: number | string;
  height?: number | string;
  svg: string;
  ariaLabel?: string;
}

export type GenUiNode =
  | GenUiCardNode
  | GenUiStackNode
  | GenUiGridNode
  | GenUiDividerNode
  | GenUiTabsNode
  | GenUiCarouselNode
  | GenUiHeadingNode
  | GenUiTextNode
  | GenUiMetricNode
  | GenUiBadgeNode
  | GenUiCalloutNode
  | GenUiIconNode
  | GenUiIconGridNode
  | GenUiTableNode
  | GenUiImageNode
  | GenUiMathNode
  | GenUiButtonNode
  | GenUiInputNode
  | GenUiSegmentedNode
  | GenUiSliderNode
  | GenUiCheckboxNode
  | GenUiSwitchNode
  | GenUiSelectNode
  | GenUiDatePickerNode
  | GenUiChartNode
  | GenUiDiagramNode
  | GenUiCustomSvgNode;

export interface GenUiSpec {
  version?: string;
  state?: GenUiStateMap;
  root: GenUiNode;
}

const ScalarSchema = z.union([z.string(), z.number(), z.boolean()]);

const ActionSchema: z.ZodType<GenUiAction> = z.discriminatedUnion('type', [
  z.object({ type: z.literal('setState'), key: z.string(), value: ScalarSchema }),
  z.object({ type: z.literal('toggle'), key: z.string() }),
  z.object({
    type: z.literal('increment'),
    key: z.string(),
    delta: z.number().optional(),
    min: z.number().optional(),
    max: z.number().optional(),
  }),
  z.object({ type: z.literal('reset') }),
  z.object({ type: z.literal('sendPrompt'), prompt: z.string() }),
]);

const GenUiNodeSchema: z.ZodType<GenUiNode> = z.lazy(() =>
  z.discriminatedUnion('type', [
    z.object({
      type: z.literal('card'),
      padding: z.enum(['sm', 'md', 'lg']).optional(),
      children: z.array(GenUiNodeSchema),
    }),
    z.object({
      type: z.literal('stack'),
      direction: z.enum(['vertical', 'horizontal']).optional(),
      gap: z.enum(['sm', 'md', 'lg']).optional(),
      align: z.enum(['start', 'center', 'end', 'stretch']).optional(),
      justify: z.enum(['start', 'center', 'end', 'between']).optional(),
      wrap: z.boolean().optional(),
      children: z.array(GenUiNodeSchema),
    }),
    z.object({
      type: z.literal('grid'),
      columns: z.union([z.literal(1), z.literal(2), z.literal(3), z.literal(4), z.literal(5)]).optional(),
      gap: z.enum(['sm', 'md', 'lg']).optional(),
      children: z.array(GenUiNodeSchema),
    }),
    z.object({
      type: z.literal('divider'),
    }),
    z.object({
      type: z.literal('tabs'),
      bind: z.string().optional(),
      defaultValue: z.string().optional(),
      items: z.array(
        z.object({
          value: z.string(),
          label: z.string(),
          children: z.array(GenUiNodeSchema),
        })
      ),
    }),
    z.object({
      type: z.literal('carousel'),
      items: z.array(
        z.object({
          title: z.string().optional(),
          subtitle: z.string().optional(),
          children: z.array(GenUiNodeSchema).optional(),
        })
      ),
    }),
    z.object({
      type: z.literal('heading'),
      text: z.string(),
      level: z.union([z.literal(1), z.literal(2), z.literal(3)]).optional(),
    }),
    z.object({
      type: z.literal('text'),
      text: z.string(),
      tone: z.enum(['default', 'muted', 'accent']).optional(),
      size: z.enum(['sm', 'md', 'lg']).optional(),
      weight: z.enum(['normal', 'medium', 'semibold']).optional(),
    }),
    z.object({
      type: z.literal('metric'),
      value: z.union([z.string(), z.number()]),
      unit: z.string().optional(),
      label: z.string().optional(),
      align: z.enum(['left', 'center']).optional(),
    }),
    z.object({
      type: z.literal('badge'),
      text: z.string(),
      tone: z.enum(['neutral', 'blue', 'green', 'amber']).optional(),
    }),
    z.object({
      type: z.literal('callout'),
      title: z.string().optional(),
      text: z.string(),
      icon: z.string().optional(),
      tone: z.enum(['neutral', 'blue']).optional(),
    }),
    z.object({
      type: z.literal('icon'),
      name: z.string(),
      size: z.number().optional(),
      label: z.string().optional(),
    }),
    z.object({
      type: z.literal('icon-grid'),
      columns: z.union([z.literal(3), z.literal(4), z.literal(5)]).optional(),
      items: z.array(
        z.object({
          name: z.string(),
          label: z.string().optional(),
        })
      ),
    }),
    z.object({
      type: z.literal('table'),
      columns: z.array(
        z.object({
          key: z.string(),
          label: z.string(),
          align: z.enum(['left', 'center', 'right']).optional(),
        })
      ),
      rows: z.array(z.record(z.string(), z.union([z.string(), z.number(), z.boolean(), z.null()]))),
    }),
    z.object({
      type: z.literal('image'),
      src: z.string(),
      alt: z.string().optional(),
      caption: z.string().optional(),
      maxHeight: z.number().optional(),
    }),
    z.object({
      type: z.literal('math'),
      latex: z.string(),
      display: z.boolean().optional(),
    }),
    z.object({
      type: z.literal('button'),
      label: z.string(),
      variant: z.enum(['primary', 'accent', 'secondary', 'ghost']).optional(),
      icon: z.string().optional(),
      action: ActionSchema.optional(),
    }),
    z.object({
      type: z.literal('input'),
      label: z.string().optional(),
      placeholder: z.string().optional(),
      bind: z.string(),
      inputType: z.enum(['text', 'number']).optional(),
    }),
    z.object({
      type: z.literal('segmented'),
      label: z.string().optional(),
      bind: z.string(),
      options: z.array(z.object({ value: z.string(), label: z.string() })),
    }),
    z.object({
      type: z.literal('slider'),
      label: z.string().optional(),
      bind: z.string(),
      min: z.number().optional(),
      max: z.number().optional(),
      step: z.number().optional(),
      unit: z.string().optional(),
      showValue: z.boolean().optional(),
    }),
    z.object({
      type: z.literal('checkbox'),
      label: z.string(),
      bind: z.string(),
    }),
    z.object({
      type: z.literal('switch'),
      label: z.string(),
      bind: z.string(),
    }),
    z.object({
      type: z.literal('select'),
      label: z.string().optional(),
      placeholder: z.string().optional(),
      bind: z.string(),
      options: z.array(z.object({ value: z.string(), label: z.string() })),
    }),
    z.object({
      type: z.literal('date-picker'),
      label: z.string().optional(),
      placeholder: z.string().optional(),
      bind: z.string(),
    }),
    z.object({
      type: z.literal('chart'),
      chartType: z.enum(['line', 'bar', 'area', 'pie', 'scatter', 'radar']),
      title: z.string().optional(),
      height: z.number().optional(),
      xKey: z.string().optional(),
      data: z.array(z.record(z.string(), z.union([z.string(), z.number()]))),
      series: z.array(
        z.object({
          key: z.string(),
          label: z.string().optional(),
          color: z.string().optional(),
        })
      ),
      showLegend: z.boolean().optional(),
    }),
    z.object({
      type: z.literal('diagram'),
      title: z.string().optional(),
      code: z.string(),
    }),
    z.object({
      type: z.literal('custom-svg'),
      viewBox: z.string().optional(),
      width: z.union([z.number(), z.string()]).optional(),
      height: z.union([z.number(), z.string()]).optional(),
      svg: z.string(),
      ariaLabel: z.string().optional(),
    }),
  ])
);

const GenUiSpecSchema = z.object({
  version: z.string().optional(),
  state: z.record(z.string(), ScalarSchema).optional(),
  root: GenUiNodeSchema,
});

function sanitizeJsonText(raw: string): string {
  return raw
    .replace(/^\uFEFF/, '')
    .trim()
    // Remove harmless trailing commas before } or ] that LLMs occasionally emit
    .replace(/,\s*([}\]])/g, '$1');
}

function normalizeDiagramNodeAliases(node: unknown): unknown {
  if (!node || typeof node !== 'object' || Array.isArray(node)) {
    return node;
  }
  const copy: Record<string, unknown> = { ...(node as Record<string, unknown>) };
  if (copy.type === 'diagram' && typeof copy.code !== 'string') {
    const alias =
      typeof copy.mermaid === 'string'
        ? copy.mermaid
        : typeof copy.content === 'string'
          ? copy.content
          : undefined;
    if (alias !== undefined) {
      copy.code = alias;
    }
    delete copy.mermaid;
    delete copy.content;
  }
  if (Array.isArray(copy.children)) {
    copy.children = copy.children.map(normalizeDiagramNodeAliases);
  }
  if (Array.isArray(copy.items)) {
    copy.items = copy.items.map((item) => {
      if (!item || typeof item !== 'object' || Array.isArray(item)) return item;
      const itemObj = { ...(item as Record<string, unknown>) };
      if (Array.isArray(itemObj.children)) {
        itemObj.children = itemObj.children.map(normalizeDiagramNodeAliases);
      }
      return itemObj;
    });
  }
  return copy;
}

export function parseGenUiSpec(
  rawJson: string
): { ok: true; spec: GenUiSpec } | { ok: false; error: string } {
  try {
    const cleaned = sanitizeJsonText(rawJson);
    if (!cleaned) return { ok: false, error: 'Empty spec' };
    const parsed = JSON.parse(cleaned) as unknown;
    if (!parsed || typeof parsed !== 'object') {
      return { ok: false, error: 'Root JSON must be an object' };
    }

    const record = parsed as Record<string, unknown>;
    // Graceful coercion if model emitted a bare node without wrapping in { root: ... }
    const normalizedObj =
      'root' in record
        ? { ...record, root: normalizeDiagramNodeAliases(record.root) }
        : typeof record.type === 'string'
          ? { root: normalizeDiagramNodeAliases(record) }
          : record;

    const validated = GenUiSpecSchema.safeParse(normalizedObj);
    if (!validated.success) {
      return {
        ok: false,
        error: validated.error.issues[0]?.message || 'Invalid Generative UI spec',
      };
    }
    return { ok: true, spec: validated.data };
  } catch (err) {
    return {
      ok: false,
      error: err instanceof Error ? err.message : 'JSON parse error',
    };
  }
}
