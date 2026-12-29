import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArchiveRestore,
  Check,
  CheckCircle2,
  Copy,
  Cpu,
  DatabaseBackup,
  Download,
  ExternalLink,
  FolderOpen,
  FolderPlus,
  FolderSync,
  Gauge,
  History,
  KeyRound,
  Lock,
  Mail,
  Power,
  RefreshCw,
  Server,
  Shield,
  ShieldCheck,
  Sparkles,
  Trash2,
  Wrench,
} from 'lucide-react';
import {
  apiDelete,
  apiDownloadFile,
  apiGet,
  apiPatch,
  apiPost,
  apiVaultRekey,
  VaultLockedError,
} from '../api';
import { useI18n } from '../i18n';
import type {
  ArchiveLintResult,
  BackupItem,
  ComputePlanInfo,
  ConnectInfo,
  GuardStatusInfo,
  HardwareCalibrationInfo,
  HardwareProfileInfo,
  IntakeLogEntry,
  JobStatus,
  NotifyFn,
  StatusInfo,
  SystemUpdateInfo,
  UpgradeHistoryItem,
  UpgradePlanInfo,
  VaultStatus,
  WatchedFolderRule,
} from '../types';
import { DocVaultLogo } from './DocVaultLogo';
import { Modal } from './Modal';
import { ModulesSettingsCard } from './modules/ModulesSettingsCard';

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

interface VaultRecoveryStatus {
  encrypt_vault: boolean;
  vault_locked: boolean;
  key_source: string;
  has_key_in_memory: boolean;
  manual_lock: boolean;
  enc_db_exists: boolean;
  plain_db_exists: boolean;
  keyring_enabled: boolean;
  keyring_has_key: boolean;
  env_key_set: boolean;
  vault_id: string;
}

interface HardwareResponse {
  ok: boolean;
  hardware: HardwareProfileInfo;
  compute_plan: ComputePlanInfo;
  guard_status: GuardStatusInfo;
  calibration?: HardwareCalibrationInfo | null;
  calibration_running?: boolean;
  auto_watch_archive: boolean;
  fallback_scan_interval_sec: number;
}

type SystemSubTab = 'quickstart' | 'folders' | 'vault' | 'diagnostics';

interface Props {
  status: StatusInfo | null;
  vaultStatus: VaultStatus | null;
  initialSubTab?: SystemSubTab;
  subTabNonce?: number;
  hwRevision?: number;
  activeJobs?: JobStatus[];
  restartBusy?: boolean;
  shutdownBusy?: boolean;
  onTriggerRestart?: () => Promise<void>;
  onTriggerShutdown?: () => Promise<void>;
  onOpenDoc?: (docId: string, page?: number) => void;
  onOpenRecoveryKey?: () => void;
  onRefresh: () => Promise<void>;
  notify: NotifyFn;
}

const CLIENT_LABELS: Record<string, string> = {
  antigravity: 'Antigravity',
  cursor: 'Cursor',
  windsurf: 'Windsurf',
  codex: 'Codex CLI',
  vscode: 'VS Code',
  'gemini-cli': 'Gemini CLI',
  'claude-desktop': 'Claude Desktop',
  'claude-code': 'Claude Code',
};

const ONNX_PROVIDER_LABELS: Record<string, string> = {
  CPUExecutionProvider: 'CPU',
  CUDAExecutionProvider: 'CUDA',
  DmlExecutionProvider: 'DirectML',
  ROCMExecutionProvider: 'ROCm',
  OpenVINOExecutionProvider: 'OpenVINO',
};

function formatProviderLabel(raw?: string): string {
  if (!raw) return '';
  return ONNX_PROVIDER_LABELS[raw] || raw;
}

function formatPressureLevel(level: string | undefined, t: ReturnType<typeof useI18n>['t']): string {
  switch ((level || 'normal').toLowerCase()) {
    case 'normal':
      return t('pressureNormal');
    case 'elevated':
      return t('pressureElevated');
    case 'high':
      return t('pressureHigh');
    case 'critical':
      return t('pressureCritical');
    default:
      return level || t('pressureNormal');
  }
}

function formatCalibrationSkipReason(reason: string | undefined, t: ReturnType<typeof useI18n>['t']): string {
  switch (reason) {
    case 'embedder_not_cached':
      return t('hardwareCalReasonNotCached');
    case 'no_candidates':
      return t('hardwareCalReasonNoCandidates');
    case 'silent_cpu_fallback':
      return t('hardwareCalReasonSilentCpu');
    case 'fastembed_missing':
      return t('hardwareCalSkippedFallback');
    default:
      return reason || t('hardwareCalSkippedFallback');
  }
}

function formatLintCheckLabel(check: string | undefined, t: ReturnType<typeof useI18n>['t']): string {
  switch (check) {
    case 'contradicting_amounts':
      return t('lintCheckContradictingAmounts');
    case 'expired_active_contracts':
      return t('lintCheckExpiredContracts');
    case 'overdue_invoices':
      return t('lintCheckOverdueInvoices');
    case 'orphan_documents':
      return t('lintCheckOrphanDocs');
    case 'stale_memories':
      return t('lintCheckStaleMemories');
    case 'stale_dossiers':
      return t('lintCheckStaleDossiers');
    case 'prompt_injection_flagged':
      return t('lintCheckPromptInjection');
    default:
      return check || 'info';
  }
}

