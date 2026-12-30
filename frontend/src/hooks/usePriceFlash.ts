import { useEffect, useRef, useState } from 'react';

export type PriceFlashDirection = 'up' | 'down' | null;

/**
 * Tracks changes of a numeric price value and returns a transient direction
 * ('up' when the value increased, 'down' when it decreased) that resets back
 * to null after `resetMs`. Intended to drive a green/red flash animation when
 * live prices update.
 */
export function usePriceFlash(
  value: number | null | undefined,
  resetMs: number = 900,
): PriceFlashDirection {
  const prevRef = useRef<number | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const [direction, setDirection] = useState<PriceFlashDirection>(null);

  useEffect(() => {
    if (value == null || !Number.isFinite(value)) return;

    const prev = prevRef.current;
    if (prev != null && Number.isFinite(prev) && value !== prev) {
      // Reset first so React re-applies the class and restarts the animation,
      // even when consecutive changes share the same direction.
      setDirection(null);
      const next: PriceFlashDirection = value > prev ? 'up' : 'down';
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
      // Defer to the next frame so the class toggles off then on again.
      const raf = requestAnimationFrame(() => setDirection(next));
      timeoutRef.current = setTimeout(() => setDirection(null), resetMs);
      prevRef.current = value;
      return () => cancelAnimationFrame(raf);
    }

    prevRef.current = value;
  }, [value, resetMs]);

  useEffect(
    () => () => {
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
    },
    [],
  );

  return direction;
}
