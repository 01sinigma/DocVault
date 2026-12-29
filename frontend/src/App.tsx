import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowUpCircle,
  Brain,
  CalendarClock,
  CheckSquare,
  FileText,
  FolderSync,
  Globe,
  KeyRound,
  Loader2,
  Maximize2,
  Minimize2,
  Moon,
  Network,
  Power,
  Radio,
  RefreshCw,
  Search,
  Server,
  Sparkles,
  Sun,
  Upload,
  WifiOff,
  X,
} from 'lucide-react';
import { ApiError, apiGet, apiPost, VaultLockedError } from './api';
import { DocVaultLogo } from './components/DocVaultLogo';
import { ViewErrorBoundary } from './components/ErrorBoundary';
import { GlobalSearchModal } from './components/GlobalSearchModal';
import { Modal } from './components/Modal';
import { VaultUnlockBanner } from './components/VaultUnlockBanner';
import { useLiveSync } from './hooks/useLiveSync';
import { usePersistedBool } from './hooks/usePaneSizes';
import { LOCALE_OPTIONS, normalizeLocaleCode, useI18n, type LocaleCode } from './i18n';
import {
  collectDataTransferFiles,
  DEFAULT_SUPPORTED_EXTENSIONS,
  SUPPORTED_FORMAT_GROUPS,
  type RawUploadItem,
} from './utils/upload';
import { formatBboxParam, parseBbox, type BBox } from './utils/bbox';
import type {
  DocInnerTab,
  DocItem,
  EventItem,
  FolderNode,
  JobStatus,
  MemoryItem,
  NotebookItem,
  NotifyAction,
  QuarantineItem,
  StatusInfo,
  TabId,
  TagDefinition,
  TodoItem,
  VaultStatus,
} from './types';

const DocumentsView = lazy(() =>
  import('./components/DocumentsView').then((m) => ({ default: m.DocumentsView })),
);
const GraphView = lazy(() =>
  import('./components/GraphView').then((m) => ({ default: m.GraphView })),
);
const SystemMcpView = lazy(() =>
  import('./components/SystemMcpView').then((m) => ({ default: m.SystemMcpView })),
);
const MemoryEventsView = lazy(() =>
  import('./components/MemoryEventsView').then((m) => ({ default: m.MemoryEventsView })),
);
const TodosNotebooksView = lazy(() =>
  import('./components/TodosNotebooksView').then((m) => ({ default: m.TodosNotebooksView })),
);
const UploadStageModal = lazy(() =>
  import('./components/UploadStageModal').then((m) => ({ default: m.UploadStageModal })),
);
const GitHubUpdateModal = lazy(() =>
  import('./components/modules/GitHubUpdateModal').then((m) => ({ default: m.GitHubUpdateModal })),
);
const RecoveryKeyModal = lazy(() =>
  import('./components/modules/RecoveryKeyModal').then((m) => ({ default: m.RecoveryKeyModal })),
);
const DailyBriefModal = lazy(() =>
  import('./components/modules/DailyBriefModal').then((m) => ({ default: m.DailyBriefModal })),
);
const CompareDocumentsModal = lazy(() =>
  import('./components/modules/CompareDocumentsModal').then((m) => ({ default: m.CompareDocumentsModal })),
);

const DOCS_PAGE_SIZE = 200;

interface PaginatedDocsResponse {
  items: DocItem[];
  total: number;
  limit: number;
  offset: number;
  next_cursor: string | null;
}

function getInitialLocationState(): {
  tab: TabId;
  docId: string;
  pageNum: number;
  innerTab: DocInnerTab | 'preview';
  bbox: BBox | null;
} {
  if (typeof window === 'undefined') {
    return { tab: 'docs', docId: '', pageNum: 1, innerTab: 'overview', bbox: null };
  }
  const params = new URLSearchParams(window.location.search);
  const docParam = params.get('doc') || '';
  const pageRaw = Number(params.get('page') || '1');
  const pageNum = !Number.isNaN(pageRaw) && pageRaw > 0 ? pageRaw : 1;
  const bbox = parseBbox(params.get('bbox'));
  const innerTab: DocInnerTab | 'preview' =
    docParam && bbox ? 'preview' : docParam && pageNum > 1 ? 'markdown' : 'overview';
  return {
    tab: 'docs',
    docId: docParam,
    pageNum,
    innerTab,
    bbox,
  };
}

function ViewLoadingFallback() {
  return (
    <div
      className="flex min-h-[260px] items-center justify-center rounded-xl border p-8"
      style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}
    >
      <Loader2 className="h-5 w-5 animate-spin" style={{ color: 'var(--accent)' }} />
    </div>
  );
}

