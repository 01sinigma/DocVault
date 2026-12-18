export class VaultLockedError extends Error {
  constructor(message = 'Хранилище заблокировано. Введите мастер-ключ.') {
    super(message);
    this.name = 'VaultLockedError';
  }
}

async function handleResponse<T>(res: Response): Promise<T> {
  if (res.status === 423) {
    window.dispatchEvent(new CustomEvent('docvault:locked'));
    const body = await res.json().catch(() => ({}));
    throw new VaultLockedError(body?.detail || 'Хранилище заблокировано');
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  return res.json() as Promise<T>;
}

export async function apiGet<T>(url: string): Promise<T> {
  const res = await fetch(url);
  return handleResponse<T>(res);
}

export async function apiPost<T>(url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return handleResponse<T>(res);
}

export async function apiPatch<T>(url: string, body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return handleResponse<T>(res);
}

export async function apiDelete<T>(url: string): Promise<T> {
  const res = await fetch(url, { method: 'DELETE' });
  return handleResponse<T>(res);
}

export async function apiUpload(file: File, topic = '', relativePath = '') {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('topic', topic);
  fd.append('relative_path', relativePath);
  const res = await fetch('/api/upload', { method: 'POST', body: fd });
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
    headers: { 'Content-Type': 'application/json' },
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
