import { useEffect, useRef, useState } from 'react';

/**
 * Visual-only price animation.
 *
 * Every `intervalMs` (default 1s) returns a random value between the previous
 * real price and the current real price. This is purely cosmetic: the real
 * price is never altered, so any purchase still uses the true backend value.
 *
 * Example: real price went 198 -> 200, so each second the displayed value
 * jitters randomly within [198, 200] while 200 remains the actual price.
 *
 * @param realPrice       The true current price (null when unavailable).
 * @param previousHint    Optional seed for the "previous" bound, used before a
 *                        second real update is observed (e.g. realPrice - change).
 * @param intervalMs      Refresh cadence in milliseconds.
 */
export function useJitteredPrice(
  realPrice: number | null | undefined,
  previousHint: number | null | undefined = null,
  intervalMs: number = 1000,
): number | null {
  const currentRef = useRef<number | null>(null);
  const prevRef = useRef<number | null>(null);
  const [display, setDisplay] = useState<number | null>(null);

  useEffect(() => {
    if (realPrice == null || !Number.isFinite(realPrice)) return;

    if (currentRef.current == null) {
      // First real value: seed the previous bound from the hint when available
      // so the animation can start immediately instead of staying flat.
      currentRef.current = realPrice;
      prevRef.current =
        previousHint != null && Number.isFinite(previousHint) ? previousHint : realPrice;
      setDisplay(realPrice);
    } else if (realPrice !== currentRef.current) {
      prevRef.current = currentRef.current;
      currentRef.current = realPrice;
    }
  }, [realPrice, previousHint]);

  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.hidden) return;
      const cur = currentRef.current;
      const prev = prevRef.current;
      if (cur == null) return;
      if (prev == null || prev === cur) {
        setDisplay(cur);
        return;
      }
      const lo = Math.min(prev, cur);
      const hi = Math.max(prev, cur);
      setDisplay(lo + Math.random() * (hi - lo));
    };

    const interval = setInterval(tick, intervalMs);
    return () => clearInterval(interval);
  }, [intervalMs]);

  return display;
}
