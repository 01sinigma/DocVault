import { getActiveLocaleHeader, getSessionToken, VaultLockedError } from '../api';
import type { TranslationKey } from '../i18n';
import type { RejectedUploadFile } from '../types';

export const DEFAULT_SUPPORTED_EXTENSIONS = [
  '.aac',
  '.bmp',
  '.csv',
  '.doc',
  '.docx',
  '.eml',
  '.epub',
  '.flac',
  '.heic',
  '.heif',
  '.htm',
  '.html',
  '.ics',
  '.jpeg',
  '.jpg',
  '.m4a',
  '.md',
  '.mp3',
  '.msg',
  '.odp',
  '.odt',
  '.ogg',
  '.opus',
  '.pdf',
  '.png',
  '.pptx',
  '.rtf',
  '.tif',
  '.tiff',
  '.txt',
  '.wav',
  '.webm',
  '.webp',
  '.xls',
  '.xlsx',
  '.zip',
];

export const SUPPORTED_FORMAT_GROUPS: Array<{ labelKey: TranslationKey; exts: string[] }> = [
  { labelKey: 'fmtGroupDocs', exts: ['.pdf', '.docx', '.doc', '.odt', '.pptx', '.odp', '.rtf', '.txt', '.md', '.html', '.epub'] },
  { labelKey: 'fmtGroupTables', exts: ['.xlsx', '.xls', '.csv'] },
  { labelKey: 'fmtGroupMail', exts: ['.eml', '.msg', '.ics'] },
  { labelKey: 'fmtGroupScans', exts: ['.png', '.jpg', '.jpeg', '.webp', '.tif', '.tiff', '.bmp', '.heic', '.heif'] },
  { labelKey: 'fmtGroupAudio', exts: ['.mp3', '.wav', '.m4a', '.ogg', '.opus', '.flac', '.aac', '.webm'] },
  { labelKey: 'fmtGroupArchives', exts: ['.zip'] },
];

const IGNORED_SYSTEM_NAMES = new Set(['.ds_store', 'thumbs.db', 'desktop.ini']);

export interface RawUploadItem {
  file: File;
  relativePath: string;
}

export function getFileExtension(name: string): string {
  const base = (name || '').split(/[\\/]/).pop() || '';
  const dotIdx = base.lastIndexOf('.');
  if (dotIdx <= 0) return '';
  return base.slice(dotIdx).toLowerCase();
}

export function isSystemJunkFile(relativePath: string): boolean {
  const norm = (relativePath || '').replace(/\\/g, '/');
  const parts = norm.split('/').filter(Boolean);
  if (parts.some((p) => p.toLowerCase() === '__macosx')) return true;
  const base = (parts[parts.length - 1] || '').toLowerCase();
  if (!base) return true;
  if (IGNORED_SYSTEM_NAMES.has(base)) return true;
  if (base.startsWith('._')) return true;
  return false;
}

