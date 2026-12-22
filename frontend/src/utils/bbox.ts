export type BBox = [number, number, number, number];

export function parseBbox(raw: unknown): BBox | null {
  let parts: unknown[] | null = null;
  if (typeof raw === 'string') {
    const trimmed = raw.trim();
    if (!trimmed) return null;
    parts = trimmed.split(',').map((s) => s.trim());
  } else if (Array.isArray(raw)) {
    parts = raw;
  }
  if (!parts || parts.length !== 4) return null;
  const nums = parts.map((v) => Number(v));
  if (nums.some((n) => !Number.isFinite(n))) return null;
  const [x0, y0, x1, y1] = nums;
  if (x0 < 0 || y0 < 0 || x1 > 1 || y1 > 1 || x1 <= x0 || y1 <= y0) return null;
  return [x0, y0, x1, y1];
}

export function formatBboxParam(bbox: BBox): string {
  return bbox.map((n) => Number(n.toFixed(4))).join(',');
}
