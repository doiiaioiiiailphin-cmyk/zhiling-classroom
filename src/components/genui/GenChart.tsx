import React from 'react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  PolarAngleAxis,
  PolarGrid,
  Radar,
  RadarChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { interpolateString, type GenUiStateMap } from './expression';
import type { GenUiChartNode } from './schema';
import { GENUI_TOKENS } from './tokens';

interface GenChartProps {
  node: GenUiChartNode;
  state: GenUiStateMap;
}

const TOOLTIP_STYLE: React.CSSProperties = {
  backgroundColor: 'rgba(255, 255, 255, 0.96)',
  border: '1px solid #E5E7EB',
  borderRadius: '12px',
  boxShadow: '0 8px 24px rgba(17, 24, 39, 0.08)',
  fontSize: '13px',
  color: '#111827',
  padding: '8px 12px',
};

const AXIS_TICK = { fill: '#6B7280', fontSize: 13 };

export const GenChart: React.FC<GenChartProps> = React.memo(({ node, state }) => {
  const title = node.title ? interpolateString(node.title, state) : '';
  const height = Math.max(160, Math.min(420, node.height ?? 230));
  const xKey = node.xKey || 'name';
  const series =
    node.series && node.series.length > 0
      ? node.series
      : [{ key: 'value', label: '数值', color: GENUI_TOKENS.accentChart }];

  const showLegend = Boolean(node.showLegend ?? series.length > 1);
  const data = Array.isArray(node.data) ? node.data : [];

  const getColor = (idx: number, custom?: string) =>
    custom || GENUI_TOKENS.chartPalette[idx % GENUI_TOKENS.chartPalette.length];

  const renderChartBody = () => {
    switch (node.chartType) {
      case 'bar':
        return (
          <BarChart data={data} accessibilityLayer={false} margin={{ top: 8, right: 8, left: -12, bottom: 2 }}>
            <CartesianGrid vertical={false} strokeDasharray="3 3" stroke={GENUI_TOKENS.chartGrid} />
            <XAxis dataKey={xKey} axisLine={false} tickLine={false} tick={AXIS_TICK} dy={6} />
            <YAxis axisLine={false} tickLine={false} tick={AXIS_TICK} width={44} />
            <Tooltip cursor={{ fill: 'rgba(59, 130, 246, 0.06)' }} contentStyle={TOOLTIP_STYLE} />
            {showLegend && <Legend wrapperStyle={{ fontSize: 13, paddingTop: 8 }} />}
            {series.map((s, idx) => (
              <Bar
                key={s.key}
                dataKey={s.key}
                name={s.label || s.key}
                fill={getColor(idx, s.color)}
                radius={[8, 8, 4, 4]}
                maxBarSize={56}
                isAnimationActive={false}
              />
            ))}
          </BarChart>
        );

      case 'area':
        return (
          <AreaChart data={data} accessibilityLayer={false} margin={{ top: 8, right: 12, left: -12, bottom: 2 }}>
            <CartesianGrid vertical={false} strokeDasharray="3 3" stroke={GENUI_TOKENS.chartGrid} />
            <XAxis dataKey={xKey} axisLine={false} tickLine={false} tick={AXIS_TICK} dy={6} />
            <YAxis axisLine={false} tickLine={false} tick={AXIS_TICK} width={44} />
            <Tooltip contentStyle={TOOLTIP_STYLE} />
            {showLegend && <Legend wrapperStyle={{ fontSize: 13, paddingTop: 8 }} />}
            {series.map((s, idx) => {
              const color = getColor(idx, s.color);
              return (
                <Area
                  key={s.key}
                  type="monotone"
                  dataKey={s.key}
                  name={s.label || s.key}
                  stroke={color}
                  strokeWidth={2}
                  fill={color}
                  fillOpacity={0.14}
                  dot={{ r: 3.5, fill: color, stroke: '#FFFFFF', strokeWidth: 2 }}
                  isAnimationActive={false}
                />
              );
            })}
          </AreaChart>
        );

      case 'pie': {
        const primaryKey = series[0]?.key || 'value';
        return (
          <PieChart accessibilityLayer={false}>
            <Tooltip contentStyle={TOOLTIP_STYLE} />
            <Legend wrapperStyle={{ fontSize: 13 }} />
            <Pie
              data={data}
              dataKey={primaryKey}
              nameKey={xKey}
              cx="50%"
              cy="48%"
              innerRadius="46%"
              outerRadius="78%"
              paddingAngle={3}
              stroke="#FFFFFF"
              strokeWidth={2}
              isAnimationActive={false}
            >
              {data.map((_, idx) => (
                <Cell key={idx} fill={getColor(idx)} />
              ))}
            </Pie>
          </PieChart>
        );
      }

      case 'scatter': {
        const yKey = series[0]?.key || 'y';
        const color = getColor(0, series[0]?.color);
        return (
          <ScatterChart accessibilityLayer={false} margin={{ top: 8, right: 12, left: -12, bottom: 2 }}>
            <CartesianGrid vertical={false} strokeDasharray="3 3" stroke={GENUI_TOKENS.chartGrid} />
            <XAxis
              type="number"
              dataKey={xKey}
              name={xKey}
              axisLine={false}
              tickLine={false}
              tick={AXIS_TICK}
            />
            <YAxis
              type="number"
              dataKey={yKey}
              name={series[0]?.label || yKey}
              axisLine={false}
              tickLine={false}
              tick={AXIS_TICK}
              width={44}
            />
            <Tooltip contentStyle={TOOLTIP_STYLE} cursor={{ strokeDasharray: '3 3' }} />
            <Scatter name={series[0]?.label || yKey} data={data} fill={color} isAnimationActive={false} />
          </ScatterChart>
        );
      }

      case 'radar':
        return (
          <RadarChart accessibilityLayer={false} cx="50%" cy="50%" outerRadius="74%" data={data}>
            <PolarGrid stroke="#E5E7EB" />
            <PolarAngleAxis dataKey={xKey} tick={{ fill: '#6B7280', fontSize: 13 }} />
            <Tooltip contentStyle={TOOLTIP_STYLE} />
            {showLegend && <Legend wrapperStyle={{ fontSize: 13 }} />}
            {series.map((s, idx) => {
              const color = getColor(idx, s.color);
              return (
                <Radar
                  key={s.key}
                  name={s.label || s.key}
                  dataKey={s.key}
                  stroke={color}
                  fill={color}
                  fillOpacity={0.18}
                  strokeWidth={2}
                  isAnimationActive={false}
                />
              );
            })}
          </RadarChart>
        );

      case 'line':
      default:
        return (
          <LineChart data={data} accessibilityLayer={false} margin={{ top: 8, right: 12, left: -12, bottom: 2 }}>
            <CartesianGrid vertical={false} strokeDasharray="3 3" stroke={GENUI_TOKENS.chartGrid} />
            <XAxis dataKey={xKey} axisLine={false} tickLine={false} tick={AXIS_TICK} dy={6} />
            <YAxis axisLine={false} tickLine={false} tick={AXIS_TICK} width={44} />
            <Tooltip contentStyle={TOOLTIP_STYLE} />
            {showLegend && <Legend wrapperStyle={{ fontSize: 13, paddingTop: 8 }} />}
            {series.map((s, idx) => {
              const color = getColor(idx, s.color);
              return (
                <Line
                  key={s.key}
                  type="linear"
                  dataKey={s.key}
                  name={s.label || s.key}
                  stroke={color}
                  strokeWidth={2.2}
                  dot={{ r: 3.8, fill: color, stroke: '#FFFFFF', strokeWidth: 2 }}
                  activeDot={{ r: 5.5, fill: color, stroke: '#FFFFFF', strokeWidth: 2 }}
                  isAnimationActive={false}
                />
              );
            })}
          </LineChart>
        );
    }
  };

  return (
    <div className="w-full min-w-0 bg-transparent" data-genui-chart={node.chartType}>
      {title && (
        <div className="text-[14px] font-medium text-[#374151] mb-2.5">{title}</div>
      )}
      <div style={{ width: '100%', height }} className="min-w-0">
        <ResponsiveContainer width="100%" height="100%" minWidth={0}>
          {renderChartBody()}
        </ResponsiveContainer>
      </div>
    </div>
  );
});

GenChart.displayName = 'GenChart';
