import { useId } from "react";

export interface SparklineDomainOptions {
  minDomain?: number;
  maxDomain?: number;
  minSpan?: number;
  clampMin?: number;
  clampMax?: number;
}

export function resolveSparklineDomain(
  data: number[],
  { minDomain, maxDomain, minSpan, clampMin, clampMax }: SparklineDomainOptions = {},
): [number, number] {
  if (minDomain !== undefined && maxDomain !== undefined) {
    return [minDomain, Math.max(maxDomain, minDomain + 1e-6)];
  }

  const dataMin = Math.min(...data);
  const dataMax = Math.max(...data);
  const rawSpan = dataMax - dataMin;
  const pad = rawSpan > 0 ? rawSpan * 0.15 : 0;

  let min = minDomain !== undefined ? minDomain : dataMin - pad;
  let max = maxDomain !== undefined ? maxDomain : dataMax + pad;

  if (minSpan !== undefined && minSpan > 0 && max - min < minSpan) {
    const center = (dataMin + dataMax) / 2;
    if (minDomain !== undefined) {
      max = minDomain + minSpan;
    } else if (maxDomain !== undefined) {
      min = maxDomain - minSpan;
    } else {
      min = center - minSpan / 2;
      max = center + minSpan / 2;
    }
  }

  if (clampMin !== undefined && min < clampMin) {
    const shift = clampMin - min;
    min = clampMin;
    if (maxDomain === undefined) {
      max = Math.max(max + shift, clampMin + (minSpan ?? 0));
    }
  }

  if (clampMax !== undefined && max > clampMax) {
    const shift = max - clampMax;
    max = clampMax;
    if (minDomain === undefined) {
      min = Math.min(min - shift, clampMax - (minSpan ?? 0));
      if (clampMin !== undefined && min < clampMin) {
        min = clampMin;
      }
    }
  }

  return [min, max];
}

interface SparklineProps extends SparklineDomainOptions {
  data: number[];
  width?: number;
  height?: number;
  color?: string;
  fillColor?: string;
}

export function Sparkline({
  data,
  width = 120,
  height = 32,
  color = "var(--accent-primary)",
  fillColor,
  minDomain,
  maxDomain,
  minSpan,
  clampMin,
  clampMax,
}: SparklineProps) {
  const gradId = `sparkline-grad-${useId().replace(/:/g, "")}`;

  if (data.length < 2) return <div style={{ width, height }} />;

  const [min, max] = resolveSparklineDomain(data, {
    minDomain,
    maxDomain,
    minSpan,
    clampMin,
    clampMax,
  });
  const range = max - min;
  const stepX = width / (data.length - 1);
  const padY = 3;
  const usableHeight = Math.max(1, height - padY * 2);

  const points = data.map((v, i) => {
    const normalized =
      range > 0 ? Math.max(0, Math.min(1, (v - min) / range)) : 0.5;
    const y = height - normalized * usableHeight - padY;
    return `${(i * stepX).toFixed(2)},${y.toFixed(2)}`;
  });
  const line = points.join(" ");
  const area = `0,${height} ${line} ${width},${height}`;

  return (
    <svg
      width="100%"
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      preserveAspectRatio="none"
      className="overflow-visible"
    >
      <defs>
        <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={color} stopOpacity="0.32" />
          <stop offset="100%" stopColor={color} stopOpacity="0.02" />
        </linearGradient>
      </defs>
      <polygon points={area} fill={fillColor ?? `url(#${gradId})`} />
      <polyline
        points={line}
        fill="none"
        stroke={color}
        strokeWidth="1.75"
        strokeLinecap="round"
        strokeLinejoin="round"
        vectorEffect="non-scaling-stroke"
      />
    </svg>
  );
}
