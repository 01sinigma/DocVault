import { useEffect, useState } from 'react';
import { Check, CheckCircle2, Copy, Download, Eye, EyeOff, KeyRound, Loader2, ShieldAlert } from 'lucide-react';
import { apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type { NotifyFn } from '../../types';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  backedUp?: boolean;
  onClose: () => void;
  onAcknowledged: () => Promise<void> | void;
  notify: NotifyFn;
}

interface RecoveryKeyResponse {
  ok: boolean;
  recovery_key: string;
  key_source: string;
  vault_id: string;
}

export function RecoveryKeyModal({ open, backedUp = false, onClose, onAcknowledged, notify }: Props) {
  const { t } = useI18n();
  const [loading, setLoading] = useState(false);
  const [ackBusy, setAckBusy] = useState(false);
  const [data, setData] = useState<RecoveryKeyResponse | null>(null);
  const [revealed, setRevealed] = useState(false);
  const [copied, setCopied] = useState(false);
  const [err, setErr] = useState('');

  useEffect(() => {
    if (!open) {
      setData(null);
      setRevealed(false);
      setCopied(false);
      setErr('');
    }
  }, [open]);

  async function handleReveal() {
    if (loading) return;
    if (data) {
      setRevealed((v) => !v);
      return;
    }
    setLoading(true);
    setErr('');
    try {
      const res = await apiPost<RecoveryKeyResponse>('/api/vault/recovery-key', {});
      setData(res);
      setRevealed(true);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }

  async function handleCopy() {
    if (!data?.recovery_key) return;
    try {
      await navigator.clipboard.writeText(data.recovery_key);
      setCopied(true);
      notify(t('copiedToast', { label: t('recoveryKeyOpenBtn') }), 'ok');
      globalThis.setTimeout(() => setCopied(false), 1800);
    } catch (e) {
      notify(e instanceof Error ? e.message : String(e), 'err');
    }
  }

  function handleDownloadTxt() {
    if (!data?.recovery_key) return;
    const content = [
      'DocVault Recovery Key Kit',
      '=========================',
      `Vault ID: ${data.vault_id || 'unknown'}`,
      `Key source: ${data.key_source || 'auto'}`,
      `Exported: ${new Date().toISOString()}`,
      '',
      'Recovery Key (store offline, never share):',
      data.recovery_key,
      '',
    ].join('\n');
    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `docvault-recovery-key-${(data.vault_id || 'vault').slice(0, 8)}.txt`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  async function handleAck() {
    if (ackBusy) return;
    setAckBusy(true);
    try {
      await apiPost('/api/vault/recovery-ack', {});
      notify(t('recoveryKeyAckOk'), 'ok');
      await onAcknowledged();
      onClose();
    } catch (e) {
      notify(e instanceof Error ? e.message : String(e), 'err');
    } finally {
      setAckBusy(false);
    }
  }

  return (
    <Modal open={open} onClose={onClose} title={t('recoveryKeyModalTitle')} maxWidth="max-w-lg">
      <div className="space-y-4 p-4 text-xs sm:p-5">
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-lg border p-3 leading-relaxed"
          style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--text)' }}
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" style={{ color: 'var(--warn)' }} />
          <span>{t('recoveryKeyModalWarn')}</span>
        </div>

        {!data ? (
          <div className="flex flex-col items-center gap-3 rounded-xl border p-5 text-center" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
            <KeyRound className="h-8 w-8" style={{ color: 'var(--accent)' }} />
            <button
              type="button"
              disabled={loading}
              onClick={() => void handleReveal()}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-2 text-xs font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent-solid)' }}
            >
              {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Eye className="h-3.5 w-3.5" />}
              {t('recoveryKeyRevealBtn')}
            </button>
          </div>
        ) : (
          <div className="space-y-3 rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
              <span>
                Vault ID: <code className="font-mono">{data.vault_id || '—'}</code>
              </span>
              <span>
                {t('vaultKeyLabel')} <code className="font-mono">{data.key_source}</code>
              </span>
            </div>
            <div
              className="flex items-center gap-2 rounded-lg border px-3 py-2"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
            >
              <code className="min-w-0 flex-1 break-all font-mono text-xs select-all">
                {revealed ? data.recovery_key : '•'.repeat(Math.min(40, Math.max(16, data.recovery_key.length)))}
              </code>
              <button
                type="button"
                onClick={() => setRevealed((v) => !v)}
                aria-label={revealed ? t('vaultHideKeyAria') : t('vaultShowKeyAria')}
                title={revealed ? t('vaultHideKeyAria') : t('vaultShowKeyAria')}
                className="inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded p-1 dv-hover"
                style={{ color: 'var(--text-muted)' }}
              >
                {revealed ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
              <button
                type="button"
                onClick={() => void handleCopy()}
                aria-label={t('copyBtn')}
                title={t('copyBtn')}
                className="inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded p-1 dv-hover"
                style={{ color: copied ? 'var(--ok)' : 'var(--accent)' }}
              >
                {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
              </button>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => void handleCopy()}
                className="inline-flex min-h-6 min-w-6 items-center gap-1.5 rounded-lg border px-3 py-1.5 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                {copied ? <Check className="h-3.5 w-3.5" style={{ color: 'var(--ok)' }} /> : <Copy className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />}
                {copied ? t('copiedShortLabel') : t('copyBtn')}
              </button>
              <button
                type="button"
                onClick={handleDownloadTxt}
                className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 font-medium"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                <Download className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                {t('recoveryKeyDownloadBtn')}
              </button>
            </div>
          </div>
        )}

        {err && (
          <div role="alert" className="rounded-lg px-3 py-2 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
            {err}
          </div>
        )}

        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3" style={{ borderColor: 'var(--border)' }}>
          <span className="text-[11px]" style={{ color: backedUp ? 'var(--ok)' : 'var(--text-muted)' }}>
            {backedUp ? t('recoveryKeyBackedUpBadge') : t('recoveryKeyNotBackedUpBadge')}
          </span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="button"
              disabled={ackBusy || !data}
              onClick={() => void handleAck()}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--ok-solid)' }}
            >
              {ackBusy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
              {t('recoveryKeyAckBtn')}
            </button>
          </div>
        </div>
      </div>
    </Modal>
  );
}
