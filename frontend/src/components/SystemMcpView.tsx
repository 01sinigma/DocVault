import { useEffect, useState } from 'react';
import {
  AlertTriangle,
  ArchiveRestore,
  CheckCircle2,
  Copy,
  DatabaseBackup,
  Download,
  FolderPlus,
  FolderSync,
  Lock,
  RefreshCw,
  Shield,
  Trash2,
  Wrench,
} from 'lucide-react';
import { apiDelete, apiGet, apiPatch, apiPost } from '../api';
import { useI18n } from '../i18n';
import type { BackupItem, ConnectInfo, StatusInfo, SystemUpdateInfo, VaultStatus, WatchedFolderRule } from '../types';
import { DocVaultLogo } from './DocVaultLogo';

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
  const { t, topicLabel } = useI18n();
  const [connectInfo, setConnectInfo] = useState<ConnectInfo | null>(null);
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [updateInfo, setUpdateInfo] = useState<SystemUpdateInfo | null>(null);
  const [watchedFolders, setWatchedFolders] = useState<WatchedFolderRule[]>([]);
  const [logs, setLogs] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  const [newWatchPath, setNewWatchPath] = useState('');
  const [newWatchTopic, setNewWatchTopic] = useState('');
  const [newWatchMode, setNewWatchMode] = useState<'copy' | 'move'>('copy');

  const [resetModalOpen, setResetModalOpen] = useState(false);
  const [resetConfirmText, setResetConfirmText] = useState('');
  const [resetBackupFirst, setResetBackupFirst] = useState(true);
  const [shortcutMode, setShortcutMode] = useState<'smart' | 'url'>('smart');

  async function loadAll() {
    try {
      const [ci, dr, bk, up, wf, lg] = await Promise.all([
        apiGet<ConnectInfo>('/api/connect-info'),
        apiGet<DoctorReport>('/api/doctor'),
        apiGet<BackupItem[]>('/api/backups'),
        apiGet<SystemUpdateInfo>('/api/system/update-check?fetch=0'),
        apiGet<WatchedFolderRule[]>('/api/watched-folders'),
        apiGet<{ lines: string[] }>('/api/logs?file=harness.log&limit=80'),
      ]);
      setConnectInfo(ci);
      setDoctor(dr);
      setBackups(bk);
      setUpdateInfo(up);
      setWatchedFolders(wf);
      setLogs(lg.lines || []);
    } catch {
      // Handled globally on 423
    }
  }

  useEffect(() => {
    void loadAll();
  }, [status?.effective_language]);

  async function copyText(label: string, text: string) {
    await navigator.clipboard.writeText(text);
    notify(t('copiedToast', { label }), 'ok');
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

  async function handleAddWatchedFolder(e: React.FormEvent) {
    e.preventDefault();
    if (!newWatchPath.trim() || busy) return;
    setBusy(true);
    try {
      await apiPost('/api/watched-folders', {
        path: newWatchPath.trim(),
        target_topic: newWatchTopic.trim(),
        mode: newWatchMode,
        recursive: true,
        sync_now: true,
      });
      setNewWatchPath('');
      setNewWatchTopic('');
      notify(t('watchedAddedOk'), 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleResetVault(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    try {
      const res = await apiPost<{ previous_documents?: number }>('/api/system/reset-vault', {
        confirm: resetConfirmText.trim(),
        create_backup_first: resetBackupFirst,
      });
      setResetModalOpen(false);
      setResetConfirmText('');
      notify(t('vaultResetDoneOk', { count: res.previous_documents ?? 0 }), 'ok');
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
      <div
        className="flex items-start gap-3 rounded-xl border p-4 text-xs"
        style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--text)' }}
      >
        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" style={{ color: 'var(--warn)' }} />
        <div>
          <div className="font-semibold">{t('mcpPolicyTitle')}</div>
          <p className="mt-0.5 leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {status?.mcp_data_notice || connectInfo?.mcp_data_notice}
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

      {/* Row 1: Security Zones + Obsidian + Backups */}
      <div className="grid gap-4 lg:grid-cols-3">
        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Shield className="h-4 w-4" style={{ color: 'var(--ok)' }} />
              {t('vaultSectionTitle')}
            </div>
            {vaultStatus?.encrypt_vault && (
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/vault/lock'), t('vaultLockedOk'))}
                className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                <Lock className="h-3 w-3" />
                {t('vaultLockBtn')}
              </button>
            )}
          </div>
          <ul className="space-y-1.5 text-xs" style={{ color: 'var(--text-muted)' }}>
            <li>
              <strong>{t('vaultOpenFilesLabel')}</strong> {t('vaultOpenFilesInfo')}
            </li>
            <li>
              <strong>{t('vaultEncCoreLabel')}</strong>{' '}
              <code>{vaultStatus?.encrypt_vault ? t('vaultEnabledWord') : t('vaultDisabledWord')}</code>{' '}
              ({t('vaultKeyLabel')} <code>{vaultStatus?.key_source || status?.key_source || 'auto'}</code>)
            </li>
            <li>{t('vaultSpotlightHidden')}</li>
          </ul>
          <div className="mt-3 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
            <button
              type="button"
              disabled={busy}
              onClick={() => setResetModalOpen(true)}
              className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px] font-medium"
              style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
            >
              <Trash2 className="h-3 w-3" />
              {t('vaultResetBtn')}
            </button>
          </div>
        </div>

        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h3 className="mb-2 text-sm font-semibold">{t('obsidianHeader')}</h3>
          <p className="mb-3 text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('obsidianDesc')}
          </p>
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/export/obsidian?export_plain=false'), t('obsidianUpdateEncOk'))}
              className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              {t('obsidianUpdateEncBtn')}
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/export/obsidian?export_plain=true'), t('obsidianExportPlainOk'))}
              className="rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              {t('obsidianExportPlainBtn')}
            </button>
          </div>
          <div className="mt-3 flex flex-wrap gap-2 border-t pt-3 text-xs" style={{ borderColor: 'var(--border)' }}>
            <a href="/api/export/registry.csv" className="inline-flex items-center gap-1 underline" style={{ color: 'var(--accent)' }}>
              <Download className="h-3.5 w-3.5" /> {t('registryCsvLink')}
            </a>
            <a href="/api/export/registry.xlsx" className="inline-flex items-center gap-1 underline" style={{ color: 'var(--accent)' }}>
              <Download className="h-3.5 w-3.5" /> {t('registryXlsxLink')}
            </a>
          </div>
        </div>

        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-2 flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <DatabaseBackup className="h-4 w-4" style={{ color: 'var(--accent)' }} />
              {t('backupsTitle', { count: backups.length })}
            </div>
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/backup'), t('backupCreatedOk'))}
              className="rounded-lg px-2.5 py-1 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              {t('backupNowBtn')}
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
                    if (window.confirm(t('backupRestoreConfirm', { name: b.name }))) {
                      void handleAction(() => apiPost('/api/backups/restore', { backup_name: b.name }), t('backupRestoredOk', { name: b.name }));
                    }
                  }}
                  className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                >
                  <ArchiveRestore className="h-3 w-3" />
                  {t('backupRestoreBtn')}
                </button>
              </div>
            ))}
            {backups.length === 0 && (
              <div className="text-xs" style={{ color: 'var(--text-muted)' }}>{t('backupsEmpty')}</div>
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
              <span>{t('diagnosticsTitle')}</span>
            </div>
            <div className="flex gap-1.5 text-xs">
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/system/reconcile'), t('reconcileOk'))}
                className="rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                {t('reconcileBtn')}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => handleAction(() => apiPost('/api/system/reanalyze'), t('reanalyzeOk'))}
                className="rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                {t('reanalyzeBtn')}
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
                  {doctor.ok ? t('systemHealthy') : t('systemWarnings')}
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

        <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-sm font-semibold">{t('updatesTitle')}</h3>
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
                {t('checkGithubBtn')}
              </button>
              {updateInfo?.update_available && updateInfo?.can_auto_update && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => handleAction(() => apiPost('/api/system/update-apply'), t('updateAppliedOk'))}
                  className="rounded-md px-2.5 py-1 font-medium text-white"
                  style={{ background: 'var(--accent)' }}
                >
                  {t('updateNowBtn')}
                </button>
              )}
            </div>
          </div>
          <div className="space-y-1.5 text-xs">
            <div style={{ color: 'var(--text-muted)' }}>
              {t('schemaVersionLabel')} v{updateInfo?.schema_version ?? status?.stats.schema_version ?? 3}
              {updateInfo?.current_version && ` · ${t('versionLabel')} ${updateInfo.current_version}`}
              {updateInfo?.current_commit && (
                <span>
                  {' '}
                  · {t('commitLabel')} <code>{updateInfo.current_commit}</code>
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

      {/* Row 3: Watched Local Folders Sync */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="flex items-center gap-2 text-sm font-semibold">
              <FolderSync className="h-4 w-4" style={{ color: 'var(--accent)' }} />
              {t('watchedFoldersTitle', { count: watchedFolders.length })}
            </h3>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('watchedFoldersDesc')}
            </p>
          </div>
          <button
            type="button"
            disabled={busy || watchedFolders.length === 0}
            onClick={async () => {
              setBusy(true);
              try {
                const res = await apiPost<{ processed: number; skipped_unchanged: number }>('/api/watched-folders/sync');
                notify(t('watchedSyncOk', { processed: res.processed || 0, skipped: res.skipped_unchanged || 0 }), 'ok');
                await onRefresh();
                await loadAll();
              } catch (err) {
                notify(err instanceof Error ? err.message : String(err), 'err');
              } finally {
                setBusy(false);
              }
            }}
            className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium disabled:opacity-40"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {t('watchedSyncNowBtn')}
          </button>
        </div>

        <form onSubmit={handleAddWatchedFolder} className="mb-3 flex flex-wrap items-center gap-2 text-xs">
          <input
            type="text"
            value={newWatchPath}
            onChange={(e) => setNewWatchPath(e.target.value)}
            placeholder={t('watchedPathPlaceholder')}
            className="min-w-60 flex-1 rounded-lg border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <input
            type="text"
            value={newWatchTopic}
            onChange={(e) => setNewWatchTopic(e.target.value)}
            placeholder={t('watchedTopicPlaceholder')}
            className="w-44 rounded-lg border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <select
            value={newWatchMode}
            onChange={(e) => setNewWatchMode(e.target.value as 'copy' | 'move')}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="copy">{t('watchedModeCopy')}</option>
            <option value="move">{t('watchedModeMove')}</option>
          </select>
          <button
            type="submit"
            disabled={busy || !newWatchPath.trim()}
            className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent)' }}
          >
            <FolderPlus className="h-3.5 w-3.5" />
            {t('watchedAddBtn')}
          </button>
        </form>

        <div className="space-y-1.5 text-xs">
          {watchedFolders.map((wf) => (
            <div
              key={wf.id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2 font-medium">
                  <span className="break-all font-mono text-[11px]">{wf.path}</span>
                  <span
                    className="rounded px-1.5 py-0.5 text-[10px]"
                    style={{
                      background: wf.exists ? 'var(--ok-bg)' : 'var(--danger-bg)',
                      color: wf.exists ? 'var(--ok)' : 'var(--danger)',
                    }}
                  >
                    {wf.exists ? t('watchedStatusOk') : t('watchedStatusErr')}
                  </span>
                  <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                    {wf.mode === 'move' ? t('watchedModeMove') : t('watchedModeCopy')}
                  </span>
                  {wf.target_topic && (
                    <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}>
                      → {topicLabel(wf.target_topic)}
                    </span>
                  )}
                </div>
                {wf.error && (
                  <div className="mt-0.5 text-[11px]" style={{ color: 'var(--danger)' }}>
                    {wf.error}
                  </div>
                )}
              </div>

              <div className="flex shrink-0 items-center gap-2">
                <input
                  type="checkbox"
                  checked={wf.enabled}
                  onChange={() =>
                    void handleAction(
                      () => apiPatch(`/api/watched-folders/${encodeURIComponent(wf.id)}`, { enabled: !wf.enabled }),
                      t('metadataSavedOk'),
                    )
                  }
                />
                <button
                  type="button"
                  disabled={busy}
                  onClick={() =>
                    void handleAction(() => apiDelete(`/api/watched-folders/${encodeURIComponent(wf.id)}`), t('watchedRemovedOk'))
                  }
                  className="rounded p-1 hover:bg-black/10"
                  style={{ color: 'var(--danger)' }}
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          ))}
          {watchedFolders.length === 0 && (
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('watchedEmpty')}
            </div>
          )}
        </div>
      </div>

      {/* Row 3.5: Desktop Shortcut & Auto-Open UI */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center gap-3">
          <DocVaultLogo className="h-10 w-10 shrink-0" />
          <div className="min-w-0 flex-1">
            <h3 className="text-sm font-semibold">{t('desktopAutoOpenSectionTitle')}</h3>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('desktopAutoOpenSectionDesc')}
            </p>
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-2">
          <div className="rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
            <label className="flex cursor-pointer items-center gap-2 font-semibold">
              <input
                type="checkbox"
                checked={status?.auto_open_ui !== false}
                disabled={busy}
                onChange={(e) =>
                  void handleAction(
                    () => apiPatch('/api/system/preferences', { auto_open_ui: e.target.checked }),
                    t('autoOpenSavedOk'),
                  )
                }
              />
              <span>{t('autoOpenUiLabel')}</span>
            </label>
            <p className="mt-1.5 leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('autoOpenUiDesc', {
                minutes: Math.max(1, Math.round((status?.auto_open_ui_cooldown_sec ?? 1800) / 60)),
              })}
            </p>
          </div>

          <div className="flex flex-col justify-between gap-2.5 rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
            <div>
              <div className="flex flex-wrap items-center justify-between gap-2 font-semibold">
                <span>{t('shortcutTitle')}</span>
                <span
                  className="rounded px-1.5 py-0.5 text-[10px]"
                  style={{
                    background: status?.desktop_shortcut?.exists ? 'var(--ok-bg)' : 'var(--surface-alt)',
                    color: status?.desktop_shortcut?.exists ? 'var(--ok)' : 'var(--text-muted)',
                  }}
                >
                  {status?.desktop_shortcut?.exists ? t('shortcutStatusCreated') : t('shortcutStatusMissing')}
                </span>
              </div>
              <p className="mt-1 leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                {t('shortcutDesc')}
              </p>
              {status?.desktop_shortcut?.path && (
                <div className="mt-1.5 truncate font-mono text-[11px]" style={{ color: 'var(--text-muted)' }} title={status.desktop_shortcut.path}>
                  {status.desktop_shortcut.path}
                </div>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <select
                value={shortcutMode}
                onChange={(e) => setShortcutMode(e.target.value as 'smart' | 'url')}
                className="rounded-lg border px-2 py-1.5 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
              >
                <option value="smart">{t('shortcutModeSmart')}</option>
                <option value="url">{t('shortcutModeUrl')}</option>
              </select>
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  setBusy(true);
                  try {
                    const res = await apiPost<{ ok: boolean; path?: string }>('/api/system/create-shortcut', { mode: shortcutMode });
                    notify(t('shortcutCreatedOk', { path: res.path || 'Desktop' }), 'ok');
                    await onRefresh();
                  } catch (err) {
                    notify(err instanceof Error ? err.message : String(err), 'err');
                  } finally {
                    setBusy(false);
                  }
                }}
                className="rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent)' }}
              >
                {t('shortcutCreateBtn')}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Row 4: MCP Clients Integration */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold">{t('mcpClientsTitle')}</h3>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('mcpClientsDesc')}
            </p>
          </div>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => handleAction(() => apiPost('/api/connect-sync'), t('resyncMcpOk'))}
              className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              {t('resyncMcpBtn')}
            </button>
            {connectInfo?.agent_prompt && (
              <button
                type="button"
                onClick={() => void copyText(t('agentPromptLabel'), connectInfo.agent_prompt)}
                className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
                style={{ background: 'var(--accent)' }}
              >
                <Copy className="h-3.5 w-3.5" />
                {t('copyPromptBtn')}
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
                      {reg ? t('mcpConnectedBadge') : t('mcpUnconfiguredBadge')}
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
                        t('mcpRegisteredOk', { client: CLIENT_LABELS[client] || client }),
                      )
                    }
                    className="flex-1 rounded border px-2 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {reg ? t('mcpUpdateBtn') : t('mcpRegisterBtn')}
                  </button>
                  {reg && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        handleAction(
                          () => apiPost('/api/connect-unregister', { client }),
                          t('mcpRemovedOk', { client: CLIENT_LABELS[client] || client }),
                        )
                      }
                      className="rounded border px-2 py-1 text-[11px]"
                      style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                    >
                      {t('mcpRemoveBtn')}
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
              <span>{t('claudeCodeCmdLabel')}</span>
              <button
                type="button"
                onClick={() => void copyText(t('claudeCodeCmdTitle'), connectInfo.claude_code_command)}
                className="underline"
                style={{ color: 'var(--accent)' }}
              >
                {t('copyBtn')}
              </button>
            </div>
            <pre className="overflow-x-auto text-[11px]">{connectInfo.claude_code_command}</pre>
          </div>
        )}
      </div>

      {/* Row 5: Recent Masked Logs */}
      <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <h3 className="mb-2 text-sm font-semibold">{t('logsHeader')}</h3>
        <pre
          className="max-h-48 overflow-auto rounded-lg border p-3 text-[11px] leading-relaxed"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text-muted)' }}
        >
          {logs.length > 0 ? logs.join('\n') : t('logsEmpty')}
        </pre>
      </div>

      {/* Reset Vault Modal */}
      {resetModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <form
            onSubmit={handleResetVault}
            className="w-full max-w-md space-y-3 rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="text-sm font-semibold" style={{ color: 'var(--danger)' }}>
              {t('vaultResetModalTitle')}
            </h3>
            <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('vaultResetModalWarn')}
            </p>
            <label className="flex cursor-pointer items-center gap-2 text-xs">
              <input
                type="checkbox"
                checked={resetBackupFirst}
                onChange={(e) => setResetBackupFirst(e.target.checked)}
              />
              {t('vaultResetBackupCheck')}
            </label>
            <div>
              <label className="mb-1 block text-xs font-medium">{t('vaultResetConfirmLabel')}</label>
              <input
                type="text"
                autoFocus
                value={resetConfirmText}
                onChange={(e) => setResetConfirmText(e.target.value)}
                placeholder="RESET DOCVAULT"
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div className="flex justify-end gap-2 text-xs">
              <button
                type="button"
                onClick={() => {
                  setResetModalOpen(false);
                  setResetConfirmText('');
                }}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="submit"
                disabled={busy || resetConfirmText.trim().toUpperCase() !== 'RESET DOCVAULT'}
                className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger)' }}
              >
                {t('vaultResetSubmit')}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
