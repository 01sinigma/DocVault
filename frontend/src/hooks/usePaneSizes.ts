import { useCallback, useEffect, useState } from 'react';

export function clampPaneValue(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return min;
  const lo = Math.min(min, max);
  const hi = Math.max(min, max);
  return Math.max(lo, Math.min(hi, value));
}

export function usePersistedPaneSize(
  storageKey: string,
  defaultSize: number,
  min: number,
  max: number,
): {
  size: number;
  setSize: (next: number) => void;
  reset: () => void;
} {
  const fullKey = `docvault_pane_${storageKey}`;
  const [size, setSizeState] = useState<number>(() => {
    try {
      const raw = localStorage.getItem(fullKey);
      if (raw !== null) {
        const parsed = Number(raw);
        if (Number.isFinite(parsed)) {
          return clampPaneValue(parsed, min, max);
        }
      }
    } catch {
      // Ignore storage errors
    }
    return clampPaneValue(defaultSize, min, max);
  });

  useEffect(() => {
    try {
      localStorage.setItem(fullKey, String(Math.round(size)));
    } catch {
      // Ignore storage errors
    }
  }, [fullKey, size]);

  const setSize = useCallback(
    (next: number) => {
      setSizeState(clampPaneValue(next, min, max));
    },
    [min, max],
  );

  const reset = useCallback(() => {
    setSizeState(clampPaneValue(defaultSize, min, max));
  }, [defaultSize, min, max]);

  return { size, setSize, reset };
}

export function usePersistedBool(
  storageKey: string,
  defaultValue: boolean,
): [boolean, (next: boolean | ((prev: boolean) => boolean)) => void] {
  const fullKey = `docvault_pane_${storageKey}`;
  const [value, setValueState] = useState<boolean>(() => {
    try {
      const raw = localStorage.getItem(fullKey);
      if (raw === '1' || raw === 'true') return true;
      if (raw === '0' || raw === 'false') return false;
    } catch {
      // Ignore storage errors
    }
    return defaultValue;
  });

  useEffect(() => {
    try {
      localStorage.setItem(fullKey, value ? '1' : '0');
    } catch {
      // Ignore storage errors
    }
  }, [fullKey, value]);

  const setValue = useCallback((next: boolean | ((prev: boolean) => boolean)) => {
    setValueState((prev) => (typeof next === 'function' ? next(prev) : next));
  }, []);

  return [value, setValue];
}
