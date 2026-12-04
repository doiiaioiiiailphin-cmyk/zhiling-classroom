import React, { useCallback, useEffect, useId, useMemo, useState } from 'react';
import type { GenUiScalar, GenUiStateMap } from './expression';
import { GenUiNodeView } from './primitives';
import { parseGenUiSpec, type GenUiAction } from './schema';

export interface GenUiRendererProps {
  specJson: string;
  isStreaming?: boolean;
  onSendPrompt?: (prompt: string) => void;
  onImageClick?: (info: { url: string; alt: string; fileName: string }) => void;
}

class GenUiErrorBoundary extends React.Component<
  { children: React.ReactNode; fallback: React.ReactNode },
  { hasError: boolean }
> {
  constructor(props: { children: React.ReactNode; fallback: React.ReactNode }) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  render() {
    if (this.state.hasError) return this.props.fallback;
    return this.props.children;
  }
}

export const GenUiRenderer: React.FC<GenUiRendererProps> = React.memo(
  ({ specJson, isStreaming = false, onSendPrompt, onImageClick }) => {
    const instanceId = useId();
    const parsed = useMemo(() => {
      if (isStreaming) return null;
      return parseGenUiSpec(specJson);
    }, [specJson, isStreaming]);

    const initialState = useMemo<GenUiStateMap>(() => {
      if (!parsed || !parsed.ok) return {};
      return parsed.spec.state ?? {};
    }, [parsed]);

    const [state, setState] = useState<GenUiStateMap>(initialState);

    useEffect(() => {
      setState(initialState);
    }, [initialState]);

    const setStateValue = useCallback((key: string, value: GenUiScalar) => {
      setState((prev) => ({ ...prev, [key]: value }));
    }, []);

    const dispatchAction = useCallback(
      (action?: GenUiAction) => {
        if (!action) return;
        switch (action.type) {
          case 'setState':
            setState((prev) => ({ ...prev, [action.key]: action.value }));
            break;
          case 'toggle':
            setState((prev) => ({ ...prev, [action.key]: !prev[action.key] }));
            break;
          case 'increment':
            setState((prev) => {
              const cur = Number(prev[action.key] ?? 0);
              const nextRaw = cur + (action.delta ?? 1);
              const lo = action.min ?? -Infinity;
              const hi = action.max ?? Infinity;
              return { ...prev, [action.key]: Math.min(hi, Math.max(lo, nextRaw)) };
            });
            break;
          case 'reset':
            setState(initialState);
            break;
          case 'sendPrompt':
            if (action.prompt.trim() && onSendPrompt) {
              onSendPrompt(action.prompt.trim());
            }
            break;
        }
      },
      [initialState, onSendPrompt]
    );

    const ctx = useMemo(
      () => ({
        instanceId,
        state,
        setStateValue,
        dispatchAction,
        onImageClick,
      }),
      [instanceId, state, setStateValue, dispatchAction, onImageClick]
    );

    if (isStreaming) {
      return (
        <div
          className="my-2.5 h-24 w-full rounded-2xl border border-[#E5E7EB] bg-[#F7F8FA] animate-pulse"
          data-genui-streaming="true"
        />
      );
    }

    if (!parsed || !parsed.ok) {
      return (
        <pre className="my-2 overflow-x-auto rounded-xl border border-[#E5E7EB] bg-[#F7F8FA] p-3 text-[13px] font-mono text-[#374151]">
          <code>{specJson}</code>
        </pre>
      );
    }

    const fallback = (
      <div className="my-2 rounded-2xl border border-[#E5E7EB] bg-[#F9FAFB] px-4 py-3 text-[14px] text-[#6B7280]">
        组件渲染异常，已自动保护对话界面。
      </div>
    );

    return (
      <div className="my-3 w-full" data-genui-block="true">
        <GenUiErrorBoundary fallback={fallback}>
          <GenUiNodeView node={parsed.spec.root} ctx={ctx} />
        </GenUiErrorBoundary>
      </div>
    );
  }
);

GenUiRenderer.displayName = 'GenUiRenderer';
