import { Component, type ErrorInfo, type ReactNode, useCallback, useEffect, useState } from 'react';
import {
  Brain,
  FileText,
  Lock,
  Moon,
  Network,
  Settings,
  Sun,
} from 'lucide-react';
import { apiGet } from './api';
import { DocumentsView } from './components/DocumentsView';
import { GraphView } from './components/GraphView';
import { MemoryEventsView } from './components/MemoryEventsView';
import { PrivateVaultView } from './components/PrivateVaultView';
import { SystemMcpView } from './components/SystemMcpView';
import type { DocumentSummary, EventItem, MemoryItem, StatusResponse } from './types';

type NavTab = 'docs' | 'graph' | 'memory' | 'private' | 'system';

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
  const [selectedDocId, setSelectedDocId] = useState<string | null>(null);
  const [focusPage, setFocusPage] = useState<number | null>(null);
  const [graphFocusDocId, setGraphFocusDocId] = useState<string | null>(null);
  const [connError, setConnError] = useState<string | null>(null);
  const [toast, setToast] = useState<{ msg: string; isErr: boolean } | null>(null);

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
      const [st, docs, mems, evs] = await Promise.all([
        apiGet<StatusResponse>('/api/status'),
        apiGet<DocumentSummary[]>('/api/documents'),
        apiGet<MemoryItem[]>('/api/memory'),
        apiGet<EventItem[]>('/api/events?include_past=true'),
      ]);
      setStatus(st);
      setDocuments(docs);
      setMemories(mems);
      setEvents(evs);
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
    { id: 'graph', label: 'Граф связей', icon: Network, count: status?.stats.relations },
    { id: 'memory', label: 'Память и события', icon: Brain, count: memories.length + events.length },
    { id: 'private', label: 'Личное', icon: Lock, count: privCount },
    { id: 'system', label: 'MCP и система', icon: Settings },
  ];

  return (
    <div className="min-h-screen flex flex-col md:flex-row" style={{ background: 'var(--bg)', color: 'var(--text)' }}>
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

        <div className="hidden md:block text-xs p-3 rounded-xl border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}>
          Поиск и глубокий анализ выполняет подключённый AI-агент по MCP.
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
        {tab === 'memory' && (
          <MemoryEventsView
            memories={memories}
            events={events}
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