export function App() {
  const { locale, setLocale, t } = useI18n();
  const initialLoc = useMemo(() => getInitialLocationState(), []);

  const [tab, setTab] = useState<TabId>(initialLoc.tab);
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem('docvault_theme');
    return saved === 'dark' ? 'dark' : 'light';
  });

  const [vaultStatus, setVaultStatus] = useState<VaultStatus | null>(null);
  const [status, setStatus] = useState<StatusInfo | null>(null);
  const [folders, setFolders] = useState<FolderNode[]>([]);
  const [docs, setDocs] = useState<DocItem[]>([]);
  const [totalDocsCount, setTotalDocsCount] = useState<number>(0);
  const [nextDocsCursor, setNextDocsCursor] = useState<string | null>(null);
  const [tagDefs, setTagDefs] = useState<TagDefinition[]>([]);
  const [quarantine, setQuarantine] = useState<QuarantineItem[]>([]);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [todos, setTodos] = useState<TodoItem[]>([]);
  const [notebooks, setNotebooks] = useState<NotebookItem[]>([]);

  const [selectedDocId, setSelectedDocId] = useState<string>(initialLoc.docId);
  const [focusPageNum, setFocusPageNum] = useState<number>(initialLoc.pageNum);
  const [focusBbox, setFocusBbox] = useState<BBox | null>(initialLoc.bbox);
  const [docInitialTab, setDocInitialTab] = useState<DocInnerTab | 'preview'>(initialLoc.innerTab);
  const [activeFolderPath, setActiveFolderPath] = useState<string>('');

  const [uploadModalOpen, setUploadModalOpen] = useState(false);
  const [incomingUploadBatch, setIncomingUploadBatch] = useState<{ id: number; items: RawUploadItem[] } | null>(null);
  const uploadBatchIdRef = useRef(0);

  const [searchModalOpen, setSearchModalOpen] = useState(false);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [briefModalOpen, setBriefModalOpen] = useState(false);
  const [recoveryModalOpen, setRecoveryModalOpen] = useState(false);
  const [recoveryBannerDismissed, setRecoveryBannerDismissed] = useState(() => {
    try {
      return sessionStorage.getItem('docvault_recovery_banner_dismissed') === '1';
    } catch {
      return false;
    }
  });
  const [compareModal, setCompareModal] = useState<{ oldDocId: string; newDocId: string } | null>(null);
  const [restartRequired, setRestartRequired] = useState(false);
  const [systemInitialSubTab, setSystemInitialSubTab] = useState<'quickstart' | 'folders' | 'vault' | 'diagnostics'>(
    'quickstart',
  );
  const [systemSubTabNonce, setSystemSubTabNonce] = useState(0);
  const [hwRevision, setHwRevision] = useState(0);
  const [restarting, setRestarting] = useState(false);
  const [shuttingDown, setShuttingDown] = useState(false);
  const [serverStopped, setServerStopped] = useState(false);
  const [restartBusy, setRestartBusy] = useState(false);
  const [upgradeBusy, setUpgradeBusy] = useState(false);
  const [confirmFullRescanOpen, setConfirmFullRescanOpen] = useState(false);
  const [upgradeBannerDismissed, setUpgradeBannerDismissed] = useState(() => {
    try {
      return sessionStorage.getItem('docvault_upgrade_banner_dismissed') === '1';
    } catch {
      return false;
    }
  });
  const restartPollRef = useRef<number | null>(null);
  const notifiedDoneJobsRef = useRef<Set<string>>(new Set());

  const [draggingOver, setDraggingOver] = useState(false);
  const dragDepthRef = useRef(0);
  const [scanBusy, setScanBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: 'info' | 'ok' | 'err'; action?: NotifyAction } | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const [fullWidth, setFullWidth] = usePersistedBool('full_width', false);

  const docsCountRef = useRef(0);
  docsCountRef.current = docs.length;
  const loadingMoreDocsRef = useRef(false);
  const debounceRefreshRef = useRef<number | null>(null);
  const tabRef = useRef<TabId>(tab);
  tabRef.current = tab;

  const hasMoreDocs = Boolean(nextDocsCursor);

  const supportedExtensions = useMemo(
    () =>
      status?.supported_extensions && status.supported_extensions.length > 0
        ? status.supported_extensions
        : DEFAULT_SUPPORTED_EXTENSIONS,
    [status?.supported_extensions],
  );

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('docvault_theme', theme);
  }, [theme]);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    const url = new URL(window.location.href);
    if (selectedDocId) {
      url.searchParams.set('doc', selectedDocId);
      url.searchParams.set('page', String(Math.max(1, focusPageNum || 1)));
      if (focusBbox) {
        url.searchParams.set('bbox', formatBboxParam(focusBbox));
      } else {
        url.searchParams.delete('bbox');
      }
    } else {
      url.searchParams.delete('doc');
      url.searchParams.delete('page');
      url.searchParams.delete('bbox');
    }
    const nextRel = `${url.pathname}${url.search}${url.hash}`;
    const curRel = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextRel !== curRel) {
      window.history.replaceState(null, '', nextRel);
    }
  }, [selectedDocId, focusPageNum, focusBbox]);

  const notify = useCallback((msg: string, kind: 'info' | 'ok' | 'err' = 'info', action?: NotifyAction) => {
    if (toastTimerRef.current !== null) {
      globalThis.clearTimeout(toastTimerRef.current);
      toastTimerRef.current = null;
    }
    setToast({ msg, kind, action });
    toastTimerRef.current = globalThis.setTimeout(
      () => {
        toastTimerRef.current = null;
        setToast((cur) => (cur?.msg === msg ? null : cur));
      },
      action ? 6500 : 4200,
    );
  }, []);

  const openUploadWithItems = useCallback((rawItems: RawUploadItem[] = []) => {
    uploadBatchIdRef.current += 1;
    setIncomingUploadBatch({ id: uploadBatchIdRef.current, items: rawItems });
    setUploadModalOpen(true);
  }, []);

  const fetchDocsFirstPage = useCallback(async () => {
    const page = await apiGet<PaginatedDocsResponse>(`/api/documents?paginated=1&limit=${DOCS_PAGE_SIZE}`);
    setDocs(page.items || []);
    setTotalDocsCount(Number(page.total ?? (page.items ? page.items.length : 0)));
    setNextDocsCursor(page.next_cursor ?? null);
    return page.items || [];
  }, []);

  const handleLoadMoreDocs = useCallback(async () => {
    if (!nextDocsCursor || loadingMoreDocsRef.current) return;
    loadingMoreDocsRef.current = true;
    try {
      const page = await apiGet<PaginatedDocsResponse>(
        `/api/documents?paginated=1&limit=${DOCS_PAGE_SIZE}&cursor=${encodeURIComponent(nextDocsCursor)}`,
      );
      setDocs((prev) => {
        const seen = new Set(prev.map((d) => d.doc_id));
        const extra = (page.items || []).filter((d) => !seen.has(d.doc_id));
        return [...prev, ...extra];
      });
      setTotalDocsCount(Number(page.total ?? 0));
      setNextDocsCursor(page.next_cursor ?? null);
    } catch (err) {
      if (err instanceof VaultLockedError) {
        setVaultStatus((prev) =>
          prev
            ? { ...prev, vault_locked: true }
            : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true },
        );
        return;
      }
      notify(t('refreshError', { error: err instanceof Error ? err.message : String(err) }), 'err');
    } finally {
      loadingMoreDocsRef.current = false;
    }
  }, [nextDocsCursor, notify, t]);

  const refreshData = useCallback(
    async (targetTab: TabId = tabRef.current, forceDocs = false) => {
      try {
        const vs = await apiGet<VaultStatus>('/api/vault/status');
        setVaultStatus(vs);
        if (vs.vault_locked) return;

        const [st, fTree] = await Promise.all([
          apiGet<StatusInfo>('/api/status'),
          apiGet<FolderNode[]>('/api/folders'),
        ]);
        setStatus(st);
        setFolders(fTree);
        setRestartRequired(Boolean(st.restart_required));

        if (!localStorage.getItem('docvault_lang') && st.ui_language && st.ui_language !== 'auto') {
          const srvNorm = normalizeLocaleCode(st.ui_language);
          if (srvNorm && srvNorm !== locale) {
            setLocale(srvNorm, false);
          }
        }

        if (targetTab === 'docs') {
          const [, tDefs, qList] = await Promise.all([
            fetchDocsFirstPage(),
            apiGet<TagDefinition[]>('/api/tag-definitions'),
            apiGet<QuarantineItem[]>('/api/quarantine'),
          ]);
          setTagDefs(tDefs);
          setQuarantine(qList);
        } else if (targetTab === 'tasks') {
          const [tdList, nbList] = await Promise.all([
            apiGet<TodoItem[]>('/api/todos'),
            apiGet<NotebookItem[]>('/api/notebooks'),
            forceDocs || docsCountRef.current === 0 ? fetchDocsFirstPage() : Promise.resolve(null),
          ]);
          setTodos(tdList);
          setNotebooks(nbList);
        } else if (targetTab === 'memory') {
          const [mList, eList] = await Promise.all([
            apiGet<MemoryItem[]>('/api/memory'),
            apiGet<EventItem[]>('/api/events?include_past=true'),
            forceDocs || docsCountRef.current === 0 ? fetchDocsFirstPage() : Promise.resolve(null),
          ]);
          setMemories(mList);
          setEvents(eList);
        }
      } catch (err) {
        if (err instanceof VaultLockedError) {
          setVaultStatus((prev) =>
            prev
              ? { ...prev, vault_locked: true }
              : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true },
          );
          return;
        }
        notify(t('refreshError', { error: err instanceof Error ? err.message : String(err) }), 'err');
      }
    },
    [fetchDocsFirstPage, locale, setLocale, notify, t],
  );

  const handleOpenDoc = useCallback(
    (docId: string, page = 1, targetInnerTab: DocInnerTab | 'preview' = page > 1 ? 'markdown' : 'overview', bbox: BBox | null = null) => {
      setSelectedDocId(docId);
      setFocusPageNum(page);
      setFocusBbox(bbox);
      setDocInitialTab(bbox ? 'preview' : targetInnerTab);
      setTab('docs');
    },
    [],
  );

  const handleJobProgress = useCallback(
    (job: JobStatus) => {
      if (job.kind === 'archive_upgrade' && job.status === 'done' && !notifiedDoneJobsRef.current.has(job.job_id)) {
        notifiedDoneJobsRef.current.add(job.job_id);
        notify(
          t('upgradeCompletedNotify', {
            count: Number(job.result?.documents_updated ?? job.current ?? 0),
          }),
          'ok',
        );
      }
    },
    [notify, t],
  );

  const { connected: liveConnected, activeJobs } = useLiveSync({
    enabled: !restarting && !shuttingDown && !serverStopped,
    vaultLocked: Boolean(vaultStatus?.vault_locked),
    onStateChanged: (data) => {
      if (data.kind === 'system_shutting_down') {
        setShuttingDown(true);
        return;
      }
      if (data.kind === 'system_restarting') {
        setRestarting(true);
        return;
      }
      if (data.kind === 'system_update' && data.restart_required === true) {
        setRestartRequired(true);
      }
      if (data.kind === 'hardware_calibrated' || data.kind === 'preferences') {
        setHwRevision((n) => n + 1);
      }
      if (data.reason === 'vault_unlocked') {
        setVaultStatus((prev) => (prev ? { ...prev, vault_locked: false } : prev));
        void refreshData(tabRef.current, true);
        return;
      }
      const docKinds = new Set([
        'upload',
        'inbox_scan',
        'document',
        'bulk_action',
        'watched_sync',
        'vault_reset',
        'backup_restored',
        'folder',
        'tag',
        'tag_definition',
        'relation',
        'relations',
        'reanalyze',
        'reconcile',
        'page_markdown',
        'quarantine_retry',
        'quick_note',
        'archive_upgrade',
        'update_check',
        'trash',
        'imap_sync',
        'mobile_upload',
        'scan_op',
        'scan_ops',
        'dossier',
      ]);
      const forceDocs = docKinds.has(String(data.kind || ''));
      if (debounceRefreshRef.current !== null) {
        globalThis.clearTimeout(debounceRefreshRef.current);
      }
      debounceRefreshRef.current = globalThis.setTimeout(() => {
        debounceRefreshRef.current = null;
        void refreshData(tabRef.current, forceDocs);
      }, 320);
    },
    onJobProgress: handleJobProgress,
    onNavigate: (docId, pageNum) => {
      handleOpenDoc(docId, pageNum, pageNum > 1 ? 'markdown' : 'overview');
    },
    onVaultLocked: () => {
      setVaultStatus((prev) =>
        prev
          ? { ...prev, vault_locked: true }
          : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true },
      );
    },
  });

  useEffect(() => {
    return () => {
      if (debounceRefreshRef.current !== null) {
        globalThis.clearTimeout(debounceRefreshRef.current);
      }
      if (toastTimerRef.current !== null) {
        globalThis.clearTimeout(toastTimerRef.current);
        toastTimerRef.current = null;
      }
      if (restartPollRef.current !== null) {
        globalThis.clearInterval(restartPollRef.current);
        restartPollRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    void refreshData(tab);
  }, [tab, refreshData]);

  useEffect(() => {
    const onLocked = () => {
      setVaultStatus((prev) =>
        prev
          ? { ...prev, vault_locked: true }
          : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true },
      );
    };
    const onDocNavigate = (ev: Event) => {
      const detail = (ev as CustomEvent<{ docId?: string; page?: number; bboxRaw?: string | null }>).detail;
      if (!detail?.docId) return;
      const page = typeof detail.page === 'number' && detail.page > 0 ? detail.page : 1;
      const bbox = parseBbox(detail.bboxRaw ?? null);
      handleOpenDoc(detail.docId, page, bbox ? 'preview' : page > 1 ? 'markdown' : 'overview', bbox);
    };
    window.addEventListener('docvault:locked', onLocked);
    window.addEventListener('docvault:navigate', onDocNavigate);
    return () => {
      window.removeEventListener('docvault:locked', onLocked);
      window.removeEventListener('docvault:navigate', onDocNavigate);
    };
  }, [handleOpenDoc]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        if (vaultStatus?.vault_locked) return;
        e.preventDefault();
        setSearchModalOpen((prev) => !prev);
        return;
      }
      if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey) {
        if (vaultStatus?.vault_locked || searchModalOpen || uploadModalOpen) return;
        const el = document.activeElement as HTMLElement | null;
        if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable)) {
          return;
        }
        e.preventDefault();
        setSearchModalOpen(true);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [vaultStatus?.vault_locked, searchModalOpen, uploadModalOpen]);

  useEffect(() => {
    const resetDrag = () => {
      dragDepthRef.current = 0;
      setDraggingOver(false);
    };
    window.addEventListener('dragend', resetDrag);
    return () => window.removeEventListener('dragend', resetDrag);
  }, []);

  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      const files = Array.from(e.clipboardData?.files || []);
      if (files.length === 0) return;
      const activeEl = document.activeElement as HTMLElement | null;
      const inEditable = Boolean(
        activeEl &&
          (activeEl.tagName === 'INPUT' ||
            activeEl.tagName === 'TEXTAREA' ||
            activeEl.isContentEditable),
      );
      const types = Array.from(e.clipboardData?.types || []);
      if (inEditable && (types.includes('text/plain') || types.includes('text/html'))) {
        return;
      }
      e.preventDefault();
      const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
      const staged = files.map((file, i) => {
        if (!file.name || file.name === 'image.png') {
          const ext = file.type.includes('jpeg') ? 'jpg' : 'png';
          const renamed = new File([file], `clipboard_${stamp}_${i + 1}.${ext}`, { type: file.type });
          return { file: renamed, relativePath: renamed.name };
        }
        return { file, relativePath: file.name };
      });
      openUploadWithItems(staged);
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, [openUploadWithItems]);

  const activeUpgradeJob = useMemo(
    () => activeJobs.find((j) => j.kind === 'archive_upgrade' && (j.status === 'queued' || j.status === 'running')),
    [activeJobs],
  );

  const handleRestartServer = useCallback(async () => {
    if (activeJobs.length > 0) {
      notify(t('restartBlockedActiveJobs'), 'err');
      return;
    }
    setRestartBusy(true);
    let reloading = false;
    try {
      let prevPid: number | null = null;
      try {
        const preHealth = await fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' });
        if (preHealth.ok) {
          const hdata = (await preHealth.json()) as { pid?: number };
          if (typeof hdata?.pid === 'number') {
            prevPid = hdata.pid;
          }
        }
      } catch {
        prevPid = null;
      }
      const res = await apiPost<{ ok: boolean; restarting: boolean; mode?: string; message?: string }>(
        '/api/system/restart',
        { force: false },
      );
      if (res.restarting) {
        reloading = true;
        setRestarting(true);
        if (restartPollRef.current !== null) {
          globalThis.clearInterval(restartPollRef.current);
        }
        const startedAt = Date.now();
        let sawDown = false;
        let inFlight = false;
        restartPollRef.current = globalThis.setInterval(() => {
          const elapsed = Date.now() - startedAt;
          if (inFlight) return;
          if (elapsed >= 35000) {
            if (restartPollRef.current !== null) {
              globalThis.clearInterval(restartPollRef.current);
              restartPollRef.current = null;
            }
            setRestarting(false);
            setRestartBusy(false);
            notify(t('restartManualHint'), 'info');
            return;
          }
          inFlight = true;
          void fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' })
            .then(async (r) => {
              if (!r.ok) {
                sawDown = true;
                return;
              }
              const data = (await r.json().catch(() => ({}))) as { ok?: boolean; app?: string; pid?: number };
              const isDocVault = data?.app === 'docvault' || data?.ok === true;
              const pidChanged = prevPid !== null && typeof data?.pid === 'number' && data.pid !== prevPid;
              if (isDocVault && (pidChanged || sawDown || elapsed >= 3000)) {
                if (restartPollRef.current !== null) {
                  globalThis.clearInterval(restartPollRef.current);
                  restartPollRef.current = null;
                }
                window.location.reload();
              }
            })
            .catch(() => {
              sawDown = true;
            })
            .finally(() => {
              inFlight = false;
            });
        }, 750);
        return;
      }
      notify(res.message || t('restartManualHint'), 'info');
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        notify(t('restartBlockedActiveJobs'), 'err');
      } else {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    } finally {
      if (!reloading) {
        setRestartBusy(false);
      }
    }
  }, [activeJobs.length, notify, t]);

  const handleShutdownServer = useCallback(async () => {
    if (activeJobs.length > 0) {
      notify(t('restartBlockedActiveJobs'), 'err');
      return;
    }
    setShuttingDown(true);
    try {
      const res = await apiPost<{ ok: boolean; shutting_down?: boolean; mode?: string; message?: string }>(
        '/api/system/shutdown',
        { force: false },
      );
      if (res.shutting_down) {
        if (restartPollRef.current !== null) {
          globalThis.clearInterval(restartPollRef.current);
        }
        const startedAt = Date.now();
        let inFlight = false;
        restartPollRef.current = globalThis.setInterval(() => {
          const elapsed = Date.now() - startedAt;
          if (elapsed >= 15000) {
            if (restartPollRef.current !== null) {
              globalThis.clearInterval(restartPollRef.current);
              restartPollRef.current = null;
            }
            setShuttingDown(false);
            setServerStopped(true);
            return;
          }
          if (inFlight) return;
          inFlight = true;
          void fetch('/api/health', { cache: 'no-store', credentials: 'same-origin' })
            .then((r) => {
              if (!r.ok) {
                if (restartPollRef.current !== null) {
                  globalThis.clearInterval(restartPollRef.current);
                  restartPollRef.current = null;
                }
                setShuttingDown(false);
                setServerStopped(true);
              }
            })
            .catch(() => {
              if (restartPollRef.current !== null) {
                globalThis.clearInterval(restartPollRef.current);
                restartPollRef.current = null;
              }
              setShuttingDown(false);
              setServerStopped(true);
            })
            .finally(() => {
              inFlight = false;
            });
        }, 600);
        return;
      }
      setShuttingDown(false);
      notify(res.message || t('serverStoppedBanner'), 'info');
    } catch (err) {
      setShuttingDown(false);
      if (err instanceof ApiError && err.status === 409) {
        notify(t('restartBlockedActiveJobs'), 'err');
      } else {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    }
  }, [activeJobs.length, notify, t]);

  const handleStartArchiveUpgrade = useCallback(
    async (scope: 'missing_only' | 'all', includeQuarantine = false) => {
      if (upgradeBusy || activeUpgradeJob) return;
      setUpgradeBusy(true);
      try {
        await apiPost('/api/system/upgrade-archive?async=1', {
          scope,
          include_quarantine: includeQuarantine,
        });
        notify(t('upgradeStartedNotify'), 'ok');
        await refreshData(tabRef.current, false);
      } catch (err) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      } finally {
        setUpgradeBusy(false);
      }
    },
    [activeUpgradeJob, notify, refreshData, t, upgradeBusy],
  );

  async function handleScanInbox() {
    if (scanBusy) return;
    setScanBusy(true);
    try {
      const res = await apiPost<{ processed: number }>('/api/inbox/scan');
      notify(t('inboxScannedNotify', { count: res.processed }), 'ok');
      await refreshData(tab, true);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanBusy(false);
    }
  }

  function handleLocaleChange(next: LocaleCode) {
    setLocale(next, true);
    globalThis.setTimeout(() => {
      void refreshData(tab);
    }, 60);
  }

  const tabs: Array<{ id: TabId; label: string; icon: typeof FileText }> = [
    { id: 'docs', label: t('tabDocs'), icon: FileText },
    { id: 'graph', label: t('tabGraph'), icon: Network },
    { id: 'tasks', label: t('tabTasks'), icon: CheckSquare },
    { id: 'memory', label: t('tabMemory'), icon: Brain },
    { id: 'system', label: t('tabSystem'), icon: Server },
  ];

  const isMac = typeof navigator !== 'undefined' && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent);

  return (
    <div
      className="flex min-h-screen flex-col"
      onDragEnter={(e) => {
        if (!e.dataTransfer?.types?.includes('Files')) return;
        e.preventDefault();
        dragDepthRef.current += 1;
        setDraggingOver(true);
      }}
      onDragOver={(e) => {
        if (!e.dataTransfer?.types?.includes('Files')) return;
        e.preventDefault();
      }}
      onDragLeave={(e) => {
        if (!e.dataTransfer?.types?.includes('Files')) return;
        e.preventDefault();
        dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
        if (dragDepthRef.current === 0) setDraggingOver(false);
      }}
      onDrop={(e) => {
        if (!e.dataTransfer?.types?.includes('Files')) return;
        e.preventDefault();
        dragDepthRef.current = 0;
        setDraggingOver(false);
        void collectDataTransferFiles(e.dataTransfer).then((collected) => {
          if (collected.length > 0) {
            openUploadWithItems(collected);
          } else {
            notify(t('dropEmptyNotify'), 'info');
          }
        });
      }}
    >
      {/* Top Navbar */}
      <header
        className="sticky top-0 z-30 border-b px-3 py-2.5 sm:px-5"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className={`mx-auto flex ${fullWidth ? 'max-w-none' : 'max-w-[1520px]'} flex-wrap items-center justify-between gap-2.5`}>
          <div className="flex items-center gap-2.5">
            <DocVaultLogo className="h-8 w-8 shrink-0" />
            <div>
              <div className="flex items-center gap-2 text-sm font-semibold leading-tight">
                DocVault
                {status?.stats && (
                  <span
                    className="rounded px-1.5 py-0.5 text-[11px] font-medium"
                    style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                  >
                    {t('docsBadge', { count: status.stats.documents })}
                  </span>
                )}
                {liveConnected && !vaultStatus?.vault_locked && (
                  <span
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
                    title={t('liveSyncedBadge')}
                  >
                    <Radio className="h-2.5 w-2.5" />
                    <span className="hidden sm:inline">{t('liveSyncedBadge')}</span>
                  </span>
                )}
                {!liveConnected &&
                  !vaultStatus?.vault_locked &&
                  status !== null &&
                  !restarting &&
                  !shuttingDown &&
                  !serverStopped && (
                    <span
                      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium"
                      style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
                      title={t('offlineReconnectingBadge')}
                    >
                      <WifiOff className="h-2.5 w-2.5" />
                      <span className="hidden sm:inline">{t('offlineReconnectingBadge')}</span>
                    </span>
                  )}
                {activeJobs.length > 0 && (
                  <span
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={Math.max(1, activeJobs[0].total)}
                    aria-valuenow={activeJobs[0].current}
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                    title={activeJobs[0].label || activeJobs[0].kind}
                  >
                    <Loader2 className="h-2.5 w-2.5 animate-spin" />
                    <span>
                      {activeJobs[0].total > 0
                        ? `${activeJobs[0].current}/${activeJobs[0].total}`
                        : activeJobs.length}
                    </span>
                  </span>
                )}
              </div>
              <div className="hidden text-[11px] xl:block" style={{ color: 'var(--text-muted)' }}>
                {status?.stats?.needs_review ? t('queueAiPrefix', { count: status.stats.needs_review }) : ''}
                {t('headerHint')}
              </div>
            </div>
          </div>

          {/* 5 Tabs */}
          <nav className="dv-no-scrollbar flex max-w-full flex-nowrap items-center gap-1 overflow-x-auto" aria-label={t('mainNavAria')}>
            {tabs.map((tb) => {
              const Icon = tb.icon;
              const active = tab === tb.id;
              return (
                <button
                  key={tb.id}
                  type="button"
                  onClick={() => setTab(tb.id)}
                  className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    color: active ? 'var(--accent)' : 'var(--text-muted)',
                  }}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{tb.label}</span>
                  {tb.id === 'system' && Boolean(status?.update_available || status?.restart_required || restartRequired) && (
                    <span
                      className="h-1.5 w-1.5 rounded-full"
                      style={{ background: status?.restart_required || restartRequired ? 'var(--warn)' : 'var(--accent)' }}
                      aria-hidden="true"
                    />
                  )}
                </button>
              );
            })}
          </nav>

          {/* Actions + Global Search + 10-Language Switcher + Theme */}
          <div className="flex items-center gap-1.5">
            {status?.modules?.github_update_modal !== false && !restartRequired && !restarting && (
              <button
                type="button"
                onClick={() => setUpdateModalOpen(true)}
                className="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-medium transition-opacity hover:opacity-90"
                style={{
                  borderColor: status?.update_available ? 'var(--accent)' : 'var(--border)',
                  background: status?.update_available ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  color: status?.update_available ? 'var(--accent)' : 'var(--text-muted)',
                }}
                title={t('updateAvailableTitle')}
              >
                <ArrowUpCircle className="h-3.5 w-3.5 shrink-0" />
                <span>
                  {status?.update_available
                    ? t('updateAvailablePill', { version: status.update_remote_version || 'new' })
                    : t('githubUpdateHeaderBtn', { version: status?.app_version || '1.4' })}
                </span>
              </button>
            )}
            {status?.modules?.github_update_modal === false && status?.update_available && !restartRequired && !restarting && (
              <button
                type="button"
                onClick={() => {
                  setSystemInitialSubTab('diagnostics');
                  setSystemSubTabNonce((n) => n + 1);
                  setTab('system');
                }}
                className="inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] font-medium transition-opacity hover:opacity-90"
                style={{ borderColor: 'var(--border)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                title={t('updateAvailableTitle')}
              >
                <ArrowUpCircle className="h-3.5 w-3.5 shrink-0" />
                <span>{t('updateAvailablePill', { version: status.update_remote_version || 'new' })}</span>
              </button>
            )}

            <button
              type="button"
              onClick={() => setBriefModalOpen(true)}
              disabled={Boolean(vaultStatus?.vault_locked)}
              className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors disabled:opacity-50"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
              title={t('dailyBriefTitle')}
              aria-label={t('dailyBriefTitle')}
            >
              <CalendarClock className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
              <span className="hidden lg:inline">{t('dailyBriefBtn')}</span>
              {((status?.stats?.needs_review || 0) + (status?.stats?.needs_vlm_pages || 0) > 0) && (
                <span className="rounded-full px-1.5 text-[10px] font-bold" style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}>
                  {(status?.stats?.needs_review || 0) + (status?.stats?.needs_vlm_pages || 0)}
                </span>
              )}
            </button>

            <button
              type="button"
              onClick={() => setSearchModalOpen(true)}
              disabled={Boolean(vaultStatus?.vault_locked)}
              className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition-colors disabled:opacity-50"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
              title={t('searchGlobalPlaceholder')}
              aria-label={t('searchGlobalPlaceholder')}
            >
              <Search className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
              <kbd
                className="hidden rounded border px-1 py-0.5 text-[10px] font-sans md:inline"
                style={{ borderColor: 'var(--border)', color: 'var(--text-muted)' }}
              >
                {isMac ? '⌘K' : 'Ctrl+K'}
              </kbd>
            </button>

            <button
              type="button"
              onClick={() => openUploadWithItems([])}
              className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent-solid)' }}
              aria-label={t('uploadBtn')}
              title={t('uploadBtnTitle')}
            >
              <Upload className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">{t('uploadBtn')}</span>
            </button>

            <button
              type="button"
              disabled={scanBusy}
              onClick={() => void handleScanInbox()}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium disabled:opacity-50"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              aria-label={`${t('inboxBtnTitle')}${status?.pending_inbox_files ? ` (${status.pending_inbox_files})` : ''}`}
              title={t('inboxBtnTitle')}
            >
              <FolderSync className="h-3.5 w-3.5" />
              <span className="hidden md:inline">{t('inboxBtnLabel')}</span>
              {(status?.pending_inbox_files || 0) > 0 && (
                <span className="rounded-full px-1.5 text-[10px] font-bold text-white" style={{ background: 'var(--warn-solid)' }}>
                  {status?.pending_inbox_files}
                </span>
              )}
            </button>

            <label
              className="inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
              title={t('langSelectAria')}
            >
              <Globe className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
              <select
                aria-label={t('langSelectAria')}
                value={locale}
                onChange={(e) => handleLocaleChange(e.target.value as LocaleCode)}
                className="bg-transparent text-xs font-medium outline-none"
                style={{ color: 'var(--text)' }}
              >
                {LOCALE_OPTIONS.map((opt) => (
                  <option key={opt.code} value={opt.code} style={{ background: 'var(--surface)', color: 'var(--text)' }}>
                    {opt.nativeName}
                  </option>
                ))}
              </select>
            </label>

            <button
              type="button"
              onClick={() => setFullWidth((prev) => !prev)}
              className="hidden rounded-lg border p-1.5 sm:inline-flex"
              style={{
                borderColor: fullWidth ? 'var(--accent)' : 'var(--border)',
                background: fullWidth ? 'var(--accent-soft)' : 'var(--surface-alt)',
                color: fullWidth ? 'var(--accent)' : 'var(--text)',
              }}
              aria-pressed={fullWidth}
              aria-label={t('fullWidthToggleBtn')}
              title={t('fullWidthToggleBtn')}
            >
              {fullWidth ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
            </button>

            <button
              type="button"
              onClick={() => setTheme((prev) => (prev === 'light' ? 'dark' : 'light'))}
              className="rounded-lg border p-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
              aria-label={t('themeSwitchAria')}
              title={t('themeSwitchTitle')}
            >
              {theme === 'light' ? <Moon className="h-4 w-4" /> : <Sun className="h-4 w-4" />}
            </button>
          </div>
        </div>
      </header>

      {/* Pending Restart & Shutdown Banners */}
      {restarting && (
        <div
          role="status"
          className="border-b px-4 py-2 text-xs"
          style={{ background: 'var(--accent-soft)', borderColor: 'var(--border)', color: 'var(--accent)' }}
        >
          <div className="mx-auto flex max-w-[1480px] items-center gap-2 font-medium">
            <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
            <span>{t('restartingBanner')}</span>
          </div>
        </div>
      )}

      {shuttingDown && (
        <div
          role="status"
          className="border-b px-4 py-2 text-xs"
          style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--warn)' }}
        >
          <div className="mx-auto flex max-w-[1480px] items-center gap-2 font-medium">
            <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
            <span>{t('shuttingDownBanner')}</span>
          </div>
        </div>
      )}

      {serverStopped && (
        <div
          role="alert"
          className="border-b px-4 py-2 text-xs"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          <div className="mx-auto flex max-w-[1480px] items-center gap-2 font-medium">
            <Power className="h-4 w-4 shrink-0" />
            <span>{t('serverStoppedBanner')}</span>
          </div>
        </div>
      )}

      {restartRequired && !restarting && (
        <div
          role="alert"
          className="border-b px-4 py-2 text-xs"
          style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--warn)' }}
        >
          <div className="mx-auto flex max-w-[1480px] flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2 font-medium">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>{t('restartRequiredBanner')}</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={restartBusy}
                onClick={() => void handleRestartServer()}
                className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                style={{ background: 'var(--accent-solid)' }}
              >
                <RefreshCw className={`h-3 w-3 ${restartBusy ? 'animate-spin' : ''}`} />
                <span>{t('restartNowBtn')}</span>
              </button>
              <button
                type="button"
                onClick={() => setRestartRequired(false)}
                aria-label={t('closeBtnAria')}
                className="rounded p-0.5 hover:opacity-80"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Recovery Key Onboarding Banner */}
      {!restarting &&
        !shuttingDown &&
        !serverStopped &&
        vaultStatus?.encrypt_vault &&
        !vaultStatus.vault_locked &&
        vaultStatus.recovery_key_backed_up === false &&
        !recoveryBannerDismissed && (
          <div
            role="status"
            className="border-b px-4 py-2 text-xs"
            style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <div className="mx-auto flex max-w-[1480px] flex-wrap items-center justify-between gap-2">
              <div className="flex min-w-0 flex-1 items-center gap-2">
                <KeyRound className="h-4 w-4 shrink-0" style={{ color: 'var(--warn)' }} />
                <span>{t('recoveryKeyBannerText')}</span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setRecoveryModalOpen(true)}
                  className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-white"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  <KeyRound className="h-3 w-3" />
                  {t('recoveryKeyOpenBtn')}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    try {
                      sessionStorage.setItem('docvault_recovery_banner_dismissed', '1');
                    } catch {
                      // Ignore storage unavailability
                    }
                    setRecoveryBannerDismissed(true);
                  }}
                  aria-label={t('closeBtnAria')}
                  className="rounded p-0.5 hover:opacity-80"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          </div>
        )}

      {/* Post-Update Archive Upgrade Banner */}
      {!restartRequired &&
        !restarting &&
        !vaultStatus?.vault_locked &&
        status?.upgrade_summary?.needs_upgrade &&
        !upgradeBannerDismissed && (
          <div
            role="status"
            className="border-b px-4 py-2.5 text-xs"
            style={{ background: 'var(--accent-soft)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <div className="mx-auto flex max-w-[1480px] flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between sm:gap-3">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 font-semibold" style={{ color: 'var(--accent)' }}>
                  <Sparkles className="h-3.5 w-3.5 shrink-0" />
                  <span>
                    {t('upgradeBannerTitle', {
                      count: status.upgrade_summary.total_affected_docs,
                      total: status.upgrade_summary.total_documents,
                    })}
                  </span>
                </div>
                <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('upgradeBannerGuarantee')}
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={upgradeBusy || Boolean(activeUpgradeJob)}
                  onClick={() => void handleStartArchiveUpgrade('missing_only')}
                  className="rounded-md px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('upgradeMissingBtn')}
                </button>
                <button
                  type="button"
                  disabled={upgradeBusy || Boolean(activeUpgradeJob)}
                  onClick={() => setConfirmFullRescanOpen(true)}
                  className="rounded-md border px-2.5 py-1 text-[11px] font-medium disabled:opacity-50"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                >
                  {t('upgradeAllSafeBtn')}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    try {
                      sessionStorage.setItem('docvault_upgrade_banner_dismissed', '1');
                    } catch {
                      // Ignore storage unavailability
                    }
                    setUpgradeBannerDismissed(true);
                  }}
                  className="rounded-md px-2 py-1 text-[11px] font-medium hover:opacity-80"
                  style={{ color: 'var(--text-muted)' }}
                >
                  {t('upgradeLaterBtn')}
                </button>
              </div>
            </div>
          </div>
        )}

      {/* Main Content */}
      <main className={`mx-auto w-full ${fullWidth ? 'max-w-none' : 'max-w-[1520px]'} flex-1 px-3 py-4 sm:px-5`}>
        <ViewErrorBoundary resetKey={tab}>
          <Suspense fallback={<ViewLoadingFallback />}>
          {tab === 'docs' && (
            <DocumentsView
              docs={docs}
              folders={folders}
              tagDefs={tagDefs}
              quarantine={quarantine}
              status={status}
              supportedExtensions={supportedExtensions}
              selectedDocId={selectedDocId}
              focusPageNum={focusPageNum}
              focusBbox={focusBbox}
              initialInnerTab={docInitialTab}
              activeFolderPath={activeFolderPath}
              onSelectFolder={setActiveFolderPath}
              onSelectDoc={(id, pg = 1, bbox = null) => {
                setSelectedDocId(id);
                setFocusPageNum(pg);
                setFocusBbox(bbox);
                setDocInitialTab(bbox ? 'preview' : pg > 1 ? 'markdown' : 'overview');
              }}
              onShowInGraph={(docId) => {
                setSelectedDocId(docId);
                setTab('graph');
              }}
              onOpenCompare={(oldId, newId = '') => setCompareModal({ oldDocId: oldId, newDocId: newId })}
              onOpenUpload={(initial = []) => openUploadWithItems(initial)}
              onRefresh={() => refreshData('docs', true)}
              notify={notify}
              hasMoreDocs={hasMoreDocs}
              totalDocsCount={totalDocsCount}
              onLoadMoreDocs={handleLoadMoreDocs}
            />
          )}

          {tab === 'graph' && (
            <GraphView
              status={status}
              folders={folders}
              focusDocId={selectedDocId}
              theme={theme}
              onOpenDoc={handleOpenDoc}
              notify={notify}
            />
          )}

          {tab === 'tasks' && (
            <TodosNotebooksView
              todos={todos}
              notebooks={notebooks}
              documents={docs}
              onOpenDoc={(id, pg = 1) => handleOpenDoc(id, pg, pg > 1 ? 'markdown' : 'overview')}
              onRefresh={() => refreshData('tasks')}
              notify={notify}
            />
          )}

          {tab === 'memory' && (
            <MemoryEventsView
              memories={memories}
              events={events}
              documents={docs}
              onOpenDoc={(id, pg = 1) => handleOpenDoc(id, pg, pg > 1 ? 'markdown' : 'overview')}
              onRefresh={() => refreshData('memory')}
              notify={notify}
            />
          )}

          {tab === 'system' && (
            <SystemMcpView
              status={status}
              vaultStatus={vaultStatus}
              initialSubTab={systemInitialSubTab}
              subTabNonce={systemSubTabNonce}
              hwRevision={hwRevision}
              activeJobs={activeJobs}
              restartBusy={restartBusy}
              shutdownBusy={shuttingDown || serverStopped}
              onTriggerRestart={handleRestartServer}
              onTriggerShutdown={handleShutdownServer}
              onOpenDoc={(id, pg = 1) => handleOpenDoc(id, pg, pg > 1 ? 'markdown' : 'overview')}
              onOpenRecoveryKey={() => setRecoveryModalOpen(true)}
              onRefresh={() => refreshData('system')}
              notify={notify}
            />
          )}
          </Suspense>
        </ViewErrorBoundary>
      </main>

      {/* Large Fullscreen Drag-and-Drop Overlay */}
      {draggingOver && !uploadModalOpen && (
        <div className="pointer-events-none fixed inset-0 z-40 flex items-center justify-center bg-slate-950/45 p-5 backdrop-blur-xs">
          <div
            className="flex h-full max-h-[520px] w-full max-w-3xl flex-col items-center justify-center rounded-2xl border-2 border-dashed px-8 py-10 text-center shadow-2xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--accent)' }}
          >
            <div
              className="mb-3 flex h-14 w-14 items-center justify-center rounded-2xl"
              style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              <Upload className="h-7 w-7" />
            </div>
            <div className="text-lg font-semibold">{t('dropOverlayTitle')}</div>
            <p className="mt-1 max-w-lg text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('dropOverlayDesc')}
            </p>
            <div className="mt-4 flex flex-wrap justify-center gap-1.5">
              {SUPPORTED_FORMAT_GROUPS.map((grp) => (
                <span
                  key={grp.labelKey}
                  className="rounded-md border px-2 py-1 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                >
                  <strong style={{ color: 'var(--text)' }}>{t(grp.labelKey)}:</strong> {grp.exts.join(', ')}
                </span>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* Upload Preview Manifest Modal */}
      {uploadModalOpen && (
        <ViewErrorBoundary resetKey={uploadModalOpen ? 'open' : 'closed'}>
          <Suspense fallback={null}>
            <UploadStageModal
              incomingBatch={incomingUploadBatch}
              folders={folders}
              supportedExtensions={supportedExtensions}
              defaultTopic={activeFolderPath}
              onClose={() => {
                setUploadModalOpen(false);
                setIncomingUploadBatch(null);
              }}
              onCompleted={async (_cnt, lastDocId) => {
                await refreshData('docs', true);
                if (lastDocId) {
                  setSelectedDocId(lastDocId);
                  setFocusPageNum(1);
                  setFocusBbox(null);
                  setDocInitialTab('overview');
                  setTab('docs');
                }
              }}
              notify={notify}
            />
          </Suspense>
        </ViewErrorBoundary>
      )}

      {/* Global Search Modal (Cmd/Ctrl+K) */}
      <GlobalSearchModal
        open={searchModalOpen}
        folders={folders}
        initialTopic={activeFolderPath}
        onClose={() => setSearchModalOpen(false)}
        onSelectHit={(docId, pageNum, bbox = null) =>
          handleOpenDoc(docId, pageNum, bbox ? 'preview' : pageNum > 1 ? 'markdown' : 'overview', bbox)
        }
      />

      {updateModalOpen && (
        <Suspense fallback={null}>
          <GitHubUpdateModal
            open={updateModalOpen}
            onClose={() => setUpdateModalOpen(false)}
            restartBusy={restartBusy}
            onTriggerRestart={handleRestartServer}
            onOpenUpgradePanel={() => {
              setUpdateModalOpen(false);
              setSystemInitialSubTab('diagnostics');
              setSystemSubTabNonce((n) => n + 1);
              setTab('system');
            }}
            notify={notify}
          />
        </Suspense>
      )}

      {recoveryModalOpen && (
        <Suspense fallback={null}>
          <RecoveryKeyModal
            open={recoveryModalOpen}
            backedUp={Boolean(vaultStatus?.recovery_key_backed_up)}
            onClose={() => setRecoveryModalOpen(false)}
            onAcknowledged={() => refreshData(tab, false)}
            notify={notify}
          />
        </Suspense>
      )}

      {briefModalOpen && (
        <Suspense fallback={null}>
          <DailyBriefModal
            open={briefModalOpen}
            onClose={() => setBriefModalOpen(false)}
            onOpenDoc={(docId, pg = 1, inner = pg > 1 ? 'markdown' : 'overview') => handleOpenDoc(docId, pg, inner, null)}
            onRefreshArchive={() => refreshData(tab, true)}
            notify={notify}
          />
        </Suspense>
      )}

      {compareModal && (
        <Suspense fallback={null}>
          <CompareDocumentsModal
            open={Boolean(compareModal)}
            documents={docs}
            initialOldDocId={compareModal.oldDocId}
            initialNewDocId={compareModal.newDocId}
            onClose={() => setCompareModal(null)}
            onSuperseded={async (_oldId, newId) => {
              await refreshData('docs', true);
              if (newId) {
                handleOpenDoc(newId, 1, 'overview', null);
              }
            }}
            notify={notify}
          />
        </Suspense>
      )}

      {/* Vault Unlock Prompt */}
      {vaultStatus?.vault_locked && (
        <VaultUnlockBanner
          encDbExists={vaultStatus.enc_db_exists}
          onUnlocked={() => refreshData(tab, true)}
          notify={notify}
        />
      )}

      {/* Safe Full Archive Rescan Confirmation Modal */}
      <Modal
        open={confirmFullRescanOpen}
        onClose={() => setConfirmFullRescanOpen(false)}
        title={t('upgradeConfirmAllTitle')}
      >
        <div className="space-y-3 p-4 text-xs">
          <p className="leading-relaxed" style={{ color: 'var(--text)' }}>
            {t('upgradeConfirmAllBody', {
              total: status?.upgrade_summary?.total_documents ?? status?.stats.documents ?? 0,
            })}
          </p>
          <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
            {t('upgradeBannerGuarantee')}
          </p>
          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setConfirmFullRescanOpen(false)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="button"
              disabled={upgradeBusy || Boolean(activeUpgradeJob)}
              onClick={() => {
                setConfirmFullRescanOpen(false);
                void handleStartArchiveUpgrade('all');
              }}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('upgradeConfirmAllSubmit')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Toast Notification */}
      {toast && (
        <div
          role={toast.kind === 'err' ? 'alert' : 'status'}
          className="fixed right-4 bottom-4 z-50 flex max-w-sm items-start gap-2 rounded-lg border px-4 py-2.5 text-xs font-medium shadow-lg"
          style={{
            background:
              toast.kind === 'err' ? 'var(--danger-bg)' : toast.kind === 'ok' ? 'var(--ok-bg)' : 'var(--surface)',
            color: toast.kind === 'err' ? 'var(--danger)' : toast.kind === 'ok' ? 'var(--ok)' : 'var(--text)',
            borderColor: 'var(--border)',
          }}
        >
          <span className="min-w-0 flex-1 break-words">{toast.msg}</span>
          {toast.action && (
            <button
              type="button"
              onClick={() => {
                const fn = toast.action?.onClick;
                if (toastTimerRef.current !== null) {
                  globalThis.clearTimeout(toastTimerRef.current);
                  toastTimerRef.current = null;
                }
                setToast(null);
                fn?.();
              }}
              className="shrink-0 rounded border px-2 py-0.5 text-[11px] font-semibold underline"
              style={{ borderColor: 'currentColor' }}
            >
              {toast.action.label}
            </button>
          )}
          <button
            type="button"
            aria-label={t('closeBtnAria')}
            onClick={() => {
              if (toastTimerRef.current !== null) {
                globalThis.clearTimeout(toastTimerRef.current);
                toastTimerRef.current = null;
              }
              setToast(null);
            }}
            className="shrink-0 rounded p-0.5 opacity-75 hover:opacity-100"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}
    </div>
  );
}

export default App;
