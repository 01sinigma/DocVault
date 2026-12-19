const LANG_STORAGE_KEY = 'docvault_lang';
const SUPPORTED_SET = new Set(['en', 'ru', 'de', 'es', 'fr', 'zh', 'ja', 'pt', 'ko', 'it']);

export function getActiveLocaleHeader(): string {
  try {
    const saved = localStorage.getItem(LANG_STORAGE_KEY);
    if (saved && SUPPORTED_SET.has(saved)) return saved;
  } catch {
    // Ignore storage unavailability
  }
  const nav = (typeof navigator !== 'undefined' ? navigator.language : 'en').toLowerCase().split(/[-_]/)[0];
  return SUPPORTED_SET.has(nav) ? nav : 'en';
}

export class VaultLockedError extends Error {
  constructor(message = 'Vault is locked. Enter master key.') {
    super(message);
    this.name = 'VaultLockedError';
  }
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (res.status === 423) {
    window.dispatchEvent(new CustomEvent('docvault:locked'));
    const body = await res.json().catch(() => ({}));
    throw new VaultLockedError(body?.detail || 'Vault is locked');
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  return res.json() as Promise<T>;
}

function buildHeaders(extra?: Record<string, string>): Record<string, string> {
  return {
    'Accept-Language': getActiveLocaleHeader(),
    ...(extra || {}),
  };
}

export async function apiGet<T>(url: string): Promise<T> {
  const res = await fetch(url, { headers: buildHeaders() });
  return handleResponse<T>(res);
}

export async function apiPost<T>(url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method: 'POST',
    headers: buildHeaders(body === undefined ? undefined : { 'Content-Type': 'application/json' }),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return handleResponse<T>(res);
}

export async function apiPatch<T>(url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method: 'PATCH',
    headers: buildHeaders(body === undefined ? undefined : { 'Content-Type': 'application/json' }),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return handleResponse<T>(res);
}

export async function apiDelete<T>(url: string): Promise<T> {
  const res = await fetch(url, { method: 'DELETE', headers: buildHeaders() });
  return handleResponse<T>(res);
}

export async function apiUpload(file: File, topic = '', relativePath = '') {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('topic', topic);
  fd.append('relative_path', relativePath);
  const res = await fetch('/api/upload', { method: 'POST', headers: buildHeaders(), body: fd });
  return handleResponse<Record<string, unknown>>(res);
}

export async function apiOpenNative(docId: string, prefer: 'archive' | 'original' = 'archive') {
  return apiPost<{ ok: boolean; path: string; filename: string }>(
    `/api/documents/${encodeURIComponent(docId)}/open-native?prefer=${prefer}`,
  );
}

export async function apiRevealInOs(docId: string, prefer: 'archive' | 'original' = 'archive') {
  return apiPost<{ ok: boolean; path: string; filename: string }>(
    `/api/documents/${encodeURIComponent(docId)}/reveal?prefer=${prefer}`,
  );
}

export async function apiDownloadZip(docIds: string[], topic = '', includeMarkdown = true): Promise<void> {
  const res = await fetch('/api/documents/download-zip', {
    method: 'POST',
    headers: buildHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ doc_ids: docIds, topic, include_markdown: includeMarkdown }),
  });
  if (res.status === 423) {
    window.dispatchEvent(new CustomEvent('docvault:locked'));
    throw new VaultLockedError();
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'docvault_export.zip';
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}
