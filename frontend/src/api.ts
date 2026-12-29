import type { SearchResponse } from './types';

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

export interface ApiOptions {
  signal?: AbortSignal;
  timeoutMs?: number;
}

export class VaultLockedError extends Error {
  constructor(message = 'Vault is locked. Enter master key.') {
    super(message);
    this.name = 'VaultLockedError';
  }
}

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail ? `${status}: ${detail}` : `HTTP ${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
  }
}

export function getSessionToken(): string {
  if (typeof document === 'undefined') return '';
  const metaEl = document.querySelector('meta[name="dv-session-token"]');
  const metaTok = metaEl?.getAttribute('content')?.trim() || '';
  if (metaTok) return metaTok;
  if (!document.cookie) return '';
  for (const part of document.cookie.split(';')) {
    const idx = part.indexOf('=');
    if (idx <= 0) continue;
    if (part.slice(0, idx).trim() === 'dv_token') {
      const raw = part.slice(idx + 1).trim();
      try {
        return decodeURIComponent(raw);
      } catch {
        return raw;
      }
    }
  }
  return '';
}

function buildHeaders(extra?: Record<string, string>): Record<string, string> {
  const headers: Record<string, string> = {
    'Accept-Language': getActiveLocaleHeader(),
    ...(extra || {}),
  };
  const token = getSessionToken();
  if (token) {
    headers['X-DocVault-Token'] = token;
  }
  return headers;
}

const DEFAULT_GET_TIMEOUT_MS = 30_000;
const DEFAULT_MUTATION_TIMEOUT_MS = 45_000;
const DEFAULT_LONG_TIMEOUT_MS = 180_000;

function resolveDefaultTimeoutMs(url: string, method: string): number {
  const path = url.split('?')[0];
  if (
    path.startsWith('/api/upload') ||
    path.startsWith('/api/documents/download-zip') ||
    path.startsWith('/api/documents/merge') ||
    path.endsWith('/split') ||
    path.endsWith('/make-searchable') ||
    path.startsWith('/api/system/update-apply') ||
    path.startsWith('/api/system/hardware/calibrate') ||
    path.startsWith('/api/system/pick-folder') ||
    path.startsWith('/api/quarantine/retry') ||
    path.startsWith('/api/imap/sync') ||
    path.startsWith('/api/export/obsidian') ||
    path.startsWith('/api/system/upgrade-archive') ||
    path.startsWith('/api/doctor')
  ) {
    return DEFAULT_LONG_TIMEOUT_MS;
  }
  return method === 'GET' ? DEFAULT_GET_TIMEOUT_MS : DEFAULT_MUTATION_TIMEOUT_MS;
}

async function fetchWithOptions(url: string, init: RequestInit, opts?: ApiOptions): Promise<Response> {
  const { signal: externalSignal } = opts || {};
  const method = (init.method || 'GET').toUpperCase();
  const timeoutMs =
    opts?.timeoutMs === undefined ? resolveDefaultTimeoutMs(url, method) : opts.timeoutMs;
  if (!timeoutMs || timeoutMs <= 0) {
    return fetch(url, { ...init, credentials: 'same-origin', signal: externalSignal });
  }
  const ctrl = new AbortController();
  let timedOut = false;
  const onExternalAbort = () => ctrl.abort(externalSignal?.reason);
  if (externalSignal) {
    if (externalSignal.aborted) {
      ctrl.abort(externalSignal.reason);
    } else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true });
    }
  }
  const timer = globalThis.setTimeout(() => {
    timedOut = true;
    ctrl.abort(new DOMException('Request timed out', 'TimeoutError'));
  }, timeoutMs);
  try {
    return await fetch(url, { ...init, credentials: 'same-origin', signal: ctrl.signal });
  } catch (err) {
    if (timedOut || (err instanceof DOMException && err.name === 'TimeoutError')) {
      throw new ApiError(408, `Request timed out after ${Math.round(timeoutMs / 1000)}s`);
    }
    throw err;
  } finally {
    globalThis.clearTimeout(timer);
    if (externalSignal) {
      externalSignal.removeEventListener('abort', onExternalAbort);
    }
  }
}

async function extractErrorDetail(res: Response): Promise<string> {
  const text = await res.text().catch(() => '');
  if (!text) return res.statusText || `HTTP ${res.status}`;
  try {
    const parsed = JSON.parse(text) as { detail?: unknown; error?: unknown };
    if (typeof parsed?.detail === 'string' && parsed.detail.trim()) return parsed.detail.trim();
    if (typeof parsed?.error === 'string' && parsed.error.trim()) return parsed.error.trim();
  } catch {
    // Plain text fallback
  }
  return text;
}

async function assertOkResponse(res: Response): Promise<Response> {
  if (res.status === 423) {
    if (typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('docvault:locked'));
    }
    const body = await res.json().catch(() => ({}));
    throw new VaultLockedError((body as { detail?: string })?.detail || 'Vault is locked');
  }
  if (!res.ok) {
    const detail = await extractErrorDetail(res);
    throw new ApiError(res.status, detail);
  }
  return res;
}

async function handleResponse<T>(res: Response): Promise<T> {
  await assertOkResponse(res);
  return res.json() as Promise<T>;
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  const objUrl = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = objUrl;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  globalThis.setTimeout(() => URL.revokeObjectURL(objUrl), 1000);
}

function parseFilenameFromDisposition(header: string | null): string {
  if (!header) return '';
  const utf8Match = header.match(/filename\*\s*=\s*UTF-8''([^;\r\n]+)/i);
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ''));
    } catch {
      return utf8Match[1].trim().replace(/^["']|["']$/g, '');
    }
  }
  const plainMatch = header.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i);
  return (plainMatch?.[1] || plainMatch?.[2] || '').trim();
}

export async function apiGet<T>(url: string, opts?: ApiOptions): Promise<T> {
  const res = await fetchWithOptions(url, { headers: buildHeaders() }, opts);
  return handleResponse<T>(res);
}

export async function apiPost<T>(url: string, body?: unknown, opts?: ApiOptions): Promise<T> {
  const res = await fetchWithOptions(
    url,
    {
      method: 'POST',
      headers: buildHeaders(body === undefined ? undefined : { 'Content-Type': 'application/json' }),
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    opts,
  );
  return handleResponse<T>(res);
}

export async function apiPatch<T>(url: string, body?: unknown, opts?: ApiOptions): Promise<T> {
  const res = await fetchWithOptions(
    url,
    {
      method: 'PATCH',
      headers: buildHeaders(body === undefined ? undefined : { 'Content-Type': 'application/json' }),
      body: body === undefined ? undefined : JSON.stringify(body),
    },
    opts,
  );
  return handleResponse<T>(res);
}

export async function apiDelete<T>(url: string, opts?: ApiOptions): Promise<T> {
  const res = await fetchWithOptions(url, { method: 'DELETE', headers: buildHeaders() }, opts);
  return handleResponse<T>(res);
}

export async function apiUpload(file: File, topic = '', relativePath = '', opts?: ApiOptions) {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('topic', topic);
  fd.append('relative_path', relativePath);
  const res = await fetchWithOptions(
    '/api/upload',
    { method: 'POST', headers: buildHeaders(), body: fd },
    opts,
  );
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

export async function apiDownloadZip(docIds: string[], topic = '', includeMarkdown = true, opts?: ApiOptions): Promise<void> {
  const res = await fetchWithOptions(
    '/api/documents/download-zip',
    {
      method: 'POST',
      headers: buildHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ doc_ids: docIds, topic, include_markdown: includeMarkdown }),
    },
    opts,
  );
  await assertOkResponse(res);
  const blob = await res.blob();
  triggerBlobDownload(blob, 'docvault_export.zip');
}

export async function apiDownloadFile(url: string, filename?: string, opts?: ApiOptions): Promise<void> {
  const res = await fetchWithOptions(url, { headers: buildHeaders() }, { timeoutMs: DEFAULT_LONG_TIMEOUT_MS, ...opts });
  await assertOkResponse(res);
  const resolvedName =
    filename ||
    parseFilenameFromDisposition(res.headers.get('content-disposition')) ||
    url.split('?')[0].split('/').pop() ||
    'download';
  const blob = await res.blob();
  triggerBlobDownload(blob, resolvedName);
}

export async function apiSearch(
  params: {
    q: string;
    mode?: 'hybrid' | 'exact' | 'date';
    topic?: string;
    limit?: number;
    include_subfolders?: boolean;
  },
  signal?: AbortSignal,
): Promise<SearchResponse> {
  const qs = new URLSearchParams();
  qs.set('q', params.q);
  if (params.mode) qs.set('mode', params.mode);
  if (params.topic) qs.set('topic', params.topic);
  if (params.limit !== undefined) qs.set('limit', String(params.limit));
  if (params.include_subfolders !== undefined) {
    qs.set('include_subfolders', String(params.include_subfolders));
  }
  return apiGet<SearchResponse>(`/api/search?${qs.toString()}`, { signal });
}

export async function apiUpdateEvent(
  eventId: number,
  payload: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  return apiPatch<Record<string, unknown>>(`/api/events/${eventId}`, payload);
}

export async function apiDeleteEvent(eventId: number): Promise<Record<string, unknown>> {
  return apiDelete<Record<string, unknown>>(`/api/events/${eventId}`);
}

export async function apiVaultRekey(payload: {
  old_passphrase: string;
  new_passphrase: string;
  remember_keyring?: boolean;
}): Promise<Record<string, unknown>> {
  return apiPost<Record<string, unknown>>('/api/vault/rekey', payload);
}
