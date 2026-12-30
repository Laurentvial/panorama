import React from 'react';
import { useJitteredPrice } from '../hooks/useJitteredPrice';
import { usePriceFlash } from '../hooks/usePriceFlash';
import '../styles/PriceFlash.css';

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
  const flashDirection = usePriceFlash(display);
  const flashClass = flashDirection ? `price-flash price-flash-${flashDirection}` : '';

  const value = display != null && Number.isFinite(display) ? display : realPrice;

  const content =
    value != null && Number.isFinite(value)
      ? value.toLocaleString('fr-FR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
      : fallback ?? null;

  return (
    <div className={`${className || ''} ${flashClass}`.trim()} style={style}>
      {content}
      {value != null && Number.isFinite(value) && currency ? ` ${currency}` : ''}
    </div>
  );
}