export function isSupportedExtension(name: string, supportedExts: string[]): boolean {
  const ext = getFileExtension(name);
  if (!ext) return false;
  const set = new Set(supportedExts.map((x) => x.toLowerCase()));
  return set.has(ext);
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

async function readAllDirectoryEntries(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  const all: FileSystemEntry[] = [];
  while (true) {
    const batch = await new Promise<FileSystemEntry[]>((resolve, reject) => {
      reader.readEntries(resolve, reject);
    });
    if (!batch || batch.length === 0) break;
    all.push(...batch);
  }
  return all;
}

async function traverseEntry(entry: FileSystemEntry, prefix = ''): Promise<RawUploadItem[]> {
  if (entry.isFile) {
    const file = await new Promise<File>((resolve, reject) => {
      (entry as FileSystemFileEntry).file(resolve, reject);
    });
    const rel = prefix ? `${prefix}/${file.name}` : file.name;
    return [{ file, relativePath: rel }];
  }
  if (entry.isDirectory) {
    const dirReader = (entry as FileSystemDirectoryEntry).createReader();
    const entries = await readAllDirectoryEntries(dirReader);
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    const out: RawUploadItem[] = [];
    for (const child of entries) {
      out.push(...(await traverseEntry(child, nextPrefix)));
    }
    return out;
  }
  return [];
}

export async function collectDataTransferFiles(dt: DataTransfer): Promise<RawUploadItem[]> {
  const items = Array.from(dt.items || []);
  const entries = items
    .map((it) => (typeof it.webkitGetAsEntry === 'function' ? it.webkitGetAsEntry() : null))
    .filter((e): e is FileSystemEntry => e !== null);

  if (entries.length > 0) {
    const out: RawUploadItem[] = [];
    for (const entry of entries) {
      out.push(...(await traverseEntry(entry, '')));
    }
    if (out.length > 0) return out;
  }
  return collectFileList(dt.files || []);
}

export function collectFileList(files: FileList | File[]): RawUploadItem[] {
  return Array.from(files).map((file) => {
    const rel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
    return { file, relativePath: rel.replace(/\\/g, '/') };
  });
}

export function partitionUploadItems(
  rawItems: RawUploadItem[],
  supportedExts: string[],
  tFn?: (key: TranslationKey, vars?: Record<string, string | number>) => string,
): {
  accepted: RawUploadItem[];
  rejected: RejectedUploadFile[];
  ignoredSystemCount: number;
} {
  const accepted: RawUploadItem[] = [];
  const rejected: RejectedUploadFile[] = [];
  let ignoredSystemCount = 0;

  rawItems.forEach((it, idx) => {
    const rel = (it.relativePath || it.file.name).replace(/\\/g, '/');
    if (isSystemJunkFile(rel)) {
      ignoredSystemCount += 1;
      return;
    }
    const ext = getFileExtension(it.file.name);
    if (isSupportedExtension(it.file.name, supportedExts)) {
      accepted.push({ file: it.file, relativePath: rel });
    } else {
      const reason = ext
        ? tFn
          ? tFn('unsupportedFormatReason', { ext })
          : `Format ${ext} is not supported`
        : tFn
          ? tFn('noExtUnsupportedReason')
          : 'Files without extension are not supported';
      rejected.push({
        id: `rej_${Date.now()}_${idx}_${rel}`,
        name: it.file.name,
        relativePath: rel,
        ext: ext || (tFn ? tFn('extNone') : '(no extension)'),
        size: it.file.size,
        reason,
      });
    }
  });

  return { accepted, rejected, ignoredSystemCount };
}

export function computeTargetPreviewPath(baseTopic: string, relativePath: string, autoDetectLabel = 'Auto-detect'): string {
  const cleanRel = (relativePath || '').replace(/\\/g, '/');
  const slashIdx = cleanRel.lastIndexOf('/');
  const relDir = slashIdx > 0 ? cleanRel.slice(0, slashIdx) : '';
  const base = (baseTopic || '').trim().replace(/^\/+|\/+$/g, '');
  if (relDir && base) return `${base}/${relDir}`;
  if (relDir) return relDir;
  if (base) return base;
  return autoDetectLabel;
}

export const ASYNC_UPLOAD_SIZE_THRESHOLD = 5 * 1024 * 1024;

export interface StagedUploadResponse {
  ok?: boolean;
  queued?: boolean;
  job_id?: string;
  status?: string;
  doc_id?: string;
  topic?: string;
  reason?: string;
  filename?: string;
}

export function readSessionTokenCookie(): string {
  return getSessionToken();
}

export async function computeSha256Hex(file: File): Promise<string> {
  if (file.size > 25 * 1024 * 1024 || !window.crypto?.subtle) return '';
  try {
    const buf = await file.arrayBuffer();
    const hashBuf = await window.crypto.subtle.digest('SHA-256', buf);
    return Array.from(new Uint8Array(hashBuf))
      .map((b) => b.toString(16).padStart(2, '0'))
      .join('');
  } catch {
    return '';
  }
}

export async function uploadStagedFile(
  file: File,
  topic = '',
  relativePath = '',
  options?: { asyncMode?: boolean; signal?: AbortSignal },
): Promise<StagedUploadResponse> {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('topic', topic);
  fd.append('relative_path', relativePath);

  const headers: Record<string, string> = {
    'Accept-Language': getActiveLocaleHeader(),
  };
  const tok = readSessionTokenCookie();
  if (tok) {
    headers['X-DocVault-Token'] = tok;
  }

  const url = options?.asyncMode ? '/api/upload?async=1' : '/api/upload';
  const res = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers,
    body: fd,
    signal: options?.signal,
  });

  if (res.status === 423) {
    window.dispatchEvent(new CustomEvent('docvault:locked'));
    const body = await res.json().catch(() => ({}));
    throw new VaultLockedError((body as { detail?: string })?.detail || 'Vault is locked');
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`${res.status} ${res.statusText}: ${text}`);
  }
  return (await res.json()) as StagedUploadResponse;
}
