import { memo } from 'react';

// Each bar is a measured peak. Relative scaling keeps quiet speech legible.
export const Waveform = memo(function Waveform({ peaks }: { peaks: readonly number[] }) {
  const max = peaks.reduce((value, peak) => Math.max(peak, value), 0.001);
  return <svg className="waveform" viewBox={`0 0 ${peaks.length * 4} 64`} preserveAspectRatio="none" aria-hidden="true">
    {peaks.map((peak, i) => {
      const h = Math.max(1.6, 60 * Math.sqrt(peak / max));
      return <rect key={i} x={4*i + .6} y={(64-h)/2} width="2.8" height={h} rx="1.4" />;
    })}
  </svg>;
});

