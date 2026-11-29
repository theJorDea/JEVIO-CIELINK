import { memo } from 'react';

type Point = { x: number; y: number };

function contour(points: Point[]) {
  return points.slice(1).map(({ x, y }, i) => {
    const middle = (points[i].x + x) / 2;
    return `C ${middle} ${points[i].y} ${middle} ${y} ${x} ${y}`;
  }).join(' ');
}

export const Waveform = memo(function Waveform({ peaks }: { peaks: readonly number[] }) {
  if (!peaks.length) return null;
  const max = peaks.reduce((value, peak) => Math.max(peak, value), 0.001);
  const width = peaks.length * 4;
  const top = peaks.map((peak, i) => ({
    x: i * 4 + 2,
    y: Math.round((32 - Math.max(.75, 29 * Math.sqrt(peak / max))) * 100) / 100,
  }));
  top.unshift({ x: 0, y: top[0].y });
  top.push({ x: width, y: top[top.length - 1].y });
  const bottom = top.map(({ x, y }) => ({ x, y: 64 - y })).reverse();
  const outline = `M 0 ${top[0].y} ${contour(top)} L ${width} ${bottom[0].y} ${contour(bottom)} Z`;
  return <svg className="waveform" viewBox={`0 0 ${width} 64`} preserveAspectRatio="none" aria-hidden="true">
    <path d={outline} />
  </svg>;
});

