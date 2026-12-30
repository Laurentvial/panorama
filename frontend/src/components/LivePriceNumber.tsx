import React, { useEffect, useRef, useState } from 'react';
import { useJitteredPrice } from '../hooks/useJitteredPrice';

interface LivePriceNumberProps {
  /** True current price (null when unavailable / non-numeric). */
  realPrice: number | null;
  /** Seed for the previous bound before a second real update (e.g. realPrice - change). */
  previousHint?: number | null;
  /** Optional currency label appended after the number. */
  currency?: string | null;
  /** Rendered when realPrice is not a finite number. */
  fallback?: React.ReactNode;
  style?: React.CSSProperties;
  className?: string;
  /** Jitter cadence in ms (default 1000). */
  intervalMs?: number;
}

/**
 * Isolated price display: shows a visual-only jittered value that refreshes
 * every second between the previous and current real price, with a green/red
 * flash on each change. Only this component re-renders on the interval, so the
 * surrounding page stays stable. The real price is never modified.
 */
export function LivePriceNumber({
  realPrice,
  previousHint = null,
  currency,
  fallback,
  style,
  className,
  intervalMs = 1000,
}: LivePriceNumberProps) {
  const display = useJitteredPrice(realPrice, previousHint, intervalMs);

  // Track the direction of the last visible change and keep that color until
  // the next change: green while the price ticks up, red while it ticks down.
  const prevDisplayRef = useRef<number | null>(null);
  const [direction, setDirection] = useState<'up' | 'down' | null>(null);

  useEffect(() => {
    if (display == null || !Number.isFinite(display)) return;
    const prev = prevDisplayRef.current;
    if (prev != null && display !== prev) {
      setDirection(display > prev ? 'up' : 'down');
    }
    prevDisplayRef.current = display;
  }, [display]);

  const value = display != null && Number.isFinite(display) ? display : realPrice;

  const content =
    value != null && Number.isFinite(value)
      ? value.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
      : fallback ?? null;

  // Drive the text color directly (overrides any base color from `style`),
  // with a smooth transition between red and green.
  const flashColor =
    direction === 'up' ? '#10b981' : direction === 'down' ? '#ef4444' : undefined;

  const mergedStyle: React.CSSProperties = {
    ...style,
    transition: 'color 0.5s ease-out',
    ...(flashColor ? { color: flashColor } : null),
  };

  return (
    <div className={className} style={mergedStyle}>
      {content}
      {value != null && Number.isFinite(value) && currency ? ` ${currency}` : ''}
    </div>
  );
}