export function SystemMcpView({
  status,
  vaultStatus,
  initialSubTab,
  subTabNonce,
  hwRevision,
  activeJobs,
  restartBusy,
  shutdownBusy,
  onTriggerRestart,
  onTriggerShutdown,
  onOpenDoc,
  onOpenRecoveryKey,
  onRefresh,
  notify,
}: Props) {
  const { t, topicLabel } = useI18n();
  const [subTab, setSubTab] = useState<SystemSubTab>(initialSubTab || 'quickstart');
  const [connectInfo, setConnectInfo] = useState<ConnectInfo | null>(null);
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [recoveryStatus, setRecoveryStatus] = useState<VaultRecoveryStatus | null>(null);
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [updateInfo, setUpdateInfo] = useState<SystemUpdateInfo | null>(null);
  const [upgradePlan, setUpgradePlan] = useState<UpgradePlanInfo | null>(null);
  const [upgradeHistory, setUpgradeHistory] = useState<UpgradeHistoryItem[]>([]);
  const [watchedFolders, setWatchedFolders] = useState<WatchedFolderRule[]>([]);
  const [hwInfo, setHwInfo] = useState<HardwareResponse | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [intakeLog, setIntakeLog] = useState<IntakeLogEntry[]>([]);
  const [lintResult, setLintResult] = useState<ArchiveLintResult | null>(null);
  const [lintBusy, setLintBusy] = useState(false);
  const [imapBusy, setImapBusy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [calibrating, setCalibrating] = useState(false);
  const [resettingStuck, setResettingStuck] = useState(false);
  const [includeQuarantine, setIncludeQuarantine] = useState(false);
  const [confirmAllOpen, setConfirmAllOpen] = useState(false);
  const prevHadUpgradeJobRef = useRef(false);

  const [newWatchPath, setNewWatchPath] = useState('');
  const [newWatchTopic, setNewWatchTopic] = useState('');
  const [newWatchMode, setNewWatchMode] = useState<'copy' | 'move'>('copy');
  const [newWatchRecursive, setNewWatchRecursive] = useState(true);
  const [newWatchPreserveSub, setNewWatchPreserveSub] = useState(false);
  const [scanIntervalInput, setScanIntervalInput] = useState<string>('30');

  const [shortcutMode, setShortcutMode] = useState<'smart' | 'url'>('smart');

  const [restoreTarget, setRestoreTarget] = useState<BackupItem | null>(null);
  const [stopServerConfirmOpen, setStopServerConfirmOpen] = useState(false);

  const [rekeyModalOpen, setRekeyModalOpen] = useState(false);
  const [rekeyOldPass, setRekeyOldPass] = useState('');
  const [rekeyNewPass, setRekeyNewPass] = useState('');
  const [rekeyRemember, setRekeyRemember] = useState(true);
  const [rekeyErr, setRekeyErr] = useState('');
  const [rekeyFillBusy, setRekeyFillBusy] = useState(false);
  const [copiedId, setCopiedId] = useState('');

  const [resetModalOpen, setResetModalOpen] = useState(false);
  const [resetConfirmText, setResetConfirmText] = useState('');
  const [resetBackupFirst, setResetBackupFirst] = useState(true);

  const loadAll = useCallback(async () => {
    if (vaultStatus?.vault_locked) return;
    let firstError: unknown = null;
    const track = <T,>(p: Promise<T>, onOk: (val: T) => void, ignoreErr = false) =>
      p.then(onOk).catch((err) => {
        if (!ignoreErr && firstError === null && !(err instanceof VaultLockedError)) {
          firstError = err;
        }
      });

    await Promise.all([
      track(apiGet<ConnectInfo>('/api/connect-info'), setConnectInfo),
      track(apiGet<VaultRecoveryStatus>('/api/vault/recovery-status'), setRecoveryStatus),
      track(apiGet<BackupItem[]>('/api/backups'), setBackups),
      track(apiGet<SystemUpdateInfo>('/api/system/update-check?fetch=0'), setUpdateInfo),
      track(apiGet<UpgradePlanInfo>('/api/system/upgrade-plan'), setUpgradePlan, true),
      track(apiGet<UpgradeHistoryItem[]>('/api/system/upgrade-history?limit=8'), (v) => setUpgradeHistory(v || []), true),
      track(apiGet<WatchedFolderRule[]>('/api/watched-folders'), setWatchedFolders),
      track(apiGet<HardwareResponse>('/api/system/hardware'), (hw) => {
        setHwInfo(hw);
        setScanIntervalInput(String(hw.fallback_scan_interval_sec ?? 30));
      }),
      track(apiGet<{ lines: string[] }>('/api/logs?file=harness.log&limit=80'), (lg) => setLogs(lg.lines || [])),
      track(
        apiGet<{ items: IntakeLogEntry[]; total?: number } | IntakeLogEntry[]>('/api/intake-log?limit=50'),
        (raw) => setIntakeLog(Array.isArray(raw) ? raw : raw?.items || []),
        true,
      ),
      track(apiGet<DoctorReport>('/api/doctor'), setDoctor),
    ]);

    if (firstError !== null) {
      notify(firstError instanceof Error ? firstError.message : String(firstError), 'err');
    }
  }, [notify, vaultStatus?.vault_locked]);

  useEffect(() => {
    if (initialSubTab) setSubTab(initialSubTab);
  }, [initialSubTab, subTabNonce]);

  useEffect(() => {
    void loadAll();
  }, [status?.effective_language, vaultStatus?.vault_locked, hwRevision, loadAll]);

  const shouldPollHardware =
    subTab === 'diagnostics' &&
    !vaultStatus?.vault_locked &&
    ((activeJobs?.length ?? 0) > 0 || Boolean(hwInfo?.calibration_running) || calibrating);

  useEffect(() => {
    if (!shouldPollHardware) return;
    let cancelled = false;
    let inFlight = false;
    const id = globalThis.setInterval(() => {
      if (inFlight) return;
      inFlight = true;
      void apiGet<HardwareResponse>('/api/system/hardware')
        .then((hw) => {
          if (!cancelled) setHwInfo(hw);
        })
        .catch((err) => {
          if (err instanceof VaultLockedError) return;
        })
        .finally(() => {
          inFlight = false;
        });
    }, 2500);
    return () => {
      cancelled = true;
      globalThis.clearInterval(id);
    };
  }, [shouldPollHardware]);

  const activeUpgradeJob = (activeJobs || []).find(
    (j) => j.kind === 'archive_upgrade' && (j.status === 'queued' || j.status === 'running'),
  );

  useEffect(() => {
    const hasNow = Boolean(activeUpgradeJob);
    if (prevHadUpgradeJobRef.current && !hasNow) {
      void loadAll();
      void onRefresh();
    }
    prevHadUpgradeJobRef.current = hasNow;
  }, [activeUpgradeJob, loadAll, onRefresh]);

  async function copyText(label: string, text: string, id = '') {
    try {
      await navigator.clipboard.writeText(text);
      notify(t('copiedToast', { label }), 'ok');
      if (id) {
        setCopiedId(id);
        globalThis.setTimeout(() => {
          setCopiedId((cur) => (cur === id ? '' : cur));
        }, 1800);
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleCopyDiagnostics() {
    if (busy) return;
    setBusy(true);
    try {
      const bundle = await apiGet<Record<string, unknown>>('/api/system/diagnostics-bundle');
      await navigator.clipboard.writeText(JSON.stringify(bundle, null, 2));
      notify(t('copyDiagnosticsOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleLockVault() {
    if (busy) return;
    setBusy(true);
    try {
      await apiPost('/api/vault/lock');
      notify(t('vaultLockedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleCalibrateHardware() {
    if (
      busy ||
      calibrating ||
      Boolean(hwInfo?.calibration_running) ||
      (activeJobs?.length ?? 0) > 0 ||
      Boolean(vaultStatus?.vault_locked)
    ) {
      return;
    }
    setCalibrating(true);
    try {
      const res = await apiPost<{
        ok: boolean;
        calibration: HardwareCalibrationInfo;
        compute_plan?: ComputePlanInfo;
        guard_status?: GuardStatusInfo;
      }>('/api/system/hardware/calibrate', {});
      setHwInfo((prev) =>
        prev
          ? {
              ...prev,
              calibration: res.calibration,
              calibration_running: false,
              ...(res.compute_plan ? { compute_plan: res.compute_plan } : {}),
              ...(res.guard_status ? { guard_status: res.guard_status } : {}),
            }
          : prev,
      );
      if (res.calibration?.ok) {
        notify(
          t('hardwareCalibratedOk', {
            tps: Number(res.calibration.throughput_texts_per_sec ?? 0).toFixed(1),
            threads:
              res.calibration.best_onnx_threads ??
              res.compute_plan?.onnx_threads ??
              hwInfo?.compute_plan.onnx_threads ??
              1,
          }),
          'ok',
        );
      } else {
        notify(formatCalibrationSkipReason(res.calibration?.reason, t), 'err');
      }
      await onRefresh();
    } catch (err) {
      if (!(err instanceof VaultLockedError)) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    } finally {
      setCalibrating(false);
    }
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

  async function handleDownload(url: string, fallbackFilename: string) {
    setBusy(true);
    try {
      await apiDownloadFile(url, fallbackFilename);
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
        recursive: newWatchRecursive,
        preserve_subfolders: newWatchPreserveSub,
        sync_now: true,
      });
      setNewWatchPath('');
      setNewWatchTopic('');
      setNewWatchPreserveSub(false);
      notify(t('watchedAddedOk'), 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleBrowseWatchedFolder() {
    if (busy) return;
    setBusy(true);
    try {
      const res = await apiPost<{ ok: boolean; path?: string; cancelled?: boolean; error?: string }>('/api/system/pick-folder');
      if (res.ok && res.path) {
        setNewWatchPath(res.path);
      } else if (!res.cancelled && res.error) {
        notify(res.error, 'err');
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleRekeyVault(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !rekeyOldPass.trim() || !rekeyNewPass.trim()) return;
    setBusy(true);
    setRekeyErr('');
    try {
      const res = await apiVaultRekey({
        old_passphrase: rekeyOldPass.trim(),
        new_passphrase: rekeyNewPass.trim(),
        remember_keyring: rekeyRemember,
      });
      setRekeyModalOpen(false);
      setRekeyOldPass('');
      setRekeyNewPass('');
      const count = typeof res.rekeyed_files === 'number' ? res.rekeyed_files : 0;
      notify(`${t('rekeyVaultTitle')} (${count})`, 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      setRekeyErr(err instanceof Error ? err.message : String(err));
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

  async function handleConfirmRestore() {
    if (!restoreTarget || busy) return;
    const target = restoreTarget;
    setRestoreTarget(null);
    await handleAction(
      () => apiPost('/api/backups/restore', { backup_name: target.name }),
      t('backupRestoredOk', { name: target.name }),
    );
  }

  async function handleStartUpgrade(scope: 'missing_only' | 'all') {
    if (busy || activeUpgradeJob) return;
    setBusy(true);
    try {
      const effectivePlan = upgradePlan ?? status?.upgrade_summary ?? null;
      await apiPost('/api/system/upgrade-archive?async=1', {
        scope,
        include_quarantine: includeQuarantine && (effectivePlan?.counts.quarantine_retryable ?? 0) > 0,
      });
      notify(t('upgradeStartedNotify'), 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleRunLint() {
    if (lintBusy) return;
    setLintBusy(true);
    try {
      const res = await apiGet<ArchiveLintResult>('/api/archive/lint');
      setLintResult(res);
      notify(
        res.total_findings === 0
          ? t('archiveLintOk', { count: 0 })
          : t('archiveLintFound', { count: res.total_findings }),
        res.total_findings === 0 ? 'ok' : 'info',
      );
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setLintBusy(false);
    }
  }

  async function handleSyncImap() {
    if (imapBusy) return;
    setImapBusy(true);
    try {
      const res = await apiPost<{ enabled?: boolean; processed?: number; count?: number; ingested?: number }>(
        '/api/imap/sync',
        {},
      );
      if (res.enabled === false) {
        notify(t('imapDisabledWarn'), 'info');
        return;
      }
      const cnt = res.processed ?? res.ingested ?? res.count ?? 0;
      notify(t('imapSyncOk', { count: cnt }), 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setImapBusy(false);
    }
  }

  async function handleCancelUpgradeJob() {
    if (!activeUpgradeJob || busy) return;
    setBusy(true);
    try {
      await apiPost(`/api/jobs/${encodeURIComponent(activeUpgradeJob.job_id)}/cancel`);
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleResetStuck() {
    if (resettingStuck) return;
    setResettingStuck(true);
    try {
      const res = await apiPost<{ ok: boolean; reset_jobs?: number }>('/api/system/reset-stuck', {});
      setBusy(false);
      setCalibrating(false);
      notify(t('resetStuckOk', { count: res.reset_jobs ?? 0 }), 'ok');
      await onRefresh();
      await loadAll();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setResettingStuck(false);
    }
  }

  const subTabs: Array<{ id: SystemSubTab; label: string; icon: typeof Server }> = [
    { id: 'quickstart', label: t('subTabQuickStart'), icon: Server },
    { id: 'folders', label: t('subTabFoldersExport'), icon: FolderSync },
    { id: 'vault', label: t('subTabVaultBackups'), icon: Shield },
    { id: 'diagnostics', label: t('subTabDiagnostics'), icon: Wrench },
  ];

  const isVaultEncrypted = Boolean(recoveryStatus?.encrypt_vault ?? vaultStatus?.encrypt_vault);
  const effectiveUpgradePlan = upgradePlan ?? status?.upgrade_summary ?? null;
  const upgradeChips = effectiveUpgradePlan
    ? [
        {
          key: 'stale_parse',
          count: effectiveUpgradePlan.counts.stale_parse,
          label: t('upgradeCountStaleParse', { count: effectiveUpgradePlan.counts.stale_parse }),
        },
        {
          key: 'missing_chunks',
          count: effectiveUpgradePlan.counts.missing_chunks,
          label: t('upgradeCountMissingChunks', { count: effectiveUpgradePlan.counts.missing_chunks }),
        },
        {
          key: 'stale_embeddings',
          count: effectiveUpgradePlan.counts.stale_embeddings,
          label: t('upgradeCountStaleEmbeddings', { count: effectiveUpgradePlan.counts.stale_embeddings }),
        },
        {
          key: 'stale_tags',
          count: effectiveUpgradePlan.counts.stale_tags,
          label: t('upgradeCountStaleTags', { count: effectiveUpgradePlan.counts.stale_tags }),
        },
        {
          key: 'missing_parsed_files',
          count: effectiveUpgradePlan.counts.missing_parsed_files,
          label: t('upgradeCountMissingParsed', { count: effectiveUpgradePlan.counts.missing_parsed_files }),
        },
        {
          key: 'truncated_docs',
          count: effectiveUpgradePlan.counts.truncated_docs,
          label: t('upgradeCountTruncated', { count: effectiveUpgradePlan.counts.truncated_docs }),
        },
        {
          key: 'quarantine_retryable',
          count: effectiveUpgradePlan.counts.quarantine_retryable,
          label: t('upgradeCountQuarantine', { count: effectiveUpgradePlan.counts.quarantine_retryable }),
        },
      ].filter((c) => c.count > 0)
    : [];
  const upgradeProgressPct =
    activeUpgradeJob && activeUpgradeJob.total > 0
      ? Math.min(100, Math.round((activeUpgradeJob.current / activeUpgradeJob.total) * 100))
      : 0;

  return (
    <div className="space-y-4">
      {doctor?.cloud_sync_warning && (
        <div
          role="alert"
          className="rounded-xl border p-3.5 text-xs font-medium"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          {doctor.cloud_sync_warning}
        </div>
      )}

      {updateInfo?.restart_required && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border p-3.5 text-xs font-medium"
          style={{ background: 'var(--warn-bg)', borderColor: 'var(--border)', color: 'var(--warn)' }}
        >
          <div className="flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>{t('restartRequiredBanner')}</span>
          </div>
          {onTriggerRestart && (
            <button
              type="button"
              disabled={restartBusy}
              onClick={() => void onTriggerRestart()}
              className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent-solid)' }}
            >
              <RefreshCw className={`h-3 w-3 ${restartBusy ? 'animate-spin' : ''}`} />
              <span>{t('restartNowBtn')}</span>
            </button>
          )}
        </div>
      )}

      {/* 4 Sub-Tabs Bar */}
      <div
        className="flex flex-wrap gap-1.5 rounded-xl border p-1.5"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        role="tablist"
      >
        {subTabs.map((item) => {
          const Icon = item.icon;
          const active = subTab === item.id;
          return (
            <button
              key={item.id}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setSubTab(item.id)}
              className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition-colors"
              style={{
                background: active ? 'var(--accent-soft)' : 'transparent',
                color: active ? 'var(--accent)' : 'var(--text-muted)',
              }}
            >
              <Icon className="h-3.5 w-3.5" />
              <span>{item.label}</span>
            </button>
          );
        })}
      </div>

      {/* Sub-Tab 1: Quick Start & MCP */}
      {subTab === 'quickstart' && (
        <div className="space-y-4">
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

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-3 flex flex-wrap items-center gap-3">
              <DocVaultLogo className="h-10 w-10 shrink-0" />
              <div className="min-w-0 flex-1">
                <h3 className="text-sm font-semibold">{t('desktopAutoOpenSectionTitle')}</h3>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                  {t('desktopAutoOpenSectionDesc')}
                </p>
              </div>
              {onTriggerShutdown && (
                <button
                  type="button"
                  disabled={busy || shutdownBusy || restartBusy}
                  onClick={() => setStopServerConfirmOpen(true)}
                  className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium disabled:opacity-40"
                  style={{ borderColor: 'var(--border)', color: 'var(--danger)', background: 'var(--surface-alt)' }}
                >
                  <Power className="h-3.5 w-3.5" />
                  <span>{t('stopServerBtn')}</span>
                </button>
              )}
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

              <div
                className="flex flex-col justify-between gap-2.5 rounded-lg border p-3 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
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
                    <div
                      className="mt-1.5 truncate font-mono text-[11px]"
                      style={{ color: 'var(--text-muted)' }}
                      title={status.desktop_shortcut.path}
                    >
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
                        const res = await apiPost<{ ok: boolean; path?: string }>('/api/system/create-shortcut', {
                          mode: shortcutMode,
                        });
                        notify(t('shortcutCreatedOk', { path: res.path || 'Desktop' }), 'ok');
                        await onRefresh();
                      } catch (err) {
                        notify(err instanceof Error ? err.message : String(err), 'err');
                      } finally {
                        setBusy(false);
                      }
                    }}
                    className="rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
                    style={{ background: 'var(--accent-solid)' }}
                  >
                    {t('shortcutCreateBtn')}
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold">{t('mcpWorkspaceTitle')}</h3>
                <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
                  {t('mcpWorkspaceDesc')}
                </p>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleAction(() => apiPost('/api/connect-sync'), t('resyncMcpOk'))}
                  className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  {t('resyncMcpBtn')}
                </button>
                {(connectInfo?.antigravity_json || connectInfo?.cursor_json) && (
                  <button
                    type="button"
                    aria-label={t('copyMcpJsonBtn')}
                    onClick={() =>
                      void copyText(
                        '.mcp.json',
                        connectInfo.antigravity_json || connectInfo.cursor_json,
                        'mcp-json',
                      )
                    }
                    className="inline-flex min-h-6 min-w-6 items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    {copiedId === 'mcp-json' ? (
                      <Check className="h-3.5 w-3.5" style={{ color: 'var(--ok)' }} />
                    ) : (
                      <Copy className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                    )}
                    {copiedId === 'mcp-json' ? t('copiedShortLabel') : t('copyMcpJsonBtn')}
                  </button>
                )}
                {connectInfo?.agent_prompt && (
                  <button
                    type="button"
                    aria-label={t('copyPromptBtn')}
                    onClick={() => void copyText(t('agentPromptLabel'), connectInfo.agent_prompt, 'agent-prompt')}
                    className="inline-flex min-h-6 min-w-6 items-center gap-1 rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
                    style={{ background: 'var(--accent-solid)' }}
                  >
                    {copiedId === 'agent-prompt' ? (
                      <Check className="h-3.5 w-3.5" />
                    ) : (
                      <Copy className="h-3.5 w-3.5" />
                    )}
                    {copiedId === 'agent-prompt' ? t('copiedShortLabel') : t('copyPromptBtn')}
                  </button>
                )}
              </div>
            </div>

            {connectInfo?.workspace_clients && Object.keys(connectInfo.workspace_clients).length > 0 && (
              <div className="mb-3 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                {Object.entries(connectInfo.workspace_clients).map(([client, info]) => {
                  const ok = Boolean(info.registered && info.paths_current);
                  return (
                    <div
                      key={client}
                      className="rounded-lg border p-2.5 text-xs"
                      style={{ borderColor: ok ? 'var(--ok)' : 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="flex items-center justify-between gap-2 font-semibold">
                        <span>{CLIENT_LABELS[client] || client}</span>
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{
                            background: ok ? 'var(--ok-bg)' : 'var(--warn-bg)',
                            color: ok ? 'var(--ok)' : 'var(--warn)',
                          }}
                        >
                          {ok ? t('mcpWorkspaceReadyBadge') : t('mcpWorkspaceStaleBadge')}
                        </span>
                      </div>
                      <div
                        className="mt-1 truncate font-mono text-[10px]"
                        style={{ color: 'var(--text-muted)' }}
                        title={info.path}
                      >
                        {info.rel_path}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}

            {connectInfo?.any_global_registered && (
              <div
                className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)' }}
              >
                <span className="min-w-0 flex-1 text-[11px]" style={{ color: 'var(--text)' }}>
                  {t('mcpGlobalCleanupNotice')}
                </span>
                <button
                  type="button"
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      const res = await apiPost<{ removed_count?: number }>('/api/connect-unregister-all', {});
                      notify(t('mcpUnregisterAllGlobalOk', { count: res.removed_count ?? 0 }), 'ok');
                      await onRefresh();
                      await loadAll();
                    } catch (err) {
                      notify(err instanceof Error ? err.message : String(err), 'err');
                    } finally {
                      setBusy(false);
                    }
                  }}
                  className="shrink-0 rounded-md px-2.5 py-1 text-[11px] font-medium text-white disabled:opacity-40"
                  style={{ background: 'var(--danger-solid)' }}
                >
                  {t('mcpUnregisterAllGlobalBtn')}
                </button>
              </div>
            )}

            {(connectInfo?.http_mcp_url ||
              status?.http_mcp_url ||
              connectInfo?.http_mcp_enabled !== undefined ||
              status?.http_mcp_enabled !== undefined ||
              connectInfo?.apple_vision_available !== undefined ||
              status?.apple_vision_available !== undefined) && (
              <div
                className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div className="flex min-w-0 flex-wrap items-center gap-2">
                  <span className="font-semibold">{t('httpMcpLabel')}:</span>
                  <span
                    className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{
                      background: (connectInfo?.http_mcp_enabled ?? status?.http_mcp_enabled) ? 'var(--ok-bg)' : 'var(--surface-alt)',
                      color: (connectInfo?.http_mcp_enabled ?? status?.http_mcp_enabled) ? 'var(--ok)' : 'var(--text-muted)',
                    }}
                  >
                    {(connectInfo?.http_mcp_enabled ?? status?.http_mcp_enabled)
                      ? t('httpMcpEnabledBadge')
                      : t('httpMcpDisabledBadge')}
                  </span>
                  {(connectInfo?.http_mcp_url || status?.http_mcp_url) && (
                    <span className="inline-flex min-w-0 items-center gap-1">
                      <code className="truncate font-mono text-[11px]">
                        {connectInfo?.http_mcp_url || status?.http_mcp_url}
                      </code>
                      <button
                        type="button"
                        onClick={() =>
                          void copyText(
                            t('httpMcpLabel'),
                            connectInfo?.http_mcp_url || status?.http_mcp_url || '',
                          )
                        }
                        aria-label={t('copyBtn')}
                        className="shrink-0 rounded p-1 dv-hover"
                      >
                        <Copy className="h-3 w-3" style={{ color: 'var(--accent)' }} />
                      </button>
                    </span>
                  )}
                </div>
                {(connectInfo?.apple_vision_available !== undefined || status?.apple_vision_available !== undefined) && (
                  <span
                    className="rounded px-2 py-0.5 text-[10px] font-medium"
                    style={{
                      background: (connectInfo?.apple_vision_available ?? status?.apple_vision_available) ? 'var(--ok-bg)' : 'var(--surface-alt)',
                      color: (connectInfo?.apple_vision_available ?? status?.apple_vision_available) ? 'var(--ok)' : 'var(--text-muted)',
                    }}
                  >
                    {t('appleVisionBadge')}:{' '}
                    {(connectInfo?.apple_vision_available ?? status?.apple_vision_available)
                      ? t('appleVisionAvailable')
                      : t('appleVisionUnavailable')}
                  </span>
                )}
              </div>
            )}

            {connectInfo && (
              <details className="rounded-lg border p-2.5 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <summary className="cursor-pointer font-medium" style={{ color: 'var(--text-muted)' }}>
                  {t('mcpGlobalSectionSummary')}
                </summary>
                <div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                  {Object.entries(connectInfo.registered_clients).map(([client, reg]) => (
                    <div
                      key={client}
                      className="flex flex-col justify-between gap-2 rounded-lg border p-3 text-xs"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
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
                            void handleAction(
                              () => apiPost('/api/connect-register', { client }),
                              t('mcpRegisteredOk', { client: CLIENT_LABELS[client] || client }),
                            )
                          }
                          className="flex-1 rounded border px-2 py-1 text-[11px] font-medium"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          {reg ? t('mcpUpdateBtn') : t('mcpRegisterBtn')}
                        </button>
                        {reg && (
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void handleAction(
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
              </details>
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
        </div>
      )}

      {/* Sub-Tab 2: Folders & Export */}
      {subTab === 'folders' && (
        <div className="space-y-4">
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

            <form onSubmit={handleAddWatchedFolder} className="mb-3 space-y-2 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <input
                  type="text"
                  value={newWatchPath}
                  onChange={(e) => setNewWatchPath(e.target.value)}
                  placeholder={t('watchedPathPlaceholder')}
                  className="min-w-60 flex-1 rounded-lg border px-2.5 py-1.5 outline-none"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                />
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleBrowseWatchedFolder()}
                  className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-40"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  <FolderOpen className="h-3.5 w-3.5" />
                  {t('watchedBrowseBtn')}
                </button>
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
                  style={{ background: 'var(--accent-solid)' }}
                >
                  <FolderPlus className="h-3.5 w-3.5" />
                  {t('watchedAddBtn')}
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-4 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                <label className="flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={newWatchRecursive}
                    onChange={(e) => setNewWatchRecursive(e.target.checked)}
                  />
                  <span>{t('watchedRecursiveLabel')}</span>
                </label>
                <label className="flex cursor-pointer items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={newWatchPreserveSub}
                    onChange={(e) => setNewWatchPreserveSub(e.target.checked)}
                  />
                  <span>{newWatchPreserveSub ? t('watchedSubfoldersPreserve') : t('watchedSubfoldersAutoSort')}</span>
                </label>
              </div>
            </form>

            <div
              className="mb-3 flex flex-wrap items-center justify-between gap-3 rounded-lg border p-2.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <div className="min-w-0 flex-1">
                <label className="flex cursor-pointer items-center gap-2 font-medium">
                  <input
                    type="checkbox"
                    checked={hwInfo?.auto_watch_archive ?? status?.auto_watch_archive ?? true}
                    disabled={busy}
                    onChange={(e) =>
                      void handleAction(
                        () => apiPatch('/api/system/preferences', { auto_watch_archive: e.target.checked }),
                        t('watchedSettingsSavedOk'),
                      )
                    }
                  />
                  <span>{t('autoWatchArchiveLabel')}</span>
                </label>
                <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('autoWatchArchiveDesc')}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('fallbackScanIntervalLabel')}
                </span>
                <input
                  type="number"
                  min={5}
                  max={3600}
                  value={scanIntervalInput}
                  disabled={busy}
                  onChange={(e) => setScanIntervalInput(e.target.value)}
                  onBlur={() => {
                    const parsed = Math.max(5, Math.min(3600, parseInt(scanIntervalInput, 10) || 30));
                    setScanIntervalInput(String(parsed));
                    if (parsed !== (hwInfo?.fallback_scan_interval_sec ?? 30)) {
                      void handleAction(
                        () => apiPatch('/api/system/preferences', { fallback_scan_interval_sec: parsed }),
                        t('watchedSettingsSavedOk'),
                      );
                    }
                  }}
                  className="w-16 rounded border px-1.5 py-1 text-xs outline-none"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                />
              </div>
            </div>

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
                      <span
                        className="rounded px-1.5 py-0.5 text-[10px]"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                      >
                        {wf.mode === 'move' ? t('watchedModeMove') : t('watchedModeCopy')}
                      </span>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void handleAction(
                            () => apiPatch(`/api/watched-folders/${encodeURIComponent(wf.id)}`, { recursive: !wf.recursive }),
                            t('watchedSettingsSavedOk'),
                          )
                        }
                        className="rounded px-1.5 py-0.5 text-[10px]"
                        style={{
                          background: wf.recursive ? 'var(--accent-soft)' : 'var(--surface-alt)',
                          color: wf.recursive ? 'var(--accent)' : 'var(--text-muted)',
                        }}
                      >
                        {t('watchedRecursiveLabel')}: {wf.recursive ? 'ON' : 'OFF'}
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() =>
                          void handleAction(
                            () =>
                              apiPatch(`/api/watched-folders/${encodeURIComponent(wf.id)}`, {
                                preserve_subfolders: !wf.preserve_subfolders,
                              }),
                            t('watchedSettingsSavedOk'),
                          )
                        }
                        className="rounded px-1.5 py-0.5 text-[10px]"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                      >
                        {wf.preserve_subfolders ? t('watchedSubfoldersPreserve') : t('watchedSubfoldersAutoSort')}
                      </button>
                      {wf.target_topic && (
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px]"
                          style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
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
                      aria-label={wf.path}
                      checked={wf.enabled}
                      disabled={busy}
                      onChange={() =>
                        void handleAction(
                          () => apiPatch(`/api/watched-folders/${encodeURIComponent(wf.id)}`, { enabled: !wf.enabled }),
                          t('watchedUpdatedOk'),
                        )
                      }
                    />
                    <button
                      type="button"
                      disabled={busy}
                      aria-label={t('deleteItem')}
                      title={t('deleteItem')}
                      onClick={() =>
                        void handleAction(
                          () => apiDelete(`/api/watched-folders/${encodeURIComponent(wf.id)}`),
                          t('watchedRemovedOk'),
                        )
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

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <h3 className="mb-2 text-sm font-semibold">{t('obsidianHeader')}</h3>
            <p className="mb-3 text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('obsidianDesc')}
            </p>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  void handleAction(() => apiPost('/api/export/obsidian?export_plain=false'), t('obsidianUpdateEncOk'))
                }
                className="rounded-lg border px-2.5 py-1.5 text-xs font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                {t('obsidianUpdateEncBtn')}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() =>
                  void handleAction(() => apiPost('/api/export/obsidian?export_plain=true'), t('obsidianExportPlainOk'))
                }
                className="rounded-lg px-2.5 py-1.5 text-xs font-medium text-white"
                style={{ background: 'var(--accent-solid)' }}
              >
                {t('obsidianExportPlainBtn')}
              </button>
            </div>
            <div className="mt-3 flex flex-wrap gap-3 border-t pt-3 text-xs" style={{ borderColor: 'var(--border)' }}>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleDownload('/api/export/registry.csv', 'harness_registry.csv')}
                className="inline-flex items-center gap-1 underline disabled:opacity-40"
                style={{ color: 'var(--accent)' }}
              >
                <Download className="h-3.5 w-3.5" /> {t('registryCsvLink')}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleDownload('/api/export/registry.xlsx', 'harness_registry.xlsx')}
                className="inline-flex items-center gap-1 underline disabled:opacity-40"
                style={{ color: 'var(--accent)' }}
              >
                <Download className="h-3.5 w-3.5" /> {t('registryXlsxLink')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Sub-Tab 3: Vault & Backups */}
      {subTab === 'vault' && (
        <div className="grid gap-4 lg:grid-cols-2">
          <div className="space-y-4">
            <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
              <div className="mb-2 flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-sm font-semibold">
                  <Shield className="h-4 w-4" style={{ color: 'var(--ok)' }} />
                  {t('vaultSectionTitle')}
                </div>
                {isVaultEncrypted && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleLockVault()}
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
                  <code>{isVaultEncrypted ? t('vaultEnabledWord') : t('vaultDisabledWord')}</code>{' '}
                  ({t('vaultKeyLabel')} <code>{recoveryStatus?.key_source || vaultStatus?.key_source || status?.key_source || 'auto'}</code>)
                </li>
                <li>{t('vaultSpotlightHidden')}</li>
              </ul>

              {recoveryStatus && (
                <div
                  className="mt-3 rounded-lg border p-2.5 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="mb-1.5 flex items-center gap-1.5 font-semibold" style={{ color: 'var(--text)' }}>
                    <ShieldCheck className="h-3.5 w-3.5" style={{ color: 'var(--ok)' }} />
                    <span>{t('vaultKeyLabel')}</span>
                    <code className="rounded px-1 py-0.5" style={{ background: 'var(--surface-alt)' }}>
                      {recoveryStatus.key_source}
                    </code>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <span
                      className="rounded px-1.5 py-0.5"
                      style={{
                        background: recoveryStatus.keyring_has_key ? 'var(--ok-bg)' : 'var(--surface-alt)',
                        color: recoveryStatus.keyring_has_key ? 'var(--ok)' : 'var(--text-muted)',
                      }}
                    >
                      Keyring: {recoveryStatus.keyring_has_key ? t('vaultEnabledWord') : t('vaultDisabledWord')}
                    </span>
                    <span
                      className="rounded px-1.5 py-0.5"
                      style={{
                        background: recoveryStatus.env_key_set ? 'var(--ok-bg)' : 'var(--surface-alt)',
                        color: recoveryStatus.env_key_set ? 'var(--ok)' : 'var(--text-muted)',
                      }}
                    >
                      HARNESS_MASTER_KEY: {recoveryStatus.env_key_set ? t('vaultEnabledWord') : t('vaultDisabledWord')}
                    </span>
                    <span
                      className="rounded px-1.5 py-0.5"
                      style={{
                        background: recoveryStatus.enc_db_exists ? 'var(--ok-bg)' : 'var(--warn-bg)',
                        color: recoveryStatus.enc_db_exists ? 'var(--ok)' : 'var(--warn)',
                      }}
                    >
                      AES-256-GCM: {recoveryStatus.enc_db_exists ? t('vaultEnabledWord') : t('vaultDisabledWord')}
                    </span>
                    <span
                      className="rounded px-1.5 py-0.5"
                      style={{
                        background: vaultStatus?.recovery_key_backed_up ? 'var(--ok-bg)' : 'var(--warn-bg)',
                        color: vaultStatus?.recovery_key_backed_up ? 'var(--ok)' : 'var(--warn)',
                      }}
                    >
                      {vaultStatus?.recovery_key_backed_up
                        ? t('recoveryKeyBackedUpBadge')
                        : t('recoveryKeyNotBackedUpBadge')}
                    </span>
                  </div>
                  {recoveryStatus.vault_id && (
                    <div className="mt-1.5 font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>
                      Vault ID: {recoveryStatus.vault_id}
                    </div>
                  )}
                </div>
              )}

              <div className="mt-3 flex flex-wrap items-center gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
                {isVaultEncrypted && onOpenRecoveryKey && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={onOpenRecoveryKey}
                    className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium text-white"
                    style={{ background: 'var(--accent-solid)' }}
                  >
                    <KeyRound className="h-3 w-3" />
                    {t('recoveryKeyOpenBtn')}
                  </button>
                )}
                {isVaultEncrypted && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => {
                      setRekeyErr('');
                      setRekeyModalOpen(true);
                    }}
                    className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <KeyRound className="h-3 w-3" style={{ color: 'var(--accent)' }} />
                    {t('rekeyVaultTitle')}
                  </button>
                )}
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
                {onTriggerShutdown && (
                  <button
                    type="button"
                    disabled={busy || shutdownBusy || restartBusy}
                    onClick={() => setStopServerConfirmOpen(true)}
                    className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-[11px] font-medium disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', color: 'var(--danger)', background: 'var(--surface-alt)' }}
                  >
                    <Power className="h-3 w-3" />
                    {t('stopServerBtn')}
                  </button>
                )}
              </div>
            </div>
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <DatabaseBackup className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                {t('backupsTitle', { count: backups.length })}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleAction(() => apiPost('/api/backup'), t('backupCreatedOk'))}
                  className="rounded-lg border px-2.5 py-1 text-xs font-medium disabled:opacity-40"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  {t('backupNowBtn')}
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void handleAction(() => apiPost('/api/backups/full'), t('fullBackupCreatedOk'))}
                  className="rounded-lg px-2.5 py-1 text-xs font-medium text-white disabled:opacity-40"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('fullBackupNowBtn')}
                </button>
              </div>
            </div>
            <div className="max-h-72 space-y-1.5 overflow-auto text-xs">
              {backups.map((b) => {
                const isBundle = b.kind === 'full_bundle' || b.name.endsWith('.zip');
                return (
                  <div
                    key={b.name}
                    className="flex items-center justify-between gap-2 rounded-md border px-2.5 py-2"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-medium">{b.name}</span>
                        {isBundle && (
                          <span
                            className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                            style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                          >
                            {t('backupKindFullZip')}
                          </span>
                        )}
                      </div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {(b.size_bytes / 1024).toFixed(0)} KB · {b.encrypted ? 'AES-GCM' : 'SQLite'} · {b.modified_at.slice(0, 16)}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        disabled={busy}
                        aria-label={t('backupDownloadBtn')}
                        title={t('backupDownloadBtn')}
                        onClick={() => void handleDownload(`/api/backups/${encodeURIComponent(b.name)}/download`, b.name)}
                        className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <Download className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => setRestoreTarget(b)}
                        className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <ArchiveRestore className="h-3 w-3" />
                        {t('backupRestoreBtn')}
                      </button>
                    </div>
                  </div>
                );
              })}
              {backups.length === 0 && (
                <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
                  {t('backupsEmpty')}
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* Sub-Tab 4: Diagnostics & Logs */}
      {subTab === 'diagnostics' && (
        <div className="space-y-4">
          <ModulesSettingsCard
            vaultLocked={vaultStatus?.vault_locked}
            onChanged={async () => {
              await onRefresh();
              await loadAll();
            }}
            notify={notify}
          />
          {hwInfo && (
            <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2 text-sm font-semibold">
                  <Cpu className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                  <span>{t('hardwareSectionTitle')}</span>
                  <span
                    className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{
                      background: hwInfo.guard_status.gpu_circuit_open ? 'var(--warn-bg)' : 'var(--ok-bg)',
                      color: hwInfo.guard_status.gpu_circuit_open ? 'var(--warn)' : 'var(--ok)',
                    }}
                  >
                    {hwInfo.guard_status.gpu_circuit_open ? t('hardwareGpuFallbackActive') : t('hardwareGuardsOk')}
                  </span>
                  <span
                    aria-live="polite"
                    className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                  >
                    {(() => {
                      const rawMax = Math.max(1, hwInfo.compute_plan.ingest_workers);
                      const dynLim = Number(hwInfo.guard_status.dynamic_workers_limit ?? 0);
                      const effectiveCap = Math.min(dynLim > 0 ? dynLim : rawMax, rawMax);
                      const activeSlots = Math.max(0, Number(hwInfo.guard_status.active_ingest_slots ?? 0));
                      return t('hardwareLivePressure', {
                        level: formatPressureLevel(hwInfo.guard_status.pressure_level, t),
                        slots: activeSlots,
                        max: effectiveCap,
                      });
                    })()}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <label className="flex items-center gap-1.5">
                    <span style={{ color: 'var(--text-muted)' }}>{t('hardwareProfileLabel')}</span>
                    <select
                      value={hwInfo.compute_plan.profile}
                      disabled={busy}
                      onChange={(e) =>
                        void handleAction(
                          () => apiPatch('/api/system/preferences', { performance_profile: e.target.value }),
                          t('hardwareSavedOk'),
                        )
                      }
                      className="rounded-md border px-2 py-1 text-xs"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                    >
                      <option value="auto">{t('profileAuto')}</option>
                      <option value="max">{t('profileMax')}</option>
                      <option value="balanced">{t('profileBalanced')}</option>
                      <option value="eco">{t('profileEco')}</option>
                    </select>
                  </label>
                  <label className="flex items-center gap-1.5">
                    <span style={{ color: 'var(--text-muted)' }}>{t('hardwareDeviceLabel')}</span>
                    <select
                      value={hwInfo.compute_plan.requested_device}
                      disabled={busy || hwInfo.hardware.is_mac}
                      onChange={(e) =>
                        void handleAction(
                          () => apiPatch('/api/system/preferences', { performance_device: e.target.value }),
                          t('hardwareSavedOk'),
                        )
                      }
                      className="rounded-md border px-2 py-1 text-xs disabled:opacity-50"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                    >
                      <option value="auto">{t('deviceAuto')}</option>
                      <option value="cpu">{t('deviceCpu')}</option>
                      <option value="gpu">{t('deviceGpu')}</option>
                    </select>
                  </label>
                  <button
                    type="button"
                    aria-busy={calibrating || Boolean(hwInfo?.calibration_running)}
                    disabled={
                      busy ||
                      calibrating ||
                      Boolean(hwInfo?.calibration_running) ||
                      (activeJobs?.length ?? 0) > 0 ||
                      Boolean(vaultStatus?.vault_locked)
                    }
                    onClick={() => void handleCalibrateHardware()}
                    className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs font-medium disabled:opacity-50"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                  >
                    <Gauge className="h-3.5 w-3.5" />
                    <span>{calibrating || hwInfo?.calibration_running ? t('hardwareCalibrating') : t('hardwareCalibrateBtn')}</span>
                  </button>
                </div>
              </div>

              <div className="grid gap-2 text-xs sm:grid-cols-2 lg:grid-cols-4">
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    CPU / RAM
                  </div>
                  <div className="mt-0.5 font-medium">
                    {hwInfo.hardware.physical_cores}c/{hwInfo.hardware.logical_cores}t ·{' '}
                    {(hwInfo.guard_status.available_ram_mb / 1024).toFixed(1)}/
                    {(hwInfo.hardware.total_ram_mb / 1024).toFixed(1)} GB
                  </div>
                </div>
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    GPU / Provider
                  </div>
                  <div
                    className="mt-0.5 truncate font-medium"
                    title={
                      hwInfo.hardware.gpu_name
                        ? `${hwInfo.hardware.gpu_name} (${hwInfo.compute_plan.onnx_provider_name})`
                        : hwInfo.compute_plan.onnx_provider_name
                    }
                  >
                    {hwInfo.compute_plan.active_device.toUpperCase()} · {formatProviderLabel(hwInfo.compute_plan.onnx_provider_name)}
                    {hwInfo.hardware.vram_total_mb > 0 ? ` (${hwInfo.hardware.vram_total_mb} MB)` : ''}
                  </div>
                </div>
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('hardwareWorkersLabel')} / {t('hardwareOcrPoolLabel')} / {t('hardwareBatchLabel')}
                  </div>
                  <div className="mt-0.5 font-medium">
                    {hwInfo.compute_plan.ingest_workers}w · {hwInfo.compute_plan.ocr_pool_size}×{hwInfo.compute_plan.ocr_workers} ·{' '}
                    {hwInfo.compute_plan.embed_batch_size}
                  </div>
                </div>
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('hardwareVramLabel')} / {t('hardwareRamGuardLabel')} / {t('hardwareTimeoutLabel')}
                  </div>
                  <div className="mt-0.5 font-medium">
                    {hwInfo.compute_plan.vram_limit_mb > 0 ? `${hwInfo.compute_plan.vram_limit_mb} MB` : 'CPU'} ·{' '}
                    {hwInfo.compute_plan.min_free_ram_mb} MB · {hwInfo.compute_plan.parse_timeout_sec}s
                  </div>
                </div>
              </div>

              {hwInfo.calibration?.ok && (() => {
                const rawProvider = hwInfo.calibration.best_provider || hwInfo.compute_plan.onnx_provider_name;
                return (
                  <div
                    aria-live="polite"
                    className="mt-2 text-[11px]"
                    style={{ color: 'var(--text-muted)' }}
                    title={rawProvider}
                  >
                    {t('hardwareCalibrationSummary', {
                      provider: formatProviderLabel(rawProvider),
                      threads: hwInfo.calibration.best_onnx_threads ?? hwInfo.compute_plan.onnx_threads,
                      tps: Number(hwInfo.calibration.throughput_texts_per_sec ?? 0).toFixed(1),
                    })}
                  </div>
                );
              })()}

              {hwInfo.hardware.gpu_detected_without_runtime && (
                <div
                  role="alert"
                  className="mt-2.5 rounded-md p-2 text-[11px]"
                  style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
                >
                  {t('hardwareGpuMissingHint', {
                    name: hwInfo.hardware.gpu_name,
                    vram: hwInfo.hardware.vram_total_mb,
                  })}
                </div>
              )}
            </div>
          )}

          <div className="grid gap-4 lg:grid-cols-2">
            <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-sm font-semibold">
                  <Wrench className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                  <span>{t('diagnosticsTitle')}</span>
                </div>
                <div className="flex flex-wrap gap-1.5 text-xs">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleAction(() => apiPost('/api/system/reconcile'), t('reconcileOk'))}
                    className="rounded-md border px-2.5 py-1 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    {t('reconcileBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleAction(() => apiPost('/api/system/reanalyze'), t('reanalyzeOk'))}
                    className="rounded-md border px-2.5 py-1 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    {t('reanalyzeBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleCopyDiagnostics()}
                    className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <Copy className="h-3 w-3" />
                    <span>{t('copyDiagnosticsBtn')}</span>
                  </button>
                  <button
                    type="button"
                    disabled={lintBusy}
                    onClick={() => void handleRunLint()}
                    className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium disabled:opacity-50"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <ShieldCheck className="h-3 w-3" />
                    <span>{t('archiveLintBtn')}</span>
                  </button>
                  <button
                    type="button"
                    disabled={resettingStuck}
                    onClick={() => void handleResetStuck()}
                    className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium disabled:opacity-50"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--warn)' }}
                  >
                    <RefreshCw className={`h-3 w-3 ${resettingStuck ? 'animate-spin' : ''}`} />
                    <span>{t('resetStuckBtn')}</span>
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
                    <div role="alert" className="rounded-md p-2" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                      {doctor.missing.join(' | ')}
                    </div>
                  )}
                  {doctor.recommendations && doctor.recommendations.length > 0 && (
                    <ul className="list-disc space-y-0.5 pl-4 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                      {doctor.recommendations.map((rec, idx) => (
                        <li key={idx}>{rec}</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>

            <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold">{t('updatesTitle')}</h3>
                <div className="flex flex-wrap gap-1.5 text-xs">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={async () => {
                      setBusy(true);
                      try {
                        const res = await apiGet<SystemUpdateInfo>('/api/system/update-check?fetch=1');
                        setUpdateInfo(res);
                        notify(res.message, res.ok ? 'ok' : 'err');
                      } catch (err) {
                        notify(err instanceof Error ? err.message : String(err), 'err');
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
                      onClick={() => void handleAction(() => apiPost('/api/system/update-apply'), t('updateAppliedOk'))}
                      className="rounded-md px-2.5 py-1 font-medium text-white"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      {t('updateNowBtn')}
                    </button>
                  )}
                  {updateInfo?.update_available && !updateInfo?.can_auto_update && updateInfo?.can_autostash_update && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() =>
                        void handleAction(
                          () => apiPost('/api/system/update-apply', { autostash: true }),
                          t('updateAutostashOk'),
                        )
                      }
                      className="rounded-md px-2.5 py-1 font-medium text-white"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      {t('updateAutostashBtn')}
                    </button>
                  )}
                  {updateInfo?.restart_required && onTriggerRestart && (
                    <button
                      type="button"
                      disabled={restartBusy}
                      onClick={() => void onTriggerRestart()}
                      className="inline-flex items-center gap-1 rounded-md px-2.5 py-1 font-medium text-white disabled:opacity-50"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      <RefreshCw className={`h-3 w-3 ${restartBusy ? 'animate-spin' : ''}`} />
                      <span>{t('restartNowBtn')}</span>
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
                {(updateInfo?.remote_commit || updateInfo?.remote_version) && (
                  <div
                    className="rounded-md border px-2 py-1 font-mono text-[11px]"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                  >
                    {t('updateLocalVsRemote', {
                      localVer: updateInfo.current_version || '?',
                      localCommit: updateInfo.current_commit || '—',
                      remoteVer: updateInfo.remote_version ? `v${updateInfo.remote_version.replace(/^v/i, '')}` : 'GitHub',
                      remoteCommit: updateInfo.remote_commit || '—',
                    })}
                  </div>
                )}
                {updateInfo?.knowledge_base_protected !== false && (
                  <div
                    className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium"
                    style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
                  >
                    <ShieldCheck className="h-3.5 w-3.5 shrink-0" />
                    <span>{t('updateKbProtectedBadge')}</span>
                  </div>
                )}
                {updateInfo?.message && <p>{updateInfo.message}</p>}
                {updateInfo?.update_kind === 'software_only' && !effectiveUpgradePlan?.needs_upgrade && (
                  <p
                    className="rounded-md px-2 py-1 text-[11px] font-medium"
                    style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
                  >
                    {t('updateSoftwareOnlyBadge')}
                  </p>
                )}
                {updateInfo?.pipeline_changes && updateInfo.pipeline_changes.length > 0 && (
                  <p
                    className="rounded-md px-2 py-1 text-[11px]"
                    style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                  >
                    {t('updatePipelineChangedBadge', { changes: updateInfo.pipeline_changes.join(', ') })}
                  </p>
                )}
                {(updateInfo?.suggest_reanalyze || effectiveUpgradePlan?.needs_upgrade) && (
                  <div
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md px-2 py-1.5 text-[11px]"
                    style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                  >
                    <span>{t('suggestReanalyzeHint')}</span>
                    {effectiveUpgradePlan?.needs_upgrade && (
                      <button
                        type="button"
                        disabled={busy || Boolean(activeUpgradeJob)}
                        onClick={() => void handleStartUpgrade('missing_only')}
                        className="shrink-0 rounded px-2 py-0.5 text-[11px] font-medium text-white disabled:opacity-40"
                        style={{ background: 'var(--accent-solid)' }}
                      >
                        {t('updateAnalyzeNewOnlyBtn', { count: effectiveUpgradePlan.total_affected_docs })}
                      </button>
                    )}
                  </div>
                )}
                {updateInfo?.dirty_files && updateInfo.dirty_files.length > 0 && (
                  <p
                    className="rounded-md px-2 py-1 text-[11px]"
                    style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
                  >
                    {t('updateDirtyFilesNotice', {
                      count: updateInfo.dirty_files.length,
                      files: updateInfo.dirty_files.slice(0, 6).join(', '),
                    })}
                  </p>
                )}
                {updateInfo?.conflicting_files && updateInfo.conflicting_files.length > 0 && (
                  <p
                    className="rounded-md px-2 py-1 text-[11px]"
                    style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                  >
                    {t('updateConflictsNotice', {
                      count: updateInfo.conflicting_files.length,
                      files: updateInfo.conflicting_files.slice(0, 6).join(', '),
                    })}
                  </p>
                )}
                {updateInfo?.changelog && updateInfo.changelog.length > 0 && (
                  <pre
                    className="max-h-24 overflow-auto rounded-md border p-2 text-[11px]"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                  >
                    {updateInfo.changelog.join('\n')}
                  </pre>
                )}
                <label className="flex cursor-pointer items-center gap-2 pt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  <input
                    type="checkbox"
                    checked={status?.updates_auto_check ?? true}
                    disabled={busy}
                    onChange={(e) =>
                      void handleAction(
                        () => apiPatch('/api/system/preferences', { updates_auto_check: e.target.checked }),
                        t('autoCheckUpdatesSavedOk'),
                      )
                    }
                  />
                  <span>{t('autoCheckUpdatesLabel')}</span>
                </label>
                <label className="flex items-center gap-2 pt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  <span>{t('checkIntervalHoursLabel')}</span>
                  <select
                    value={status?.updates_check_interval_hours ?? 24}
                    disabled={busy}
                    onChange={(e) =>
                      void handleAction(
                        () =>
                          apiPatch('/api/system/preferences', {
                            updates_check_interval_hours: Number(e.target.value),
                          }),
                        t('autoCheckUpdatesSavedOk'),
                      )
                    }
                    className="rounded-md border px-2 py-0.5 text-[11px]"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                  >
                    {[6, 12, 24, 48, 168].map((hours) => (
                      <option key={hours} value={hours}>
                        {hours}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="flex cursor-pointer items-center gap-2 pt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  <input
                    type="checkbox"
                    checked={status?.updates_auto_apply_lightweight ?? false}
                    disabled={busy}
                    onChange={(e) =>
                      void handleAction(
                        () =>
                          apiPatch('/api/system/preferences', {
                            updates_auto_apply_lightweight: e.target.checked,
                          }),
                        t('autoCheckUpdatesSavedOk'),
                      )
                    }
                  />
                  <span>{t('autoLightweightUpgradeLabel')}</span>
                </label>
              </div>
            </div>
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-2 flex flex-wrap items-start justify-between gap-2">
              <div>
                <div className="flex items-center gap-2 text-sm font-semibold">
                  <Sparkles className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                  <span>{t('upgradeCardTitle')}</span>
                </div>
                <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('upgradePipelineVersions', {
                    schema: effectiveUpgradePlan?.current_versions?.schema_version ?? status?.stats.schema_version ?? 5,
                    parse: effectiveUpgradePlan?.current_versions?.parse_version ?? 1,
                    chunks: effectiveUpgradePlan?.current_versions?.chunk_version ?? 1,
                    tags: effectiveUpgradePlan?.current_versions?.tag_version ?? 1,
                  })}
                </div>
              </div>
              <div className="flex flex-wrap gap-1.5 text-xs">
                <button
                  type="button"
                  disabled={busy || Boolean(activeUpgradeJob) || !effectiveUpgradePlan?.needs_upgrade}
                  onClick={() => void handleStartUpgrade('missing_only')}
                  className="rounded-md px-2.5 py-1 font-medium text-white disabled:opacity-40"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('upgradeMissingBtn')}
                </button>
                <button
                  type="button"
                  disabled={busy || Boolean(activeUpgradeJob) || (effectiveUpgradePlan?.total_documents ?? 0) === 0}
                  onClick={() => setConfirmAllOpen(true)}
                  className="rounded-md border px-2.5 py-1 font-medium disabled:opacity-40"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                >
                  {t('upgradeAllSafeBtn')}
                </button>
              </div>
            </div>

            <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
              {t('upgradeBannerGuarantee')}
            </p>

            {effectiveUpgradePlan && !effectiveUpgradePlan.needs_upgrade && (
              <div
                className="mt-2.5 inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium"
                style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
              >
                <CheckCircle2 className="h-3.5 w-3.5" />
                <span>{t('upgradeAllUpToDate')}</span>
              </div>
            )}

            {effectiveUpgradePlan?.needs_upgrade && upgradeChips.length > 0 && (
              <div className="mt-2.5 flex flex-wrap gap-1.5 text-[11px]">
                {upgradeChips.map((chip) => (
                  <span
                    key={chip.key}
                    className="rounded-md border px-2 py-0.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                  >
                    {chip.label}
                  </span>
                ))}
              </div>
            )}

            {effectiveUpgradePlan?.stale_parse_by_format &&
              Object.keys(effectiveUpgradePlan.stale_parse_by_format).length > 0 && (
                <div className="mt-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('upgradeFormatBreakdown', {
                    formats: Object.entries(effectiveUpgradePlan.stale_parse_by_format)
                      .map(([ext, cnt]) => `${ext}: ${cnt}`)
                      .join(', '),
                  })}
                </div>
              )}

            {(effectiveUpgradePlan?.counts.quarantine_retryable ?? 0) > 0 && (
              <label className="mt-2.5 flex cursor-pointer items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                <input
                  type="checkbox"
                  checked={includeQuarantine}
                  disabled={busy || Boolean(activeUpgradeJob)}
                  onChange={(e) => setIncludeQuarantine(e.target.checked)}
                />
                <span>
                  {t('upgradeIncludeQuarantineLabel', {
                    count: effectiveUpgradePlan?.counts.quarantine_retryable ?? 0,
                  })}
                </span>
              </label>
            )}

            {activeUpgradeJob && (
              <div
                className="mt-3 rounded-lg border p-2.5 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div className="mb-1.5 flex items-center justify-between gap-2">
                  <div className="min-w-0 flex-1 truncate font-medium">
                    {activeUpgradeJob.total > 0 ? `${activeUpgradeJob.current}/${activeUpgradeJob.total}` : '…'}
                    {activeUpgradeJob.detail ? ` · ${activeUpgradeJob.detail}` : ''}
                  </div>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void handleCancelUpgradeJob()}
                    className="shrink-0 rounded border px-2 py-0.5 text-[11px] font-medium disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                  >
                    {t('upgradeCancelJobBtn')}
                  </button>
                </div>
                <div
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={Math.max(1, activeUpgradeJob.total)}
                  aria-valuenow={activeUpgradeJob.current}
                  className="h-1.5 w-full overflow-hidden rounded-full"
                  style={{ background: 'var(--surface-alt)' }}
                >
                  <div
                    className="h-full transition-all"
                    style={{ width: `${upgradeProgressPct}%`, background: 'var(--accent)' }}
                  />
                </div>
              </div>
            )}

            <div className="mt-3 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
              <div className="mb-1.5 flex items-center gap-1.5 text-xs font-medium">
                <History className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                <span>{t('upgradeHistoryTitle')}</span>
              </div>
              {upgradeHistory.length === 0 ? (
                <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('upgradeHistoryEmpty')}
                </div>
              ) : (
                <div className="space-y-1.5">
                  {upgradeHistory.slice(0, 5).map((item) => (
                    <div
                      key={item.id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-[11px]"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="flex items-center gap-2">
                        <span className="font-mono" style={{ color: 'var(--text-muted)' }}>
                          {(item.created_at || '').slice(0, 16).replace('T', ' ')}
                        </span>
                        <span
                          className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                        >
                          {item.event_type === 'lightweight_auto_upgrade'
                            ? t('upgradeHistoryLightweight')
                            : String(item.details?.scope || 'missing_only')}
                        </span>
                      </div>
                      <span style={{ color: 'var(--text-muted)' }}>
                        {t('upgradeHistorySummary', {
                          updated: Number(item.details?.documents_updated ?? item.details?.parsed_cache_rebuilt ?? 0),
                          reparsed: Number(item.details?.reparsed ?? 0),
                          vlm: Number(item.details?.preserved_vlm_pages ?? 0),
                        })}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <ShieldCheck className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                <span>{t('archiveLintTitle')}</span>
                {lintResult && (
                  <span
                    className="rounded px-2 py-0.5 text-[10px] font-medium"
                    style={{
                      background: lintResult.total_findings === 0 ? 'var(--ok-bg)' : 'var(--warn-bg)',
                      color: lintResult.total_findings === 0 ? 'var(--ok)' : 'var(--warn)',
                    }}
                  >
                    {lintResult.total_findings === 0
                      ? t('archiveLintOk', { count: 0 })
                      : t('archiveLintFound', { count: lintResult.total_findings })}
                  </span>
                )}
              </div>
              <button
                type="button"
                disabled={lintBusy}
                onClick={() => void handleRunLint()}
                className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium disabled:opacity-50"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                <RefreshCw className={`h-3 w-3 ${lintBusy ? 'animate-spin' : ''}`} />
                {t('archiveLintBtn')}
              </button>
            </div>
            {!lintResult ? (
              <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
                {t('archiveLintNotRun')}
              </p>
            ) : (
              <div className="space-y-2 text-xs">
                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  {lintResult.checked_at && (
                    <span className="font-mono" style={{ color: 'var(--text-muted)' }}>
                      {lintResult.checked_at.slice(0, 19).replace('T', ' ')}
                    </span>
                  )}
                  {Object.entries(lintResult.summary || {}).map(([k, v]) => (
                    <span
                      key={k}
                      className="rounded border px-1.5 py-0.5 text-[10px] font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      {formatLintCheckLabel(k, t)}: {v}
                    </span>
                  ))}
                </div>
                {lintResult.findings.length > 0 && (
                  <div className="max-h-48 space-y-1 overflow-auto">
                    {lintResult.findings.slice(0, 50).map((f, idx) => {
                      const targetDocId = f.doc_id || f.ev?.d || '';
                      const targetPage = f.ev?.p && f.ev.p > 0 ? f.ev.p : 1;
                      const checkText = formatLintCheckLabel(f.check || f.code || f.kind, t);
                      return (
                        <div
                          key={idx}
                          className="flex flex-wrap items-center gap-2 rounded border px-2.5 py-1.5 text-[11px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <span
                            className="rounded px-1.5 py-0.5 text-[10px] font-semibold"
                            style={{
                              background: f.severity === 'error' || f.severity === 'high' ? 'var(--danger-bg)' : 'var(--warn-bg)',
                              color: f.severity === 'error' || f.severity === 'high' ? 'var(--danger)' : 'var(--warn)',
                            }}
                          >
                            {checkText}
                          </span>
                          {f.path && <code className="text-[10px]">{f.path}</code>}
                          <span className="min-w-0 flex-1">{f.message}</span>
                          {targetDocId && onOpenDoc && (
                            <button
                              type="button"
                              onClick={() => onOpenDoc(targetDocId, targetPage)}
                              className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-0.5 text-[10px] font-medium"
                              style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                            >
                              <ExternalLink className="h-2.5 w-2.5" />
                              {t('openDocJumpBtn')}
                            </button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-sm font-semibold">
                <Mail className="h-4 w-4" style={{ color: 'var(--accent)' }} />
                <span>{t('intakeLogTitle')}</span>
              </div>
              <div className="flex items-center gap-1.5 text-xs">
                <button
                  type="button"
                  disabled={imapBusy}
                  onClick={() => void handleSyncImap()}
                  className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium disabled:opacity-50"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  <RefreshCw className={`h-3 w-3 ${imapBusy ? 'animate-spin' : ''}`} />
                  {t('imapSyncBtn')}
                </button>
                <button
                  type="button"
                  disabled={busy}
                  aria-label={t('intakeLogTitle')}
                  title={t('intakeLogTitle')}
                  onClick={() => void loadAll()}
                  className="inline-flex items-center gap-1 rounded-md border px-2 py-1 font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  <RefreshCw className="h-3 w-3" />
                </button>
              </div>
            </div>
            {intakeLog.length === 0 ? (
              <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
                {t('intakeLogEmpty')}
              </p>
            ) : (
              <div className="max-h-60 overflow-auto rounded-lg border" style={{ borderColor: 'var(--border)' }}>
                <table className="w-full text-left text-[11px]">
                  <thead style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                    <tr>
                      <th className="px-2.5 py-1.5 font-medium">{t('intakeColChannel')}</th>
                      <th className="px-2.5 py-1.5 font-medium">{t('intakeColStatus')}</th>
                      <th className="px-2.5 py-1.5 font-medium">{t('intakeColFileRef')}</th>
                      <th className="px-2.5 py-1.5 font-medium">{t('intakeColExt')}</th>
                      <th className="px-2.5 py-1.5 font-medium">{t('intakeColTime')}</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y" style={{ borderColor: 'var(--border)' }}>
                    {intakeLog.map((entry, idx) => {
                      const st = (entry.status || '').toLowerCase();
                      const isErr = st.includes('err') || st.includes('fail') || st.includes('reject') || st.includes('block');
                      const ts = (entry.created_at || entry.timestamp || '').slice(0, 19).replace('T', ' ');
                      return (
                        <tr key={entry.id ?? idx} style={{ background: 'var(--bg)' }}>
                          <td className="px-2.5 py-1.5 font-medium">{entry.channel || '—'}</td>
                          <td className="px-2.5 py-1.5">
                            <span
                              className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                              style={{
                                background: isErr ? 'var(--danger-bg)' : 'var(--ok-bg)',
                                color: isErr ? 'var(--danger)' : 'var(--ok)',
                              }}
                            >
                              {entry.status || 'ok'}
                            </span>
                          </td>
                          <td className="px-2.5 py-1.5 font-mono text-[10px]">{entry.file_ref || entry.doc_id || '—'}</td>
                          <td className="px-2.5 py-1.5 font-mono text-[10px]">{entry.ext || '—'}</td>
                          <td className="px-2.5 py-1.5 font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>
                            {ts || '—'}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
            <div className="mb-2 flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">{t('logsHeader')}</h3>
              <button
                type="button"
                disabled={busy}
                aria-label={t('logsHeader')}
                title={t('logsHeader')}
                onClick={() => void loadAll()}
                className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                <RefreshCw className="h-3 w-3" />
              </button>
            </div>
            <pre
              className="max-h-60 overflow-auto rounded-lg border p-3 text-[11px] leading-relaxed"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text-muted)' }}
            >
              {logs.length > 0 ? logs.join('\n') : t('logsEmpty')}
            </pre>
          </div>
        </div>
      )}

      {/* Restore Backup Confirmation Modal */}
      <Modal
        open={restoreTarget !== null}
        onClose={() => setRestoreTarget(null)}
        title={t('backupRestoreBtn')}
      >
        {restoreTarget && (
          <div className="space-y-4 p-4 text-xs">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {t('backupRestoreConfirm', { name: restoreTarget.name })}
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setRestoreTarget(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleConfirmRestore()}
                className="inline-flex items-center gap-1 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
                <ArchiveRestore className="h-3.5 w-3.5" />
                {t('backupRestoreBtn')}
              </button>
            </div>
          </div>
        )}
      </Modal>

      {/* Vault Re-key Modal */}
      <Modal
        open={rekeyModalOpen}
        onClose={() => {
          setRekeyModalOpen(false);
          setRekeyOldPass('');
          setRekeyNewPass('');
          setRekeyErr('');
        }}
        title={t('rekeyVaultTitle')}
      >
        <form onSubmit={handleRekeyVault} className="space-y-3 p-4 text-xs">
          <div>
            <div className="mb-1 flex items-center justify-between gap-2">
              <label className="font-medium">{t('rekeyOldPass')}</label>
              <button
                type="button"
                disabled={rekeyFillBusy || busy}
                onClick={async () => {
                  setRekeyFillBusy(true);
                  setRekeyErr('');
                  try {
                    const res = await apiPost<{ recovery_key?: string }>('/api/vault/recovery-key', {});
                    if (res.recovery_key) {
                      setRekeyOldPass(res.recovery_key);
                    }
                  } catch (err) {
                    setRekeyErr(err instanceof Error ? err.message : String(err));
                  } finally {
                    setRekeyFillBusy(false);
                  }
                }}
                className="text-[11px] font-medium underline disabled:opacity-40"
                style={{ color: 'var(--accent)' }}
              >
                {t('rekeyUseCurrentBtn')}
              </button>
            </div>
            <input
              type="password"
              autoFocus
              autoComplete="current-password"
              value={rekeyOldPass}
              onChange={(e) => setRekeyOldPass(e.target.value)}
              className="w-full rounded-lg border px-3 py-1.5 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <div>
            <label className="mb-1 block font-medium">{t('rekeyNewPass')}</label>
            <input
              type="password"
              autoComplete="new-password"
              value={rekeyNewPass}
              onChange={(e) => setRekeyNewPass(e.target.value)}
              className="w-full rounded-lg border px-3 py-1.5 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <label className="flex cursor-pointer items-center gap-2" style={{ color: 'var(--text-muted)' }}>
            <input
              type="checkbox"
              checked={rekeyRemember}
              onChange={(e) => setRekeyRemember(e.target.checked)}
            />
            <span>{t('vaultRememberKeyring')}</span>
          </label>
          {rekeyErr && (
            <div role="alert" className="rounded-lg px-3 py-2 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
              {rekeyErr}
            </div>
          )}
          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => {
                setRekeyModalOpen(false);
                setRekeyOldPass('');
                setRekeyNewPass('');
                setRekeyErr('');
              }}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={busy || !rekeyOldPass.trim() || !rekeyNewPass.trim()}
              className="inline-flex items-center gap-1 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              <KeyRound className="h-3.5 w-3.5" />
              {t('rekeySubmit')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Reset Vault Modal */}
      <Modal
        open={resetModalOpen}
        onClose={() => {
          setResetModalOpen(false);
          setResetConfirmText('');
        }}
        title={t('vaultResetModalTitle')}
      >
        <form onSubmit={handleResetVault} className="space-y-3 p-4 text-xs">
          <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('vaultResetModalWarn')}
          </p>
          <label className="flex cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={resetBackupFirst}
              onChange={(e) => setResetBackupFirst(e.target.checked)}
            />
            {t('vaultResetBackupCheck')}
          </label>
          <div>
            <label className="mb-1 block font-medium">{t('vaultResetConfirmLabel')}</label>
            <input
              type="text"
              autoFocus
              value={resetConfirmText}
              onChange={(e) => setResetConfirmText(e.target.value)}
              placeholder="RESET DOCVAULT"
              className="w-full rounded-lg border px-3 py-1.5 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <div className="flex justify-end gap-2 pt-1">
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
              style={{ background: 'var(--danger-solid)' }}
            >
              {t('vaultResetSubmit')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Safe Full Archive Rescan Modal */}
      <Modal
        open={confirmAllOpen}
        onClose={() => setConfirmAllOpen(false)}
        title={t('upgradeConfirmAllTitle')}
      >
        <div className="space-y-3 p-4 text-xs">
          <p className="leading-relaxed" style={{ color: 'var(--text)' }}>
            {t('upgradeConfirmAllBody', { total: effectiveUpgradePlan?.total_documents ?? 0 })}
          </p>
          <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
            {t('upgradeBannerGuarantee')}
          </p>
          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setConfirmAllOpen(false)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="button"
              disabled={busy || Boolean(activeUpgradeJob)}
              onClick={() => {
                setConfirmAllOpen(false);
                void handleStartUpgrade('all');
              }}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('upgradeConfirmAllSubmit')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Stop Server Confirmation Modal */}
      <Modal
        open={stopServerConfirmOpen}
        onClose={() => setStopServerConfirmOpen(false)}
        title={t('stopServerConfirmTitle')}
      >
        <div className="space-y-4 p-4 text-xs">
          <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('stopServerConfirmBody')}
          </p>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setStopServerConfirmOpen(false)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="button"
              disabled={busy || shutdownBusy}
              onClick={() => {
                setStopServerConfirmOpen(false);
                void onTriggerShutdown?.();
              }}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--danger-solid)' }}
            >
              {t('stopServerConfirmSubmit')}
            </button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
