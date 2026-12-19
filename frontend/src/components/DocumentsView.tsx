import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  BookOpen,
  Calendar,
  Check,
  CheckSquare,
  Download,
  ExternalLink,
  Eye,
  FileArchive,
  FilePlus2,
  FileSearch,
  FolderInput,
  FolderOpen,
  FolderPlus,
  Lock,
  Network,
  Pencil,
  RefreshCw,
  Search,
  Sparkles,
  Table2,
  Tag,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { apiDownloadZip, apiGet, apiOpenNative, apiPatch, apiPost, apiRevealInOs } from '../api';
import { useI18n } from '../i18n';
import type {
  DocDetail,
  DocInnerTab,
  DocItem,
  FolderNode,
  QuarantineItem,
  StatusInfo,
  TagDefinition,
} from '../types';
import { collectFileList, formatBytes, SUPPORTED_FORMAT_GROUPS, type RawUploadItem } from '../utils/upload';
import { FolderTreePicker } from './FolderTreePicker';
import { ReviewStatusBadge } from './ReviewStatusBadge';
import { SafeMarkdown } from './SafeMarkdown';

interface Props {
  docs: DocItem[];
  folders: FolderNode[];
  tagDefs: TagDefinition[];
  quarantine: QuarantineItem[];
  status: StatusInfo | null;
  supportedExtensions: string[];
  selectedDocId: string;
  focusPageNum: number;
  initialInnerTab?: DocInnerTab;
  activeFolderPath: string;
  onSelectFolder: (path: string) => void;
  onSelectDoc: (docId: string, page?: number) => void;
  onOpenUpload: (initial?: RawUploadItem[]) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function DocumentsView({
  docs,
  folders,
  tagDefs,
  quarantine,
  status,
  supportedExtensions,
  selectedDocId,
  focusPageNum,
  initialInnerTab = 'overview',
  activeFolderPath,
  onSelectFolder,
  onSelectDoc,
  onOpenUpload,
  onRefresh,
  notify,
}: Props) {
  const { t, topicLabel, entityLabel, formatNumber } = useI18n();
  const [searchQ, setSearchQ] = useState('');
  const [reviewFilter, setReviewFilter] = useState<'all' | 'pending' | 'verified' | 'recheck'>('all');
  const [detail, setDetail] = useState<DocDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [innerTab, setInnerTab] = useState<DocInnerTab>(initialInnerTab);
  const [brokenImgPages, setBrokenImgPages] = useState<Record<number, boolean>>({});
  const [pageSearchQ, setPageSearchQ] = useState('');
  const [dropHover, setDropHover] = useState(false);

  const inlineFileInputRef = useRef<HTMLInputElement>(null);
  const inlineFolderInputRef = useRef<HTMLInputElement>(null);

  const [folderModal, setFolderModal] = useState<{ mode: 'create' | 'rename'; path: string; input: string } | null>(null);

  const [moveModal, setMoveModal] = useState<{
    docId: string;
    filename: string;
    topic: string;
    summary: string;
    docDate: string;
  } | null>(null);

  // Bulk selection state & modals
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkMoveTopic, setBulkMoveTopic] = useState('');
  const [bulkMoveModalOpen, setBulkMoveModalOpen] = useState(false);
  const [bulkDeleteModalOpen, setBulkDeleteModalOpen] = useState(false);
  const [bulkDeleteOriginals, setBulkDeleteOriginals] = useState(false);

  const [newTagType, setNewTagType] = useState('doc_number');
  const [newTagVal, setNewTagVal] = useState('');
  const [zipBusy, setZipBusy] = useState(false);

  const pageRefs = useRef<Record<number, HTMLDivElement | null>>({});

  useEffect(() => {
    const valid = new Set(docs.map((d) => d.doc_id));
    setSelectedIds((prev) => prev.filter((id) => valid.has(id)));
  }, [docs]);

