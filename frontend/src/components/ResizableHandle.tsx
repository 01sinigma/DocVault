import { useEffect, useRef, useState } from 'react';
import { clampPaneValue } from '../hooks/usePaneSizes';

interface Props {
  orientation: 'vertical' | 'horizontal';
  value: number;
  min: number;
  max: number;
  step?: number;
  invert?: boolean;
  unit?: 'px' | 'percent';
  onChange: (next: number) => void;
  onReset: () => void;
  ariaLabel: string;
  className?: string;
}

export function ResizableHandle({
  orientation,
  value,
  min,
  max,
  step = 24,
  invert = false,
  unit = 'px',
  onChange,
  onReset,
  ariaLabel,
  className = '',
}: Props) {
  const [dragging, setDragging] = useState(false);
  const dragStateRef = useRef<{
    pointerId: number;
    startPos: number;
    startVal: number;
    parentSize: number;
    prevUserSelect: string;
    prevCursor: string;
  } | null>(null);

  const isVertical = orientation === 'vertical';

  const cleanupDrag = () => {
    if (!dragStateRef.current) return;
    document.body.style.userSelect = dragStateRef.current.prevUserSelect;
    document.body.style.cursor = dragStateRef.current.prevCursor;
    dragStateRef.current = null;
    setDragging(false);
  };

  useEffect(() => {
    return () => {
      cleanupDrag();
    };
  }, []);

  const handlePointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0 && e.pointerType === 'mouse') return;
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    const parentRect = e.currentTarget.parentElement?.getBoundingClientRect();
    const parentSize = parentRect
      ? isVertical
        ? parentRect.width
        : parentRect.height
      : 1000;
    dragStateRef.current = {
      pointerId: e.pointerId,
      startPos: isVertical ? e.clientX : e.clientY,
      startVal: value,
      parentSize: Math.max(200, parentSize || 1000),
      prevUserSelect: document.body.style.userSelect,
      prevCursor: document.body.style.cursor,
    };
    document.body.style.userSelect = 'none';
    document.body.style.cursor = isVertical ? 'col-resize' : 'row-resize';
    setDragging(true);
  };

  const handlePointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    const state = dragStateRef.current;
    if (!state || state.pointerId !== e.pointerId) return;
    const curPos = isVertical ? e.clientX : e.clientY;
    const rawDelta = curPos - state.startPos;
    const signedPx = invert ? -rawDelta : rawDelta;
    const delta = unit === 'percent' ? (signedPx / Math.max(200, state.parentSize)) * 100 : signedPx;
    onChange(clampPaneValue(state.startVal + delta, min, max));
  };

  const handlePointerEnd = (e: React.PointerEvent<HTMLDivElement>) => {
    const state = dragStateRef.current;
    if (!state || state.pointerId !== e.pointerId) return;
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      // Already released
    }
    cleanupDrag();
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const deltaMag = e.shiftKey ? step * 2 : step;
    const dir = invert ? -1 : 1;
    if (isVertical && e.key === 'ArrowRight') {
      e.preventDefault();
      onChange(clampPaneValue(value + deltaMag * dir, min, max));
    } else if (isVertical && e.key === 'ArrowLeft') {
      e.preventDefault();
      onChange(clampPaneValue(value - deltaMag * dir, min, max));
    } else if (!isVertical && e.key === 'ArrowDown') {
      e.preventDefault();
      onChange(clampPaneValue(value + deltaMag * dir, min, max));
    } else if (!isVertical && e.key === 'ArrowUp') {
      e.preventDefault();
      onChange(clampPaneValue(value - deltaMag * dir, min, max));
    } else if (e.key === 'Home') {
      e.preventDefault();
      onChange(min);
    } else if (e.key === 'End') {
      e.preventDefault();
      onChange(max);
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onReset();
    }
  };

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-orientation={orientation}
      aria-valuenow={Math.round(value)}
      aria-valuemin={Math.round(min)}
      aria-valuemax={Math.round(max)}
      aria-label={ariaLabel}
      title={ariaLabel}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerEnd}
      onPointerCancel={handlePointerEnd}
      onDoubleClick={onReset}
      onKeyDown={handleKeyDown}
      className={`group flex shrink-0 items-center justify-center outline-none select-none focus-visible:outline-none ${
        isVertical ? 'w-3 cursor-col-resize self-stretch' : 'h-3 w-full cursor-row-resize'
      } ${className}`}
      style={{ touchAction: 'none' }}
    >
      <span
        aria-hidden="true"
        className={`rounded-full transition-colors ${
          isVertical ? 'h-12 w-1 group-hover:h-20 group-focus-visible:h-20' : 'h-1 w-14 group-hover:w-24 group-focus-visible:w-24'
        }`}
        style={{
          background: dragging ? 'var(--accent)' : 'var(--border)',
        }}
      />
    </div>
  );
}
