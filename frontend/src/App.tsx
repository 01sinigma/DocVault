import { Component, type ErrorInfo, type ReactNode, useCallback, useEffect, useState } from 'react';
import {
  Brain,
  CheckSquare,
  FileText,
  Lock,
  Moon,
  Network,
  Settings,
  Sun,
  Upload,
} from 'lucide-react';
import { apiGet, apiPost, apiUpload } from './api';
import { DocumentsView } from './components/DocumentsView';
import { GraphView } from './components/GraphView';
import { MemoryEventsView } from './components/MemoryEventsView';
import { PrivateVaultView } from './components/PrivateVaultView';
import { SystemMcpView } from './components/SystemMcpView';
import { TodosNotebooksView } from './components/TodosNotebooksView';
import type { DocumentSummary, EventItem, MemoryItem, NotebookItem, StatusResponse, TodoItem } from './types';

type NavTab = 'docs' | 'graph' | 'todos' | 'memory' | 'private' | 'system';

class TabErrorBoundary extends Component<{ children: ReactNode }, { err: string | null }> {
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { err: null };
  }
  static getDerivedStateFromError(error: Error) {
    return { err: error.message || String(error) };
  }
  componentDidCatch(_err: Error, _info: ErrorInfo) {}
  render() {
    if (this.state.err) {
      return (
        <div className="rounded-xl border p-6 space-y-3" style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)' }}>
          <div className="text-sm font-semibold" style={{ color: 'var(--danger)' }}>Ошибка отображения вкладки</div>
          <div className="text-xs font-mono" style={{ color: 'var(--text-muted)' }}>{this.state.err}</div>
          <button
            onClick={() => this.setState({ err: null })}
            className="px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
            style={{ background: 'var(--accent)' }}
          >
            Повторить
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

export function App() {
  const [tab, setTab] = useState<NavTab>('docs');
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    try {
      const saved = localStorage.getItem('docvault_theme');
      if (saved === 'light' || saved === 'dark') return saved;
    } catch {
      /* ignore */
    }
    return 'dark';
  });

  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [todos, setTodos] = useState<TodoItem[]>([]);
  const [notebooks, setNotebooks] = useState<NotebookItem[]>([]);
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [focusPage, setFocusPage] = useState<number | null>(null);
  const [graphFocusDocId, setGraphFocusDocId] = useState<string | null>(null);
  const [connError, setConnError] = useState<string | null>(null);
  const [toast, setToast] = useState<{ msg: string; isErr: boolean } | null>(null);
  const [globalDrag, setGlobalDrag] = useState(false);
  const [pasteText, setPasteText] = useState<string | null>(null);
  const [pasteTitle, setPasteTitle] = useState('');
  const [lastStateVersion, setLastStateVersion] = useState<string>('');

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    try {
      localStorage.setItem('docvault_theme', theme);
    } catch {
      /* ignore */
    }
  }, [theme]);

  const notify = useCallback((msg: string, isErr = false) => {
    setToast({ msg, isErr });
    window.setTimeout(() => setToast(null), 3500);
  }, []);

  const refreshAll = useCallback(async () => {
    try {
      const [st, docs, mems, evs, td, nbs] = await Promise.all([
        apiGet<StatusResponse>('/api/status'),
        apiGet<DocumentSummary[]>('/api/documents'),
        apiGet<MemoryItem[]>('/api/memory'),
        apiGet<EventItem[]>('/api/events?include_past=true'),
        apiGet<TodoItem[]>('/api/todos'),
        apiGet<NotebookItem[]>('/api/notebooks'),
      ]);
      setStatus(st);
      setDocuments(docs);
      setMemories(mems);
      setEvents(evs);
      setTodos(td);
      setNotebooks(nbs);
      if (st.stats.state_version) setLastStateVersion(st.stats.state_version);
      setConnError(null);
    } catch (err) {
      setConnError('Нет связи с сервером DocVault. Запустите ./start.sh и откройте http://127.0.0.1:8765');
      notify(String(err), true);
    }
  }, [notify]);

  useEffect(() => {
    refreshAll();
    const sp = new URLSearchParams(window.location.search);
    const docParam = sp.get('doc');
    const pageParam = sp.get('page');
    if (docParam) {
      setSelectedDocId(docParam);
      if (pageParam) setFocusPage(parseInt(pageParam, 10) || null);
      setTab('docs');
    }
  }, [refreshAll]);

  // Live-Sync polling every 4s while tab is visible
  useEffect(() => {
    const timer = window.setInterval(async () => {
      if (document.visibilityState !== 'visible') return;
      try {
        const st = await apiGet<StatusResponse>('/api/status');
        const nextVer = st.stats.state_version || '';
        if (lastStateVersion && nextVer && nextVer !== lastStateVersion) {
          await refreshAll();
          window.dispatchEvent(new CustomEvent('docvault:sync'));
        } else if (!lastStateVersion && nextVer) {
          setLastStateVersion(nextVer);
        }
      } catch {
        /* ignore background polling errors */
      }
    }, 4000);
    return () => window.clearInterval(timer);
  }, [lastStateVersion, refreshAll]);

  // Global Ctrl+V / Cmd+V paste handler for files, screenshots, or quick text
  useEffect(() => {
    const onPaste = async (e: ClipboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)) {
        return;
      }
      const cd = e.clipboardData;
      if (!cd) return;
      const files = Array.from(cd.files || []);
      if (files.length === 0 && cd.items) {
        for (const item of Array.from(cd.items)) {
          if (item.kind === 'file') {
            const f = item.getAsFile();
            if (f) files.push(f);
          }
        }
      }
      const priv = tab === 'private' ? 'local_only' : 'standard';
      if (files.length > 0) {
        e.preventDefault();
        try {
          let lastId = '';
          for (const f of files) {
            const stamped = f.name === 'image.png'
              ? new File([f], `clipboard_${Date.now()}.png`, { type: f.type || 'image/png' })
              : f;
            const res = await apiUpload(stamped, tab === 'private' ? 'Личное' : '', priv);
            if (res.doc_id) lastId = res.doc_id;
          }
          notify(`Вставлено из буфера: ${files.length} файл(ов)`);
          await refreshAll();
          if (lastId && tab !== 'private') {
            setSelectedDocId(lastId);
            setTab('docs');
          }
        } catch (err) {
          notify(String(err), true);
        }
        return;
      }
      const txt = cd.getData('text/plain')?.trim();
      if (txt) {
        e.preventDefault();
        setPasteText(txt);
        setPasteTitle(txt.split('\n')[0].slice(0, 60));
      }
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, [tab, refreshAll, notify]);

  async function savePastedAs(mode: 'todo' | 'notebook' | 'note') {
    if (!pasteText) return;
    const priv = tab === 'private' ? 'local_only' : 'standard';
    try {
      if (mode === 'todo') {
        await apiPost('/api/todos', {
          title: (pasteTitle || pasteText).slice(0, 140),
          notes: pasteText.length > 140 ? pasteText : '',
          privacy_level: priv,
        });
        notify('Сохранено как задача');
      } else if (mode === 'notebook') {
        await apiPost('/api/notebooks', {
          title: pasteTitle || 'Заметка из буфера',
          content: pasteText,
          privacy_level: priv,
        });
        notify('Сохранено в блокнот');
      } else {
        await apiPost('/api/notes/quick', {
          title: pasteTitle || 'Вставка из буфера',
          content: pasteText,
          topic: tab === 'private' ? 'Личное' : 'Заметки',
          privacy_level: priv,
        });
        notify('Сохранено как индексируемый документ');
      }
      setPasteText(null);
      setPasteTitle('');
      await refreshAll();
    } catch (err) {
      notify(String(err), true);
    }
  }

  function openDoc(docId: string) {
    setSelectedDocId(docId);
    setFocusPage(null);
    setTab('docs');
  }

  function focusInGraph(docId: string) {
    setGraphFocusDocId(docId);
    setTab('graph');
  }

  const privCount = documents.filter((d) => d.privacy_level === 'local_only').length;

  const navItems: Array<{ id: NavTab; label: string; icon: typeof FileText; count?: number }> = [
    { id: 'docs', label: 'Документы', icon: FileText, count: documents.length },
    { id: 'graph', label: 'Граф связей', icon: Network, count: status?.stats.unique_relations ?? status?.stats.relations },
    { id: 'todos', label: 'Задачи и блокноты', icon: CheckSquare, count: todos.filter((t) => !t.done).length },
    { id: 'memory', label: 'Память и события', icon: Brain, count: memories.length + events.length },
    { id: 'private', label: 'Личное', icon: Lock, count: privCount },
    { id: 'system', label: 'MCP и система', icon: Settings },
  ];

  async function handleWindowDrop(e: React.DragEvent) {
    e.preventDefault();
    setGlobalDrag(false);
    const files = Array.from(e.dataTransfer.files || []);
    if (!files.length) return;
    const priv = tab === 'private' ? 'local_only' : 'standard';
    try {
      let lastId = '';
      for (const f of files) {
        const res = await apiUpload(f, tab === 'private' ? 'Личное' : '', priv);
        if (res.doc_id) lastId = res.doc_id;
      }
      notify(`Загружено файлов: ${files.length}`);
      await refreshAll();
      if (lastId && tab !== 'private') setSelectedDocId(lastId);
    } catch (err) {
      notify(String(err), true);
    }
  }

  return (
    <div
      className="min-h-screen flex flex-col md:flex-row relative"
      style={{ background: 'var(--bg)', color: 'var(--text)' }}
      onDragOver={(e) => {
        if (e.dataTransfer.types.includes('Files')) {
          e.preventDefault();
          setGlobalDrag(true);
        }
      }}
      onDragLeave={(e) => {
        if (e.currentTarget === e.target) setGlobalDrag(false);
      }}
      onDrop={handleWindowDrop}
    >
      {/* Sidebar */}
      <aside
        className="w-full md:w-64 shrink-0 border-b md:border-b-0 md:border-r p-4 flex flex-col justify-between gap-4"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="space-y-5">
          <div className="flex items-center justify-between">
            <div>
              <div className="text-lg font-bold tracking-tight">DocVault</div>
              <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
                Архив документов и памяти
              </div>
            </div>
            <button
              onClick={() => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))}
              title="Переключить тему"
              className="p-2 rounded-lg border cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              {theme === 'dark' ? <Sun className="w-4 h-4" /> : <Moon className="w-4 h-4" />}
            </button>
          </div>

          <nav className="flex md:flex-col gap-1 overflow-x-auto">
            {navItems.map((item) => {
              const Icon = item.icon;
              const active = tab === item.id;
              return (
                <button
                  key={item.id}
                  onClick={() => setTab(item.id)}
                  className="flex items-center justify-between gap-2 px-3 py-2 rounded-lg text-sm font-medium whitespace-nowrap cursor-pointer transition-colors"
                  style={{
                    background: active ? 'var(--accent)' : 'transparent',
                    color: active ? '#ffffff' : 'var(--text)',
                  }}
                >
                  <span className="inline-flex items-center gap-2">
                    <Icon className="w-4 h-4 shrink-0" />
                    {item.label}
                  </span>
                  {item.count !== undefined && (
                    <span
                      className="text-xs px-1.5 py-0.5 rounded-full"
                      style={{
                        background: active ? 'rgba(255,255,255,0.2)' : 'var(--surface-alt)',
                        color: active ? '#ffffff' : 'var(--text-muted)',
                      }}
                    >
                      {item.count}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        <div className="hidden md:block text-xs p-3 rounded-xl border space-y-1.5" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}>
          <div>Поиск и глубокий анализ выполняет подключённый AI-агент по MCP.</div>
          <div>Быстрая загрузка: перетащите файл в окно или нажмите <code>Ctrl/Cmd+V</code>.</div>
        </div>
      </aside>

      {/* Main Content */}
      <main className="flex-1 min-w-0 p-4 md:p-6 overflow-y-auto space-y-4">
        {connError && (
          <div className="rounded-xl border p-3.5 flex flex-wrap items-center justify-between gap-2 text-sm" style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)' }}>
            <span style={{ color: 'var(--danger)' }}>{connError}</span>
            <button
              onClick={refreshAll}
              className="px-3 py-1 rounded-lg text-xs font-medium text-white cursor-pointer"
              style={{ background: 'var(--accent)' }}
            >
              Повторить
            </button>
          </div>
        )}
        <TabErrorBoundary key={tab}>
        {tab === 'docs' && (
          <DocumentsView
            status={status}
            documents={documents}
            selectedDocId={selectedDocId}
            focusPage={focusPage}
            onSelectDoc={(id) => {
              setSelectedDocId(id);
              setFocusPage(null);
            }}
            onFocusInGraph={focusInGraph}
            onRefreshAll={refreshAll}
            notify={notify}
          />
        )}
        {tab === 'graph' && (
          <GraphView
            status={status}
            focusDocId={graphFocusDocId}
            theme={theme}
            onOpenDoc={openDoc}
            notify={notify}
          />
        )}
        {tab === 'todos' && (
          <TodosNotebooksView
            todos={todos}
            notebooks={notebooks}
            documents={documents}
            onOpenDoc={openDoc}
            onRefresh={refreshAll}
            notify={notify}
          />
        )}
        {tab === 'memory' && (
          <MemoryEventsView
            memories={memories}
            events={events}
            documents={documents}
            onOpenDoc={openDoc}
            onRefresh={refreshAll}
            notify={notify}
          />
        )}
        {tab === 'private' && (
          <PrivateVaultView
            documents={documents}
            memories={memories}
            events={events}
            todos={todos}
            notebooks={notebooks}
            onOpenDoc={openDoc}
            onRefresh={refreshAll}
            notify={notify}
          />
        )}
        {tab === 'system' && (
          <SystemMcpView status={status} onRefresh={refreshAll} notify={notify} />
        )}
        </TabErrorBoundary>
      </main>

      {globalDrag && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-6 pointer-events-none"
          style={{ background: 'rgba(15, 23, 42, 0.72)' }}
        >
          <div
            className="rounded-2xl border-2 border-dashed px-8 py-6 text-center space-y-2"
            style={{ background: 'var(--surface)', borderColor: 'var(--accent)' }}
          >
            <Upload className="w-8 h-8 mx-auto" style={{ color: 'var(--accent)' }} />
            <div className="text-base font-semibold">Отпустите файлы для загрузки в DocVault</div>
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {tab === 'private' ? 'Будет сохранено с уровнем local_only' : 'PDF, сканы, Word, Excel, ODT, EML, ZIP'}
            </div>
          </div>
        </div>
      )}

      {pasteText !== null && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4" style={{ background: 'rgba(15, 23, 42, 0.65)' }}>
          <div className="w-full max-w-md rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <h3 className="text-sm font-semibold">Быстрая вставка из буфера обмена</h3>
            <input
              type="text"
              value={pasteTitle}
              onChange={(e) => setPasteTitle(e.target.value)}
              placeholder="Заголовок..."
              className="w-full rounded-lg border px-3 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <textarea
              rows={4}
              value={pasteText}
              onChange={(e) => setPasteText(e.target.value)}
              className="w-full rounded-lg border p-2.5 text-xs"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <div className="flex flex-wrap gap-2">
              <button onClick={() => savePastedAs('todo')} className="px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer" style={{ background: 'var(--accent)' }}>
                В задачи
              </button>
              <button onClick={() => savePastedAs('notebook')} className="px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                В блокнот
              </button>
              <button onClick={() => savePastedAs('note')} className="px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                Как документ .md
              </button>
              <button onClick={() => setPasteText(null)} className="ml-auto px-3 py-1.5 text-xs cursor-pointer" style={{ color: 'var(--text-muted)' }}>
                Отмена
              </button>
            </div>
          </div>
        </div>
      )}

      {toast && (
        <div
          className="fixed bottom-4 right-4 px-4 py-2.5 rounded-xl border text-sm font-medium shadow-lg z-50"
          style={{
            background: toast.isErr ? 'var(--danger-bg)' : 'var(--surface)',
            borderColor: toast.isErr ? 'var(--danger)' : 'var(--border)',
            color: toast.isErr ? 'var(--danger)' : 'var(--text)',
          }}
        >
          {toast.msg}
        </div>
      )}
    </div>
  );
}

export default App;
