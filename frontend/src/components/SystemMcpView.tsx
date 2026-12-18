import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  ArchiveRestore,
  CheckCircle2,
  Copy,
  DatabaseBackup,
  Download,
  Lock,
  RefreshCw,
  Shield,
  Wrench,
} from 'lucide-react';
import { apiGet, apiPost } from '../api';
import type { BackupItem, ConnectInfo, StatusInfo, SystemUpdateInfo, VaultStatus } from '../types';

interface DoctorReport {
  ok: boolean;
  platform?: string;
  machine?: string;
  python_bin: string;
  ocria_nano_ok: boolean;
  ocria_runtime_arch_ok?: boolean;
  embedder_dim: number;
  reranker_ok?: boolean;
  vault_encrypted?: boolean;
  cloud_sync_warning?: string;
  global_mcp_registered: boolean;
  mcp_clients: Record<string, { detected: boolean; registered: boolean; config_path: string }>;
  latest_backup: string | null;
  missing: string[];
  recommendations: string[];
}

interface Props {
  status: StatusInfo | null;
  vaultStatus: VaultStatus | null;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

const CLIENT_LABELS: Record<string, string> = {
  antigravity: 'Antigravity',
  cursor: 'Cursor',
  windsurf: 'Windsurf',
  codex: 'Codex CLI',
  'claude-desktop': 'Claude Desktop',
  'claude-code': 'Claude Code',
};

export function SystemMcpView({ status, vaultStatus, onRefresh, notify }: Props) {
  const [connectInfo, setConnectInfo] = useState<ConnectInfo | null>(null);
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [updateInfo, setUpdateInfo] = useState<SystemUpdateInfo | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  async function loadAll() {
    try {
      const [ci, dr, bk, up, lg] = await Promise.all([
        apiGet<ConnectInfo>('/api/connect-info'),
        apiGet<DoctorReport>('/api/doctor'),
        apiGet<BackupItem[]>('/api/backups'),
        apiGet<SystemUpdateInfo>('/api/system/update-check?fetch=0'),
        apiGet<{ lines: string[] }>('/api/logs?file=harness.log&limit=80'),
      ]);
      setConnectInfo(ci);
      setDoctor(dr);
      setBackups(bk);
      setUpdateInfo(up);
      setLogs(lg.lines || []);
    } catch {
      // Handled by global 423 or silent partial load
    }
  }

  useEffect(() => {
    void loadAll();
  }, []);

  async function copyText(label: string, text: string) {
    await navigator.clipboard.writeText(text);
    notify(`${label} скопировано`, 'ok');
  }

  async function handleAction(fn: () => Promise<unknown>, okMsg: string) {
    setBusy(true);
    try {
      await fn();
      notify(okMsg, 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      {/* Cloud MCP Notice */}
      <div
        className="flex items-start gap-3 rounded-xl border p-4 text-xs"
        style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--text)' }}
      >
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" style={{ color: 'var(--warn)' }} />
        <div>
          <div className="font-semibold">Политика доступа MCP и облачных моделей</div>
          <p className="mt-0.5 leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {status?.mcp_data_notice ||
              'Подключённый по MCP внешний AI-агент видит весь разблокированный архив DocVault. При подключении облачной модели содержимое ответов MCP отправляется её провайдеру.'}
          </p>
        </div>
      </div>

      {doctor?.cloud_sync_warning && (
        <div
          className="rounded-xl border p-3.5 text-xs font-medium"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          {doctor.cloud_sync_warning}
        </div>
      )}

      {/* Row 1: Security Zones + Backups + Obsidian */}
      <div className="grid gap-4 lg:grid-cols-3">
        {/* Storage & Encryption Zone */}
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Shield className="h-4 w-4" style={{ color: 'var(--ok)' }} />
              Защита аналитического ядра
            </div>
            {vaultStatus?.encrypt_vault && (
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/vault/lock'), 'Ядро заблокировано в памяти')}
                className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                <Lock className="h-3 w-3" />
                Заблокировать
              </button>
            )}
          </div>
          <ul className="space-y-1.5 text-xs" style={{ color: 'var(--text-muted)' }}>
            <li>
              <strong>Открытые файлы:</strong> <code>data/archive/</code> и <code>data/originals/</code> не шифруются и открываются напрямую в ОС.
            </li>
            <li>
              <strong>Зашифрованное ядро (AES-256-GCM):</strong> <code>{vaultStatus?.encrypt_vault ? 'Включено' : 'Отключено'}</code>{' '}
              (ключ: <code>{vaultStatus?.key_source || status?.key_source || 'auto'}</code>)
            </li>
            <li>
              Скрыты от Spotlight/Windows Search через <code>.metadata_never_index</code>.
            </li>
          </ul>
        </div>

        {/* Obsidian Export */}
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h3 className="mb-2 text-sm font-semibold">Граф Obsidian</h3>
          <p className="mb-3 text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            По умолчанию граф хранится в зашифрованном пакете <code>data/obsidian_vault/vault_bundle.enc</code>.
            Открытый экспорт <code>.md</code> создаётся только по явному нажатию кнопки.
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/export/obsidian?export_plain=false'), 'Зашифрованный снимок Obsidian обновлён')}
              className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              Обновить .enc снимок
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/export/obsidian?export_plain=true'), 'Открытый Obsidian Vault (.md) экспортирован')}
              className="rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              Экспортировать открытый Vault (.md)
            </button>
          </div>
          <div className="mt-3 flex flex-wrap gap-2 border-t pt-3 text-xs" style={{ borderColor: 'var(--border)' }}>
            <a href="/api/export/registry.csv" className="inline-flex items-center gap-1 underline" style={{ color: 'var(--accent)' }}>
              <Download className="h-3.5 w-3.5" /> Реестр CSV
            </a>
            <a href="/api/export/registry.xlsx" className="inline-flex items-center gap-1 underline" style={{ color: 'var(--accent)' }}>
              <Download className="h-3.5 w-3.5" /> Реестр XLSX
            </a>
          </div>
        </div>

        {/* Backups */}
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <DatabaseBackup className="h-4 w-4" style={{ color: 'var(--accent)' }} />
              Резервные копии ({backups.length})
            </div>
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/backup'), 'Бэкап создан')}
              className="rounded-lg px-2.5 py-1 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              + Бэкап сейчас
            </button>
          </div>
          <div className="max-h-36 space-y-1.5 overflow-auto text-xs">
            {backups.map((b) => (
              <div
                key={b.name}
                className="flex items-center justify-between gap-2 rounded-md border px-2 py-1.5"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div className="min-w-0">
                  <div className="truncate font-medium">{b.name}</div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {(b.size_bytes / 1024).toFixed(0)} KB · {b.encrypted ? 'AES-GCM' : 'SQLite'}
                  </div>
                </div>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`Восстановить базу из ${b.name}? Будет создан страховочный снимок текущей базы.`)) {
                      void handleAction(() => apiPost('/api/backups/restore', { backup_name: b.name }), `Восстановлено из ${b.name}`);
                    }
                  }}
                  className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                >
                  <ArchiveRestore className="h-3 w-3" />
                  Откат
                </button>
              </div>
            ))}
            {backups.length === 0 && (
              <div className="text-xs" style={{ color: 'var(--text-muted)' }}>Бэкапов пока нет</div>
            )}
          </div>
        </div>
      </div>

      {/* Row 2: Diagnostics & Updates */}
      <div className="grid gap-4 lg:grid-cols-2">
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Wrench className="h-4 w-4" style={{ color: 'var(--accent)' }} />
              <span>
                Диагностика и сверка (<code>--doctor</code> / <code>--reconcile</code>)
              </span>
            </div>
            <div className="flex gap-1.5 text-xs">
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/system/reconcile'), 'Сверка архива и БД завершена')}
                className="rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                Сверка файлов
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/system/reanalyze'), 'Перепроверка тегов и связей завершена')}
                className="rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                Пересчитать граф
              </button>
            </div>
          </div>

          {doctor && (
            <div className="space-y-2 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <span
                  className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium"
                  style={{
                    background: doctor.ok ? 'var(--ok-bg)' : 'var(--danger-bg)',
                    color: doctor.ok ? 'var(--ok)' : 'var(--danger)',
                  }}
                >
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  {doctor.ok ? 'Система исправна' : 'Есть предупреждения'}
                </span>
                <span>
                  {doctor.ocria_nano_ok ? 'OCR OK' : 'OCR —'} · {doctor.embedder_dim || 0}d ·{' '}
                  {doctor.reranker_ok ? 'Rerank OK' : 'Rerank —'}
                </span>
              </div>
              <div style={{ color: 'var(--text-muted)' }}>
                OS: {doctor.platform} ({doctor.machine}) · Python: <code>{doctor.python_bin}</code>
              </div>
              {doctor.missing.length > 0 && (
                <div className="rounded-md p-2" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                  {doctor.missing.join(' | ')}
                </div>
              )}
            </div>
          )}
        </div>

        {/* GitHub / Release ZIP Updater */}
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">Обновления DocVault</h3>
            <div className="flex gap-1.5 text-xs">
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  try {
                    const res = await apiGet<SystemUpdateInfo>('/api/system/update-check?fetch=1');
                    setUpdateInfo(res);
                    notify(res.message, res.ok ? 'ok' : 'err');
                  } finally {
                    setBusy(false);
                  }
                }}
                className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                <RefreshCw className="h-3 w-3" />
                Проверить GitHub
              </button>
              {updateInfo?.update_available && updateInfo?.can_auto_update && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => handleAction(() => apiPost('/api/system/update-apply'), 'Обновление безопасно применено!')}
                  className="rounded-md px-2.5 py-1 font-medium text-white"
                  style={{ background: 'var(--accent)' }}
                >
                  Обновить сейчас
                </button>
              )}
            </div>
          </div>
          <div className="space-y-1.5 text-xs">
            <div style={{ color: 'var(--text-muted)' }}>
              Схема БД: v{updateInfo?.schema_version ?? status?.stats.schema_version ?? 3}
              {updateInfo?.current_version && ` · Версия: ${updateInfo.current_version}`}
              {updateInfo?.current_commit && (
                <span>
                  {' '}
                  · Коммит: <code>{updateInfo.current_commit}</code>
                </span>
              )}
              {updateInfo?.branch && <span> ({updateInfo.branch})</span>}
            </div>
            {updateInfo?.message && <p>{updateInfo.message}</p>}
            {updateInfo?.changelog && updateInfo.changelog.length > 0 && (
              <pre className="max-h-24 overflow-auto rounded-md border p-2 text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                {updateInfo.changelog.join('\n')}
              </pre>
            )}
          </div>
        </div>
      </div>

      {/* Row 3: MCP Clients Integration */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold">Подключение AI-агентов по MCP</h3>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              Все клиенты подключаются без ключей в файле конфига (ключ берётся из окружения / системного Keychain / Web UI).
            </p>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/connect-sync'), 'Файлы .mcp.json синхронизированы')}
              className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              Пересоздать .mcp.json
            </button>
            {connectInfo?.agent_prompt && (
              <button
                type="button"
                onClick={() => void copyText('Промпт для агента', connectInfo.agent_prompt)}
                className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
                style={{ background: 'var(--accent)' }}
              >
                <Copy className="h-3.5 w-3.5" />
                Промпт агенту
              </button>
            )}
          </div>
        </div>

        {connectInfo && (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {Object.entries(connectInfo.registered_clients).map(([client, reg]) => (
              <div
                key={client}
                className="flex flex-col justify-between gap-2 rounded-lg border p-3 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div>
                  <div className="flex items-center justify-between font-semibold">
                    <span>{CLIENT_LABELS[client] || client}</span>
                    <span style={{ color: reg ? 'var(--ok)' : 'var(--text-muted)' }}>
                      {reg ? 'Подключён' : 'Не настроен'}
                    </span>
                  </div>
                  <div className="mt-1 truncate text-[11px]" style={{ color: 'var(--text-muted)' }} title={connectInfo.client_paths[client]}>
                    {connectInfo.client_paths[client]}
                  </div>
                </div>
                <div className="flex gap-1.5">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() =>
                      handleAction(
                        () => apiPost('/api/connect-register', { client }),
                        `MCP зарегистрирован для ${CLIENT_LABELS[client] || client}`,
                      )
                    }
                    className="flex-1 rounded border px-2 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {reg ? 'Обновить' : 'Зарегистрировать'}
                  </button>
                  {reg && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        handleAction(
                          () => apiPost('/api/connect-unregister', { client }),
                          `MCP отключён для ${CLIENT_LABELS[client] || client}`,
                        )
                      }
                      className="rounded border px-2 py-1 text-[11px]"
                      style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                    >
                      Убрать
                    </button>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        {connectInfo?.claude_code_command && (
          <div className="mt-3 rounded-lg border p-2.5 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
            <div className="mb-1 flex items-center justify-between font-medium">
              <span>Команда для Claude Code (macOS/Linux + PowerShell):</span>
              <button
                type="button"
                onClick={() => void copyText('Команда Claude Code', connectInfo.claude_code_command)}
                className="underline"
                style={{ color: 'var(--accent)' }}
              >
                Копировать
              </button>
            </div>
            <pre className="overflow-x-auto text-[11px]">{connectInfo.claude_code_command}</pre>
          </div>
        )}
      </div>

      {/* Row 4: Recent Masked Logs */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <h3 className="mb-2 text-sm font-semibold">Журнал событий (harness.log)</h3>
        <pre
          className="max-h-48 overflow-auto rounded-lg border p-3 text-[11px] leading-relaxed"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text-muted)' }}
        >
          {logs.length > 0 ? logs.join('\n') : 'Записей пока нет.'}
        </pre>
      </div>
    </div>
  );
}
