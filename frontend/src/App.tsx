import { useCallback, useEffect, useRef, useState } from 'react';
import {
  Brain,
  CheckSquare,
  FileText,
  FolderSync,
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
import type {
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

async function traverseEntry(entry: FileSystemEntry, prefix = ''): Promise<Array<{ file: File; relativePath: string }>> {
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
    const out: Array<{ file: File; relativePath: string }> = [];
    for (const child of entries) {
      out.push(...(await traverseEntry(child, nextPrefix)));
    }
    return out;
  }
  return [];
}

async function collectDataTransferFiles(dt: DataTransfer): Promise<Array<{ file: File; relativePath: string }>> {
  const items = Array.from(dt.items || []);
  const entries = items
    .map((it) => (typeof it.webkitGetAsEntry === 'function' ? it.webkitGetAsEntry() : null))
    .filter((e): e is FileSystemEntry => e !== null);

  if (entries.length > 0) {
    const out: Array<{ file: File; relativePath: string }> = [];
    for (const entry of entries) {
      out.push(...(await traverseEntry(entry, '')));
    }
    return out;
  }
  return Array.from(dt.files || []).map((file) => ({ file, relativePath: file.name }));
}

export function App() {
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
  const [activeFolderPath, setActiveFolderPath] = useState<string>('');

  const [stagedUpload, setStagedUpload] = useState<Array<{ file: File; relativePath: string }> | null>(null);
  const [draggingOver, setDraggingOver] = useState(false);
  const dragDepthRef = useRef(0);
  const [scanBusy, setScanBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: 'info' | 'ok' | 'err' } | null>(null);

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('docvault_theme', theme);
  }, [theme]);

  const notify = useCallback((msg: string, kind: 'info' | 'ok' | 'err' = 'info') => {
    setToast({ msg, kind });
    window.setTimeout(() => setToast((cur) => (cur?.msg === msg ? null : cur)), 4200);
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
      notify(`Ошибка обновления: ${err instanceof Error ? err.message : String(err)}`, 'err');
    }
  }, [tab, docs.length, notify]);

  // Initial load + deep-link parser (?doc=<id>&page=<N>)
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const docParam = params.get('doc') || '';
    const pageParam = Number(params.get('page') || '1');
    if (docParam) {
      setSelectedDocId(docParam);
      if (!Number.isNaN(pageParam) && pageParam > 0) setFocusPageNum(pageParam);
      setTab('docs');
    }
    void refreshData(docParam ? 'docs' : 'docs');
  }, []);

  // Re-fetch active tab lazily on tab switch
  useEffect(() => {
    void refreshData(tab);
  }, [tab]);

  // Listen to 423 VaultLocked events globally
  useEffect(() => {
    const onLocked = () => {
      setVaultStatus((prev) => (prev ? { ...prev, vault_locked: true } : { encrypt_vault: true, vault_locked: true, key_source: 'locked', has_key_in_memory: false, enc_db_exists: true }));
    };
    window.addEventListener('docvault:locked', onLocked);
    return () => window.removeEventListener('docvault:locked', onLocked);
  }, []);

  // Global clipboard Ctrl+V / Cmd+V handler -> opens UploadStageModal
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
      setStagedUpload(staged);
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, []);

  async function handleScanInbox() {
    if (scanBusy) return;
    setScanBusy(true);
    try {
      const res = await apiPost<{ processed: number }>('/api/inbox/scan');
      notify(`Разобрано файлов из INBOX: ${res.processed}`, 'ok');
      await refreshData(tab);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanBusy(false);
    }
  }

  function handleOpenDoc(docId: string, page = 1) {
    setSelectedDocId(docId);
    setFocusPageNum(page);
    setTab('docs');
  }

  const tabs: Array<{ id: TabId; label: string; icon: typeof FileText }> = [
    { id: 'docs', label: 'Документы', icon: FileText },
    { id: 'graph', label: 'Граф связей', icon: Network },
    { id: 'tasks', label: 'Задачи и блокноты', icon: CheckSquare },
    { id: 'memory', label: 'Память и события', icon: Brain },
    { id: 'system', label: 'MCP и система', icon: Server },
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
          if (collected.length > 0) setStagedUpload(collected);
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
                    {status.stats.documents} док.
                  </span>
                )}
              </div>
              <div className="hidden text-[11px] sm:block" style={{ color: 'var(--text-muted)' }}>
                {status?.stats?.needs_review ? `${status.stats.needs_review} в очереди AI · ` : ''}
                Двойной клик — открыть файл на ПК
              </div>
            </div>
          </div>

          {/* 5 Tabs */}
          <nav className="flex flex-wrap items-center gap-1" aria-label="Основные разделы">
            {tabs.map((t) => {
              const Icon = t.icon;
              const active = tab === t.id;
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => setTab(t.id)}
                  className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-colors"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    color: active ? 'var(--accent)' : 'var(--text-muted)',
                  }}
                >
                  <Icon className="h-3.5 w-3.5" />
                  <span>{t.label}</span>
                </button>
              );
            })}
          </nav>

          {/* Actions */}
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => setStagedUpload([])}
              className="inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
              title="Загрузить файлы (также работает Drag & Drop и Ctrl+V)"
            >
              <Upload className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">Загрузить</span>
            </button>

            <button
              type="button"
              disabled={scanBusy}
              onClick={() => void handleScanInbox()}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium disabled:opacity-50"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              title="Сканировать INBOX_DROP_HERE/ и data/inbox/"
            >
              <FolderSync className="h-3.5 w-3.5" />
              <span className="hidden md:inline">INBOX</span>
              {(status?.pending_inbox_files || 0) > 0 && (
                <span className="rounded-full px-1.5 text-[10px] font-bold text-white" style={{ background: 'var(--warn)' }}>
                  {status?.pending_inbox_files}
                </span>
              )}
            </button>

            <button
              type="button"
              onClick={() => setTheme((prev) => (prev === 'light' ? 'dark' : 'light'))}
              className="rounded-lg border p-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
              aria-label="Переключить тему"
              title="Светлая / Тёмная тема"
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
            selectedDocId={selectedDocId}
            focusPageNum={focusPageNum}
            activeFolderPath={activeFolderPath}
            onSelectFolder={setActiveFolderPath}
            onSelectDoc={(id, pg = 1) => {
              setSelectedDocId(id);
              setFocusPageNum(pg);
            }}
            onOpenUpload={(initial = []) => setStagedUpload(initial)}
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
            onOpenDoc={handleOpenDoc}
            onRefresh={() => refreshData('tasks')}
            notify={notify}
          />
        )}

        {tab === 'memory' && (
          <MemoryEventsView
            memories={memories}
            events={events}
            documents={docs}
            onOpenDoc={handleOpenDoc}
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

      {/* Fullscreen Drag-and-Drop Overlay */}
      {draggingOver && (
        <div className="pointer-events-none fixed inset-0 z-40 flex items-center justify-center bg-blue-950/35 backdrop-blur-xs">
          <div
            className="rounded-2xl border-2 border-dashed px-8 py-6 text-center shadow-2xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--accent)' }}
          >
            <Upload className="mx-auto mb-2 h-8 w-8" style={{ color: 'var(--accent)' }} />
            <div className="text-base font-semibold">Отпустите файлы или папки</div>
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              Откроется окно предпросмотра с выбором папки и проверкой дубликатов
            </div>
          </div>
        </div>
      )}

      {/* Upload Preview Modal (DnD / Ctrl+V / Button) */}
      {stagedUpload !== null && (
        <UploadStageModal
          initialItems={stagedUpload}
          folders={folders}
          defaultTopic={activeFolderPath}
          onClose={() => setStagedUpload(null)}
          onCompleted={async (_cnt, lastDocId) => {
            await refreshData('docs');
            if (lastDocId) {
              setSelectedDocId(lastDocId);
              setTab('docs');
            }
          }}
          notify={notify}
        />
      )}

      {/* Vault Unlock Prompt when locked */}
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
