const STRIP_EXTENSIONS_RE =
  /\.(pdf|docx?|xlsx?|pptx?|odt|odp|txt|md|png|jpe?g|webp|tif{1,2}|bmp|gif|heic|heif|eml|msg|rtf|csv|html?|epub|ics|mp3|wav|m4a|ogg|opus|flac|aac|webm|zip)$/i;

export function extractFileExtBadge(filename: string): string {
  const s = (filename || '').trim();
  const idx = s.lastIndexOf('.');
  if (idx <= 0 || idx === s.length - 1) return '';
  const ext = s.slice(idx + 1).replace(/[^a-zA-Z0-9]/g, '');
  if (!ext || ext.length > 5) return '';
  return ext.toUpperCase();
}

export function formatGraphNodeLabel(rawLabel: string, nodeType?: string, maxLen = 30): string {
  const cleanedRaw = (rawLabel || '').trim();
  if (!cleanedRaw) return '';

  const isDoc = !nodeType || nodeType === 'document';
  let text = isDoc ? cleanedRaw.replace(STRIP_EXTENSIONS_RE, '') : cleanedRaw;
  if (isDoc) {
    text = text.replace(/_+/g, ' ');
  }
  text = text.replace(/\s+/g, ' ').trim();
  if (!text) text = cleanedRaw;

  const limit = Math.max(4, Math.round(maxLen));
  if (text.length <= limit) return text;
  return `${text.slice(0, limit - 1).trimEnd()}…`;
}

export interface LabelCandidate {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  priority: number;
  alwaysShow?: boolean;
}

interface Box {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

function boxesOverlap(a: Box, b: Box): boolean {
  return !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
}

export function computeVisibleLabelIds(candidates: LabelCandidate[], paddingPx = 6): Set<string> {
  const pad = Math.max(0, paddingPx);
  const sorted = [...candidates].sort((a, b) => {
    if (Boolean(a.alwaysShow) !== Boolean(b.alwaysShow)) {
      return a.alwaysShow ? -1 : 1;
    }
    if (b.priority !== a.priority) return b.priority - a.priority;
    return a.id.localeCompare(b.id);
  });

  const acceptedBoxes: Box[] = [];
  const visible = new Set<string>();

  for (const c of sorted) {
    const box: Box = {
      left: c.x - c.width / 2 - pad,
      top: c.y - pad,
      right: c.x + c.width / 2 + pad,
      bottom: c.y + c.height + pad,
    };

    if (c.alwaysShow) {
      visible.add(c.id);
      acceptedBoxes.push(box);
      continue;
    }

    let collides = false;
    for (const existing of acceptedBoxes) {
      if (boxesOverlap(box, existing)) {
        collides = true;
        break;
      }
    }
    if (!collides) {
      visible.add(c.id);
      acceptedBoxes.push(box);
    }
  }

  return visible;
}
