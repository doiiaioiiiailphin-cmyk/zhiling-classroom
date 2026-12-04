export const GENUI_TOKENS = {
  surface: '#FFFFFF',
  mutedSurface: '#F3F4F6',
  subtleSurface: '#F9FAFB',
  border: '#E5E7EB',
  divider: '#EFEFEF',
  ink: '#111827',
  secondaryInk: '#374151',
  mutedInk: '#6B7280',
  subtleInk: '#9CA3AF',
  accent: '#3B82F6',
  accentStrong: '#2563EB',
  accentChart: '#4B9BFF',
  accentSoft: '#EFF6FF',
  accentTrack: '#DBEAFE',
  chartGrid: '#F0F1F3',
  chartPalette: ['#4B9BFF', '#111827', '#10B981', '#F59E0B', '#8B5CF6', '#EC4899'],
} as const;

export const GENUI_IFRAME_DESIGN_CSS = `
<style data-zhiling-genui-tokens="1">
  :root {
    --ui-surface: ${GENUI_TOKENS.surface};
    --ui-muted-surface: ${GENUI_TOKENS.mutedSurface};
    --ui-subtle-surface: ${GENUI_TOKENS.subtleSurface};
    --ui-border: ${GENUI_TOKENS.border};
    --ui-divider: ${GENUI_TOKENS.divider};
    --ui-ink: ${GENUI_TOKENS.ink};
    --ui-secondary-ink: ${GENUI_TOKENS.secondaryInk};
    --ui-muted-ink: ${GENUI_TOKENS.mutedInk};
    --ui-accent: ${GENUI_TOKENS.accent};
    --ui-accent-strong: ${GENUI_TOKENS.accentStrong};
    --ui-accent-chart: ${GENUI_TOKENS.accentChart};
    --ui-accent-soft: ${GENUI_TOKENS.accentSoft};
    --ui-accent-track: ${GENUI_TOKENS.accentTrack};
    --ui-radius-card: 16px;
    --ui-radius-pill: 9999px;
    --ui-font: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }
  *, *::before, *::after { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: transparent;
    color: var(--ui-ink);
    font-family: var(--ui-font);
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
  }
  .ui-card {
    background: var(--ui-surface);
    border: 1px solid var(--ui-border);
    border-radius: var(--ui-radius-card);
    padding: 20px;
  }
  .ui-title {
    margin: 0 0 8px 0;
    font-size: 15px;
    font-weight: 600;
    color: var(--ui-ink);
  }
  .ui-label {
    font-size: 14px;
    font-weight: 500;
    color: var(--ui-secondary-ink);
  }
  .ui-metric {
    font-size: 40px;
    font-weight: 700;
    line-height: 1.1;
    color: var(--ui-ink);
    font-variant-numeric: tabular-nums;
  }
  .ui-divider {
    height: 1px;
    background: var(--ui-divider);
    border: 0;
    margin: 14px 0;
  }
  .ui-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    height: 38px;
    padding: 0 18px;
    border-radius: var(--ui-radius-pill);
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    border: 1px solid transparent;
    transition: background-color 140ms ease, border-color 140ms ease, transform 100ms ease;
    font-family: inherit;
  }
  .ui-btn:active { transform: scale(0.98); }
  .ui-btn-primary { background: var(--ui-ink); color: #FFFFFF; }
  .ui-btn-primary:hover { background: #1F2937; }
  .ui-btn-accent { background: var(--ui-accent); color: #FFFFFF; }
  .ui-btn-accent:hover { background: var(--ui-accent-strong); }
  .ui-btn-secondary { background: #FFFFFF; color: var(--ui-ink); border-color: var(--ui-border); }
  .ui-btn-secondary:hover { background: var(--ui-subtle-surface); }
  .ui-btn-ghost { background: transparent; color: var(--ui-ink); }
  .ui-btn-ghost:hover { background: var(--ui-muted-surface); }
  .ui-input {
    width: 100%;
    height: 42px;
    padding: 0 16px;
    border-radius: var(--ui-radius-pill);
    border: 1px solid var(--ui-border);
    background: #FFFFFF;
    color: var(--ui-ink);
    font-size: 14px;
    font-family: inherit;
    outline: none;
  }
  .ui-input:focus {
    border-color: var(--ui-accent);
    box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.14);
  }
  .ui-seg {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    flex-wrap: wrap;
  }
  .ui-seg-item {
    height: 34px;
    padding: 0 14px;
    border-radius: var(--ui-radius-pill);
    border: 0;
    background: transparent;
    color: var(--ui-muted-ink);
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    font-family: inherit;
  }
  .ui-seg-item[data-active="true"], .ui-seg-item.active {
    background: var(--ui-accent-soft);
    color: var(--ui-accent-strong);
  }
  input[type="range"].ui-slider {
    -webkit-appearance: none;
    appearance: none;
    width: 100%;
    height: 14px;
    border-radius: var(--ui-radius-pill);
    background: var(--ui-muted-surface);
    outline: none;
    cursor: pointer;
  }
  input[type="range"].ui-slider::-webkit-slider-thumb {
    -webkit-appearance: none;
    appearance: none;
    width: 20px;
    height: 20px;
    border-radius: 50%;
    background: radial-gradient(circle, var(--ui-accent) 0 4px, #FFFFFF 4.5px 100%);
    border: 1px solid #D1D5DB;
    box-shadow: 0 1px 4px rgba(17, 24, 39, 0.16);
    cursor: pointer;
  }
</style>
`;
