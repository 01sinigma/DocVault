const CHUNK_RELOAD_KEY = 'docvault_chunk_reloaded';
const CHUNK_RELOAD_COOLDOWN_MS = 15_000;

export function isChunkLoadError(err: unknown): boolean {
  if (!err) return false;
  const name = typeof err === 'object' && 'name' in err ? String((err as { name?: unknown }).name || '') : '';
  const msg =
    typeof err === 'string'
      ? err
      : typeof err === 'object' && 'message' in err
        ? String((err as { message?: unknown }).message || '')
        : String(err);
  const hay = `${name} ${msg}`;
  return (
    /ChunkLoadError/i.test(hay) ||
    /Failed to fetch dynamically imported module/i.test(hay) ||
    /Importing a module script failed/i.test(hay) ||
    /Loading chunk [\w-]+ failed/i.test(hay)
  );
}

export function shouldAutoReloadForChunk(nowMs: number = Date.now()): boolean {
  try {
    const raw = sessionStorage.getItem(CHUNK_RELOAD_KEY);
    if (raw) {
      const prev = Number(raw);
      if (Number.isFinite(prev) && nowMs - prev < CHUNK_RELOAD_COOLDOWN_MS) {
        return false;
      }
    }
    sessionStorage.setItem(CHUNK_RELOAD_KEY, String(nowMs));
    return true;
  } catch {
    return false;
  }
}
