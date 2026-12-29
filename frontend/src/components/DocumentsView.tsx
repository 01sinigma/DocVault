import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  CheckCircle2,
  Columns2,
  Copy,
  FileArchive,
  FilePlus2,
  FolderPlus,
  GitCompare,
  KeyRound,
  Loader2,
  Lock,
  Merge,
  PanelLeftClose,
  PanelLeftOpen,
  QrCode,
  RotateCcw,
  Search,
  Sparkles,
  Trash2,
  Unlink,
  Upload,
  X,
} from 'lucide-react';
import { apiDelete, apiDownloadZip, apiGet, apiOpenNative, apiPatch, apiPost, apiRevealInOs } from '../api';
import { usePersistedBool, usePersistedPaneSize } from '../hooks/usePaneSizes';
import { useI18n } from '../i18n';
import type {
  DocDetail,
  DocInnerTab,
  DocItem,
  DocPage,
  FolderNode,
  MobileUploadSession,
  NotifyFn,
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
import { OrphanTriageModal } from './modules/OrphanTriageModal';
import { PdfMergeModal } from './modules/PdfMergeModal';
import { ResizableHandle } from './ResizableHandle';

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
  onShowInGraph?: (docId: string) => void;
  onOpenCompare?: (oldDocId: string, newDocId?: string) => void;
  onOpenUpload: (initial?: RawUploadItem[]) => void;
  onRefresh: () => Promise<void>;
  notify: NotifyFn;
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
  onShowInGraph,
  onOpenCompare,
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
  const [foldersCollapsed, setFoldersCollapsed] = usePersistedBool('docs_folders_collapsed', false);
  const foldersPane = usePersistedPaneSize('docs_folders_w', 240, 175, 420);
  const listPane = usePersistedPaneSize('docs_list_w', 360, 260, 560);
  const [isWideDesktop, setIsWideDesktop] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true,
  );
  const [showDetailPane, setShowDetailPane] = useState<boolean>(() => Boolean(selectedDocId));
  const listContainerRef = useRef<HTMLDivElement>(null);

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

  const [folderModal, setFolderModal] = useState<{
    mode: 'create' | 'rename';
    path: string;
    input: string;
    atRoot?: boolean;
  } | null>(null);
  const [folderSaving, setFolderSaving] = useState(false);
  const [moveModal, setMoveModal] = useState<{
    docId: string;
    filename: string;
    topic: string;
    initialTopic: string;
    summary: string;
    initialSummary: string;
    docDate: string;
    initialDocDate: string;
    displayTitle: string;
    initialDisplayTitle: string;
    lockedFields: string[];
    initialLockedFields: string[];
    renameFile: boolean;
  } | null>(null);
  const [moveSaving, setMoveSaving] = useState(false);
  const [orphanModalOpen, setOrphanModalOpen] = useState(false);
  const [pdfMergeModalOpen, setPdfMergeModalOpen] = useState(false);

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const lastCheckedIdRef = useRef<string | null>(null);
  const [bulkBusy, setBulkBusy] = useState(false);
  const [bulkMoveTopic, setBulkMoveTopic] = useState('');
  const [bulkMoveModalOpen, setBulkMoveModalOpen] = useState(false);
  const [deleteModalIds, setDeleteModalIds] = useState<string[] | null>(null);
  const [deleteOriginals, setDeleteOriginals] = useState(false);
  const [deletePermanent, setDeletePermanent] = useState(false);
  const [zipBusy, setZipBusy] = useState(false);
  const [quarantineBusy, setQuarantineBusy] = useState(false);
  const [quarantineConfirm, setQuarantineConfirm] = useState<
    { mode: 'one'; filename: string } | { mode: 'all' } | null
  >(null);
  const [quarantineRetryModal, setQuarantineRetryModal] = useState<{ filename: string; password: string } | null>(null);

  const [trashMode, setTrashMode] = useState(false);
  const [trashItems, setTrashItems] = useState<DocItem[]>([]);
  const [trashLoading, setTrashLoading] = useState(false);
  const [trashBusy, setTrashBusy] = useState(false);
  const [trashSelectedIds, setTrashSelectedIds] = useState<string[]>([]);
  const [purgeConfirmMode, setPurgeConfirmMode] = useState<'expired' | 'all' | null>(null);
  const [trashDeleteOneTarget, setTrashDeleteOneTarget] = useState<DocItem | null>(null);
  const [purgeOriginals, setPurgeOriginals] = useState(false);
  const [deleteFolderModal, setDeleteFolderModal] = useState<{ node: FolderNode; moveDocsTo: string } | null>(null);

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
    return filteredDocs[0]?.doc_id || '';
  }, [selectedDocId, filteredDocs]);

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

  async function handlePurgeTrash(targetDocIds?: string[], mode: 'expired' | 'all' = 'expired') {
    if (trashBusy) return;
    setTrashBusy(true);
    try {
      const payload =
        targetDocIds && targetDocIds.length > 0
          ? {
              doc_ids: targetDocIds,
              delete_archive_files: true,
              delete_original_files: false,
            }
          : {
              purge_all: mode === 'all',
              delete_archive_files: true,
              delete_original_files: purgeOriginals,
            };
      const res = await apiPost<{ purged_count?: number; deleted_count?: number; count?: number }>('/api/trash/purge', payload);
      const cnt = res.purged_count ?? res.deleted_count ?? res.count ?? 0;
      if (targetDocIds && targetDocIds.length > 0) {
        const rmSet = new Set(targetDocIds);
        setTrashDeleteOneTarget(null);
        setTrashSelectedIds((prev) => prev.filter((id) => !rmSet.has(id)));
        if (detail && rmSet.has(detail.doc_id)) {
          setDetail(null);
          setShowDetailPane(false);
        }
        notify(t('trashDeletePermOk', { count: cnt }), 'ok');
      } else {
        setPurgeConfirmMode(null);
        setPurgeOriginals(false);
        setTrashSelectedIds([]);
        notify(t('trashPurgedOk', { count: cnt }), 'ok');
      }
      await loadTrash();
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setTrashBusy(false);
    }
  }

  async function handleQuickMoveToTrash(doc: DocItem) {
    if (bulkBusy) return;
    setBulkBusy(true);
    try {
      await apiPost('/api/documents/bulk-action', {
        doc_ids: [doc.doc_id],
        action: 'delete',
        delete_archive_files: true,
        delete_original_files: false,
        permanent: false,
      });
      setSelectedIds((prev) => prev.filter((id) => id !== doc.doc_id));
      if (detail?.doc_id === doc.doc_id) {
        setDetail(null);
        setShowDetailPane(false);
      }
      if (selectedDocId === doc.doc_id) {
        onSelectDoc('', 1, null);
      }
      notify(t('bulkMovedToTrashOk', { count: 1 }), 'ok', {
        label: t('undoBtn'),
        onClick: () => {
          void handleRestoreTrash([doc.doc_id]);
        },
      });
      await onRefresh();
      if (trashMode) await loadTrash();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
    }
  }

  async function handleCopyAiQueuePrompt(targetDocs: DocItem[]) {
    if (targetDocs.length === 0) return;
    const sampleIds = targetDocs
      .slice(0, 12)
      .map((d) => d.doc_id)
      .join(', ');
    const prompt = t('aiReviewQueuePromptTemplate', {
      count: targetDocs.length,
      ids: sampleIds,
    });
    try {
      await navigator.clipboard.writeText(prompt);
      notify(t('aiReviewPromptCopiedOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleDeleteQuarantineFile(filename: string) {
    if (quarantineBusy) return;
    setQuarantineBusy(true);
    try {
      await apiDelete(`/api/quarantine?filename=${encodeURIComponent(filename)}`);
      setQuarantineConfirm(null);
      notify(t('quarantineDeletedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setQuarantineBusy(false);
    }
  }

  async function handleClearQuarantine() {
    if (quarantineBusy) return;
    setQuarantineBusy(true);
    try {
      const res = await apiDelete<{ deleted_count?: number }>('/api/quarantine?all=1');
      setQuarantineConfirm(null);
      notify(t('quarantineClearedOk', { count: res.deleted_count ?? quarantine.length }), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setQuarantineBusy(false);
    }
  }

  async function handleRetrySingleQuarantine(e: React.FormEvent) {
    e.preventDefault();
    if (!quarantineRetryModal || quarantineBusy) return;
    setQuarantineBusy(true);
    try {
      const res = await apiPost<{ status?: string; reason?: string; error?: string }>('/api/quarantine/retry', {
        filename: quarantineRetryModal.filename,
        password: quarantineRetryModal.password,
      });
      const st = res.status || 'ok';
      if (st === 'quarantined' || st === 'error') {
        notify(res.reason || res.error || st, 'err');
      } else {
        notify(t('quarantineRetryOk', { name: quarantineRetryModal.filename, status: st }), 'ok');
        setQuarantineRetryModal(null);
      }
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setQuarantineBusy(false);
    }
  }

  async function handleConfirmDeleteFolder(e: React.FormEvent) {
    e.preventDefault();
    if (!deleteFolderModal || bulkBusy) return;
    setBulkBusy(true);
    try {
      const targetPath = deleteFolderModal.node.path;
      const moveTarget = deleteFolderModal.moveDocsTo.trim();
      const qs = new URLSearchParams({ path: targetPath });
      if (moveTarget) qs.set('move_docs_to', moveTarget);
      await apiDelete(`/api/folders?${qs.toString()}`);
      if (activeFolderPath === targetPath || activeFolderPath.startsWith(`${targetPath}/`)) {
        onSelectFolder(moveTarget || '');
      }
      setDeleteFolderModal(null);
      notify(t('folderDeletedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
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
    if (innerTab === 'markdown' || innerTab === 'preview' || focusPageNum > 1) {
      void loadMarkdownOnDemand(detail.doc_id);
    }
  }, [detail?.doc_id, innerTab, focusPageNum, markdownLoadedDocId]);

  function toggleDocSelected(docId: string, shiftKey = false) {
    if (shiftKey && lastCheckedIdRef.current) {
      const ids = filteredDocs.map((d) => d.doc_id);
      const a = ids.indexOf(lastCheckedIdRef.current);
      const b = ids.indexOf(docId);
      if (a >= 0 && b >= 0) {
        const [start, end] = a < b ? [a, b] : [b, a];
        const range = ids.slice(start, end + 1);
        setSelectedIds((prev) => Array.from(new Set([...prev, ...range])));
        lastCheckedIdRef.current = docId;
        return;
      }
    }
    lastCheckedIdRef.current = docId;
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

  async function handleUnlockFields(docId: string, fields?: string[]) {
    if (!fields || fields.length === 0) return;
    try {
      await apiPatch(`/api/documents/${encodeURIComponent(docId)}/metadata`, {
        unlock_fields: fields,
        lock_edited_fields: false,
      });
      notify(t('fieldsUnlockedOk'), 'ok');
      await onRefresh();
      await loadDetail(docId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveFolderModal(e: React.FormEvent) {
    e.preventDefault();
    if (!folderModal || !folderModal.input.trim() || folderSaving) return;
    setFolderSaving(true);
    try {
      if (folderModal.mode === 'create') {
        const basePath = folderModal.atRoot ? '' : folderModal.path;
        const fullPath = basePath ? `${basePath}/${folderModal.input.trim()}` : folderModal.input.trim();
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
    } finally {
      setFolderSaving(false);
    }
  }

  async function handleSaveMoveModal(e: React.FormEvent) {
    e.preventDefault();
    if (!moveModal || moveSaving) return;
    setMoveSaving(true);
    try {
      const topicChanged = moveModal.topic.trim() !== moveModal.initialTopic.trim();
      const summaryChanged = moveModal.summary !== moveModal.initialSummary;
      const dateChanged = moveModal.docDate.trim() !== moveModal.initialDocDate.trim();
      const unlocked = moveModal.initialLockedFields.filter((f) => !moveModal.lockedFields.includes(f));

      const patchPayload: Record<string, unknown> = {
        lock_edited_fields: true,
      };
      if (topicChanged && moveModal.topic.trim()) patchPayload.topic = moveModal.topic.trim();
      if (summaryChanged) patchPayload.summary = moveModal.summary;
      if (dateChanged) patchPayload.doc_date = moveModal.docDate.trim();
      if (unlocked.length > 0) patchPayload.unlock_fields = unlocked;

      if (topicChanged || summaryChanged || dateChanged || unlocked.length > 0) {
        await apiPatch(`/api/documents/${encodeURIComponent(moveModal.docId)}/metadata`, patchPayload);
      }
      const smartTitlesEnabled = status?.modules?.smart_titles !== false;
      if (
        smartTitlesEnabled &&
        (moveModal.displayTitle.trim() !== moveModal.initialDisplayTitle || moveModal.renameFile)
      ) {
        await apiPost(`/api/modules/titles/${encodeURIComponent(moveModal.docId)}/rename`, {
          display_title: moveModal.displayTitle.trim(),
          rename_file: moveModal.renameFile,
        });
      }
      notify(t('metadataSavedOk'), 'ok');
      const curId = moveModal.docId;
      setMoveModal(null);
      await onRefresh();
      await loadDetail(curId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setMoveSaving(false);
    }
  }

  async function handleBulkVerify() {
    if (selectedIds.length === 0 || bulkBusy) return;
    setBulkBusy(true);
    try {
      const res = await apiPost<{ updated_count?: number }>('/api/documents/bulk-action', {
        doc_ids: selectedIds,
        action: 'mark_verified',
      });
      notify(t('bulkVerifyNotifyOk', { count: res.updated_count ?? selectedIds.length }), 'ok');
      setSelectedIds([]);
      await onRefresh();
      if (effectiveDocId) await loadDetail(effectiveDocId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBulkBusy(false);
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

  const pendingQueueDocs = useMemo(
    () =>
      filteredDocs.filter((d) => {
        const ast =
          d.analysis_status ||
          (d.quality_tier?.startsWith('high:') && d.quality_tier.includes('agent') ? 'verified_agent' : 'raw');
        return ast !== 'verified_agent' || Boolean(d.recheck_requested);
      }),
    [filteredDocs],
  );
  const retryableQuarantine = useMemo(
    () => quarantine.filter((q) => (q.size_bytes === undefined ? true : q.size_bytes > 0)),
    [quarantine],
  );

  const isDualSplitActive = splitView && isWideDesktop;
  const showFoldersPane = (!showDetailPane || isWideDesktop) && (!isWideDesktop || !foldersCollapsed);
  const showListPane = isDualSplitActive || !showDetailPane;
  const showPreviewPane = isDualSplitActive || showDetailPane;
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
              style={{ background: 'var(--accent-solid)' }}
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
          className="space-y-2 rounded-xl border px-4 py-2.5 text-xs"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="flex items-center gap-2 font-medium">
              <AlertCircle className="h-4 w-4 shrink-0" />
              {t('quarantineBanner', { count: quarantine.length, files: quarantine.map((q) => q.filename).join(', ') })}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              {retryableQuarantine.length > 0 && (
                <button
                  type="button"
                  disabled={quarantineBusy}
                  onClick={async () => {
                    setQuarantineBusy(true);
                    try {
                      for (const q of retryableQuarantine) {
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
              )}
              <button
                type="button"
                disabled={quarantineBusy}
                onClick={() => setQuarantineConfirm({ mode: 'all' })}
                className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium text-white disabled:opacity-50"
                style={{ background: 'var(--danger-solid)' }}
              >
                <Trash2 className="h-3 w-3" />
                {t('quarantineClearAllBtn')}
              </button>
            </div>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {quarantine.map((q) => {
              const isEmpty = q.size_bytes === 0;
              const reason = q.error || q.error_reason || '';
              return (
                <div
                  key={q.filename}
                  className="inline-flex max-w-full items-center gap-1.5 rounded-lg border px-2 py-1 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                >
                  <span className="truncate font-medium">{q.filename}</span>
                  {isEmpty && (
                    <span
                      className="shrink-0 rounded px-1 py-0.5 text-[10px] font-semibold"
                      style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
                    >
                      {t('quarantineEmptyFileBadge')}
                    </span>
                  )}
                  {reason && (
                    <span className="max-w-44 truncate text-[10px]" style={{ color: 'var(--text-muted)' }} title={reason}>
                      {reason}
                    </span>
                  )}
                  {!isEmpty && (
                    <button
                      type="button"
                      disabled={quarantineBusy}
                      onClick={() => setQuarantineRetryModal({ filename: q.filename, password: '' })}
                      title={t('quarantineRetryWithPassBtn')}
                      aria-label={`${t('quarantineRetryWithPassBtn')}: ${q.filename}`}
                      className="shrink-0 rounded p-0.5 dv-hover disabled:opacity-40"
                      style={{ color: 'var(--accent)' }}
                    >
                      <KeyRound className="h-3 w-3" />
                    </button>
                  )}
                  <button
                    type="button"
                    disabled={quarantineBusy}
                    onClick={() => setQuarantineConfirm({ mode: 'one', filename: q.filename })}
                    title={t('quarantineDeleteBtn')}
                    aria-label={`${t('quarantineDeleteBtn')}: ${q.filename}`}
                    className="shrink-0 rounded p-0.5 dv-hover disabled:opacity-40"
                    style={{ color: 'var(--danger)' }}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Resizable Workspace: Folder Tree + List + Preview */}
      <div className="flex flex-col gap-3 lg:flex-row lg:items-stretch lg:gap-0">
        {/* Pane 1: Nested Folder Tree */}
        {showFoldersPane && (
          <aside
            className="min-w-0 shrink-0 rounded-xl border p-3"
            style={{
              background: 'var(--surface)',
              borderColor: 'var(--border)',
              width: isWideDesktop ? `${foldersPane.size}px` : '100%',
            }}
          >
            <div className="mb-2 flex items-center justify-between gap-1">
              <span className="truncate text-xs font-semibold">{t('archiveFoldersHeader')}</span>
              <div className="flex shrink-0 items-center gap-1">
                {isWideDesktop && (
                  <>
                    <button
                      type="button"
                      onClick={() => setFoldersCollapsed(true)}
                      title={t('hideFoldersBtn')}
                      aria-label={t('hideFoldersBtn')}
                      className="rounded border p-1"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                    >
                      <PanelLeftClose className="h-3 w-3" />
                    </button>
                    <button
                      type="button"
                      aria-pressed={splitView}
                      aria-label={t('splitView')}
                      onClick={toggleSplitView}
                      title={t('splitView')}
                      className="inline-flex items-center rounded border p-1"
                      style={{
                        borderColor: splitView ? 'var(--accent)' : 'var(--border)',
                        background: splitView ? 'var(--accent-soft)' : 'var(--surface-alt)',
                        color: splitView ? 'var(--accent)' : 'var(--text-muted)',
                      }}
                    >
                      <Columns2 className="h-3 w-3" />
                    </button>
                  </>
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
            <div className="max-h-[420px] overflow-auto lg:max-h-[calc(100vh-220px)]">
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
                onDeleteFolder={(node) => setDeleteFolderModal({ node, moveDocsTo: '' })}
              />
            </div>
          </aside>
        )}

        {isWideDesktop && showFoldersPane && (
          <ResizableHandle
            orientation="vertical"
            value={foldersPane.size}
            min={175}
            max={420}
            onChange={foldersPane.setSize}
            onReset={foldersPane.reset}
            ariaLabel={t('resizeFoldersAria')}
          />
        )}

        {/* Pane 2: Document List + Filters + Sort + Bulk Selection */}
        {showListPane && (
          <section
            className={`flex min-w-0 flex-col rounded-xl border ${isDualSplitActive ? 'shrink-0' : 'flex-1'}`}
            style={{
              background: 'var(--surface)',
              borderColor: 'var(--border)',
              width: isDualSplitActive ? `${listPane.size}px` : undefined,
            }}
          >
            <div className="space-y-2 border-b p-3" style={{ borderColor: 'var(--border)' }}>
              {!trashMode && (
                <div className="flex items-center gap-1.5">
                  {isWideDesktop && foldersCollapsed && (
                    <button
                      type="button"
                      onClick={() => setFoldersCollapsed(false)}
                      title={t('showFoldersBtn')}
                      aria-label={t('showFoldersBtn')}
                      className="shrink-0 rounded-lg border p-1.5"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--accent)' }}
                    >
                      <PanelLeftOpen className="h-3.5 w-3.5" />
                    </button>
                  )}
                  <div className="relative min-w-0 flex-1">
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
                </div>
              )}

              <div className="flex flex-wrap items-center justify-between gap-1.5">
                {!trashMode ? (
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
                ) : (
                  <div className="flex items-center gap-1.5">
                    {isWideDesktop && foldersCollapsed && (
                      <button
                        type="button"
                        onClick={() => setFoldersCollapsed(false)}
                        title={t('showFoldersBtn')}
                        aria-label={t('showFoldersBtn')}
                        className="shrink-0 rounded-lg border p-1.5"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--accent)' }}
                      >
                        <PanelLeftOpen className="h-3.5 w-3.5" />
                      </button>
                    )}
                    <span className="text-xs font-semibold" style={{ color: 'var(--danger)' }}>
                      {t('trashHeader', { count: trashItems.length })}
                    </span>
                  </div>
                )}
                <div className="flex flex-wrap items-center gap-1">
                  {pendingQueueDocs.length > 0 && !trashMode && (
                    <button
                      type="button"
                      onClick={() => void handleCopyAiQueuePrompt(pendingQueueDocs)}
                      title={t('aiReviewCopyQueueTitle')}
                      className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                      style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                    >
                      <Sparkles className="h-3 w-3" />
                      {t('aiReviewCopyQueueBtn', { count: pendingQueueDocs.length })}
                    </button>
                  )}
                  {!trashMode && filteredDocs.length > 0 && (
                    <button
                      type="button"
                      onClick={toggleSelectAllFiltered}
                      className="rounded border px-2 py-1 text-[11px] font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                    >
                      {t('selectAllFiltered')}
                    </button>
                  )}
                  {!trashMode && (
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
                  )}
                  {status?.modules?.orphan_triage !== false && !trashMode && (
                    <button
                      type="button"
                      onClick={() => setOrphanModalOpen(true)}
                      className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                      title={t('orphanModalTitle')}
                    >
                      <Unlink className="h-3 w-3" />
                      {t('orphanToolbarBtn')}
                    </button>
                  )}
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
              {!trashMode && (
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
              )}

              {/* Bulk Actions Toolbar */}
              {!trashMode && selectedIds.length > 0 && (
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
                      disabled={bulkBusy}
                      onClick={() => void handleBulkVerify()}
                      className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 font-medium"
                      style={{ borderColor: 'var(--ok)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                    >
                      <CheckCircle2 className="h-3 w-3" />
                      {t('bulkVerifyBtn')}
                    </button>
                    {selectedIds.length === 2 && onOpenCompare && (
                      <button
                        type="button"
                        disabled={bulkBusy}
                        onClick={() => onOpenCompare(selectedIds[0], selectedIds[1])}
                        className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 font-medium"
                        style={{ borderColor: 'var(--accent)', background: 'var(--surface)', color: 'var(--accent)' }}
                      >
                        <GitCompare className="h-3 w-3" />
                        {t('bulkCompareBtn')}
                      </button>
                    )}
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
                    {docs.filter((d) => selectedIds.includes(d.doc_id) && d.filename.toLowerCase().endsWith('.pdf')).length >= 2 && (
                      <button
                        type="button"
                        disabled={bulkBusy}
                        onClick={() => setPdfMergeModalOpen(true)}
                        className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 font-medium"
                        style={{ borderColor: 'var(--accent)', background: 'var(--surface)', color: 'var(--accent)' }}
                      >
                        <Merge className="h-3 w-3" />
                        {t('pdfMergeToolbarBtn')}
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() =>
                        void handleCopyAiQueuePrompt(docs.filter((d) => selectedIds.includes(d.doc_id)))
                      }
                      title={t('aiReviewCopyQueueTitle')}
                      className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 font-medium"
                      style={{ borderColor: 'var(--accent)', background: 'var(--surface)', color: 'var(--accent)' }}
                    >
                      <Sparkles className="h-3 w-3" />
                      {t('aiReviewCopyQueueBtn', { count: selectedIds.length })}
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
                  <div className="flex items-center gap-1.5">
                    {trashItems.length > 0 && (
                      <button
                        type="button"
                        onClick={() => {
                          const allIds = trashItems.map((it) => it.doc_id);
                          const allSel = allIds.every((id) => trashSelectedIds.includes(id));
                          setTrashSelectedIds(allSel ? [] : allIds);
                        }}
                        className="rounded border px-2 py-0.5 font-medium"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        {t('selectAllFiltered')}
                      </button>
                    )}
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
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <button
                      type="button"
                      disabled={trashBusy || trashItems.length === 0}
                      onClick={() => {
                        setPurgeOriginals(false);
                        setPurgeConfirmMode('expired');
                      }}
                      className="rounded border px-2 py-0.5 font-medium disabled:opacity-40"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                    >
                      {t('trashPurgeExpiredBtn')}
                    </button>
                    <button
                      type="button"
                      disabled={trashBusy || trashItems.length === 0}
                      onClick={() => {
                        setPurgeOriginals(false);
                        setPurgeConfirmMode('all');
                      }}
                      className="rounded border px-2 py-0.5 font-medium disabled:opacity-40"
                      style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)', color: 'var(--danger)' }}
                    >
                      {t('trashPurgeAllBtn')}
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
                  {!trashLoading && trashItems.length > 0 && (
                    <div className="px-3 py-1.5 text-[10px]" style={{ color: 'var(--text-muted)', background: 'var(--bg)' }}>
                      {t('trashPreviewHint')}
                    </div>
                  )}
                  {!trashLoading &&
                    trashItems.map((item) => {
                      const checked = trashSelectedIds.includes(item.doc_id);
                      const isActiveTrash = item.doc_id === effectiveDocId;
                      const deletedMs = item.deleted_at ? Date.parse(item.deleted_at) : Number.NaN;
                      const daysLeft = Number.isFinite(deletedMs)
                        ? Math.max(0, 30 - Math.floor((Date.now() - deletedMs) / 86400000))
                        : null;
                      return (
                        <div
                          key={item.doc_id}
                          onClick={() => {
                            onSelectDoc(item.doc_id, 1, null);
                            setShowDetailPane(true);
                          }}
                          className="flex cursor-pointer items-start gap-2 px-3 py-2.5 text-xs transition-colors"
                          style={{ background: isActiveTrash ? 'var(--accent-soft)' : 'transparent' }}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onClick={(e) => e.stopPropagation()}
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
                            <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              <span>{topicLabel(item.original_topic || item.topic)}</span>
                              {item.deleted_at && <span>· {item.deleted_at.slice(0, 16).replace('T', ' ')}</span>}
                              {daysLeft !== null && (
                                <span
                                  className="rounded px-1.5 py-0.5 font-medium"
                                  style={{
                                    background: daysLeft <= 3 ? 'var(--danger-bg)' : 'var(--surface-alt)',
                                    color: daysLeft <= 3 ? 'var(--danger)' : 'var(--text-muted)',
                                  }}
                                >
                                  {t('trashRetentionDaysLeft', { days: daysLeft })}
                                </span>
                              )}
                            </div>
                          </div>
                          <div className="flex shrink-0 items-center gap-1" onClick={(e) => e.stopPropagation()}>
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
                            <button
                              type="button"
                              disabled={trashBusy}
                              onClick={() => setTrashDeleteOneTarget(item)}
                              title={t('trashDeletePermBtn')}
                              aria-label={`${t('trashDeletePermBtn')}: ${item.filename}`}
                              className="inline-flex shrink-0 items-center rounded border p-1 disabled:opacity-40 dv-hover"
                              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--danger)' }}
                            >
                              <Trash2 className="h-3 w-3" />
                            </button>
                          </div>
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
            <div
              ref={listContainerRef}
              onKeyDown={(e) => {
                if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
                if (filteredDocs.length === 0) return;
                const tag = (e.target as HTMLElement | null)?.tagName;
                if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
                e.preventDefault();
                const curIdx = filteredDocs.findIndex((d) => d.doc_id === effectiveDocId);
                const nextIdx =
                  e.key === 'ArrowDown'
                    ? curIdx < 0
                      ? 0
                      : Math.min(filteredDocs.length - 1, curIdx + 1)
                    : curIdx <= 0
                      ? 0
                      : curIdx - 1;
                const nextDoc = filteredDocs[nextIdx];
                if (nextDoc) {
                  onSelectDoc(nextDoc.doc_id, 1, null);
                  setShowDetailPane(true);
                  const rowEl = listContainerRef.current?.querySelectorAll<HTMLElement>('[data-doc-row="1"]')[nextIdx];
                  rowEl?.focus();
                  rowEl?.scrollIntoView({ block: 'nearest' });
                }
              }}
              className="max-h-[680px] flex-1 divide-y overflow-auto"
              style={{ borderColor: 'var(--border)' }}
            >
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
                      initialTopic: item.topic,
                      summary: item.summary || '',
                      initialSummary: item.summary || '',
                      docDate: item.doc_date || '',
                      initialDocDate: item.doc_date || '',
                      displayTitle: item.display_title || '',
                      initialDisplayTitle: (item.display_title || '').trim(),
                      lockedFields: [...(item.locked_fields || [])],
                      initialLockedFields: [...(item.locked_fields || [])],
                      renameFile: false,
                    })
                  }
                  onMoveToTrash={(item) => void handleQuickMoveToTrash(item)}
                />
              ))}

              {filteredDocs.length === 0 && (
                <div className="p-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                  <p className="mb-2">{t('noDocsFilterMatch')}</p>
                  <button
                    type="button"
                    onClick={() => onOpenUpload([])}
                    className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent-solid)' }}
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

        {isDualSplitActive && (
          <ResizableHandle
            orientation="vertical"
            value={listPane.size}
            min={260}
            max={560}
            onChange={listPane.setSize}
            onReset={listPane.reset}
            ariaLabel={t('resizeListAria')}
          />
        )}

        {/* Pane 3: Document Detail Card & Interactive Viewer */}
        {showPreviewPane && (
          <div className="min-w-0 flex-1">
            {isWideDesktop && foldersCollapsed && !showListPane && (
              <div className="mb-2 flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setFoldersCollapsed(false)}
                  className="inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--accent)' }}
                >
                  <PanelLeftOpen className="h-3.5 w-3.5" />
                  {t('showFoldersBtn')}
                </button>
              </div>
            )}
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
              onShowInGraph={onShowInGraph}
              onOpenNative={handleOpenNative}
              onReveal={handleReveal}
              onOpenMoveModal={(d) =>
                setMoveModal({
                  docId: d.doc_id,
                  filename: d.filename,
                  topic: d.topic,
                  initialTopic: d.topic,
                  summary: d.summary || '',
                  initialSummary: d.summary || '',
                  docDate: d.doc_date || '',
                  initialDocDate: d.doc_date || '',
                  displayTitle: d.display_title || '',
                  initialDisplayTitle: (d.display_title || '').trim(),
                  lockedFields: [...(d.locked_fields || [])],
                  initialLockedFields: [...(d.locked_fields || [])],
                  renameFile: false,
                })
              }
              onMarkVerified={handleMarkVerified}
              onRequestRecheck={handleRequestRecheck}
              onUnlockFields={handleUnlockFields}
              onCompareDoc={onOpenCompare ? (docId) => onOpenCompare(docId) : undefined}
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
          </div>
        )}
      </div>

      {/* Folder Create / Rename Modal */}
      <Modal
        open={Boolean(folderModal)}
        onClose={() => setFolderModal(null)}
        title={
          folderModal
            ? folderModal.mode === 'create'
              ? folderModal.path && !folderModal.atRoot
                ? t('newSubfolderModalTitle', { path: topicLabel(folderModal.path) })
                : t('newRootFolderModalTitle')
              : t('renameFolderModalTitle', { path: topicLabel(folderModal.path) })
            : undefined
        }
        maxWidth="max-w-md"
      >
        {folderModal && (
          <form onSubmit={handleSaveFolderModal} className="space-y-4 p-4 sm:p-5">
            {folderModal.mode === 'create' && folderModal.path && (
              <label className="flex cursor-pointer items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                <input
                  type="checkbox"
                  checked={Boolean(folderModal.atRoot)}
                  onChange={(e) => setFolderModal({ ...folderModal, atRoot: e.target.checked })}
                />
                <span>{t('folderCreateAtRootLabel')}</span>
              </label>
            )}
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
              <button
                type="submit"
                disabled={folderSaving || !folderModal.input.trim()}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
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
            {status?.modules?.smart_titles !== false && (
              <div className="space-y-2 rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}>
                <div>
                  <label className="mb-1 block text-xs font-medium">{t('displayTitleInputLabel')}</label>
                  <input
                    type="text"
                    value={moveModal.displayTitle}
                    onChange={(e) => setMoveModal({ ...moveModal, displayTitle: e.target.value })}
                    placeholder={moveModal.filename}
                    className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                  />
                </div>
                <label className="flex cursor-pointer items-center gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  <input
                    type="checkbox"
                    checked={moveModal.renameFile}
                    onChange={(e) => setMoveModal({ ...moveModal, renameFile: e.target.checked })}
                  />
                  <span>{t('renameArchiveCopyLabel')}</span>
                </label>
              </div>
            )}
            <div className="space-y-1.5">
              <label className="block text-xs font-medium">{t('folderPathSlashLabel')}</label>
              <input
                type="text"
                value={moveModal.topic}
                onChange={(e) => setMoveModal({ ...moveModal, topic: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
              <div className="max-h-36 overflow-auto rounded-lg border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <FolderTreePicker
                  folders={folders}
                  selectedPath={moveModal.topic}
                  onSelect={(p) => setMoveModal({ ...moveModal, topic: p })}
                  showAllOption={false}
                />
              </div>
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
            {moveModal.lockedFields.length > 0 && (
              <div className="space-y-1.5 rounded-lg border p-2.5 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <div className="flex items-center gap-1.5 text-[11px] font-medium" style={{ color: 'var(--text-muted)' }}>
                  <Lock className="h-3 w-3" />
                  <span>{t('lockedFieldsSectionLabel')}</span>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {moveModal.lockedFields.map((field) => (
                    <button
                      key={field}
                      type="button"
                      onClick={() =>
                        setMoveModal({
                          ...moveModal,
                          lockedFields: moveModal.lockedFields.filter((x) => x !== field),
                        })
                      }
                      className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px]"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                      title={t('unlockFieldBtn')}
                    >
                      <code>{field}</code>
                      <X className="h-3 w-3" style={{ color: 'var(--text-muted)' }} />
                    </button>
                  ))}
                </div>
              </div>
            )}
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setMoveModal(null)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={moveSaving}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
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
              style={{ background: 'var(--accent-solid)' }}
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
                style={{ background: 'var(--danger-solid)' }}
              >
                {deletePermanent
                  ? t('bulkDeleteConfirmBtn', { count: deleteModalIds.length })
                  : `${t('trashBtn')} (${deleteModalIds.length})`}
              </button>
            </div>
          </form>
        )}
      </Modal>

      {/* Delete Folder Modal */}
      <Modal
        open={Boolean(deleteFolderModal)}
        onClose={() => setDeleteFolderModal(null)}
        title={
          deleteFolderModal
            ? t('deleteFolderModalTitle', { path: topicLabel(deleteFolderModal.node.path) })
            : undefined
        }
        maxWidth="max-w-md"
      >
        {deleteFolderModal && (
          <form onSubmit={handleConfirmDeleteFolder} className="space-y-3 p-4 text-xs sm:p-5">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {deleteFolderModal.node.total_doc_count === 0
                ? t('deleteFolderEmptyDesc')
                : t('deleteFolderNonEmptyDesc', { count: deleteFolderModal.node.total_doc_count })}
            </p>
            {deleteFolderModal.node.total_doc_count > 0 && (
              <div className="space-y-1.5">
                <input
                  type="text"
                  value={deleteFolderModal.moveDocsTo}
                  onChange={(e) =>
                    setDeleteFolderModal({ ...deleteFolderModal, moveDocsTo: e.target.value })
                  }
                  placeholder={t('folderInputCreatePlaceholder')}
                  className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                />
                <div className="max-h-36 overflow-auto rounded-lg border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <FolderTreePicker
                    folders={folders.filter(
                      (f) =>
                        f.path !== deleteFolderModal.node.path &&
                        !f.path.startsWith(`${deleteFolderModal.node.path}/`),
                    )}
                    selectedPath={deleteFolderModal.moveDocsTo}
                    onSelect={(p) => setDeleteFolderModal({ ...deleteFolderModal, moveDocsTo: p })}
                    showAllOption={false}
                  />
                </div>
              </div>
            )}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setDeleteFolderModal(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={bulkBusy || (deleteFolderModal.node.total_doc_count > 0 && !deleteFolderModal.moveDocsTo.trim())}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger-solid)' }}
              >
                {t('deleteFolderBtn')}
              </button>
            </div>
          </form>
        )}
      </Modal>

      {/* Purge Trash (Expired / All) Confirmation Modal */}
      <Modal
        open={purgeConfirmMode !== null}
        onClose={() => {
          setPurgeConfirmMode(null);
          setPurgeOriginals(false);
        }}
        title={t('trashPurgeConfirmTitle')}
        maxWidth="max-w-md"
      >
        {purgeConfirmMode && (
          <div className="space-y-3 p-4 text-xs sm:p-5">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {purgeConfirmMode === 'all' ? t('trashPurgeAllConfirmDesc') : t('trashPurgeConfirmDesc')}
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
                  setPurgeConfirmMode(null);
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
                onClick={() => void handlePurgeTrash(undefined, purgeConfirmMode)}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger-solid)' }}
              >
                {purgeConfirmMode === 'all' ? t('trashPurgeAllBtn') : t('trashPurgeExpiredBtn')}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Single Trash Item Permanent Delete Confirmation Modal */}
      <Modal
        open={trashDeleteOneTarget !== null}
        onClose={() => setTrashDeleteOneTarget(null)}
        title={t('trashDeleteOneConfirmTitle')}
        maxWidth="max-w-sm"
      >
        {trashDeleteOneTarget && (
          <div className="space-y-3 p-4 text-xs sm:p-5">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('trashDeleteOneConfirmDesc', { name: trashDeleteOneTarget.filename })}
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setTrashDeleteOneTarget(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="button"
                disabled={trashBusy}
                onClick={() => void handlePurgeTrash([trashDeleteOneTarget.doc_id])}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger-solid)' }}
              >
                {t('trashDeletePermBtn')}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Quarantine Delete / Clear Confirmation Modal */}
      <Modal
        open={quarantineConfirm !== null}
        onClose={() => setQuarantineConfirm(null)}
        title={
          quarantineConfirm?.mode === 'all'
            ? t('quarantineClearConfirmTitle')
            : t('quarantineDeleteConfirmTitle')
        }
        maxWidth="max-w-sm"
      >
        {quarantineConfirm && (
          <div className="space-y-3 p-4 text-xs sm:p-5">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {quarantineConfirm.mode === 'all'
                ? t('quarantineClearConfirmDesc', { count: quarantine.length })
                : t('quarantineDeleteConfirmDesc', { name: quarantineConfirm.filename })}
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setQuarantineConfirm(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="button"
                disabled={quarantineBusy}
                onClick={() =>
                  quarantineConfirm.mode === 'all'
                    ? void handleClearQuarantine()
                    : void handleDeleteQuarantineFile(quarantineConfirm.filename)
                }
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger-solid)' }}
              >
                {quarantineConfirm.mode === 'all' ? t('quarantineClearAllBtn') : t('quarantineDeleteBtn')}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Quarantine Single File Password Retry Modal */}
      <Modal
        open={quarantineRetryModal !== null}
        onClose={() => setQuarantineRetryModal(null)}
        title={
          quarantineRetryModal
            ? t('quarantineRetryModalTitle', { name: quarantineRetryModal.filename })
            : undefined
        }
        maxWidth="max-w-md"
      >
        {quarantineRetryModal && (
          <form onSubmit={handleRetrySingleQuarantine} className="space-y-3 p-4 text-xs sm:p-5">
            <input
              type="password"
              autoFocus
              value={quarantineRetryModal.password}
              onChange={(e) =>
                setQuarantineRetryModal({ ...quarantineRetryModal, password: e.target.value })
              }
              placeholder={t('quarantinePasswordPlaceholder')}
              className="w-full rounded-lg border px-3 py-2 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setQuarantineRetryModal(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={quarantineBusy}
                className="inline-flex items-center gap-1 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
                {quarantineBusy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                {t('quarantineRetrySubmitBtn')}
              </button>
            </div>
          </form>
        )}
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
                  style={{ background: 'var(--danger-solid)' }}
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

      <OrphanTriageModal
        open={orphanModalOpen}
        onClose={() => setOrphanModalOpen(false)}
        onOpenDoc={(docId) => {
          setOrphanModalOpen(false);
          onSelectDoc(docId, 1, null);
          setShowDetailPane(true);
        }}
        onRefreshArchive={onRefresh}
        notify={notify}
      />

      <PdfMergeModal
        open={pdfMergeModalOpen}
        docs={selectedIds
          .map((id) => docs.find((d) => d.doc_id === id))
          .filter((d): d is DocItem => Boolean(d && d.filename.toLowerCase().endsWith('.pdf')))}
        onClose={() => setPdfMergeModalOpen(false)}
        onMerged={async (newDocId) => {
          setSelectedIds([]);
          await onRefresh();
          if (newDocId) {
            onSelectDoc(newDocId, 1, null);
            setShowDetailPane(true);
          }
        }}
        notify={notify}
      />
    </div>
  );
}