  const filteredDocs = useMemo(() => {
    const q = searchQ.trim().toLowerCase();
    const prefix = activeFolderPath ? `${activeFolderPath}/` : '';
    return docs.filter((d) => {
      if (activeFolderPath && d.topic !== activeFolderPath && !d.topic.startsWith(prefix)) {
        return false;
      }
      const ast = d.analysis_status || (d.quality_tier?.startsWith('high:') && d.quality_tier.includes('agent') ? 'verified_agent' : 'raw');
      if (reviewFilter === 'pending' && ast === 'verified_agent') return false;
      if (reviewFilter === 'verified' && ast !== 'verified_agent') return false;
      if (reviewFilter === 'recheck' && ast !== 'needs_recheck' && !d.recheck_requested) return false;
      if (q) {
        const hay = `${d.filename} ${d.original_filename || ''} ${d.topic} ${topicLabel(d.topic)} ${d.summary}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [docs, activeFolderPath, reviewFilter, searchQ, topicLabel]);

  const effectiveDocId = useMemo(() => {
    if (selectedDocId && docs.some((d) => d.doc_id === selectedDocId)) return selectedDocId;
    return filteredDocs[0]?.doc_id || docs[0]?.doc_id || '';
  }, [selectedDocId, docs, filteredDocs]);

  async function loadDetail(docId: string) {
    if (!docId) {
      setDetail(null);
      return;
    }
    setLoadingDetail(true);
    setBrokenImgPages({});
    setPageSearchQ('');
    try {
      const res = await apiGet<DocDetail>(`/api/documents/${encodeURIComponent(docId)}`);
      setDetail(res);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setLoadingDetail(false);
    }
  }

  useEffect(() => {
    void loadDetail(effectiveDocId);
  }, [effectiveDocId]);

  useEffect(() => {
    if (focusPageNum > 1) {
      setInnerTab('markdown');
    } else if (initialInnerTab) {
      setInnerTab(initialInnerTab);
    }
  }, [effectiveDocId, focusPageNum, initialInnerTab]);

  useEffect(() => {
    if (!detail || focusPageNum <= 1 || innerTab !== 'markdown') return;
    const el = pageRefs.current[focusPageNum];
    if (el) {
      window.setTimeout(() => el.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
    }
  }, [detail?.doc_id, focusPageNum, innerTab]);

  function jumpToPage(pageNum: number) {
    setInnerTab('markdown');
    onSelectDoc(effectiveDocId, pageNum);
    window.setTimeout(() => {
      const el = pageRefs.current[pageNum];
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 80);
  }

  function toggleDocSelected(docId: string) {
    setSelectedIds((prev) => (prev.includes(docId) ? prev.filter((x) => x !== docId) : [...prev, docId]));
  }

  function toggleSelectAllFiltered() {
    const fIds = filteredDocs.map((d) => d.doc_id);
    const allChosen = fIds.length > 0 && fIds.every((id) => selectedIds.includes(id));
    if (allChosen) {
      const fSet = new Set(fIds);
      setSelectedIds((prev) => prev.filter((id) => !fSet.has(id)));
    } else {
      setSelectedIds(Array.from(new Set([...selectedIds, ...fIds])));
    }
  }

  async function handleOpenNative(docId: string, prefer: 'archive' | 'original' = 'archive') {
    try {
      const res = await apiOpenNative(docId, prefer);
      notify(t('openFileOk', { name: res.filename }), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleReveal(docId: string, prefer: 'archive' | 'original' = 'archive') {
    try {
      const res = await apiRevealInOs(docId, prefer);
      notify(t('showInFolderOk', { name: res.filename }), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveFolderModal(e: React.FormEvent) {
    e.preventDefault();
    if (!folderModal || !folderModal.input.trim()) return;
    try {
      if (folderModal.mode === 'create') {
        const fullPath = folderModal.path ? `${folderModal.path}/${folderModal.input.trim()}` : folderModal.input.trim();
        await apiPost('/api/folders', { path: fullPath });
        onSelectFolder(fullPath);
        notify(t('folderCreatedOk', { path: topicLabel(fullPath) }), 'ok');
      } else {
        await apiPatch('/api/folders', { old_path: folderModal.path, new_path: folderModal.input.trim() });
        onSelectFolder(folderModal.input.trim());
        notify(t('folderRenamedOk'), 'ok');
      }
      setFolderModal(null);
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveMoveModal(e: React.FormEvent) {
    e.preventDefault();
    if (!moveModal) return;
    try {
      await apiPatch(`/api/documents/${encodeURIComponent(moveModal.docId)}/metadata`, {
        topic: moveModal.topic.trim() || undefined,
        summary: moveModal.summary,
        doc_date: moveModal.docDate.trim(),
        lock_edited_fields: true,
      });
      notify(t('metadataSavedOk'), 'ok');
      const curId = moveModal.docId;
      setMoveModal(null);
      await onRefresh();
      await loadDetail(curId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleDownloadZip(targetIds?: string[]) {
    const ids = targetIds && targetIds.length > 0 ? targetIds : filteredDocs.map((d) => d.doc_id);
    if (zipBusy || ids.length === 0) return;
    setZipBusy(true);
    try {
      await apiDownloadZip(ids, targetIds ? '' : activeFolderPath, true);
      notify(t('zipDownloadedOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setZipBusy(false);
    }
  }

  async function handleBulkRecheck() {
    if (selectedIds.length === 0 || bulkBusy) return;
    setBulkBusy(true);
    try {
      const res = await apiPost<{ updated_count: number }>('/api/documents/bulk-action', {
        doc_ids: selectedIds,
        action: 'recheck',
        reason: 'Bulk recheck requested from Web UI',
      });
      notify(t('bulkRecheckNotifyOk', { count: res.updated_count ?? selectedIds.length }), 'ok');
      await onRefresh();
      if (effectiveDocId) await loadDetail(effectiveDocId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
    }
  }

  async function handleBulkMove(e: React.FormEvent) {
    e.preventDefault();
    if (!bulkMoveTopic.trim() || selectedIds.length === 0 || bulkBusy) return;
    setBulkBusy(true);
    try {
      const res = await apiPost<{ updated_count: number }>('/api/documents/bulk-action', {
        doc_ids: selectedIds,
        action: 'move',
        topic: bulkMoveTopic.trim(),
      });
      setBulkMoveModalOpen(false);
      setBulkMoveTopic('');
      setSelectedIds([]);
      notify(t('bulkMoveNotifyOk', { count: res.updated_count ?? 0 }), 'ok');
      await onRefresh();
      if (effectiveDocId) await loadDetail(effectiveDocId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
    }
  }

  async function handleBulkDelete(e: React.FormEvent) {
    e.preventDefault();
    if (selectedIds.length === 0 || bulkBusy) return;
    setBulkBusy(true);
    try {
      const res = await apiPost<{ deleted_count: number }>('/api/documents/bulk-action', {
        doc_ids: selectedIds,
        action: 'delete',
        delete_archive_files: true,
        delete_original_files: bulkDeleteOriginals,
      });
      setBulkDeleteModalOpen(false);
      setBulkDeleteOriginals(false);
      setSelectedIds([]);
      if (detail && selectedIds.includes(detail.doc_id)) {
        setDetail(null);
      }
      notify(t('bulkDeletedOk', { count: res.deleted_count ?? 0 }), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
    }
  }

  const groupedEntities = useMemo(() => {
    if (!detail?.entities?.length) return [];
    const groups = new Map<string, Array<{ value: string; pages: number[] }>>();
    const seen = new Map<string, Set<number>>();
    for (const ent of detail.entities) {
      const k = `${ent.entity_type}::${ent.value}`;
      if (!seen.has(k)) {
        seen.set(k, new Set([ent.page_num]));
        const arr = groups.get(ent.entity_type) || [];
        arr.push({ value: ent.value, pages: [] });
        groups.set(ent.entity_type, arr);
      } else {
        seen.get(k)!.add(ent.page_num);
      }
    }
    return Array.from(groups.entries()).map(([entityType, items]) => ({
      entityType,
      label: entityLabel(entityType),
      items: items.map((it) => ({
        value: it.value,
        pages: Array.from(seen.get(`${entityType}::${it.value}`) || []).sort((a, b) => a - b),
      })),
    }));
  }, [detail?.entities, entityLabel]);

  const groupedTags = useMemo(() => {
    if (!detail?.tags?.length) return [];
    const groups = new Map<string, { label: string; items: DocDetail['tags'] }>();
    for (const tg of detail.tags) {
      if (tg.status === 'rejected') continue;
      const g = groups.get(tg.tag_type) || { label: tg.label || tg.tag_type, items: [] };
      g.items.push(tg);
      groups.set(tg.tag_type, g);
    }
    return Array.from(groups.entries()).map(([tagType, val]) => ({ tagType, ...val }));
  }, [detail?.tags]);

  const visiblePages = useMemo(() => {
    if (!detail?.pages) return [];
    const q = pageSearchQ.trim().toLowerCase();
    if (!q) return detail.pages;
    return detail.pages.filter((p) => (p.text || '').toLowerCase().includes(q) || String(p.page_num) === q);
  }, [detail?.pages, pageSearchQ]);

  const es = detail?.extraction_stats;
  const textSnippet = useMemo(() => {
    if (!detail) return '';
    const firstNonEmpty = detail.pages.find((p) => (p.text || '').trim().length > 0)?.text || detail.full_markdown || '';
    const cleaned = firstNonEmpty
      .replace(/<!--\s*Page\s+\d+\s*-->/g, '')
      .replace(
        /!\[([^\]]*)\]\((?!https?:\/\/|\/api\/|data:)([^)\s]+?\.(?:png|jpe?g|webp|gif|bmp|svg))\)/gi,
        (_m, alt: string, imgPath: string) =>
          alt?.trim() ? `[${alt.trim()}]` : `[${(imgPath || 'image').split('/').pop() || 'image'}]`,
      )
      .trim();
    return cleaned.length > 560 ? `${cleaned.slice(0, 560)}…` : cleaned;
  }, [detail]);

  return (
    <div className="space-y-4">
      {/* Top Direct Multi-File / Folder Dropzone */}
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
        className="rounded-xl border-2 border-dashed px-4 py-3 transition-colors"
        style={{
          borderColor: dropHover ? 'var(--accent)' : 'var(--border)',
          background: dropHover ? 'var(--accent-soft)' : 'var(--surface)',
        }}
      >
        <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 text-xs font-semibold">
              <Upload className="h-4 w-4 shrink-0" style={{ color: 'var(--accent)' }} />
              <span>{t('dropzoneHeadline')}</span>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
              <span>{t('dropzoneSubline')}</span>
              {SUPPORTED_FORMAT_GROUPS.map((g) => (
                <span key={g.labelKey} className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)' }}>
                  {g.exts.join(' ')}
                </span>
              ))}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <input
              ref={inlineFileInputRef}
              type="file"
              multiple
              accept={supportedExtensions.join(',')}
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) onOpenUpload(collectFileList(e.target.files));
                e.target.value = '';
              }}
            />
            <input
              ref={inlineFolderInputRef}
              type="file"
              multiple
              {...({ webkitdirectory: '', directory: '' } as Record<string, string>)}
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) onOpenUpload(collectFileList(e.target.files));
                e.target.value = '';
              }}
            />
            <button
              type="button"
              onClick={() => inlineFileInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              <FilePlus2 className="h-3.5 w-3.5" />
              {t('selectFilesBtn')}
            </button>
            <button
              type="button"
              onClick={() => inlineFolderInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <FolderPlus className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
              {t('selectFolderBtn')}
            </button>
          </div>
        </div>
      </div>

      {/* Top Quarantine alert */}
      {quarantine.length > 0 && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          <span className="flex items-center gap-2 font-medium">
            <AlertCircle className="h-4 w-4 shrink-0" />
            {t('quarantineBanner', { count: quarantine.length, files: quarantine.map((q) => q.filename).join(', ') })}
          </span>
          <button
            type="button"
            onClick={async () => {
              for (const q of quarantine) {
                await apiPost('/api/quarantine/retry', { filename: q.filename, password: '' });
              }
              await onRefresh();
            }}
            className="rounded-md border px-2.5 py-1 font-medium"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          >
            {t('quarantineRetryBtn')}
          </button>
        </div>
      )}

      {/* 3-pane layout */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[240px_345px_1fr]">
        {/* Pane 1: Nested Folder Tree */}
        <aside
          className="rounded-xl border p-3"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="mb-2 flex items-center justify-between">
            <span className="text-xs font-semibold">{t('archiveFoldersHeader')}</span>
            <button
              type="button"
              onClick={() => setFolderModal({ mode: 'create', path: activeFolderPath, input: '' })}
              className="inline-flex items-center gap-1 rounded px-1.5 py-1 text-[11px] font-medium hover:bg-black/5"
              style={{ color: 'var(--accent)' }}
              title={t('newFolderBtnTitle')}
            >
              <FolderPlus className="h-3.5 w-3.5" />
              {t('newFolderBtn')}
            </button>
          </div>
          <div className="max-h-[420px] overflow-auto">
            <FolderTreePicker
              folders={folders}
              selectedPath={activeFolderPath}
              onSelect={onSelectFolder}
              totalDocumentsCount={status?.stats?.documents ?? docs.length}
              onCreateFolder={(parent) => setFolderModal({ mode: 'create', path: parent, input: '' })}
              onRenameFolder={(p) => setFolderModal({ mode: 'rename', path: p, input: p })}
            />
          </div>
        </aside>

        {/* Pane 2: Document List + Bulk Selection */}
        <section
          className="flex flex-col rounded-xl border"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="space-y-2 border-b p-3" style={{ borderColor: 'var(--border)' }}>
            <div className="relative">
              <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
              <input
                type="text"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                placeholder={t('filterDocsPlaceholder')}
                className="w-full rounded-lg border py-1.5 pr-7 pl-8 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
              {searchQ && (
                <button
                  type="button"
                  onClick={() => setSearchQ('')}
                  className="absolute top-1.5 right-2 rounded p-0.5 hover:bg-black/10"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-1.5">
              <div className="flex flex-wrap gap-1 text-[11px]">
                {([
                  ['all', t('filterAll')],
                  ['pending', t('filterPending')],
                  ['verified', t('filterVerified')],
                  ['recheck', t('filterRecheck')],
                ] as const).map(([val, lbl]) => (
                  <button
                    key={val}
                    type="button"
                    onClick={() => setReviewFilter(val)}
                    className="rounded px-2 py-1 font-medium"
                    style={{
                      background: reviewFilter === val ? 'var(--accent-soft)' : 'var(--surface-alt)',
                      color: reviewFilter === val ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
              <div className="flex items-center gap-1">
                {filteredDocs.length > 0 && (
                  <button
                    type="button"
                    onClick={toggleSelectAllFiltered}
                    className="rounded border px-2 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    {t('selectAllFiltered')}
                  </button>
                )}
                <button
                  type="button"
                  disabled={zipBusy || filteredDocs.length === 0}
                  onClick={() => void handleDownloadZip()}
                  className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  title={t('zipFilteredTitle')}
                >
                  <FileArchive className="h-3 w-3" />
                  ZIP ({filteredDocs.length})
                </button>
              </div>
            </div>

            {/* Bulk Actions Toolbar */}
            {selectedIds.length > 0 && (
              <div
                className="flex flex-wrap items-center justify-between gap-1.5 rounded-lg border px-2.5 py-2 text-[11px]"
                style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)' }}
              >
                <span className="font-semibold" style={{ color: 'var(--accent)' }}>
                  {t('selectedCountBadge', { count: selectedIds.length })}
                </span>
                <div className="flex flex-wrap items-center gap-1">
                  <button
                    type="button"
                    disabled={bulkBusy || zipBusy}
                    onClick={() => void handleDownloadZip(selectedIds)}
                    className="rounded border px-1.5 py-0.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {t('bulkZipBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={bulkBusy}
                    onClick={() => {
                      setBulkMoveTopic(activeFolderPath || '');
                      setBulkMoveModalOpen(true);
                    }}
                    className="rounded border px-1.5 py-0.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {t('bulkMoveBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={bulkBusy}
                    onClick={() => void handleBulkRecheck()}
                    className="rounded border px-1.5 py-0.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {t('bulkRecheckBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={bulkBusy}
                    onClick={() => setBulkDeleteModalOpen(true)}
                    className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--danger)' }}
                  >
                    <Trash2 className="h-3 w-3" />
                    {t('bulkDeleteBtn')}
                  </button>
                  <button
                    type="button"
                    onClick={() => setSelectedIds([])}
                    className="px-1 underline"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    {t('bulkClearBtn')}
                  </button>
                </div>
              </div>
            )}
          </div>

          <div className="max-h-[680px] flex-1 divide-y overflow-auto" style={{ borderColor: 'var(--border)' }}>
            {filteredDocs.map((d) => {
              const active = d.doc_id === effectiveDocId;
              const checked = selectedIds.includes(d.doc_id);
              return (
                <div
                  key={d.doc_id}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSelectDoc(d.doc_id, 1)}
                  onDoubleClick={() => void handleOpenNative(d.doc_id, 'archive')}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') onSelectDoc(d.doc_id, 1);
                  }}
                  title={t('docRowTitle')}
                  className="group cursor-pointer p-3 transition-colors outline-none"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    borderColor: 'var(--border)',
                  }}
                >
                  <div className="flex items-start justify-between gap-2">
                    <input
                      type="checkbox"
                      checked={checked}
                      onClick={(e) => e.stopPropagation()}
                      onChange={() => toggleDocSelected(d.doc_id)}
                      className="mt-1 shrink-0 cursor-pointer"
                      aria-label={d.filename}
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-semibold">{d.filename}</div>
                      {d.original_filename && d.original_filename !== d.filename && (
                        <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          {t('originalNamePrefix', { name: d.original_filename })}
                        </div>
                      )}
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                        <span className="truncate">{topicLabel(d.topic)}</span>
                        {d.doc_date && <span>· {d.doc_date}</span>}
                        <span>· {t('pagesShort', { count: d.page_count })}</span>
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-0.5">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleOpenNative(d.doc_id, 'archive');
                        }}
                        className="rounded p-1 opacity-85 hover:bg-black/10 hover:opacity-100"
                        title={t('openOnPcTitle')}
                        aria-label={`${t('openOnPcTitle')}: ${d.filename}`}
                      >
                        <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleReveal(d.doc_id, 'archive');
                        }}
                        className="rounded p-1 opacity-70 hover:bg-black/10 hover:opacity-100 sm:opacity-0 sm:group-hover:opacity-100"
                        title={t('showInFolderTitle')}
                      >
                        <FolderOpen className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          setMoveModal({
                            docId: d.doc_id,
                            filename: d.filename,
                            topic: d.topic,
                            summary: d.summary || '',
                            docDate: d.doc_date || '',
                          });
                        }}
                        className="rounded p-1 opacity-70 hover:bg-black/10 hover:opacity-100 sm:opacity-0 sm:group-hover:opacity-100"
                        title={t('moveDocTitle')}
                      >
                        <FolderInput className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      </button>
                    </div>
                  </div>

                  <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1.5 pl-5">
                    <ReviewStatusBadge
                      analysisStatus={d.analysis_status}
                      qualityTier={d.quality_tier}
                      compact
                    />
                    {!d.is_active && (
                      <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                        {t('supersededBadge')}
                      </span>
                    )}
                  </div>
                </div>
              );
            })}

            {filteredDocs.length === 0 && (
              <div className="p-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                <p className="mb-2">{t('noDocsFilterMatch')}</p>
                <button
                  type="button"
                  onClick={() => onOpenUpload([])}
                  className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                  style={{ background: 'var(--accent)' }}
                >
                  <Upload className="h-3.5 w-3.5" />
                  {t('uploadFilesBtn')}
                </button>
              </div>
            )}
          </div>
        </section>

        {/* Pane 3: Document Detail Card & Extraction Inspector */}
        <section
          className="min-w-0 rounded-xl border p-4"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {loadingDetail && !detail && (
            <div className="py-10 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('loadingDocDetail')}
            </div>
          )}

          {!loadingDetail && !detail && (
            <div className="py-12 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('selectDocEmptyHint')}
            </div>
          )}

          {detail && (
            <div className="space-y-4">
              <div className="space-y-3 border-b pb-4" style={{ borderColor: 'var(--border)' }}>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <h1
                      onDoubleClick={() => void handleOpenNative(detail.doc_id, 'archive')}
                      className="cursor-pointer break-words text-base font-semibold hover:underline"
                      title={t('docHeadlineTitle')}
                    >
                      {detail.filename}
                    </h1>
                    {detail.original_filename && detail.original_filename !== detail.filename && (
                      <div className="mt-0.5 break-words text-xs" style={{ color: 'var(--text-muted)' }}>
                        {t('origFileLine')} <strong style={{ color: 'var(--text)' }}>{detail.original_filename}</strong>
                      </div>
                    )}
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <span className="font-medium" style={{ color: 'var(--text)' }}>{topicLabel(detail.topic)}</span>
                      {detail.doc_date && <span>· {t('dateLabel')} {detail.doc_date}</span>}
                      <span>· {t('pagesShort', { count: detail.page_count })}</span>
                      <span>· {t('tablesShort', { count: detail.table_count })}</span>
                      {es && es.file_size_bytes > 0 && <span>· {formatBytes(es.file_size_bytes)}</span>}
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <ReviewStatusBadge
                      analysisStatus={detail.analysis_status}
                      qualityTier={detail.quality_tier}
                    />
                    {detail.locked_fields && detail.locked_fields.length > 0 && (
                      <span
                        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px]"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                        title={t('lockedBadgeTitle', { fields: detail.locked_fields.join(', ') })}
                      >
                        <Lock className="h-3 w-3" />
                        {t('lockedBadge', { count: detail.locked_fields.length })}
                      </span>
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <button
                    type="button"
                    onClick={() => void handleOpenNative(detail.doc_id, 'archive')}
                    className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent)' }}
                    title={t('openOnPcBtnTitle')}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    {t('openOnPcBtn')}
                  </button>

                  {es?.original_file_exists && (
                    <button
                      type="button"
                      onClick={() => void handleOpenNative(detail.doc_id, 'original')}
                      className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                      title={t('openOriginalOnPcBtnTitle')}
                    >
                      <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('openOriginalOnPcBtn')}
                    </button>
                  )}

                  <button
                    type="button"
                    onClick={() => void handleReveal(detail.doc_id, 'archive')}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                    {t('showInFolderTitle')}
                  </button>

                  {detail.can_preview_in_browser && (
                    <a
                      href={`/api/documents/${encodeURIComponent(detail.doc_id)}/original?inline=1`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                    >
                      <Eye className="h-3.5 w-3.5" />
                      {t('inBrowserBtn')}
                    </a>
                  )}

                  <a
                    href={`/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=original`}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <Download className="h-3.5 w-3.5" />
                    {t('downloadOriginalBtn')}
                  </a>

                  <a
                    href={`/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=markdown`}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <Download className="h-3.5 w-3.5" />
                    {t('downloadMdBtn')}
                  </a>

                  <button
                    type="button"
                    onClick={() =>
                      setMoveModal({
                        docId: detail.doc_id,
                        filename: detail.filename,
                        topic: detail.topic,
                        summary: detail.summary || '',
                        docDate: detail.doc_date || '',
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                    {t('folderSummaryBtn')}
                  </button>

                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/recheck`, {
                        reason: 'Requested from Web UI',
                      });
                      notify(t('recheckQueuedOk'), 'ok');
                      await onRefresh();
                      await loadDetail(detail.doc_id);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    <RefreshCw className="h-3.5 w-3.5" />
                    {t('recheckAiBtn')}
                  </button>
                </div>

                {detail.summary && (
                  <p className="rounded-lg border p-2.5 text-xs leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    {detail.summary}
                  </p>
                )}
              </div>

              <div className="flex flex-wrap gap-1 border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
                {([
                  ['overview', t('subtabOverview')],
                  ['markdown', t('subtabMarkdown', { count: detail.pages.length })],
                  ['tables', t('subtabTables', { count: detail.tables.length })],
                  ['tags', t('subtabTags', { count: detail.tags.length + detail.entities.length })],
                  ['links', t('subtabLinks', { count: detail.relations.length })],
                ] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => setInnerTab(id)}
                    className="rounded-md px-3 py-1.5 font-medium"
                    style={{
                      background: innerTab === id ? 'var(--accent-soft)' : 'transparent',
                      color: innerTab === id ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {innerTab === 'overview' && (
                <div className="space-y-4 text-xs">
                  <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
                    <button
                      type="button"
                      onClick={() => setInnerTab('markdown')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiParsed')}</div>
                      <div className="mt-0.5 text-sm font-bold">{t('pagesShort', { count: detail.page_count })}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {t('kpiWordsCount', { count: formatNumber(es?.words_count ?? 0) })}
                      </div>
                    </button>

                    <div
                      className="rounded-lg border p-2.5 text-left"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiSearchIndex')}</div>
                      <div className="mt-0.5 text-sm font-bold">
                        {t('kpiChunksCount', { count: es?.chunks_count ?? detail.analysis_stages?.indexed_chunks ?? 0 })}
                      </div>
                      <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {t('kpiCharsCount', { count: formatNumber(es?.chars_count ?? 0) })}
                      </div>
                    </div>

                    <button
                      type="button"
                      onClick={() => setInnerTab('tables')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiTables')}</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.tables.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>CSV + Markdown</div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('tags')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiEntitiesTags')}</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.tags.length + detail.entities.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {t('kpiTagsEntitiesSub', { tags: detail.tags.length, entities: detail.entities.length })}
                      </div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('links')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiGraphLinks')}</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.relations.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {detail.proposed_relations_count ? t('kpiProposedSuffix', { count: detail.proposed_relations_count }) : t('kpiActiveLinks')}
                      </div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('links')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiMemoryTasks')}</div>
                      <div className="mt-0.5 text-sm font-bold">
                        {(detail.memories?.length || 0) + (detail.events?.length || 0) + (detail.todos?.length || 0)}
                      </div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {t('kpiMemoryTasksSub', {
                          mem: detail.memories?.length || 0,
                          todo: detail.todos?.length || 0,
                          ev: detail.events?.length || 0,
                        })}
                      </div>
                    </button>
                  </div>

                  {detail.quality_warning && (
                    <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                      <strong>{t('parsingWarningLabel')}</strong> {detail.quality_warning}
                    </div>
                  )}

                  {detail.recheck_requested && (
                    <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                      <strong>{t('recheckBannerLabel')}</strong> {detail.recheck_reason || t('recheckManualDefault')}
                    </div>
                  )}

                  <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <div className="mb-2 flex items-center gap-1.5 font-semibold">
                      <FileSearch className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('passportHeader')}
                    </div>
                    <dl className="grid gap-x-4 gap-y-1.5 sm:grid-cols-2">
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportTypeDate')}</dt>
                        <dd className="font-medium">
                          {detail.doc_type || 'document'} · {detail.doc_date || t('dateUnknown')}{' '}
                          {detail.doc_date_source && (
                            <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              ({detail.doc_date_source === 'content' ? t('passportDateFromText') : t('passportDateFromFile')})
                            </span>
                          )}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportOcrVlm')}</dt>
                        <dd className="font-medium">
                          {es?.ocr_backend || status?.ocr_backend || 'ocria-nano'} ·{' '}
                          {detail.needs_vlm_pages_count > 0
                            ? t('passportVlmCount', { count: detail.needs_vlm_pages_count })
                            : t('passportTextComplete')}
                        </dd>
                      </div>
                      {detail.sender && (
                        <div>
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportSender')}</dt>
                          <dd className="break-words font-medium">{detail.sender}</dd>
                        </div>
                      )}
                      {detail.recipient && (
                        <div>
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportRecipient')}</dt>
                          <dd className="break-words font-medium">{detail.recipient}</dd>
                        </div>
                      )}
                      {detail.subject && (
                        <div className="sm:col-span-2">
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportSubject')}</dt>
                          <dd className="break-words font-medium">{detail.subject}</dd>
                        </div>
                      )}
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportArchiveFile')}</dt>
                        <dd className="break-all font-mono text-[11px]">{detail.archive_path || '—'}</dd>
                      </div>
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportOriginalId')}</dt>
                        <dd className="break-all font-mono text-[11px]">
                          {detail.original_path || detail.original_filename || '—'} · id:{detail.doc_id.slice(0, 12)}
                        </dd>
                      </div>
                    </dl>
                  </div>

                  {detail.outline && detail.outline.length > 0 && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center gap-1.5 font-semibold">
                        <BookOpen className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        {t('outlineHeader', { count: detail.outline.length })}
                      </div>
                      <div className="flex max-h-44 flex-col gap-1 overflow-auto">
                        {detail.outline.slice(0, 40).map((h, i) => (
                          <button
                            key={i}
                            type="button"
                            onClick={() => jumpToPage(h.page)}
                            className="flex items-center justify-between gap-2 rounded px-2 py-1 text-left hover:bg-black/5"
                            style={{ paddingLeft: `${8 + Math.max(0, h.level - 1) * 12}px` }}
                          >
                            <span className="truncate font-medium">{h.title}</span>
                            <span className="shrink-0 rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                              {t('pagePrefix', { num: h.page })}
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {(groupedTags.length > 0 || groupedEntities.length > 0) && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2.5 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Tag className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          {t('extractedTagsEntitiesHeader')}
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('tags')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          {t('viewAllLink', { count: detail.tags.length + detail.entities.length })}
                        </button>
                      </div>

                      <div className="grid gap-3 md:grid-cols-2">
                        {groupedTags.map((g) => (
                          <div key={g.tagType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <div className="mb-1.5 font-semibold">
                              {g.label} <span style={{ color: 'var(--text-muted)' }}>({g.items.length})</span>
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {g.items.slice(0, 8).map((tg) => (
                                <button
                                  key={tg.id}
                                  type="button"
                                  onClick={() => jumpToPage(tg.page_num || 1)}
                                  className="rounded px-1.5 py-0.5 text-[11px] hover:underline"
                                  style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                                  title={t('tagStatusTooltip', { status: tg.status, page: tg.page_num })}
                                >
                                  {tg.value} <span style={{ color: 'var(--text-muted)' }}>· {t('pagePrefix', { num: tg.page_num })}</span>
                                </button>
                              ))}
                              {g.items.length > 8 && (
                                <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                  {t('moreItemsCount', { count: g.items.length - 8 })}
                                </span>
                              )}
                            </div>
                          </div>
                        ))}

                        {groupedEntities.map((eg) => (
                          <div key={eg.entityType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <div className="mb-1.5 font-semibold">
                              {eg.label} <span style={{ color: 'var(--text-muted)' }}>({eg.items.length})</span>
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {eg.items.slice(0, 8).map((it, idx) => (
                                <button
                                  key={idx}
                                  type="button"
                                  onClick={() => jumpToPage(it.pages[0] || 1)}
                                  className="rounded px-1.5 py-0.5 text-[11px] hover:underline"
                                  style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                                  title={t('seenOnPagesTooltip', { pages: it.pages.join(', ') })}
                                >
                                  {it.value}{' '}
                                  <span style={{ color: 'var(--text-muted)' }}>· {t('pagePrefix', { num: it.pages.slice(0, 2).join(',') })}</span>
                                </button>
                              ))}
                              {eg.items.length > 8 && (
                                <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                  {t('moreItemsCount', { count: eg.items.length - 8 })}
                                </span>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.tables.length > 0 && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Table2 className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          {t('extractedTablesHeader', { count: detail.tables.length })}
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('tables')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          {t('openAllTablesLink')}
                        </button>
                      </div>
                      <div className="grid gap-1.5 sm:grid-cols-2">
                        {detail.tables.slice(0, 8).map((tbl) => (
                          <div
                            key={tbl.id}
                            className="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5"
                            style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                          >
                            <button
                              type="button"
                              onClick={() => setInnerTab('tables')}
                              className="truncate text-left font-medium hover:underline"
                            >
                              {t('tableRowLabel', { idx: tbl.table_idx, page: tbl.page_num, rows: tbl.row_count, cols: tbl.col_count })}
                            </button>
                            <a
                              href={`/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${tbl.table_idx}/csv?page_num=${tbl.page_num}`}
                              className="shrink-0 rounded border px-1.5 py-0.5 text-[10px]"
                              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                            >
                              CSV
                            </a>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {((detail.memories && detail.memories.length > 0) ||
                    (detail.events && detail.events.length > 0) ||
                    detail.relations.length > 0) && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Network className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          {t('linksSnapshotHeader')}
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('links')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          {t('detailsArrow')}
                        </button>
                      </div>
                      <div className="space-y-1.5">
                        {detail.memories.slice(0, 3).map((m) => (
                          <div key={m.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <span className="font-semibold">{t('memoryPrefix')}</span> {m.fact}
                          </div>
                        ))}
                        {detail.events.slice(0, 3).map((ev) => (
                          <div key={ev.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <span className="font-semibold">{t('eventPrefix', { date: ev.event_date })}</span> {ev.title}
                          </div>
                        ))}
                        {detail.relations.slice(0, 4).map((rel, i) => (
                          <div key={i} className="flex flex-wrap items-center justify-between gap-2 rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <button
                              type="button"
                              onClick={() => onSelectDoc(rel.doc_id, 1)}
                              className="min-w-0 truncate font-medium underline"
                              style={{ color: 'var(--accent)' }}
                            >
                              {rel.filename}
                            </button>
                            <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {rel.relation_type} · {rel.status || 'auto'}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {textSnippet && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="font-semibold">{t('textPreviewHeader')}</span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('markdown')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          {t('readAllPagesLink', { count: detail.pages.length })}
                        </button>
                      </div>
                      <pre className="whitespace-pre-wrap text-[11px] leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                        {textSnippet}
                      </pre>
                    </div>
                  )}
                </div>
              )}

              {innerTab === 'markdown' && (
                <div className="space-y-4">
                  {detail.pages.length > 1 && (
                    <div
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="relative min-w-48 flex-1">
                        <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                        <input
                          type="text"
                          value={pageSearchQ}
                          onChange={(e) => setPageSearchQ(e.target.value)}
                          placeholder={t('pageSearchPlaceholder', { count: detail.pages.length })}
                          className="w-full rounded-md border py-1 pr-7 pl-8 text-xs outline-none"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                        />
                        {pageSearchQ && (
                          <button
                            type="button"
                            onClick={() => setPageSearchQ('')}
                            className="absolute top-1.5 right-2 rounded p-0.5 hover:bg-black/10"
                          >
                            <X className="h-3 w-3" />
                          </button>
                        )}
                      </div>
                      <div className="flex items-center gap-1.5">
                        <span style={{ color: 'var(--text-muted)' }}>{t('jumpToPageLabel')}</span>
                        <select
                          value={focusPageNum}
                          onChange={(e) => jumpToPage(Number(e.target.value))}
                          className="rounded border px-2 py-1 text-xs"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                        >
                          {detail.pages.map((p) => (
                            <option key={p.page_num} value={p.page_num}>
                              {t('pageOptionLabel', { num: p.page_num })}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                  )}

                  {visiblePages.map((p) => (
                    <div
                      key={p.page_num}
                      ref={(el) => {
                        pageRefs.current[p.page_num] = el;
                      }}
                      className="rounded-xl border p-4"
                      style={{
                        borderColor: focusPageNum === p.page_num ? 'var(--accent)' : 'var(--border)',
                        background: 'var(--bg)',
                      }}
                    >
                      <div className="mb-2 flex items-center justify-between border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
                        <span className="font-semibold">{t('pageCardHeader', { num: p.page_num })}</span>
                        {p.needs_vlm_ocr && (
                          <span className="rounded px-2 py-0.5 text-[11px] font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                            {t('vlmNeedsReviewBadge')}
                          </span>
                        )}
                      </div>

                      {p.screenshot_url && !brokenImgPages[p.page_num] && (
                        <div className="mb-3 overflow-hidden rounded-lg border" style={{ borderColor: 'var(--border)' }}>
                          <img
                            src={p.screenshot_url}
                            alt={t('pageCardHeader', { num: p.page_num })}
                            loading="lazy"
                            onError={() => setBrokenImgPages((prev) => ({ ...prev, [p.page_num]: true }))}
                            className="max-h-72 w-full bg-white object-contain"
                          />
                        </div>
                      )}

                      <div className="doc-prose">
                        <SafeMarkdown text={p.text || t('noTextDetected')} />
                      </div>
                    </div>
                  ))}

                  {visiblePages.length === 0 && (
                    <div className="py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                      {t('noPageMatches', { query: pageSearchQ })}
                    </div>
                  )}
                </div>
              )}

              {innerTab === 'tables' && (
                <div className="space-y-3">
                  {detail.tables.map((tbl) => (
                    <div key={tbl.id} className="rounded-xl border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="font-semibold">
                          {t('tableRowLabel', { idx: tbl.table_idx, page: tbl.page_num, rows: tbl.row_count, cols: tbl.col_count })}
                        </span>
                        <a
                          href={`/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${tbl.table_idx}/csv?page_num=${tbl.page_num}`}
                          className="inline-flex items-center gap-1 rounded border px-2 py-1 font-medium"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          <Download className="h-3 w-3" />
                          CSV
                        </a>
                      </div>
                      <div className="doc-prose">
                        <SafeMarkdown text={tbl.markdown} />
                      </div>
                    </div>
                  ))}
                  {detail.tables.length === 0 && (
                    <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>{t('noTablesFound')}</div>
                  )}
                </div>
              )}

              {innerTab === 'tags' && (
                <div className="space-y-5 text-xs">
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <form
                        onSubmit={async (e) => {
                          e.preventDefault();
                          if (!newTagVal.trim()) return;
                          await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags`, {
                            tag_type: newTagType,
                            value: newTagVal.trim(),
                            status: 'verified',
                          });
                          setNewTagVal('');
                          await loadDetail(detail.doc_id);
                        }}
                        className="flex flex-wrap items-center gap-2"
                      >
                        <Tag className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        <select
                          value={newTagType}
                          onChange={(e) => setNewTagType(e.target.value)}
                          className="rounded border px-2 py-1"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                        >
                          {tagDefs.map((td) => (
                            <option key={td.tag_type} value={td.tag_type}>{td.label}</option>
                          ))}
                        </select>
                        <input
                          type="text"
                          value={newTagVal}
                          onChange={(e) => setNewTagVal(e.target.value)}
                          placeholder={t('addTagPlaceholder')}
                          className="rounded border px-2 py-1 outline-none"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                        />
                        <button
                          type="submit"
                          disabled={!newTagVal.trim()}
                          className="rounded px-2.5 py-1 font-medium text-white disabled:opacity-40"
                          style={{ background: 'var(--accent)' }}
                        >
                          {t('addBtn')}
                        </button>
                      </form>

                      <button
                        type="button"
                        onClick={async () => {
                          await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags/verify-all`);
                          await loadDetail(detail.doc_id);
                        }}
                        className="inline-flex items-center gap-1 rounded border px-2.5 py-1 font-medium"
                        style={{ borderColor: 'var(--border)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                      >
                        <Check className="h-3.5 w-3.5" />
                        {t('verifyAllBtn')}
                      </button>
                    </div>

                    <div className="space-y-1.5">
                      {detail.tags.map((tg) => (
                        <div
                          key={tg.id}
                          className="flex items-center justify-between gap-2 rounded-lg border px-3 py-2"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <div className="min-w-0">
                            <span className="font-semibold">{tg.label || tg.tag_type}:</span>{' '}
                            <span className="break-words">{tg.value}</span>{' '}
                            <button
                              type="button"
                              onClick={() => jumpToPage(tg.page_num || 1)}
                              className="text-[10px] underline"
                              style={{ color: 'var(--text-muted)' }}
                            >
                              ({tg.status}, {t('pagePrefix', { num: tg.page_num })})
                            </button>
                          </div>
                          <div className="flex shrink-0 gap-1">
                            {tg.status !== 'verified' && (
                              <button
                                type="button"
                                onClick={async () => {
                                  await apiPost(`/api/tags/${tg.id}/review`, { status: 'verified' });
                                  await loadDetail(detail.doc_id);
                                }}
                                className="rounded border px-2 py-0.5 text-[11px]"
                                style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                              >
                                ✓
                              </button>
                            )}
                            {tg.status !== 'rejected' && (
                              <button
                                type="button"
                                onClick={async () => {
                                  await apiPost(`/api/tags/${tg.id}/review`, { status: 'rejected' });
                                  await loadDetail(detail.doc_id);
                                }}
                                className="rounded border px-2 py-0.5 text-[11px]"
                                style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                              >
                                ✕
                              </button>
                            )}
                          </div>
                        </div>
                      ))}
                      {detail.tags.length === 0 && (
                        <div className="py-3" style={{ color: 'var(--text-muted)' }}>{t('noDynamicTags')}</div>
                      )}
                    </div>
                  </div>

                  <div className="border-t pt-4" style={{ borderColor: 'var(--border)' }}>
                    <h3 className="mb-2.5 font-semibold">
                      {t('autoEntitiesHeader', { count: detail.entities.length })}
                    </h3>
                    {groupedEntities.length > 0 ? (
                      <div className="grid gap-2.5 md:grid-cols-2">
                        {groupedEntities.map((eg) => (
                          <div key={eg.entityType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="mb-1.5 font-semibold">
                              {eg.label} ({eg.items.length})
                            </div>
                            <div className="max-h-40 space-y-1 overflow-auto">
                              {eg.items.map((it, idx) => (
                                <div key={idx} className="flex items-center justify-between gap-2 text-[11px]">
                                  <span className="min-w-0 break-words">{it.value}</span>
                                  <button
                                    type="button"
                                    onClick={() => jumpToPage(it.pages[0] || 1)}
                                    className="shrink-0 rounded px-1.5 py-0.5 text-[10px] hover:underline"
                                    style={{ background: 'var(--surface-alt)', color: 'var(--accent)' }}
                                  >
                                    {t('pagePrefix', { num: it.pages.slice(0, 3).join(', ') })}
                                  </button>
                                </div>
                              ))}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div style={{ color: 'var(--text-muted)' }}>{t('noEntitiesFound')}</div>
                    )}
                  </div>
                </div>
              )}

              {innerTab === 'links' && (
                <div className="space-y-4 text-xs">
                  <div>
                    <h3 className="mb-2 font-semibold">{t('docRelationsHeader', { count: detail.relations.length })}</h3>
                    <div className="space-y-1.5">
                      {detail.relations.map((rel, idx) => (
                        <div
                          key={`${rel.doc_id}_${rel.relation_type}_${idx}`}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <div className="min-w-0 flex-1">
                            <button
                              type="button"
                              onClick={() => onSelectDoc(rel.doc_id, 1)}
                              className="break-words text-left font-semibold underline"
                              style={{ color: 'var(--accent)' }}
                            >
                              {rel.filename}
                            </button>
                            <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {rel.relation_type} · <code>{rel.shared_value}</code> · {t('relationStatusPrefix')} <strong>{rel.status || 'auto'}</strong>
                            </div>
                            {rel.evidence_note && (
                              <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                {rel.evidence_note}
                              </div>
                            )}
                          </div>
                          {rel.relation_id && (
                            <div className="flex shrink-0 gap-1">
                              {rel.status !== 'verified' && (
                                <button
                                  type="button"
                                  onClick={async () => {
                                    await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'verify' });
                                    await loadDetail(detail.doc_id);
                                  }}
                                  className="inline-flex items-center gap-1 rounded border px-2 py-0.5"
                                  style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                                >
                                  <Sparkles className="h-3 w-3" />
                                  {t('verifyBtn')}
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={async () => {
                                  await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'reject' });
                                  await loadDetail(detail.doc_id);
                                }}
                                className="rounded border px-2 py-0.5"
                                style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                              >
                                {t('rejectBtn')}
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                      {detail.relations.length === 0 && (
                        <div style={{ color: 'var(--text-muted)' }}>{t('noRelationsYet')}</div>
                      )}
                    </div>
                  </div>

                  {detail.memories && detail.memories.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 font-semibold">{t('memoriesHeader', { count: detail.memories.length })}</h3>
                      <div className="space-y-1.5">
                        {detail.memories.map((m) => (
                          <div key={m.id} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div>{m.fact}</div>
                            <div className="mt-1 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              {m.author_agent} · {topicLabel(m.topic)}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.events && detail.events.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 flex items-center gap-1.5 font-semibold">
                        <Calendar className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        {t('eventsHeader', { count: detail.events.length })}
                      </h3>
                      <div className="space-y-1.5">
                        {detail.events.map((ev) => (
                          <div key={ev.id} className="rounded-lg border px-2.5 py-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="font-medium">
                              {ev.event_date} {ev.event_time && `(${ev.event_time})`} — {ev.title}
                            </div>
                            {ev.notes && <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>{ev.notes}</div>}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.notebooks && detail.notebooks.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 font-semibold">{t('linkedNotebooksHeader', { count: detail.notebooks.length })}</h3>
                      <div className="space-y-1">
                        {detail.notebooks.map((nb) => (
                          <div key={nb.id} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="font-medium">{nb.title}</div>
                            {nb.content && <p className="mt-1 line-clamp-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>{nb.content}</p>}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.todos && detail.todos.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 flex items-center gap-1.5 font-semibold">
                        <CheckSquare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        {t('linkedTodosHeader', { count: detail.todos.length })}
                      </h3>
                      <div className="space-y-1">
                        {detail.todos.map((td) => (
                          <div key={td.id} className="rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            {td.done ? '☑' : '☐'} {td.title} {td.due_date && t('duePrefix', { date: td.due_date })}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Folder Create / Rename Modal */}
      {folderModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4">
          <form
            onSubmit={handleSaveFolderModal}
            className="w-full max-w-md rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="mb-2 text-sm font-semibold">
              {folderModal.mode === 'create'
                ? folderModal.path
                  ? t('newSubfolderModalTitle', { path: topicLabel(folderModal.path) })
                  : t('newRootFolderModalTitle')
                : t('renameFolderModalTitle', { path: topicLabel(folderModal.path) })}
            </h3>
            <input
              type="text"
              autoFocus
              value={folderModal.input}
              onChange={(e) => setFolderModal({ ...folderModal, input: e.target.value })}
              placeholder={folderModal.mode === 'create' ? t('folderInputCreatePlaceholder') : t('folderInputRenamePlaceholder')}
              className="mb-4 w-full rounded-lg border px-3 py-2 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setFolderModal(null)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                {t('cancelBtn')}
              </button>
              <button type="submit" className="rounded-lg px-4 py-1.5 font-medium text-white" style={{ background: 'var(--accent)' }}>
                {t('saveBtn')}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Single Move / Metadata Modal */}
      {moveModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4">
          <form
            onSubmit={handleSaveMoveModal}
            className="w-full max-w-lg space-y-3 rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="break-words text-sm font-semibold">{t('moveModalTitle', { name: moveModal.filename })}</h3>
            <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
              {t('moveModalHint')}
            </p>
            <div>
              <label className="mb-1 block text-xs font-medium">{t('folderPathSlashLabel')}</label>
              <input
                type="text"
                value={moveModal.topic}
                onChange={(e) => setMoveModal({ ...moveModal, topic: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium">{t('docDateInputLabel')}</label>
              <input
                type="date"
                value={moveModal.docDate}
                onChange={(e) => setMoveModal({ ...moveModal, docDate: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium">{t('summaryInputLabel')}</label>
              <textarea
                rows={3}
                value={moveModal.summary}
                onChange={(e) => setMoveModal({ ...moveModal, summary: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setMoveModal(null)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                {t('cancelBtn')}
              </button>
              <button type="submit" className="rounded-lg px-4 py-1.5 font-medium text-white" style={{ background: 'var(--accent)' }}>
                {t('applyBtn')}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Bulk Move Modal */}
      {bulkMoveModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4">
          <form
            onSubmit={handleBulkMove}
            className="w-full max-w-md space-y-3 rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="text-sm font-semibold">{t('bulkMoveModalTitle', { count: selectedIds.length })}</h3>
            <div>
              <label className="mb-1 block text-xs font-medium">{t('folderPathSlashLabel')}</label>
              <input
                type="text"
                autoFocus
                value={bulkMoveTopic}
                onChange={(e) => setBulkMoveTopic(e.target.value)}
                placeholder={t('folderInputCreatePlaceholder')}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div className="max-h-44 overflow-auto rounded-lg border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <FolderTreePicker folders={folders} selectedPath={bulkMoveTopic} onSelect={setBulkMoveTopic} showAllOption={false} />
            </div>
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setBulkMoveModalOpen(false)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={bulkBusy || !bulkMoveTopic.trim()}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent)' }}
              >
                {t('applyBtn')}
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Bulk Delete Confirmation Modal */}
      {bulkDeleteModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <form
            onSubmit={handleBulkDelete}
            className="w-full max-w-md space-y-3 rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="text-sm font-semibold" style={{ color: 'var(--danger)' }}>
              {t('bulkDeleteConfirmTitle', { count: selectedIds.length })}
            </h3>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('bulkDeleteConfirmDesc')}
            </p>
            <label className="flex cursor-pointer items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={bulkDeleteOriginals}
                onChange={(e) => setBulkDeleteOriginals(e.target.checked)}
              />
              {t('bulkDeleteIncludeOriginals')}
            </label>
            <div className="flex justify-end gap-2 text-xs">
              <button
                type="button"
                onClick={() => {
                  setBulkDeleteModalOpen(false);
                  setBulkDeleteOriginals(false);
                }}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={bulkBusy}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger)' }}
              >
                {t('bulkDeleteConfirmBtn', { count: selectedIds.length })}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
