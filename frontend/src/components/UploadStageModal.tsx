import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  FilePlus2,
  FolderInput,
  FolderPlus,
  Loader2,
  Trash2,
  Upload,
} from 'lucide-react';
import { apiGet, apiPost } from '../api';
import { useI18n } from '../i18n';
import type {
  FolderNode,
  JobStatus,
  RejectedUploadFile,
  StagedUploadFile,
  UploadPreflightResult,
} from '../types';
import {
  ASYNC_UPLOAD_SIZE_THRESHOLD,
  collectDataTransferFiles,
  collectFileList,
  computeSha256Hex,
  computeTargetPreviewPath,
  formatBytes,
  getFileExtension,
  partitionUploadItems,
  SUPPORTED_FORMAT_GROUPS,
  uploadStagedFile,
  type RawUploadItem,
} from '../utils/upload';
import { FolderTreePicker } from './FolderTreePicker';
import { Modal } from './Modal';

interface Props {
  incomingBatch: { id: number; items: RawUploadItem[] } | null;
  folders: FolderNode[];
  supportedExtensions: string[];
  defaultTopic?: string;
  onClose: () => void;
  onCompleted: (uploadedCount: number, lastDocId?: string) => Promise<void> | void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

function isAbortError(err: unknown): boolean {
  return (err instanceof DOMException && err.name === 'AbortError') || (err instanceof Error && err.name === 'AbortError');
}

function sleepAbortable(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('Aborted', 'AbortError'));
      return;
    }
    const timer = window.setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      window.clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    signal?.addEventListener('abort', onAbort, { once: true });
  });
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
  const { t, topicLabel } = useI18n();
  const [items, setItems] = useState<StagedUploadFile[]>([]);
  const [rejectedItems, setRejectedItems] = useState<RejectedUploadFile[]>([]);
  const [ignoredSystemCount, setIgnoredSystemCount] = useState(0);
  const [targetTopic, setTargetTopic] = useState(defaultTopic);
  const [customSubfolder, setCustomSubfolder] = useState('');
  const [showFolderTree, setShowFolderTree] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [activeJob, setActiveJob] = useState<JobStatus | null>(null);
  const [preflightBusy, setPreflightBusy] = useState(false);
  const [dropHover, setDropHover] = useState(false);

  const fileInputRef = useRef<HTMLInputElement>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const lastBatchIdRef = useRef<number>(0);
  const abortControllerRef = useRef<AbortController | null>(null);
  const activeJobIdRef = useRef<string | null>(null);
  const cancelledRef = useRef(false);

  const effectiveTopic = customSubfolder.trim() || targetTopic;

  useEffect(() => {
    return () => {
      cancelledRef.current = true;
      abortControllerRef.current?.abort();
    };
  }, []);

  function appendRawItems(rawItems: RawUploadItem[]) {
    if (!rawItems || rawItems.length === 0) return;
    const { accepted, rejected, ignoredSystemCount: sysIgnored } = partitionUploadItems(rawItems, supportedExtensions, t);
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

  useEffect(() => {
    if (!unpreflightedKey) return;
    const controller = new AbortController();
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
        if (controller.signal.aborted) return;
        const res = await apiPost<{ ok: boolean; items: UploadPreflightResult[] }>(
          '/api/upload/preflight',
          { files: reqFiles },
          { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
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
        // Ignore non-fatal or aborted preflight requests
      } finally {
        if (!controller.signal.aborted) setPreflightBusy(false);
      }
    })();

    return () => {
      controller.abort();
    };
  }, [unpreflightedKey]);

  const pendingQueueCount = items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error').length;

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Enter' && !uploading && pendingQueueCount > 0) {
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

  function applyUploadResult(itemId: string, res: Record<string, unknown>): { ok: boolean; skipped: boolean; docId?: string } {
    const st = String(res.status || '');
    if (st === 'duplicate') {
      setItems((prev) =>
        prev.map((x) => (x.id === itemId ? { ...x, uploadStatus: 'duplicate', message: t('uploadStatusDuplicate') } : x)),
      );
      return { ok: false, skipped: false };
    }
    if (st === 'skipped' || st === 'blocked') {
      setItems((prev) =>
        prev.map((x) =>
          x.id === itemId ? { ...x, uploadStatus: 'error', message: t('uploadStatusSkipped', { reason: String(res.reason || st) }) } : x,
        ),
      );
      return { ok: false, skipped: true };
    }
    const docId = typeof res.doc_id === 'string' ? res.doc_id : undefined;
    const dstLabel = topicLabel(String(res.topic || effectiveTopic || '')) || t('autoDetectTopic');
    setItems((prev) =>
      prev.map((x) =>
        x.id === itemId
          ? { ...x, uploadStatus: 'done', message: t('uploadStatusAdded', { topic: dstLabel }) }
          : x,
      ),
    );
    return { ok: true, skipped: false, docId };
  }

  async function pollJobUntilDone(jobId: string, signal: AbortSignal): Promise<JobStatus> {
    while (true) {
      if (signal.aborted || cancelledRef.current) {
        throw new DOMException('Aborted', 'AbortError');
      }
      const job = await apiGet<JobStatus>(`/api/jobs/${encodeURIComponent(jobId)}`, { signal });
      setActiveJob(job);
      if (job.status === 'done' || job.status === 'error' || job.status === 'cancelled') {
        return job;
      }
      await sleepAbortable(450, signal);
    }
  }

  async function handleCancelUpload() {
    if (!uploading || cancelling) return;
    setCancelling(true);
    cancelledRef.current = true;
    const currentJobId = activeJobIdRef.current;
    if (currentJobId) {
      await apiPost(`/api/jobs/${encodeURIComponent(currentJobId)}/cancel`).catch(() => undefined);
    }
    abortControllerRef.current?.abort();
  }

  async function startUpload() {
    if (uploading) return;
    const queue = items.filter((i) => i.uploadStatus === 'pending' || i.uploadStatus === 'error');
    if (queue.length === 0) {
      onClose();
      return;
    }

    const controller = new AbortController();
    abortControllerRef.current = controller;
    cancelledRef.current = false;
    activeJobIdRef.current = null;
    setCancelling(false);
    setActiveJob(null);
    setUploading(true);

    const useAsync = queue.length > 1 || queue.some((it) => it.file.size >= ASYNC_UPLOAD_SIZE_THRESHOLD);
    let okCount = 0;
    let skippedCount = 0;
    let lastDocId: string | undefined;

    for (const item of queue) {
      if (cancelledRef.current || controller.signal.aborted) break;

      setItems((prev) =>
        prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'uploading', message: t('uploadStatusIndexing') } : x)),
      );
      try {
        const res = await uploadStagedFile(item.file, effectiveTopic, item.relativePath, {
          asyncMode: useAsync,
          signal: controller.signal,
        });

        if (res.queued && typeof res.job_id === 'string' && res.job_id) {
          activeJobIdRef.current = res.job_id;
          const job = await pollJobUntilDone(res.job_id, controller.signal);
          activeJobIdRef.current = null;

          if (job.status === 'cancelled') {
            cancelledRef.current = true;
            setItems((prev) =>
              prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'pending', message: undefined } : x)),
            );
            break;
          }
          if (job.status === 'error') {
            skippedCount += 1;
            const errMsg = typeof job.error === 'string' && job.error ? job.error : 'Upload job failed';
            setItems((prev) => prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'error', message: errMsg } : x)));
            continue;
          }
          const jobResult = (job.result && typeof job.result === 'object' ? job.result : {}) as Record<string, unknown>;
          const applied = applyUploadResult(item.id, jobResult);
          if (applied.ok) okCount += 1;
          if (applied.skipped) skippedCount += 1;
          if (applied.docId) lastDocId = applied.docId;
        } else {
          const applied = applyUploadResult(item.id, res as Record<string, unknown>);
          if (applied.ok) okCount += 1;
          if (applied.skipped) skippedCount += 1;
          if (applied.docId) lastDocId = applied.docId;
        }
      } catch (err) {
        activeJobIdRef.current = null;
        if (isAbortError(err) || cancelledRef.current) {
          setItems((prev) =>
            prev.map((x) => (x.uploadStatus === 'uploading' ? { ...x, uploadStatus: 'pending', message: undefined } : x)),
          );
          break;
        }
        skippedCount += 1;
        const msg = err instanceof Error ? err.message : String(err);
        setItems((prev) => prev.map((x) => (x.id === item.id ? { ...x, uploadStatus: 'error', message: msg } : x)));
      }
    }

    const wasCancelled = cancelledRef.current;
    activeJobIdRef.current = null;
    abortControllerRef.current = null;
    setActiveJob(null);
    setUploading(false);
    setCancelling(false);

    if (okCount > 0 || !wasCancelled) {
      await onCompleted(okCount, lastDocId);
    }
    if (!wasCancelled) {
      notify(t('uploadCompletedNotify', { ok: okCount, total: queue.length }), okCount > 0 ? 'ok' : 'info');
      if (skippedCount === 0) {
        onClose();
      }
    }
  }

  const doneCount = items.filter((i) => i.uploadStatus === 'done' || i.uploadStatus === 'duplicate').length;
  const dupCount = items.filter((i) => i.preflight?.status === 'exact_duplicate').length;
  const totalBytes = items.reduce((acc, it) => acc + (it.file.size || 0), 0);
  const newCount = items.filter((i) => i.preflight?.status === 'new').length;
  const jobTotal = Number(activeJob?.total || 0);
  const jobCurrent = Number(activeJob?.current || 0);

  return (
    <Modal
      open={true}
      onClose={() => {
        if (!uploading) onClose();
      }}
      title={t('uploadModalTitle', { count: items.length, size: formatBytes(totalBytes) })}
      maxWidth="max-w-3xl"
    >
      <div className="flex max-h-[78vh] flex-col gap-3 p-4 sm:p-5">
        <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
          {t('uploadModalSub')}
        </p>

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
          onDrop={(e) => {
            if (!e.dataTransfer?.types?.includes('Files')) return;
            e.preventDefault();
            e.stopPropagation();
            setDropHover(false);
            if (!uploading) {
              void collectDataTransferFiles(e.dataTransfer).then(appendRawItems);
            }
          }}
          className="rounded-xl border-2 border-dashed p-3.5 transition-colors"
          style={{
            borderColor: dropHover ? 'var(--accent)' : 'var(--border)',
            background: dropHover ? 'var(--accent-soft)' : 'var(--surface-alt)',
          }}
        >
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 text-xs font-semibold">
                <Upload className="h-4 w-4 shrink-0" style={{ color: 'var(--accent)' }} />
                <span>{t('uploadDropMore')}</span>
              </div>
              <div className="mt-1 flex flex-wrap gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                {SUPPORTED_FORMAT_GROUPS.map((g) => (
                  <span key={g.labelKey} className="rounded px-1.5 py-0.5" style={{ background: 'var(--surface)' }}>
                    <strong>{t(g.labelKey)}:</strong> {g.exts.join(', ')}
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
                {t('selectFilesBtn')}
              </button>
              <button
                type="button"
                disabled={uploading}
                onClick={() => folderInputRef.current?.click()}
                className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium disabled:opacity-40"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                <FolderPlus className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                {t('selectFolderBtn')}
              </button>
            </div>
          </div>
        </div>

        <div className="rounded-lg border px-3.5 py-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}>
          <div className="flex flex-wrap items-center gap-2">
            <label className="text-xs font-medium">{t('targetFolderLabel')}</label>
            <input
              type="text"
              value={customSubfolder}
              onChange={(e) => setCustomSubfolder(e.target.value)}
              disabled={uploading}
              placeholder={targetTopic ? topicLabel(targetTopic) : t('targetFolderPlaceholder')}
              className="min-w-56 flex-1 rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => setShowFolderTree((v) => !v)}
              className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs font-medium disabled:opacity-40"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
            >
              <FolderInput className="h-3.5 w-3.5" />
              {t('folderTreeBtn', { count: folders.length })}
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

          <div className="mt-2 flex flex-wrap items-center gap-2 text-[11px]">
            <span className="rounded px-2 py-0.5 font-medium" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
              {t('manifestToUpload', { count: items.length })}
            </span>
            {newCount > 0 && (
              <span className="rounded px-2 py-0.5" style={{ background: 'var(--surface)', color: 'var(--text-muted)' }}>
                {t('manifestNew', { count: newCount })}
              </span>
            )}
            {dupCount > 0 && (
              <>
                <span className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                  <AlertTriangle className="h-3 w-3" />
                  {t('manifestDuplicates', { count: dupCount })}
                </span>
                {!uploading && (
                  <button
                    type="button"
                    onClick={() => setItems((prev) => prev.filter((i) => i.preflight?.status !== 'exact_duplicate'))}
                    className="underline"
                    style={{ color: 'var(--accent)' }}
                  >
                    {t('manifestRemoveDuplicates')}
                  </button>
                )}
              </>
            )}
            {rejectedItems.length > 0 && (
              <span className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                <Ban className="h-3 w-3" />
                {t('manifestSkippedFormats', { count: rejectedItems.length })}
              </span>
            )}
            {ignoredSystemCount > 0 && (
              <span style={{ color: 'var(--text-muted)' }}>
                {t('manifestIgnoredSys', { count: ignoredSystemCount })}
              </span>
            )}
          </div>
        </div>

        {rejectedItems.length > 0 && (
          <div className="rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)' }}>
            <div className="mb-1.5 flex items-center justify-between font-semibold" style={{ color: 'var(--danger)' }}>
              <span className="flex items-center gap-1.5">
                <Ban className="h-3.5 w-3.5" />
                {t('unsupportedFilesHeader', { count: rejectedItems.length })}
              </span>
              <button type="button" onClick={() => setRejectedItems([])} className="text-[11px] underline">
                {t('hideList')}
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

        <div className="min-h-[120px] flex-1 space-y-1.5 overflow-auto pr-0.5">
          {items.map((item) => {
            const ext = getFileExtension(item.file.name).replace(/^\./, '').toUpperCase() || 'FILE';
            const destPreview = computeTargetPreviewPath(
              effectiveTopic ? topicLabel(effectiveTopic) : '',
              item.relativePath,
              t('autoDetectTopic'),
            );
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
                      {t('manifestPathPrefix', { path: item.relativePath })}
                    </div>
                  )}
                  <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px]">
                    {item.preflight?.status === 'exact_duplicate' && (
                      <span style={{ color: 'var(--warn)' }}>
                        {t('exactDuplicateText', {
                          name: item.preflight.duplicate_filename || '',
                          topic: topicLabel(item.preflight.duplicate_topic || ''),
                        })}
                      </span>
                    )}
                    {item.preflight?.status === 'name_match' && (
                      <span style={{ color: 'var(--text-muted)' }}>
                        {t('nameMatchText', { topic: topicLabel(item.preflight.duplicate_topic || '') })}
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
                      aria-label={t('removeFromQueueAria', { name: item.file.name })}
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
              {rejectedItems.length > 0 ? t('uploadEmptyRejected') : t('uploadEmptyHint')}
            </div>
          )}
        </div>

        {uploading && activeJob && (
          <div className="rounded-lg border px-3 py-2 text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}>
            <div className="flex items-center justify-between gap-2">
              <span className="font-medium" style={{ color: 'var(--text)' }}>
                {activeJob.phase || activeJob.status}
                {activeJob.detail ? ` · ${activeJob.detail}` : ''}
              </span>
              {jobTotal > 0 && (
                <span style={{ color: 'var(--text-muted)' }}>
                  {jobCurrent} / {jobTotal}
                </span>
              )}
            </div>
            <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full" style={{ background: 'var(--border)' }}>
              <div
                className="h-full transition-all"
                style={{
                  background: 'var(--accent)',
                  width: `${items.length > 0 ? Math.min(100, Math.round(((doneCount + (jobTotal > 0 ? jobCurrent / jobTotal : 0.2)) / items.length) * 100)) : 0}%`,
                }}
              />
            </div>
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
          <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
            {preflightBusy ? t('checkingDuplicates') : t('totalToAnalyze', { count: pendingQueueCount })}
          </div>

          <div className="flex items-center gap-2">
            {uploading && (
              <span className="text-xs font-medium" style={{ color: 'var(--accent)' }}>
                {t('scanningProgress', { done: doneCount, total: items.length })}
              </span>
            )}
            {uploading ? (
              <button
                type="button"
                disabled={cancelling}
                onClick={() => void handleCancelUpload()}
                className="rounded-lg border px-3.5 py-1.5 text-xs font-medium disabled:opacity-40"
                style={{ borderColor: 'var(--danger)', color: 'var(--danger)' }}
              >
                {t('cancelUpload')}
              </button>
            ) : (
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg border px-3.5 py-1.5 text-xs font-medium"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
            )}
            <button
              type="button"
              disabled={uploading || pendingQueueCount === 0}
              onClick={() => void startUpload()}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 text-xs font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent-solid)' }}
            >
              <Upload className="h-3.5 w-3.5" />
              {uploading ? t('scanningBtnBusy') : t('confirmScanBtn', { count: pendingQueueCount })}
            </button>
          </div>
        </div>
      </div>
    </Modal>
  );
}
