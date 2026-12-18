import { useEffect, useState } from 'react';
import { CheckCircle2, Copy, Database, Download, FolderGit2, Shield, Terminal } from 'lucide-react';
import { apiGet, apiPost } from '../api';
import type { HistoryItem, StatusResponse } from '../types';

interface ConnectInfo {
  root_dir: string;
  enforce_local_only_in_mcp: boolean;
  allow_offline_mcp_override: boolean;
  antigravity_json: string;
  cursor_json: string;
  offline_local_json: string;
  agent_prompt: string;
}

interface DoctorReport {
  ok: boolean;
  ocria_nano_ok: boolean;
  embedder_dim: number;
  reranker_ok?: boolean;
  db_integrity?: { ok: boolean; documents: number; fk_violations: number };
  errors: string[];
  warnings: string[];
}

interface Props {
  status: StatusResponse | null;
  onRefresh: () => Promise<void>;
  notify: (msg: string, isErr?: boolean) => void;
}

export function SystemMcpView({ status, onRefresh, notify }: Props) {
  const [connectInfo, setConnectInfo] = useState<ConnectInfo | null>(null);
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);

  async function loadAll() {
    try {
      const [ci, doc, hist] = await Promise.all([
        apiGet<ConnectInfo>('/api/connect-info'),
        apiGet<DoctorReport>('/api/doctor'),
        apiGet<HistoryItem[]>('/api/history'),
      ]);
      setConnectInfo(ci);
      setDoctor(doc);
      setHistory(hist);
    } catch (err) {
      notify(String(err), true);
    }
  }

  useEffect(() => {
    loadAll();
  }, []);

  function copyText(txt: string, label: string) {
    navigator.clipboard.writeText(txt).then(() => notify(`Скопировано: ${label}`));
  }

  async function registerClient(client: 'antigravity' | 'cursor' | 'claude-desktop') {
    try {
      await apiPost('/api/connect-register', { client });
      notify(`MCP зарегистрирован для ${client}`);
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function exportObsidian() {
    try {
      const res = await apiPost<{ documents_exported: number }>('/api/export/obsidian');
      notify(`Obsidian граф экспортирован (документов: ${res.documents_exported})`);
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function runBackup() {
    try {
      await apiPost('/api/backup');
      notify('Бэкап SQLite создан');
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function toggleMcpPrivacy() {
    if (!connectInfo) return;
    try {
      await apiPost('/api/security/mcp-privacy', {
        enforce_local_only_in_mcp: !connectInfo.enforce_local_only_in_mcp,
        allow_offline_mcp_override: connectInfo.allow_offline_mcp_override,
      });
      await loadAll();
      await onRefresh();
      notify('Политика MCP-приватности обновлена');
    } catch (err) {
      notify(String(err), true);
    }
  }

  return (
    <div className="space-y-4">
      {/* Top Status & Quick Actions */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <section className="rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="flex items-center justify-between">
            <h2 className="text-base font-semibold inline-flex items-center gap-2">
              <Database className="w-4 h-4" />
              Состояние системы
            </h2>
            {doctor && (
              <span
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium"
                style={{
                  background: doctor.ok ? 'var(--ok-bg)' : 'var(--danger-bg)',
                  color: doctor.ok ? 'var(--ok)' : 'var(--danger)',
                }}
              >
                <CheckCircle2 className="w-3.5 h-3.5" />
                {doctor.ok ? 'Исправно' : 'Есть ошибки'}
              </span>
            )}
          </div>

          <div className="grid grid-cols-2 gap-2 text-xs">
            <div className="p-2.5 rounded-lg border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
              <div style={{ color: 'var(--text-muted)' }}>Документы / Страницы</div>
              <div className="text-sm font-semibold mt-0.5">{status?.stats.documents ?? 0} / {status?.stats.pages ?? 0}</div>
            </div>
            <div className="p-2.5 rounded-lg border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
              <div style={{ color: 'var(--text-muted)' }}>OCR + Эмбеддер + Reranker</div>
              <div className="text-sm font-semibold mt-0.5">
                {doctor?.ocria_nano_ok ? 'OCR OK' : 'OCR —'} · {doctor?.embedder_dim || 0}d · {doctor?.reranker_ok ? 'Rerank OK' : 'Rerank —'}
              </div>
            </div>
          </div>

          <div className="flex flex-wrap gap-2 pt-1">
            <button
              onClick={exportObsidian}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
              style={{ background: 'var(--accent)' }}
            >
              <FolderGit2 className="w-3.5 h-3.5" />
              Экспорт Obsidian
            </button>
            <button
              onClick={runBackup}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              Бэкап БД
            </button>
            <a
              href="/api/export/registry.csv"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <Download className="w-3.5 h-3.5" />
              Реестр CSV
            </a>
            <a
              href="/api/export/registry.xlsx"
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <Download className="w-3.5 h-3.5" />
              Реестр XLSX
            </a>
          </div>
        </section>

        <section className="rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h2 className="text-base font-semibold inline-flex items-center gap-2">
            <Shield className="w-4 h-4" />
            Приватность и регистрация MCP
          </h2>
          <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
            Проектные конфиги (<code>.mcp.json</code>) автоматически скрывают <code>local_only</code> от облачных моделей.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              onClick={toggleMcpPrivacy}
              className="px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              Изоляция local_only: {connectInfo?.enforce_local_only_in_mcp ? 'ВКЛ' : 'ВЫКЛ'}
            </button>
            <button
              onClick={() => registerClient('antigravity')}
              className="px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              Прописать Antigravity
            </button>
            <button
              onClick={() => registerClient('cursor')}
              className="px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              Прописать Cursor
            </button>
          </div>
        </section>
      </div>

      {/* MCP Config Snippets */}
      {connectInfo && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section className="rounded-xl border p-4 space-y-2" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-semibold inline-flex items-center gap-1.5 min-w-0">
                <Terminal className="w-4 h-4 shrink-0" />
                <span className="truncate">Cloud-safe MCP (<code>.mcp.json</code>)</span>
              </span>
              <button
                onClick={() => copyText(connectInfo.antigravity_json, 'Cloud-safe JSON')}
                className="inline-flex items-center gap-1 text-xs cursor-pointer shrink-0"
                style={{ color: 'var(--accent)' }}
              >
                <Copy className="w-3.5 h-3.5" />
                Копировать
              </button>
            </div>
            <pre className="p-3 rounded-lg border text-xs overflow-x-auto" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
              {connectInfo.antigravity_json}
            </pre>
          </section>

          <section className="rounded-xl border p-4 space-y-2" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-semibold inline-flex items-center gap-1.5 min-w-0">
                <Terminal className="w-4 h-4 shrink-0" />
                <span className="truncate">Оффлайн-MCP (<code>--allow-local-only</code>)</span>
              </span>
              <button
                onClick={() => copyText(connectInfo.offline_local_json, 'Offline MCP JSON')}
                className="inline-flex items-center gap-1 text-xs cursor-pointer shrink-0"
                style={{ color: 'var(--accent)' }}
              >
                <Copy className="w-3.5 h-3.5" />
                Копировать
              </button>
            </div>
            <pre className="p-3 rounded-lg border text-xs overflow-x-auto" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
              {connectInfo.offline_local_json}
            </pre>
          </section>
        </div>
      )}

      {/* Recent Audit History */}
      <section className="rounded-xl border p-4 space-y-2.5" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <h3 className="text-sm font-semibold">Журнал действий ({history.length})</h3>
        <div className="space-y-1.5 max-h-[260px] overflow-y-auto text-xs">
          {history.slice(0, 30).map((h) => (
            <div key={h.id} className="flex flex-wrap items-center justify-between gap-2 py-1.5 border-b last:border-b-0" style={{ borderColor: 'var(--border)' }}>
              <div>
                <span className="font-medium">{h.event_type}</span>
                {h.actor && <span className="ml-2" style={{ color: 'var(--text-muted)' }}>({h.actor})</span>}
              </div>
              <span style={{ color: 'var(--text-muted)' }}>{h.created_at}</span>
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
