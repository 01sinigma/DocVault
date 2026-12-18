import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  FilePlus2,
  FileUp,
  FolderInput,
  FolderPlus,
  Loader2,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { apiPost, apiUpload } from '../api';
import type { FolderNode, RejectedUploadFile, StagedUploadFile, UploadPreflightResult } from '../types';
import {
  collectFileList,
  computeTargetPreviewPath,
  formatBytes,
  getFileExtension,
  partitionUploadItems,
  SUPPORTED_FORMAT_GROUPS,
  type RawUploadItem,
} from '../utils/upload';
import { FolderTreePicker } from './FolderTreePicker';

interface Props {
  incomingBatch: { id: number; items: RawUploadItem[] } | null;
  folders: FolderNode[];
  supportedExtensions: string[];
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

export function UploadStageModal({
  incomingBatch,
  folders,
  supportedExtensions,
  defaultTopic = '',
  onClose,
  onCompleted,
  notify,
}: Props) {
  const [items, setItems] = useState<StagedUploadFile[]>([]);
  const [rejectedItems, setRejectedItems] = useState<RejectedUploadFile[]>([]);
  const [ignoredSystemCount, setIgnoredSystemCount] = useState(0);
  const [targetTopic, setTargetTopic] = useState(defaultTopic);
  const [customSubfolder, setCustomSubfolder] = useState('');
  const [showFolderTree, setShowFolderTree] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [preflightBusy, setPreflightBusy] = useState(false);
  const [dropHover, setDropHover] = useState(false);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const lastBatchIdRef = useRef<number>(0);

  const effectiveTopic = customSubfolder.trim() || targetTopic;

  function appendRawItems(rawItems: RawUploadItem[]) {
    if (!rawItems || rawItems.length === 0) return;
    const { accepted, rejected, ignoredSystemCount: sysIgnored } = partitionUploadItems(rawItems, supportedExtensions);
    if (sysIgnored > 0) {
      setIgnoredSystemCount((prev) => prev + sysIgnored);
    }
    if (rejected.length > 0) {
      setRejectedItems((prev) => {
        const seen = new Set(prev.map((r) => `${r.relativePath}::${r.size}`));
        const fresh = rejected.filter((r) => !seen.has(`${r.relativePath}::${r.size}`));
        return [...prev, ...fresh];
      });
    }
    if (accepted.length > 0) {
      setItems((prev) => {
        const seen = new Set(prev.map((it) => `${it.relativePath}::${it.file.size}::${it.file.lastModified}`));
        const fresh: StagedUploadFile[] = [];
        accepted.forEach((it, idx) => {
          const sig = `${it.relativePath}::${it.file.size}::${it.file.lastModified}`;
          if (seen.has(sig)) return;
          seen.add(sig);
          fresh.push({
            id: `${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 7)}`,
            file: it.file,
            relativePath: it.relativePath,
            uploadStatus: 'pending',
          });
        });
        return [...prev, ...fresh];
      });
    }
  }

  // Receive initial & subsequent dropped / pasted batches cleanly (once per batch.id)
  useEffect(() => {
    if (!incomingBatch || incomingBatch.id === lastBatchIdRef.current) return;
    lastBatchIdRef.current = incomingBatch.id;
    if (incomingBatch.items.length > 0) {
      appendRawItems(incomingBatch.items);
    }
  }, [incomingBatch?.id, supportedExtensions]);

  const unpreflightedKey = useMemo(
    () =>
      items
        .filter((i) => !i.preflight)
        .map((i) => i.id)
        .join('|'),
    [items],
  );

  // Positional preflight check for newly added items (works reliably even with same filename in subfolders)
  useEffect(() => {
    if (!unpreflightedKey) return;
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
        const res = await apiPost<{ ok: boolean; items: UploadPreflightResult[] }>('/api/upload/preflight', {
          files: reqFiles,
        });
        if (cancelled) return;
        const byId = new Map<string, UploadPreflightResult>();
        pendingItems.forEach((it, idx) => {
          if (res.items[idx]) byId.set(it.id, res.items[idx]);
        });
        setItems((prev) =>
          prev.map((it) => {
            const pf = byId.get(it.id);
            return pf ? { ...it, preflight: pf } : it;
          }),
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
  }, [unpreflightedKey]);

  const pendingQueueCount = items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error').length;

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !uploading) {
        e.preventDefault();
        onClose();
      } else if (e.key === 'Enter' && !uploading && pendingQueueCount > 0) {
        const tag = document.activeElement?.tagName;
        if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT' && tag !== 'BUTTON') {
          e.preventDefault();
          void startUpload();
        }
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  });

  async function startUpload() {
    if (uploading) return;
    const queue = items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error');
    if (queue.length === 0) {
      onClose();
      return;
    }
    setUploading(true);
    let okCount = 0;
    let skippedCount = 0;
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
        } else if (st === 'skipped' || st === 'blocked') {
          skippedCount += 1;
          setItems((prev) =>
            prev.map((x) =>
              x.id === item.id ? { ...x, uploadStatus: 'error', message: `Пропущено: ${String(res.reason || st)}` } : x,
            ),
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
        skippedCount += 1;
        const msg = err instanceof Error ? err.message : String(err);
        setItems((prev) => prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'error', message: msg } : x)));
      }
    }

    setUploading(false);
    await onCompleted(okCount, lastDocId);
    notify(`Обработано файлов: ${okCount} из ${queue.length}`, okCount > 0 ? 'ok' : 'info');
    if (skippedCount === 0) {
      onClose();
    }
  }

  const doneCount = items.filter((i) => i.uploadStatus === 'done' || i.uploadStatus === 'duplicate').length;
  const dupCount = items.filter((i) => i.preflight?.status === 'exact_duplicate').length;
  const totalBytes = items.reduce((acc, it) => acc + (it.file.size || 0), 0);
  const newCount = items.filter((i) => i.preflight?.status === 'new').length;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-3 sm:p-4 backdrop-blur-xs">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Предпросмотр и подтверждение загрузки в DocVault"
        className="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-hidden rounded-xl border shadow-2xl"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b px-5 py-3.5" style={{ borderColor: 'var(--border)' }}>
          <div className="flex items-center gap-2.5">
            <FileUp className="h-5 w-5" style={{ color: 'var(--accent)' }} />
            <div>
              <h2 className="text-sm font-semibold">
                Предпросмотр перед сканированием ({items.length} файл. · {formatBytes(totalBytes)})
              </h2>
              <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                Файлы в data/archive/ и data/originals/ открыты для ОС; индекс и текст шифруются AES-256-GCM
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

        {/* Interactive Drag & Drop + Multi-File / Folder Picker Zone */}
        <div
          onDragEnter={(e) => {
            if (e.dataTransfer?.types?.includes('Files')) setDropHover(true);
          }}
          onDragOver={(e) => {
            if (e.dataTransfer?.types?.includes('Files')) {
              e.preventDefault();
              setDropHover(true);
            }
          }}
          onDragLeave={() => setDropHover(false)}
          onDrop={() => setDropHover(false)}
          className="mx-5 mt-3 rounded-xl border-2 border-dashed p-4 transition-colors"
          style={{
            borderColor: dropHover ? 'var(--accent)' : 'var(--border)',
            background: dropHover ? 'var(--accent-soft)' : 'var(--surface-alt)',
          }}
        >
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 text-xs font-semibold">
                <Upload className="h-4 w-4 shrink-0" style={{ color: 'var(--accent)' }} />
                <span>Перетащите сюда ещё файлы или целые папки с документами (или Ctrl+V)</span>
              </div>
              <div className="mt-1 flex flex-wrap gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                {SUPPORTED_FORMAT_GROUPS.map((g) => (
                  <span key={g.label} className="rounded px-1.5 py-0.5" style={{ background: 'var(--surface)' }}>
                    <strong>{g.label}:</strong> {g.exts.join(', ')}
                  </span>
                ))}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept={supportedExtensions.join(',')}
                className="hidden"
                onChange={(e) => {
                  if (e.target.files?.length) appendRawItems(collectFileList(e.target.files));
                  e.target.value = '';
                }}
              />
              <input
                ref={folderInputRef}
                type="file"
                multiple
                {...({ webkitdirectory: '', directory: '' } as Record<string, string>)}
                className="hidden"
                onChange={(e) => {
                  if (e.target.files?.length) appendRawItems(collectFileList(e.target.files));
                  e.target.value = '';
                }}
              />
              <button
                type="button"
                disabled={uploading}
                onClick={() => fileInputRef.current?.click()}
                className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium disabled:opacity-40"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                <FilePlus2 className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                Выбрать файлы
              </button>
              <button
                type="button"
                disabled={uploading}
                onClick={() => folderInputRef.current?.click()}
                className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium disabled:opacity-40"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                <FolderPlus className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                Выбрать папку
              </button>
            </div>
          </div>
        </div>

        {/* Folder Target */}
        <div className="mt-3 border-y px-5 py-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}>
          <div className="flex flex-wrap items-center gap-2">
            <label className="text-xs font-medium">Целевая папка:</label>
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

          {/* Manifest summary pills */}
          <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
            <span className="rounded px-2 py-0.5 font-medium" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
              К загрузке: {items.length}
            </span>
            {newCount > 0 && (
              <span className="rounded px-2 py-0.5" style={{ background: 'var(--surface)', color: 'var(--text-muted)' }}>
                Новых: {newCount}
              </span>
            )}
            {dupCount > 0 && (
              <>
                <span className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                  <AlertTriangle className="h-3 w-3" />
                  Дубликаты: {dupCount}
                </span>
                {!uploading && (
                  <button
                    type="button"
                    onClick={() => setItems((prev) => prev.filter((i) => i.preflight?.status !== 'exact_duplicate'))}
                    className="underline"
                    style={{ color: 'var(--accent)' }}
                  >
                    Убрать дубликаты
                  </button>
                )}
              </>
            )}
            {rejectedItems.length > 0 && (
              <span className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                <Ban className="h-3 w-3" />
                Пропущено форматов: {rejectedItems.length}
              </span>
            )}
            {ignoredSystemCount > 0 && (
              <span style={{ color: 'var(--text-muted)' }}>
                Служебных файлов скрыто: {ignoredSystemCount}
              </span>
            )}
          </div>
        </div>

        {/* Rejected Unsupported Files Warning Box */}
        {rejectedItems.length > 0 && (
          <div className="mx-5 mt-3 rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)' }}>
            <div className="mb-1.5 flex items-center justify-between font-semibold" style={{ color: 'var(--danger)' }}>
              <span className="flex items-center gap-1.5">
                <Ban className="h-3.5 w-3.5" />
                Неподдерживаемые форматы не будут загружены ({rejectedItems.length})
              </span>
              <button
                type="button"
                onClick={() => setRejectedItems([])}
                className="text-[11px] underline"
              >
                Скрыть список
              </button>
            </div>
            <div className="max-h-24 space-y-1 overflow-auto text-[11px]">
              {rejectedItems.map((r) => (
                <div key={r.id} className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium" style={{ color: 'var(--text)' }}>
                    {r.relativePath}
                  </span>
                  <span className="shrink-0" style={{ color: 'var(--danger)' }}>
                    {r.reason} · {formatBytes(r.size)}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Accepted File Manifest List */}
        <div className="flex-1 space-y-1.5 overflow-auto px-5 py-3">
          {items.map((item) => {
            const ext = getFileExtension(item.file.name).replace(/^\./, '').toUpperCase() || 'FILE';
            const destPreview = computeTargetPreviewPath(effectiveTopic, item.relativePath);
            return (
              <div
                key={item.id}
                className="flex items-center justify-between gap-3 rounded-lg border px-3 py-2 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span
                      className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold"
                      style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                    >
                      {ext}
                    </span>
                    <span className="break-words font-medium">{item.file.name}</span>
                    <span className="shrink-0 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                      {formatBytes(item.file.size)}
                    </span>
                    <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                      → {destPreview}
                    </span>
                  </div>
                  {item.relativePath !== item.file.name && (
                    <div className="mt-0.5 truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                      Путь: {item.relativePath}
                    </div>
                  )}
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
                  {!uploading && (item.uploadStatus === 'pending' || item.uploadStatus === 'error') && (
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
            );
          })}

          {items.length === 0 && (
            <div className="py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {rejectedItems.length > 0
                ? 'Подходящих файлов для сканирования нет. Перетащите или выберите файлы в поддерживаемых форматах.'
                : 'Перетащите файлы или целые папки в область выше, либо выберите их кнопками «Выбрать файлы» / «Выбрать папку».'}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t px-5 py-3" style={{ borderColor: 'var(--border)' }}>
          <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
            {preflightBusy ? 'Проверка дубликатов...' : `Всего к анализу: ${pendingQueueCount} файл.`}
          </div>

          <div className="flex items-center gap-2">
            {uploading && (
              <span className="text-xs font-medium" style={{ color: 'var(--accent)' }}>
                Сканирование {doneCount} / {items.length}...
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
              disabled={uploading || pendingQueueCount === 0}
              onClick={() => void startUpload()}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-xs font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent)' }}
            >
              <Upload className="h-3.5 w-3.5" />
              {uploading ? 'Сканирование и индексация...' : `Подтвердить и просканировать (${pendingQueueCount})`}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
