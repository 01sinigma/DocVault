import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Brain,
  CheckSquare,
  FileText,
  FolderSync,
  Globe,
  Moon,
  Network,
  Server,
  Sun,
  Upload,
} from 'lucide-react';
import { apiGet, apiPost, VaultLockedError } from './api';
import { GraphView } from './components/GraphView';
import { DocumentsView } from './components/DocumentsView';
import { MemoryEventsView } from './components/MemoryEventsView';
import { SystemMcpView } from './components/SystemMcpView';
import { TodosNotebooksView } from './components/TodosNotebooksView';
import { UploadStageModal } from './components/UploadStageModal';
import { VaultUnlockBanner } from './components/VaultUnlockBanner';
import { LOCALE_OPTIONS, normalizeLocaleCode, useI18n, type LocaleCode } from './i18n';
import {
  collectDataTransferFiles,
  DEFAULT_SUPPORTED_EXTENSIONS,
  SUPPORTED_FORMAT_GROUPS,
  type RawUploadItem,
} from './utils/upload';
import type {
  DocInnerTab,
  DocItem,
  EventItem,
  FolderNode,
  MemoryItem,
  NotebookItem,
  QuarantineItem,
  StatusInfo,
  TabId,
  TagDefinition,
  TodoItem,
  VaultStatus,
} from './types';

