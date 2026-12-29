import { useCallback, useEffect, useState } from 'react';
import { Loader2, RefreshCw, ShieldCheck } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type { SystemUpdateInfo } from '../../types';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  onClose: () => void;
  restartBusy?: boolean;
  onTriggerRestart?: () => Promise<void>;
  onOpenUpgradePanel: () => void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function GitHubUpdateModal({
  open,
  onClose,
  restartBusy,
  onTriggerRestart,
  onOpenUpgradePanel,
  notify,
}: Props) {
  const { t } = useI18n();
  const [info, setInfo] = useState<SystemUpdateInfo | null>(null);
  const [loading, setLoading] = useState(false);
  const [applying, setApplying] = useState(false);

  const checkNow = useCallback(
    async (fetchRemote: boolean, silent = false) => {
      setLoading(true);
      try {
        const res = await apiGet<SystemUpdateInfo>(`/api/system/update-check?fetch=${fetchRemote ? '1' : '0'}`);
        setInfo(res);
        if (fetchRemote && !silent) notify(res.message, res.ok ? 'ok' : 'err');
      } catch (err) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      } finally {
        setLoading(false);
      }
    },
    [notify],
  );

  useEffect(() => {
    if (open) void checkNow(true, true);
  }, [open, checkNow]);

  async function applyUpdate(autostash: boolean) {
    setApplying(true);
    try {
      const res = await apiPost<{ ok: boolean; message?: string; error?: string }>('/api/system/update-apply', {
        autostash,
      });
      if (!res.ok) {
        notify(res.error || res.message || 'Update failed', 'err');
      } else {
        notify(autostash ? t('updateAutostashOk') : t('updateAppliedOk'), 'ok');
      }
      await checkNow(false);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setApplying(false);
    }
  }

  return (
    <Modal open={open} onClose={onClose} title={t('updatesTitle')} maxWidth="max-w-lg">
      <div className="space-y-3 p-4 text-xs sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div style={{ color: 'var(--text-muted)' }}>
            {info?.current_version ? `${t('versionLabel')} ${info.current_version}` : '—'}
            {info?.current_commit ? ` · ${info.current_commit}` : ''}
            {info?.branch ? ` (${info.branch})` : ''}
          </div>
          <button
            type="button"
            disabled={loading || applying}
            onClick={() => void checkNow(true)}
            className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium disabled:opacity-50"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
          >
            {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            {t('checkGithubBtn')}
          </button>
        </div>

        {info && (
          <div className="space-y-2">
            {(info.remote_commit || info.remote_version) && (
              <div className="rounded-md border px-2.5 py-1.5 font-mono text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                {t('updateLocalVsRemote', {
                  localVer: info.current_version || '?',
                  localCommit: info.current_commit || '—',
                  remoteVer: info.remote_version ? `v${info.remote_version.replace(/^v/i, '')}` : 'GitHub',
                  remoteCommit: info.remote_commit || '—',
                })}
              </div>
            )}

            <div className="inline-flex items-center gap-1.5 rounded-md px-2 py-1 text-[11px] font-medium" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
              <ShieldCheck className="h-3.5 w-3.5 shrink-0" />
              <span>{t('updateKbProtectedBadge')}</span>
            </div>

            {info.message && <p className="leading-relaxed">{info.message}</p>}

            {info.update_kind === 'software_only' && (
              <p className="rounded-md px-2 py-1 text-[11px] font-medium" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
                {t('updateSoftwareOnlyBadge')}
              </p>
            )}

            {info.pipeline_changes && info.pipeline_changes.length > 0 && (
              <p className="rounded-md px-2 py-1 text-[11px]" style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}>
                {t('updatePipelineChangedBadge', { changes: info.pipeline_changes.join(', ') })}
              </p>
            )}

            {info.dirty_files && info.dirty_files.length > 0 && (
              <p className="rounded-md px-2 py-1 text-[11px]" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                {t('updateDirtyFilesNotice', { count: info.dirty_files.length, files: info.dirty_files.slice(0, 6).join(', ') })}
              </p>
            )}

            {info.conflicting_files && info.conflicting_files.length > 0 && (
              <p className="rounded-md px-2 py-1 text-[11px]" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                {t('updateConflictsNotice', { count: info.conflicting_files.length, files: info.conflicting_files.slice(0, 6).join(', ') })}
              </p>
            )}

            {info.changelog && info.changelog.length > 0 && (
              <pre className="max-h-36 overflow-auto rounded-md border p-2 text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                {info.changelog.join('\n')}
              </pre>
            )}

            <div className="flex flex-wrap justify-end gap-2 pt-2">
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onOpenUpgradePanel();
                }}
                className="rounded-md border px-3 py-1.5 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
              >
                {t('subTabDiagnostics')}
              </button>
              {info.update_available && info.can_auto_update && (
                <button
                  type="button"
                  disabled={applying}
                  onClick={() => void applyUpdate(false)}
                  className="rounded-md px-3 py-1.5 font-medium text-white disabled:opacity-50"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('updateNowBtn')}
                </button>
              )}
              {info.update_available && !info.can_auto_update && info.can_autostash_update && (
                <button
                  type="button"
                  disabled={applying}
                  onClick={() => void applyUpdate(true)}
                  className="rounded-md px-3 py-1.5 font-medium text-white disabled:opacity-50"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('updateAutostashBtn')}
                </button>
              )}
              {info.restart_required && onTriggerRestart && (
                <button
                  type="button"
                  disabled={restartBusy}
                  onClick={() => void onTriggerRestart()}
                  className="rounded-md px-3 py-1.5 font-medium text-white disabled:opacity-50"
                  style={{ background: 'var(--accent-solid)' }}
                >
                  {t('restartNowBtn')}
                </button>
              )}
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
