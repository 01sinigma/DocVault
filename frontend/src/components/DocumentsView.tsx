import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  Columns2,
  Copy,
  FileArchive,
  FilePlus2,
  FolderPlus,
  Loader2,
  QrCode,
  RotateCcw,
  Search,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { apiDelete, apiDownloadZip, apiGet, apiOpenNative, apiPatch, apiPost, apiRevealInOs } from '../api';
import { useI18n } from '../i18n';
import type {
  DocDetail,
  DocInnerTab,
  DocItem,
  DocPage,
  FolderNode,
  MobileUploadSession,
  QuarantineItem,
  StatusInfo,
  TagDefinition,
} from '../types';
import type { BBox } from '../utils/bbox';
import { collectFileList, SUPPORTED_FORMAT_GROUPS, type RawUploadItem } from '../utils/upload';
import { DocumentListRow } from './documents/DocumentListRow';
import { DocumentPreviewPane, type DetailSubTab } from './documents/DocumentPreviewPane';
import { FolderTreePicker } from './FolderTreePicker';
import { Modal } from './Modal';

type SortKey = 'added' | 'date' | 'name' | 'pages';

const SPLIT_VIEW_STORAGE_KEY = 'docvault_split_view';

function isAbortError(err: unknown): boolean {
  return (err instanceof DOMException && err.name === 'AbortError') || (err instanceof Error && err.name === 'AbortError');
}

function readInitialSplitView(): boolean {
  try {
    const saved = localStorage.getItem(SPLIT_VIEW_STORAGE_KEY);
    if (saved === '0' || saved === 'false') return false;
    if (saved === '1' || saved === 'true') return true;
  } catch {
    // Ignore storage unavailability
  }
  return typeof window !== 'undefined' ? window.innerWidth >= 1024 : true;
}