export function App() {
  const { locale, setLocale, t } = useI18n();
  const [tab, setTab] = useState<TabId>('docs');
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem('docvault_theme');
    return saved === 'dark' ? 'dark' : 'light';
  });

  const [vaultStatus, setVaultStatus] = useState<VaultStatus | null>(null);
  const [status, setStatus] = useState<StatusInfo | null>(null);
  const [folders, setFolders] = useState<FolderNode[]>([]);
  const [docs, setDocs] = useState<DocItem[]>([]);
  const [tagDefs, setTagDefs] = useState<TagDefinition[]>([]);
  const [quarantine, setQuarantine] = useState<QuarantineItem[]>([]);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [todos, setTodos] = useState<TodoItem[]>([]);
  const [notebooks, setNotebooks] = useState<NotebookItem[]>([]);

  const [selectedDocId, setSelectedDocId] = useState<string>('');
  const [focusPageNum, setFocusPageNum] = useState<number>(1);
  const [docInitialTab, setDocInitialTab] = useState<DocInnerTab>('overview');
  const [activeFolderPath, setActiveFolderPath] = useState<string>('');

  const [uploadModalOpen, setUploadModalOpen] = useState(false);
  const [incomingUploadBatch, setIncomingUploadBatch] = useState<{ id: number; items: RawUploadItem[] } | null>(null);
  const uploadBatchIdRef = useRef(0);

  const [draggingOver, setDraggingOver] = useState(false);
  const dragDepthRef = useRef(0);
  const [scanBusy, setScanBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: 'info' | 'ok' | 'err' } | null>(null);

  const supportedExtensions = useMemo(
    () => (status?.supported_extensions && status.supported_extensions.length > 0 ? status.supported_extensions : DEFAULT_SUPPORTED_EXTENSIONS),
    [status?.supported_extensions],
  );

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('docvault_theme', theme);
  }, [theme]);

  const notify = useCallback((msg: string, kind: 'info' | 'ok' | 'err' = 'info') => {
    setToast({ msg, kind });
    window.setTimeout(() => setToast((cur) => (cur?.msg === msg ? null : cur)), 4200);
  }, []);

  const openUploadWithItems = useCallback((rawItems: RawUploadItem[] = []) => {
    uploadBatchIdRef.current += 1;
    setIncomingUploadBatch({ id: uploadBatchIdRef.current, items: rawItems });
    setUploadModalOpen(true);
  }, []);

  const refreshData = useCallback(async (targetTab: TabId = tab) => {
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

      if (!localStorage.getItem('docvault_lang') && st.ui_language && st.ui_language !== 'auto') {
        const srvNorm = normalizeLocaleCode(st.ui_language);
        if (srvNorm && srvNorm !== locale) {
          setLocale(srvNorm, false);
        }
      }

      if (targetTab === 'docs') {
        const [dList, tDefs, qList] = await Promise.all([
          apiGet<DocItem[]>('/api/documents?limit=500'),
          apiGet<TagDefinition[]>('/api/tag-definitions'),
          apiGet<QuarantineItem[]>('/api/quarantine'),
        ]);
        setDocs(dList);
        setTagDefs(tDefs);
        setQuarantine(qList);
      } else if (targetTab === 'tasks') {
        const [tdList, nbList, dList] = await Promise.all([
          apiGet<TodoItem[]>('/api/todos'),
          apiGet<NotebookItem[]>('/api/notebooks'),
          docs.length > 0 ? Promise.resolve(docs) : apiGet<DocItem[]>('/api/documents?limit=500'),
        ]);
        setTodos(tdList);
        setNotebooks(nbList);
        setDocs(dList);
      } else if (targetTab === 'memory') {
        const [mList, eList, dList] = await Promise.all([
          apiGet<MemoryItem[]>('/api/memory'),
          apiGet<EventItem[]>('/api/events?include_past=true'),
          docs.length > 0 ? Promise.resolve(docs) : apiGet<DocItem[]>('/api/documents?limit=500'),
        ]);
        setMemories(mList);
        setEvents(eList);
        setDocs(dList);
      }
    } catch (err) {
      if (err instanceof VaultLockedError) {
        setVaultStatus((prev) => (prev ? { ...prev, vault_locked: true } : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true }));
        return;
      }
      notify(t('refreshError', { error: err instanceof Error ? err.message : String(err) }), 'err');
    }
  }, [tab, docs.length, locale, setLocale, notify, t]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const docParam = params.get('doc') || '';
    const pageParam = Number(params.get('page') || '1');
    if (docParam) {
      setSelectedDocId(docParam);
      if (!Number.isNaN(pageParam) && pageParam > 0) {
        setFocusPageNum(pageParam);
        if (pageParam > 1) setDocInitialTab('markdown');
      }
      setTab('docs');
    }
    void refreshData('docs');
  }, []);

  useEffect(() => {
    void refreshData(tab);
  }, [tab]);

  useEffect(() => {
    const onLocked = () => {
      setVaultStatus((prev) => (prev ? { ...prev, vault_locked: true } : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true }));
    };
    window.addEventListener('docvault:locked', onLocked);
    return () => window.removeEventListener('docvault:locked', onLocked);
  }, []);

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

  async function handleScanInbox() {
    if (scanBusy) return;
    setScanBusy(true);
    try {
      const res = await apiPost<{ processed: number }>('/api/inbox/scan');
      notify(t('inboxScannedNotify', { count: res.processed }), 'ok');
      await refreshData(tab);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanBusy(false);
    }
  }

  function handleOpenDoc(docId: string, page = 1, targetInnerTab: DocInnerTab = page > 1 ? 'markdown' : 'overview') {
    setSelectedDocId(docId);
    setFocusPageNum(page);
    setDocInitialTab(targetInnerTab);
    setTab('docs');
  }

  function handleLocaleChange(next: LocaleCode) {
    setLocale(next, true);
    window.setTimeout(() => {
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
        <div className="mx-auto flex max-w-[1480px] flex-wrap items-center justify-between gap-2.5">
          <div className="flex items-center gap-2.5">
            <div
              className="flex h-8 w-8 items-center justify-center rounded-lg text-xs font-bold text-white"
              style={{ background: 'var(--accent)' }}
            >
              DV
            </div>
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
              </div>
              <div className="hidden text-[11px] sm:block" style={{ color: 'var(--text-muted)' }}>
                {status?.stats?.needs_review ? t('queueAiPrefix', { count: status.stats.needs_review }) : ''}
                {t('headerHint')}
              </div>
            </div>
          </div>

          {/* 5 Tabs */}
          <nav className="flex flex-wrap items-center gap-1" aria-label={t('mainNavAria')}>
            {tabs.map((tb) => {
              const Icon = tb.icon;
              const active = tab === tb.id;
              return (
                <button
                  key={tb.id}
                  type="button"
                  onClick={() => setTab(tb.id)}
                  className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    color: active ? 'var(--accent)' : 'var(--text-muted)',
                  }}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{tb.label}</span>
                </button>
              );
            })}
          </nav>

          {/* Actions + 10-Language Switcher + Theme */}
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => openUploadWithItems([])}
              className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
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
              title={t('inboxBtnTitle')}
            >
              <FolderSync className="h-3.5 w-3.5" />
              <span className="hidden md:inline">INBOX</span>
              {(status?.pending_inbox_files || 0) > 0 && (
                <span className="rounded-full px-1.5 text-[10px] font-bold text-white" style={{ background: 'var(--warn)' }}>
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

      {/* Main Content */}
      <main className="mx-auto w-full max-w-[1480px] flex-1 px-3 py-4 sm:px-5">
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
            initialInnerTab={docInitialTab}
            activeFolderPath={activeFolderPath}
            onSelectFolder={setActiveFolderPath}
            onSelectDoc={(id, pg = 1) => {
              setSelectedDocId(id);
              setFocusPageNum(pg);
              setDocInitialTab(pg > 1 ? 'markdown' : 'overview');
            }}
            onOpenUpload={(initial = []) => openUploadWithItems(initial)}
            onRefresh={() => refreshData('docs')}
            notify={notify}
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
            onRefresh={() => refreshData('system')}
            notify={notify}
          />
        )}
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
            await refreshData('docs');
            if (lastDocId) {
              setSelectedDocId(lastDocId);
              setFocusPageNum(1);
              setDocInitialTab('overview');
              setTab('docs');
            }
          }}
          notify={notify}
        />
      )}

      {/* Vault Unlock Prompt */}
      {vaultStatus?.vault_locked && (
        <VaultUnlockBanner
          onUnlocked={() => refreshData(tab)}
          notify={notify}
        />
      )}

      {/* Toast Notification */}
      {toast && (
        <div
          role="status"
          className="fixed right-4 bottom-4 z-50 max-w-sm rounded-lg border px-4 py-2.5 text-xs font-medium shadow-lg"
          style={{
            background:
              toast.kind === 'err' ? 'var(--danger-bg)' : toast.kind === 'ok' ? 'var(--ok-bg)' : 'var(--surface)',
            color: toast.kind === 'err' ? 'var(--danger)' : toast.kind === 'ok' ? 'var(--ok)' : 'var(--text)',
            borderColor: 'var(--border)',
          }}
        >
          {toast.msg}
        </div>
      )}
    </div>
  );
}

export default App;
