import { useEffect, useRef, useState } from 'react';
import { AlertTriangle, CheckCircle2, FileUp, FolderInput, Loader2, Trash2, Upload, X } from 'lucide-react';
import { apiPost, apiUpload } from '../api';
import type { FolderNode, StagedUploadFile, UploadPreflightResult } from '../types';
import { FolderTreePicker } from './FolderTreePicker';

interface Props {
  initialItems: Array<{ file: File; relativePath: string }>;
  folders: FolderNode[];
  defaultTopic?: string;
  onClose: () => void;
  onCompleted: (uploadedCount: number, lastDocId?: string) => Promise<void> | void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

async function computeSha256Hex(file: File): Promise<string> {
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

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function UploadStageModal({ initialItems, folders, defaultTopic = '', onClose, onCompleted, notify }: Props) {
  const [items, setItems] = useState<StagedUploadFile[]>(() =>
    initialItems.map((it, idx) => ({
      id: `${Date.now()}_${idx}_${it.file.name}`,
      file: it.file,
      relativePath: it.relativePath,
      uploadStatus: 'pending',
    })),
  );
  const [targetTopic, setTargetTopic] = useState(defaultTopic);
  const [customSubfolder, setCustomSubfolder] = useState('');
  const [showFolderTree, setShowFolderTree] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [preflightBusy, setPreflightBusy] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const effectiveTopic = customSubfolder.trim() || targetTopic;

  useEffect(() => {
    let cancelled = false;
    const pendingItems = items.filter((i) => !i.preflight);
    if (pendingItems.length === 0) return;

    setPreflightBusy(true);
    (async () => {
      try {
        const reqFiles = await Promise.all(
          pendingItems.map(async (it) => ({
            name: it.file.name,
            size: it.file.size,
            sha256: await computeSha256Hex(it.file),
          })),
        );
        const res = await apiPost<{ ok: boolean; items: UploadPreflightResult[] }>('/api/upload/preflight', { files: reqFiles });
        if (cancelled) return;
        const byName = new Map(res.items.map((r) => [r.name, r]));
        setItems((prev) =>
          prev.map((it) => (it.preflight ? it : { ...it, preflight: byName.get(it.file.name) })),
        );
      } catch {
        // Ignore non-fatal preflight errors
      } finally {
        if (!cancelled) setPreflightBusy(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [items.length]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !uploading) {
        e.preventDefault();
        onClose();
      } else if (e.key === 'Enter' && !uploading && document.activeElement?.tagName !== 'INPUT') {
        e.preventDefault();
        void startUpload();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  function appendFiles(fileList: FileList | null) {
    if (!fileList || fileList.length === 0) return;
    const added: StagedUploadFile[] = Array.from(fileList).map((f, idx) => ({
      id: `${Date.now()}_add_${idx}_${f.name}`,
      file: f,
      relativePath: (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name,
      uploadStatus: 'pending',
    }));
    setItems((prev) => [...prev, ...added]);
  }

  async function startUpload() {
    if (uploading) return;
    const queue = items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error');
    if (queue.length === 0) {
      onClose();
      return;
    }
    setUploading(true);
    let okCount = 0;
    let lastDocId: string | undefined;

    for (const item of queue) {
      setItems((prev) =>
        prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'uploading', message: 'Парсинг и индексация...' } : x)),
      );
      try {
        const res = await apiUpload(item.file, effectiveTopic, item.relativePath);
        const st = String(res.status || '');
        if (st === 'duplicate') {
          setItems((prev) =>
            prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'duplicate', message: 'Дубликат уже в архиве' } : x)),
          );
        } else {
          okCount += 1;
          if (typeof res.doc_id === 'string') lastDocId = res.doc_id;
          setItems((prev) =>
            prev.map((x) =>
              x.id === item.id
                ? { ...x, uploadStatus: 'done', message: `Добавлено в ${String(res.topic || effectiveTopic || 'авто')}` }
                : x,
            ),
          );
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        setItems((prev) => prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'error', message: msg } : x)));
      }
    }

    setUploading(false);
    await onCompleted(okCount, lastDocId);
    notify(`Обработано файлов: ${okCount} из ${queue.length}`, okCount > 0 ? 'ok' : 'info');
    if (okCount === queue.length) {
      onClose();
    }
  }

  const doneCount = items.filter((i) => i.uploadStatus === 'done' || i.uploadStatus === 'duplicate').length;
  const dupCount = items.filter((i) => i.preflight?.status === 'exact_duplicate').length;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Предпросмотр загрузки в DocVault"
        className="flex max-h-[90vh] w-full max-w-2xl flex-col overflow-hidden rounded-xl border shadow-2xl"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b px-5 py-3.5" style={{ borderColor: 'var(--border)' }}>
          <div className="flex items-center gap-2.5">
            <FileUp className="h-5 w-5" style={{ color: 'var(--accent)' }} />
            <div>
              <h2 className="text-sm font-semibold">Загрузка документов в DocVault ({items.length})</h2>
              <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
                Файлы в data/archive/ и data/originals/ остаются открытыми; индекс и текст шифруются
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={uploading}
            onClick={onClose}
            className="rounded-md p-1.5 hover:bg-black/10 disabled:opacity-40"
            aria-label="Закрыть"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Folder Target */}
        <div className="border-b px-5 py-3" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}>
          <div className="flex flex-wrap items-center gap-2">
            <label className="text-xs font-medium">Целевая папка / подпапка:</label>
            <input
              type="text"
              value={customSubfolder}
              onChange={(e) => setCustomSubfolder(e.target.value)}
              disabled={uploading}
              placeholder={targetTopic || 'Автоопределение по содержимому (или введите Письма/Jobcenter)'}
              className="min-w-56 flex-1 rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => setShowFolderTree((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
            >
              <FolderInput className="h-3.5 w-3.5" />
              Дерево ({folders.length})
            </button>
          </div>
          {showFolderTree && (
            <div className="mt-2 max-h-40 overflow-auto rounded-lg border p-2" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
              <FolderTreePicker
                folders={folders}
                selectedPath={targetTopic}
                onSelect={(p) => {
                  setTargetTopic(p);
                  setCustomSubfolder('');
                  setShowFolderTree(false);
                }}
              />
            </div>
          )}
          {dupCount > 0 && (
            <div className="mt-2 flex items-center gap-1.5 text-xs font-medium" style={{ color: 'var(--warn)' }}>
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              Обнаружены точные дубликаты ({dupCount}) — при загрузке они не создадут копий в БД
            </div>
          )}
        </div>

        {/* File list */}
        <div className="flex-1 space-y-1.5 overflow-auto px-5 py-3">
          {items.map((item) => (
            <div
              key={item.id}
              className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-2">
                  <span className="truncate font-medium">{item.file.name}</span>
                  <span className="shrink-0 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {formatBytes(item.file.size)}
                  </span>
                  {item.relativePath.includes('/') && (
                    <span className="truncate rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                      {item.relativePath}
                    </span>
                  )}
                </div>
                <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px]">
                  {item.preflight?.status === 'exact_duplicate' && (
                    <span style={{ color: 'var(--warn)' }}>
                      Точный дубликат «{item.preflight.duplicate_filename}» ({item.preflight.duplicate_topic})
                    </span>
                  )}
                  {item.preflight?.status === 'name_match' && (
                    <span style={{ color: 'var(--text-muted)' }}>
                      Похожее имя в «{item.preflight.duplicate_topic}»
                    </span>
                  )}
                  {item.message && (
                    <span style={{ color: item.uploadStatus === 'error' ? 'var(--danger)' : 'var(--ok)' }}>
                      {item.message}
                    </span>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-1.5">
                {item.uploadStatus === 'uploading' && <Loader2 className="h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />}
                {item.uploadStatus === 'done' && <CheckCircle2 className="h-4 w-4" style={{ color: 'var(--ok)' }} />}
                {item.uploadStatus === 'duplicate' && <AlertTriangle className="h-4 w-4" style={{ color: 'var(--warn)' }} />}
                {!uploading && item.uploadStatus === 'pending' && (
                  <button
                    type="button"
                    aria-label={`Удалить ${item.file.name} из очереди`}
                    onClick={() => setItems((prev) => prev.filter((x) => x.id !== item.id))}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t px-5 py-3" style={{ borderColor: 'var(--border)' }}>
          <div className="flex items-center gap-2">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(e) => {
                appendFiles(e.target.files);
                e.target.value = '';
              }}
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
              className="rounded-lg border px-3 py-1.5 text-xs font-medium disabled:opacity-40"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              + Добавить ещё файлы
            </button>
            {preflightBusy && (
              <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>Проверка дубликатов...</span>
            )}
          </div>

          <div className="flex items-center gap-2">
            {uploading && (
              <span className="text-xs font-medium" style={{ color: 'var(--accent)' }}>
                Загрузка {doneCount} / {items.length}...
              </span>
            )}
            <button
              type="button"
              disabled={uploading}
              onClick={onClose}
              className="rounded-lg border px-3.5 py-1.5 text-xs font-medium disabled:opacity-40"
              style={{ borderColor: 'var(--border)' }}
            >
              Отмена
            </button>
            <button
              type="button"
              disabled={uploading || items.length === 0}
              onClick={() => void startUpload()}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-xs font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent)' }}
            >
              <Upload className="h-3.5 w-3.5" />
              {uploading ? 'Индексация...' : `Загрузить (${items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error').length})`}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