interface Props {
  docs: DocItem[];
  folders: FolderNode[];
  tagDefs: TagDefinition[];
  quarantine: QuarantineItem[];
  status: StatusInfo | null;
  supportedExtensions: string[];
  selectedDocId: string;
  focusPageNum: number;
  focusBbox?: BBox | null;
  initialInnerTab?: DocInnerTab | 'preview';
  activeFolderPath: string;
  onSelectFolder: (path: string) => void;
  onSelectDoc: (docId: string, page?: number, bbox?: BBox | null) => void;
  onOpenUpload: (initial?: RawUploadItem[]) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
  hasMoreDocs?: boolean;
  totalDocsCount?: number;
  onLoadMoreDocs?: () => Promise<void>;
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
  focusBbox = null,
  initialInnerTab = 'overview',
  activeFolderPath,
  onSelectFolder,
  onSelectDoc,
  onOpenUpload,
  onRefresh,
  notify,
  hasMoreDocs = false,
  totalDocsCount,
  onLoadMoreDocs,
}: Props) {
  const { t, topicLabel } = useI18n();
  const [searchQ, setSearchQ] = useState('');
  const [reviewFilter, setReviewFilter] = useState<'all' | 'pending' | 'verified' | 'recheck'>('all');
  const [hideSuperseded, setHideSuperseded] = useState(false);
  const [needsVlmOnly, setNeedsVlmOnly] = useState(false);
  const [sortBy, setSortBy] = useState<SortKey>('added');

  const [splitView, setSplitView] = useState<boolean>(readInitialSplitView);
  const [isWideDesktop, setIsWideDesktop] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true,
  );
  const [showDetailPane, setShowDetailPane] = useState<boolean>(() => Boolean(selectedDocId));

  const [detail, setDetail] = useState<DocDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [loadingMarkdown, setLoadingMarkdown] = useState(false);
  const [markdownLoadedDocId, setMarkdownLoadedDocId] = useState('');
  const [innerTab, setInnerTab] = useState<DetailSubTab>(initialInnerTab);
  const [dropHover, setDropHover] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  const inlineFileInputRef = useRef<HTMLInputElement>(null);
  const inlineFolderInputRef = useRef<HTMLInputElement>(null);
  const detailAbortRef = useRef<AbortController | null>(null);
  const markdownAbortRef = useRef<AbortController | null>(null);
  const prevSelectedPropRef = useRef<string>(selectedDocId);

  const [folderModal, setFolderModal] = useState<{ mode: 'create' | 'rename'; path: string; input: string } | null>(null);
  const [moveModal, setMoveModal] = useState<{
    docId: string;
    filename: string;
    topic: string;
    summary: string;
    docDate: string;
  } | null>(null);

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkMoveTopic, setBulkMoveTopic] = useState('');
  const [bulkMoveModalOpen, setBulkMoveModalOpen] = useState(false);
  const [deleteModalIds, setDeleteModalIds] = useState<string[] | null>(null);
  const [deleteOriginals, setDeleteOriginals] = useState(false);
  const [deletePermanent, setDeletePermanent] = useState(false);
  const [zipBusy, setZipBusy] = useState(false);
  const [quarantineBusy, setQuarantineBusy] = useState(false);

  const [trashMode, setTrashMode] = useState(false);
  const [trashItems, setTrashItems] = useState<DocItem[]>([]);
  const [trashLoading, setTrashLoading] = useState(false);
  const [trashBusy, setTrashBusy] = useState(false);
  const [trashSelectedIds, setTrashSelectedIds] = useState<string[]>([]);
  const [purgeConfirmOpen, setPurgeConfirmOpen] = useState(false);
  const [purgeOriginals, setPurgeOriginals] = useState(false);

  const [qrModalOpen, setQrModalOpen] = useState(false);
  const [qrSession, setQrSession] = useState<MobileUploadSession | null>(null);
  const [qrLoading, setQrLoading] = useState(false);
  const [qrTtlSec, setQrTtlSec] = useState(900);
  const [qrNowMs, setQrNowMs] = useState(() => Date.now());

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)');
    const onChange = () => setIsWideDesktop(mq.matches);
    onChange();
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

  useEffect(() => {
    return () => {
      detailAbortRef.current?.abort();
      markdownAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if ((selectedDocId && selectedDocId !== prevSelectedPropRef.current) || focusPageNum > 1) {
      setShowDetailPane(true);
    }
    prevSelectedPropRef.current = selectedDocId;
  }, [selectedDocId, focusPageNum]);

  useEffect(() => {
    const valid = new Set(docs.map((d) => d.doc_id));
    setSelectedIds((prev) => prev.filter((id) => valid.has(id)));
  }, [docs]);

  function toggleSplitView() {
    setSplitView((prev) => {
      const next = !prev;
      try {
        localStorage.setItem(SPLIT_VIEW_STORAGE_KEY, next ? '1' : '0');
      } catch {
        // Ignore storage unavailability
      }
      return next;
    });
  }

  const filteredDocs = useMemo(() => {
    const q = searchQ.trim().toLowerCase();
    const prefix = activeFolderPath ? `${activeFolderPath}/` : '';
    const list = docs.filter((d) => {
      if (activeFolderPath && d.topic !== activeFolderPath && !d.topic.startsWith(prefix)) {
        return false;
      }
      if (hideSuperseded && (!d.is_active || Boolean(d.superseded_by))) {
        return false;
      }
      const vlmCount = d.needs_vlm_pages_count ?? d.needs_vlm_pages?.length ?? 0;
      if (needsVlmOnly && vlmCount <= 0) {
        return false;
      }
      const ast =
        d.analysis_status ||
        (d.quality_tier?.startsWith('high:') && d.quality_tier.includes('agent') ? 'verified_agent' : 'raw');
      if (reviewFilter === 'pending' && ast === 'verified_agent') return false;
      if (reviewFilter === 'verified' && ast !== 'verified_agent') return false;
      if (reviewFilter === 'recheck' && ast !== 'needs_recheck' && !d.recheck_requested) return false;
      if (q) {
        const hay = `${d.filename} ${d.original_filename || ''} ${d.topic} ${topicLabel(d.topic)} ${d.summary} ${d.subject || ''} ${d.sender || ''} ${d.recipient || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    if (sortBy === 'added') {
      return [...list].sort((a, b) => {
        const ta = a.created_at || a.updated_at || '';
        const tb = b.created_at || b.updated_at || '';
        return tb.localeCompare(ta) || b.doc_id.localeCompare(a.doc_id);
      });
    }
    if (sortBy === 'date') {
      return [...list].sort((a, b) => {
        const da = a.doc_date || '';
        const db = b.doc_date || '';
        if (da !== db) return db.localeCompare(da);
        return a.filename.localeCompare(b.filename, undefined, { numeric: true, sensitivity: 'base' });
      });
    }
    if (sortBy === 'name') {
      return [...list].sort((a, b) =>
        a.filename.localeCompare(b.filename, undefined, { numeric: true, sensitivity: 'base' }),
      );
    }
    return [...list].sort((a, b) => {
      const diff = (b.page_count || 0) - (a.page_count || 0);
      return diff !== 0 ? diff : a.filename.localeCompare(b.filename, undefined, { numeric: true, sensitivity: 'base' });
    });
  }, [docs, activeFolderPath, hideSuperseded, needsVlmOnly, reviewFilter, searchQ, sortBy, topicLabel]);

  const effectiveDocId = useMemo(() => {
    if (selectedDocId) return selectedDocId;
    return filteredDocs[0]?.doc_id || docs[0]?.doc_id || '';
  }, [selectedDocId, docs, filteredDocs]);

  async function loadTrash() {
    setTrashLoading(true);
    try {
      const res = await apiGet<DocItem[] | { items: DocItem[] }>('/api/trash');
      const items = Array.isArray(res) ? res : res?.items || [];
      setTrashItems(items);
      const valid = new Set(items.map((it) => it.doc_id));
      setTrashSelectedIds((prev) => prev.filter((id) => valid.has(id)));
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setTrashLoading(false);
    }
  }

  useEffect(() => {
    if (trashMode) {
      void loadTrash();
    }
  }, [trashMode]);

  useEffect(() => {
    if (!qrModalOpen) return;
    setQrNowMs(Date.now());
    const id = globalThis.setInterval(() => setQrNowMs(Date.now()), 1000);
    return () => globalThis.clearInterval(id);
  }, [qrModalOpen]);

  async function openQrModal() {
    setQrModalOpen(true);
    setQrLoading(true);
    try {
      const res = await apiGet<MobileUploadSession | { active?: boolean; session?: MobileUploadSession | null } | null>(
        '/api/mobile-upload/session',
      );
      if (res && typeof res === 'object' && 'qr_svg' in res && res.qr_svg) {
        setQrSession(res);
      } else if (res && typeof res === 'object' && 'session' in res && res.session?.qr_svg) {
        setQrSession(res.session);
      } else {
        setQrSession(null);
      }
    } catch {
      setQrSession(null);
    } finally {
      setQrLoading(false);
    }
  }

  async function handleCreateQrSession() {
    if (qrLoading) return;
    setQrLoading(true);
    try {
      const res = await apiPost<MobileUploadSession>('/api/mobile-upload/session', {
        target_topic: activeFolderPath || undefined,
        ttl_sec: qrTtlSec,
      });
      setQrSession(res?.qr_svg ? res : null);
      setQrNowMs(Date.now());
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setQrLoading(false);
    }
  }

  async function handleRevokeQrSession() {
    if (qrLoading) return;
    setQrLoading(true);
    try {
      await apiDelete('/api/mobile-upload/session');
      setQrSession(null);
      notify(t('mobileQrRevokedOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setQrLoading(false);
    }
  }

  async function handleRestoreTrash(docIds: string[]) {
    if (docIds.length === 0 || trashBusy) return;
    setTrashBusy(true);
    try {
      const res = await apiPost<{ restored_count?: number; count?: number }>('/api/trash/restore', {
        doc_ids: docIds,
      });
      const cnt = res.restored_count ?? res.count ?? docIds.length;
      notify(t('trashRestoredOk', { count: cnt }), 'ok');
      setTrashSelectedIds((prev) => prev.filter((id) => !docIds.includes(id)));
      await loadTrash();
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setTrashBusy(false);
    }
  }

  async function handlePurgeTrash() {
    if (trashBusy) return;
    setTrashBusy(true);
    try {
      const res = await apiPost<{ purged_count?: number; deleted_count?: number; count?: number }>('/api/trash/purge', {
        delete_archive_files: true,
        delete_original_files: purgeOriginals,
      });
      const cnt = res.purged_count ?? res.deleted_count ?? res.count ?? 0;
      setPurgeConfirmOpen(false);
      setPurgeOriginals(false);
      notify(t('trashPurgedOk', { count: cnt }), 'ok');
      await loadTrash();
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setTrashBusy(false);
    }
  }

  async function loadMarkdownOnDemand(docId: string) {
    if (!docId) return;
    markdownAbortRef.current?.abort();
    const controller = new AbortController();
    markdownAbortRef.current = controller;
    setLoadingMarkdown(true);
    try {
      const mdRes = await apiGet<{ doc_id: string; full_markdown: string; pages: DocPage[] }>(
        `/api/documents/${encodeURIComponent(docId)}/markdown`,
        { signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      setDetail((prev) =>
        prev && prev.doc_id === docId
          ? {
              ...prev,
              full_markdown: mdRes.full_markdown,
              pages: mdRes.pages,
            }
          : prev,
      );
      setMarkdownLoadedDocId(docId);
    } catch (err) {
      if (!isAbortError(err)) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    } finally {
      if (!controller.signal.aborted) {
        setLoadingMarkdown(false);
      }
    }
  }

  async function loadDetail(docId: string) {
    detailAbortRef.current?.abort();
    markdownAbortRef.current?.abort();

    if (!docId) {
      setDetail(null);
      setMarkdownLoadedDocId('');
      setLoadingDetail(false);
      setLoadingMarkdown(false);
      return;
    }

    const controller = new AbortController();
    detailAbortRef.current = controller;
    setLoadingDetail(true);
    setLoadingMarkdown(false);
    setMarkdownLoadedDocId('');

    try {
      const res = await apiGet<DocDetail>(
        `/api/documents/${encodeURIComponent(docId)}?include_markdown=0&include_blocks=0`,
        { signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      setDetail(res);
    } catch (err) {
      if (!isAbortError(err)) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    } finally {
      if (!controller.signal.aborted) {
        setLoadingDetail(false);
      }
    }
  }

  useEffect(() => {
    void loadDetail(effectiveDocId);
  }, [effectiveDocId]);

  useEffect(() => {
    if (initialInnerTab === 'preview') {
      setInnerTab('preview');
    } else if (focusPageNum > 1) {
      setInnerTab('markdown');
    } else if (initialInnerTab) {
      setInnerTab(initialInnerTab);
    }
  }, [effectiveDocId, focusPageNum, initialInnerTab]);

  useEffect(() => {
    if (!detail?.doc_id) return;
    if (markdownLoadedDocId === detail.doc_id) return;
    if (innerTab === 'markdown' || focusPageNum > 1) {
      void loadMarkdownOnDemand(detail.doc_id);
    }
  }, [detail?.doc_id, innerTab, focusPageNum, markdownLoadedDocId]);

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

  async function handleMarkVerified(docId: string) {
    try {
      await apiPost('/api/documents/bulk-action', {
        doc_ids: [docId],
        action: 'mark_verified',
      });
      notify(t('badgeVerifiedFull'), 'ok');
      await onRefresh();
      await loadDetail(docId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleRequestRecheck(docId: string) {
    try {
      await apiPost(`/api/documents/${encodeURIComponent(docId)}/recheck`, {
        reason: 'Requested from Web UI',
      });
      notify(t('recheckQueuedOk'), 'ok');
      await onRefresh();
      await loadDetail(docId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSavePageOcr(
    docId: string,
    pageNum: number,
    markdownText: string,
    clearVlmFlag: boolean,
  ): Promise<boolean> {
    try {
      await apiPost(`/api/documents/${encodeURIComponent(docId)}/pages/${pageNum}/markdown`, {
        markdown_text: markdownText,
        clear_vlm_flag: clearVlmFlag,
      });
      notify(t('metadataSavedOk'), 'ok');
      await onRefresh();
      await loadDetail(docId);
      await loadMarkdownOnDemand(docId);
      return true;
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
      return false;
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

  async function handleConfirmDelete(e: React.FormEvent) {
    e.preventDefault();
    if (!deleteModalIds || deleteModalIds.length === 0 || bulkBusy) return;
    const idsToDelete = deleteModalIds;
    setBulkBusy(true);
    try {
      const res = await apiPost<{ deleted_count?: number; trashed_count?: number; soft_deleted?: boolean }>(
        '/api/documents/bulk-action',
        {
          doc_ids: idsToDelete,
          action: 'delete',
          delete_archive_files: true,
          delete_original_files: deleteOriginals,
          permanent: deletePermanent,
        },
      );
      const idSet = new Set(idsToDelete);
      const wasPermanent = deletePermanent || (typeof res.deleted_count === 'number' && !res.trashed_count && !res.soft_deleted);
      setDeleteModalIds(null);
      setDeleteOriginals(false);
      setDeletePermanent(false);
      setSelectedIds((prev) => prev.filter((id) => !idSet.has(id)));
      if (detail && idSet.has(detail.doc_id)) {
        setDetail(null);
        setShowDetailPane(false);
      }
      if (selectedDocId && idSet.has(selectedDocId)) {
        onSelectDoc('', 1, null);
      }
      if (wasPermanent) {
        notify(t('bulkDeletedOk', { count: res.deleted_count ?? idsToDelete.length }), 'ok');
      } else {
        notify(t('bulkMovedToTrashOk', { count: res.trashed_count ?? res.deleted_count ?? idsToDelete.length }), 'ok');
      }
      await onRefresh();
      if (trashMode) await loadTrash();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
    }
  }

  const isDualSplitActive = splitView && isWideDesktop;
  const showListPane = isDualSplitActive || !showDetailPane;
  const showPreviewPane = isDualSplitActive || showDetailPane;
  const gridColsClass = isDualSplitActive ? 'lg:grid-cols-[240px_360px_1fr]' : 'lg:grid-cols-[240px_1fr]';
  const trashCount = status?.stats?.trashed_docs ?? status?.trash_count ?? trashItems.length;
  const qrExpiresMs = qrSession?.expires_at ? Date.parse(qrSession.expires_at) : 0;
  const qrRemainingSec = qrExpiresMs > 0 ? Math.max(0, Math.floor((qrExpiresMs - qrNowMs) / 1000)) : 0;
  const qrExpired = Boolean(qrSession && qrExpiresMs > 0 && qrRemainingSec <= 0);
  const qrCountdown = `${Math.floor(qrRemainingSec / 60)}:${String(qrRemainingSec % 60).padStart(2, '0')}`;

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
            <button
              type="button"
              onClick={() => void openQrModal()}
              className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <QrCode className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
              {t('mobileQrBtn')}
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
            disabled={quarantineBusy}
            onClick={async () => {
              setQuarantineBusy(true);
              try {
                for (const q of quarantine) {
                  await apiPost('/api/quarantine/retry', { filename: q.filename, password: '' });
                }
                await onRefresh();
              } catch (err) {
                notify(err instanceof Error ? err.message : String(err), 'err');
              } finally {
                setQuarantineBusy(false);
              }
            }}
            className="rounded-md border px-2.5 py-1 font-medium disabled:opacity-50"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          >
            {t('quarantineRetryBtn')}
          </button>
        </div>
      )}

      {/* Workspace grid: Folder Tree + List + Preview */}
      <div className={`grid grid-cols-1 gap-4 ${gridColsClass}`}>
        {/* Pane 1: Nested Folder Tree */}
        {(!showDetailPane || isWideDesktop) && (
          <aside
            className="rounded-xl border p-3"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <div className="mb-2 flex items-center justify-between">
              <span className="text-xs font-semibold">{t('archiveFoldersHeader')}</span>
              <div className="flex items-center gap-1">
                {isWideDesktop && (
                  <button
                    type="button"
                    aria-pressed={splitView}
                    onClick={toggleSplitView}
                    title={t('splitView')}
                    className="inline-flex items-center gap-1 rounded border px-1.5 py-1 text-[11px] font-medium"
                    style={{
                      borderColor: splitView ? 'var(--accent)' : 'var(--border)',
                      background: splitView ? 'var(--accent-soft)' : 'var(--surface-alt)',
                      color: splitView ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    <Columns2 className="h-3 w-3" />
                    <span className="hidden xl:inline">{t('splitView')}</span>
                  </button>
                )}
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
            </div>
            <div className="max-h-[420px] overflow-auto">
              <FolderTreePicker
                folders={folders}
                selectedPath={activeFolderPath}
                onSelect={(p) => {
                  onSelectFolder(p);
                  if (!isDualSplitActive) setShowDetailPane(false);
                }}
                totalDocumentsCount={totalDocsCount ?? status?.stats?.documents ?? docs.length}
                onCreateFolder={(parent) => setFolderModal({ mode: 'create', path: parent, input: '' })}
                onRenameFolder={(p) => setFolderModal({ mode: 'rename', path: p, input: p })}
              />
            </div>
          </aside>
        )}

        {/* Pane 2: Document List + Filters + Sort + Bulk Selection */}
        {showListPane && (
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
                    aria-label={t('docPickerClearAria')}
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
                  <button
                    type="button"
                    aria-pressed={trashMode}
                    onClick={() => setTrashMode((v) => !v)}
                    className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                    style={{
                      borderColor: trashMode ? 'var(--danger)' : 'var(--border)',
                      background: trashMode ? 'var(--danger-bg)' : 'var(--surface-alt)',
                      color: trashMode ? 'var(--danger)' : 'var(--text)',
                    }}
                  >
                    <Trash2 className="h-3 w-3" />
                    <span>{t('trashBtn')}</span>
                    {trashCount > 0 && (
                      <span
                        className="rounded-full px-1.5 text-[10px] font-bold"
                        style={{ background: 'var(--surface)', color: 'var(--danger)' }}
                      >
                        {trashCount}
                      </span>
                    )}
                  </button>
                </div>
              </div>

              {/* Filter & Sort Bar */}
              <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                <div className="flex flex-wrap items-center gap-2.5">
                  <label className="inline-flex cursor-pointer items-center gap-1">
                    <input
                      type="checkbox"
                      checked={hideSuperseded}
                      onChange={(e) => setHideSuperseded(e.target.checked)}
                    />
                    <span style={{ color: 'var(--text-muted)' }}>{t('hideSuperseded')}</span>
                  </label>
                  <label className="inline-flex cursor-pointer items-center gap-1">
                    <input
                      type="checkbox"
                      checked={needsVlmOnly}
                      onChange={(e) => setNeedsVlmOnly(e.target.checked)}
                    />
                    <span style={{ color: 'var(--text-muted)' }}>{t('needsVlmOnly')}</span>
                  </label>
                </div>

                <select
                  value={sortBy}
                  onChange={(e) => setSortBy(e.target.value as SortKey)}
                  aria-label={t('sortByDate')}
                  className="rounded border px-2 py-1 text-[11px] outline-none"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                >
                  <option value="added">{t('sortByAdded')}</option>
                  <option value="date">{t('sortByDate')}</option>
                  <option value="name">{t('sortByName')}</option>
                  <option value="pages">{t('sortByPages')}</option>
                </select>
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
                      onClick={() => {
                        setDeleteOriginals(false);
                        setDeleteModalIds(selectedIds);
                      }}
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

            {trashMode ? (
              <div className="flex flex-1 flex-col">
                <div
                  className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <span className="font-semibold" style={{ color: 'var(--danger)' }}>
                    {t('trashHeader', { count: trashItems.length })}
                  </span>
                  <div className="flex items-center gap-1.5">
                    {trashSelectedIds.length > 0 && (
                      <button
                        type="button"
                        disabled={trashBusy}
                        onClick={() => void handleRestoreTrash(trashSelectedIds)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-0.5 font-medium disabled:opacity-40"
                        style={{ borderColor: 'var(--ok)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                      >
                        <RotateCcw className="h-3 w-3" />
                        {t('trashRestoreBtn')} ({trashSelectedIds.length})
                      </button>
                    )}
                    <button
                      type="button"
                      disabled={trashBusy || trashItems.length === 0}
                      onClick={() => {
                        setPurgeOriginals(false);
                        setPurgeConfirmOpen(true);
                      }}
                      className="rounded border px-2 py-0.5 font-medium disabled:opacity-40"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--danger)' }}
                    >
                      {t('trashPurgeBtn')}
                    </button>
                  </div>
                </div>
                <div className="max-h-[620px] flex-1 divide-y overflow-auto" style={{ borderColor: 'var(--border)' }}>
                  {trashLoading && (
                    <div className="flex items-center justify-center p-6 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
                      {t('loadingDocDetail')}
                    </div>
                  )}
                  {!trashLoading &&
                    trashItems.map((item) => {
                      const checked = trashSelectedIds.includes(item.doc_id);
                      return (
                        <div key={item.doc_id} className="flex items-start gap-2 px-3 py-2.5 text-xs">
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() =>
                              setTrashSelectedIds((prev) =>
                                prev.includes(item.doc_id)
                                  ? prev.filter((x) => x !== item.doc_id)
                                  : [...prev, item.doc_id],
                              )
                            }
                            className="mt-0.5"
                          />
                          <div className="min-w-0 flex-1">
                            <div className="truncate font-medium">{item.filename}</div>
                            <div className="mt-0.5 flex flex-wrap gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              <span>{topicLabel(item.original_topic || item.topic)}</span>
                              {item.deleted_at && <span>· {item.deleted_at.slice(0, 16).replace('T', ' ')}</span>}
                            </div>
                          </div>
                          <button
                            type="button"
                            disabled={trashBusy}
                            onClick={() => void handleRestoreTrash([item.doc_id])}
                            className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--ok)' }}
                          >
                            <RotateCcw className="h-3 w-3" />
                            {t('trashRestoreBtn')}
                          </button>
                        </div>
                      );
                    })}
                  {!trashLoading && trashItems.length === 0 && (
                    <div className="p-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                      {t('trashEmpty')}
                    </div>
                  )}
                </div>
              </div>
            ) : (
            <div className="max-h-[680px] flex-1 divide-y overflow-auto" style={{ borderColor: 'var(--border)' }}>
              {filteredDocs.map((d) => (
                <DocumentListRow
                  key={d.doc_id}
                  doc={d}
                  active={d.doc_id === effectiveDocId}
                  checked={selectedIds.includes(d.doc_id)}
                  topicDisplay={topicLabel(d.topic)}
                  onSelect={(docId) => {
                    onSelectDoc(docId, 1, null);
                    setShowDetailPane(true);
                  }}
                  onToggleCheck={toggleDocSelected}
                  onOpenNative={(docId) => void handleOpenNative(docId, 'archive')}
                  onReveal={(docId) => void handleReveal(docId, 'archive')}
                  onMoveEdit={(item) =>
                    setMoveModal({
                      docId: item.doc_id,
                      filename: item.filename,
                      topic: item.topic,
                      summary: item.summary || '',
                      docDate: item.doc_date || '',
                    })
                  }
                />
              ))}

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
            )}

            {!trashMode && hasMoreDocs && onLoadMoreDocs && (
              <div className="border-t p-2.5 text-center" style={{ borderColor: 'var(--border)' }}>
                <button
                  type="button"
                  disabled={loadingMore}
                  onClick={async () => {
                    setLoadingMore(true);
                    try {
                      await onLoadMoreDocs();
                    } catch (err) {
                      notify(err instanceof Error ? err.message : String(err), 'err');
                    } finally {
                      setLoadingMore(false);
                    }
                  }}
                  className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium disabled:opacity-50"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  {loadingMore && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                  {t('loadMoreDocs')}
                  {totalDocsCount !== undefined ? ` (${docs.length}/${totalDocsCount})` : ''}
                </button>
              </div>
            )}
          </section>
        )}

        {/* Pane 3: Document Detail Card & Interactive Viewer */}
        {showPreviewPane && (
          <DocumentPreviewPane
            detail={detail}
            loadingDetail={loadingDetail}
            loadingMarkdown={loadingMarkdown}
            markdownLoaded={Boolean(detail && markdownLoadedDocId === detail.doc_id)}
            status={status}
            tagDefs={tagDefs}
            innerTab={innerTab}
            focusPageNum={focusPageNum}
            focusBbox={focusBbox}
            showBackButton={!isDualSplitActive && showDetailPane}
            onBackToList={() => setShowDetailPane(false)}
            onChangeInnerTab={setInnerTab}
            onSelectDoc={(docId, pg = 1, bbox = null) => {
              onSelectDoc(docId, pg, bbox);
              setShowDetailPane(true);
            }}
            onOpenNative={handleOpenNative}
            onReveal={handleReveal}
            onOpenMoveModal={(d) =>
              setMoveModal({
                docId: d.doc_id,
                filename: d.filename,
                topic: d.topic,
                summary: d.summary || '',
                docDate: d.doc_date || '',
              })
            }
            onMarkVerified={handleMarkVerified}
            onRequestRecheck={handleRequestRecheck}
            onRequestDelete={(docId) => {
              setDeleteOriginals(false);
              setDeletePermanent(false);
              setDeleteModalIds([docId]);
            }}
            onSavePageOcr={handleSavePageOcr}
            onReloadDetail={loadDetail}
            onRefreshArchive={onRefresh}
            onEnsureMarkdownLoaded={(docId) => void loadMarkdownOnDemand(docId)}
            notify={notify}
          />
        )}
      </div>

      {/* Folder Create / Rename Modal */}
      <Modal
        open={Boolean(folderModal)}
        onClose={() => setFolderModal(null)}
        title={
          folderModal
            ? folderModal.mode === 'create'
              ? folderModal.path
                ? t('newSubfolderModalTitle', { path: topicLabel(folderModal.path) })
                : t('newRootFolderModalTitle')
              : t('renameFolderModalTitle', { path: topicLabel(folderModal.path) })
            : undefined
        }
        maxWidth="max-w-md"
      >
        {folderModal && (
          <form onSubmit={handleSaveFolderModal} className="space-y-4 p-4 sm:p-5">
            <input
              type="text"
              autoFocus
              value={folderModal.input}
              onChange={(e) => setFolderModal({ ...folderModal, input: e.target.value })}
              placeholder={folderModal.mode === 'create' ? t('folderInputCreatePlaceholder') : t('folderInputRenamePlaceholder')}
              className="w-full rounded-lg border px-3 py-2 text-xs outline-none"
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
        )}
      </Modal>

      {/* Single Move / Metadata Modal */}
      <Modal
        open={Boolean(moveModal)}
        onClose={() => setMoveModal(null)}
        title={moveModal ? t('moveModalTitle', { name: moveModal.filename }) : undefined}
        maxWidth="max-w-lg"
      >
        {moveModal && (
          <form onSubmit={handleSaveMoveModal} className="space-y-3 p-4 sm:p-5">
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
        )}
      </Modal>

      {/* Bulk Move Modal */}
      <Modal
        open={bulkMoveModalOpen}
        onClose={() => setBulkMoveModalOpen(false)}
        title={t('bulkMoveModalTitle', { count: selectedIds.length })}
        maxWidth="max-w-md"
      >
        <form onSubmit={handleBulkMove} className="space-y-3 p-4 sm:p-5">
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
      </Modal>

      {/* Single & Bulk Delete Confirmation Modal */}
      <Modal
        open={Boolean(deleteModalIds && deleteModalIds.length > 0)}
        onClose={() => {
          setDeleteModalIds(null);
          setDeleteOriginals(false);
        }}
        title={deleteModalIds ? t('bulkDeleteConfirmTitle', { count: deleteModalIds.length }) : undefined}
        maxWidth="max-w-md"
      >
        {deleteModalIds && (
          <form onSubmit={handleConfirmDelete} className="space-y-3 p-4 sm:p-5">
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('bulkDeleteConfirmDesc')}
            </p>
            <label className="flex cursor-pointer items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={deletePermanent}
                onChange={(e) => setDeletePermanent(e.target.checked)}
              />
              {t('deletePermanentOption')}
            </label>
            <label className="flex cursor-pointer items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={deleteOriginals}
                onChange={(e) => setDeleteOriginals(e.target.checked)}
              />
              {t('bulkDeleteIncludeOriginals')}
            </label>
            <div className="flex justify-end gap-2 text-xs">
              <button
                type="button"
                onClick={() => {
                  setDeleteModalIds(null);
                  setDeleteOriginals(false);
                  setDeletePermanent(false);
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
                {deletePermanent
                  ? t('bulkDeleteConfirmBtn', { count: deleteModalIds.length })
                  : `${t('trashBtn')} (${deleteModalIds.length})`}
              </button>
            </div>
          </form>
        )}
      </Modal>

      {/* Purge Expired Trash Confirmation Modal */}
      <Modal
        open={purgeConfirmOpen}
        onClose={() => {
          setPurgeConfirmOpen(false);
          setPurgeOriginals(false);
        }}
        title={t('trashPurgeConfirmTitle')}
        maxWidth="max-w-md"
      >
        <div className="space-y-3 p-4 text-xs sm:p-5">
          <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('trashPurgeConfirmDesc')}
          </p>
          <label className="flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={purgeOriginals}
              onChange={(e) => setPurgeOriginals(e.target.checked)}
            />
            {t('bulkDeleteIncludeOriginals')}
          </label>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => {
                setPurgeConfirmOpen(false);
                setPurgeOriginals(false);
              }}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="button"
              disabled={trashBusy}
              onClick={() => void handlePurgeTrash()}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--danger)' }}
            >
              {t('trashPurgeBtn')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Mobile LAN QR Upload Modal */}
      <Modal
        open={qrModalOpen}
        onClose={() => setQrModalOpen(false)}
        title={t('mobileQrTitle')}
        maxWidth="max-w-md"
      >
        <div className="space-y-4 p-4 text-xs sm:p-5">
          <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('mobileQrDesc')}
          </p>

          {qrLoading && (
            <div className="flex items-center justify-center py-6" style={{ color: 'var(--text-muted)' }}>
              <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
              {t('loadingDocDetail')}
            </div>
          )}

          {!qrLoading && qrSession && (
            <div className="flex flex-col items-center gap-3">
              <img
                src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(qrSession.qr_svg)}`}
                alt={t('mobileQrTitle')}
                className="h-52 w-52 rounded-xl border bg-white p-2"
                style={{ borderColor: 'var(--border)' }}
              />
              <div className="flex w-full items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <code className="min-w-0 flex-1 truncate text-[11px]">{qrSession.url}</code>
                <button
                  type="button"
                  onClick={() => {
                    void navigator.clipboard.writeText(qrSession.url).then(
                      () => notify(t('copiedToast', { label: 'URL' }), 'ok'),
                      (err) => notify(err instanceof Error ? err.message : String(err), 'err'),
                    );
                  }}
                  aria-label={t('copyBtn')}
                  className="shrink-0 rounded p-1 hover:bg-black/10"
                >
                  <Copy className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                </button>
              </div>
              <div className="flex flex-wrap items-center justify-center gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                <span
                  className="rounded px-2 py-0.5 font-medium"
                  style={{
                    background: qrExpired ? 'var(--danger-bg)' : 'var(--ok-bg)',
                    color: qrExpired ? 'var(--danger)' : 'var(--ok)',
                  }}
                >
                  {qrExpired ? t('mobileQrExpired') : t('mobileQrExpiresIn', { time: qrCountdown })}
                </span>
                {typeof qrSession.max_files === 'number' && qrSession.max_files > 0 && (
                  <span className="rounded px-2 py-0.5" style={{ background: 'var(--surface-alt)' }}>
                    {t('mobileQrUploadsCount', { used: qrSession.used_count ?? 0, max: qrSession.max_files })}
                  </span>
                )}
              </div>
              <div className="flex w-full justify-between gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => void handleCreateQrSession()}
                  className="rounded-lg border px-3 py-1.5 font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  {t('mobileQrCreateBtn')}
                </button>
                <button
                  type="button"
                  onClick={() => void handleRevokeQrSession()}
                  className="rounded-lg px-3 py-1.5 font-medium text-white"
                  style={{ background: 'var(--danger)' }}
                >
                  {t('mobileQrRevokeBtn')}
                </button>
              </div>
            </div>
          )}

          {!qrLoading && !qrSession && (
            <div className="space-y-3">
              <label className="flex items-center justify-between gap-2">
                <span style={{ color: 'var(--text-muted)' }}>{t('mobileQrTtlLabel')}</span>
                <select
                  value={qrTtlSec}
                  onChange={(e) => setQrTtlSec(Number(e.target.value))}
                  className="rounded-md border px-2 py-1"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                >
                  <option value={300}>5 min</option>
                  <option value={900}>15 min</option>
                  <option value={1800}>30 min</option>
                  <option value={3600}>60 min</option>
                </select>
              </label>
              <button
                type="button"
                onClick={() => void handleCreateQrSession()}
                className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg px-4 py-2 font-medium text-white"
                style={{ background: 'var(--accent-solid)' }}
              >
                <QrCode className="h-4 w-4" />
                {t('mobileQrCreateBtn')}
              </button>
            </div>
          )}
        </div>
      </Modal>
    </div>
  );
}
