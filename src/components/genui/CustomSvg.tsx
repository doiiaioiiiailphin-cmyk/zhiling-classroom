import React, { useMemo } from 'react';
import DOMPurify from 'dompurify';
import { interpolateString, type GenUiStateMap } from './expression';

export interface CustomSvgProps {
  svg: string;
  state: GenUiStateMap;
  viewBox?: string;
  width?: number | string;
  height?: number | string;
  ariaLabel?: string;
}

export const CustomSvg: React.FC<CustomSvgProps> = React.memo(
  ({ svg, state, viewBox, width, height, ariaLabel }) => {
    const sanitizedSvg = useMemo(() => {
      const interpolated = interpolateString(svg, state).trim();
      if (!interpolated) return '';

      let source = interpolated;
      if (!/^<svg\b/i.test(source)) {
        const vb = viewBox || '0 0 320 200';
        source = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${vb}">${source}</svg>`;
      }

      return DOMPurify.sanitize(source, {
        USE_PROFILES: { svg: true, svgFilters: true },
        FORBID_TAGS: [
          'script',
          'foreignObject',
          'iframe',
          'object',
          'embed',
          'animate',
          'set',
          'link',
          'style',
        ],
        FORBID_ATTR: [
          'onload',
          'onerror',
          'onclick',
          'onmouseover',
          'onmouseenter',
          'onfocus',
          'onblur',
          'href',
          'xlink:href',
        ],
      });
    }, [svg, state, viewBox]);

    if (!sanitizedSvg) return null;

    return (
      <div
        aria-label={ariaLabel || '自定义可视化图形'}
        className="w-full flex items-center justify-center [&_svg]:max-w-full [&_svg]:h-auto select-none"
        style={{
          width: width !== undefined ? width : undefined,
          height: height !== undefined ? height : undefined,
        }}
        dangerouslySetInnerHTML={{ __html: sanitizedSvg }}
      />
    );
  }
);

CustomSvg.displayName = 'CustomSvg';
