import { useEffect, useState } from 'react';
import { Clock, Eye, EyeOff, KeyRound, Lock, ShieldCheck } from 'lucide-react';
import { ApiError, apiPost } from '../api';
import { useI18n } from '../i18n';

interface Props {
  onUnlocked: () => Promise<void> | void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function VaultUnlockBanner({ onUnlocked, notify }: Props) {
  const { t } = useI18n();
  const [passphrase, setPassphrase] = useState('');
  const [showKey, setShowKey] = useState(false);
  const [rememberKeyring, setRememberKeyring] = useState(true);
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState('');
  const [cooldownSec, setCooldownSec] = useState(0);

  useEffect(() => {
    if (cooldownSec <= 0) return;
    const timer = globalThis.setInterval(() => {
      setCooldownSec((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => globalThis.clearInterval(timer);
  }, [cooldownSec]);

  async function handleUnlock(e: React.FormEvent) {
    e.preventDefault();
    if (!passphrase.trim() || busy || cooldownSec > 0) return;
    setBusy(true);
    setErrMsg('');
    try {
      await apiPost('/api/vault/unlock', {
        passphrase: passphrase.trim(),
        remember_keyring: rememberKeyring,
      });
      setPassphrase('');
      setCooldownSec(0);
      notify(t('vaultUnlockedOk'), 'ok');
      await onUnlocked();
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) {
        const match = err.detail.match(/(\d+)\s*s/i);
        const wait = match ? Math.max(1, Number(match[1])) : 60;
        setCooldownSec(wait);
        setErrMsg(err.detail);
      } else if (err instanceof ApiError) {
        setErrMsg(err.detail);
      } else {
        const msg = err instanceof Error ? err.message : String(err);
        if (msg.includes('429')) {
          setCooldownSec(60);
        }
        setErrMsg(msg);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      className="dv-backdrop fixed inset-0 z-50 flex items-center justify-center p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="vault-unlock-title"
    >
      <form
        onSubmit={handleUnlock}
        className="dv-modal-panel w-full max-w-md rounded-xl border p-6"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="mb-3 flex items-center gap-3">
          <div
            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg"
            style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
          >
            <Lock className="h-5 w-5" />
          </div>
          <div>
            <h2 id="vault-unlock-title" className="text-base font-semibold">
              {t('vaultUnlockTitle')}
            </h2>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('vaultUnlockSub')}
            </p>
          </div>
        </div>

        <p
          className="mb-3 rounded-lg border p-2.5 text-xs leading-relaxed"
          style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
        >
          {t('vaultUnlockInfo')}
        </p>

        <label htmlFor="vault-master-key-input" className="mb-1 block text-xs font-medium">
          {t('vaultMasterKeyLabel')}
        </label>
        <div className="relative mb-3">
          <KeyRound className="pointer-events-none absolute top-2.5 left-3 h-4 w-4" style={{ color: 'var(--text-muted)' }} />
          <input
            id="vault-master-key-input"
            type={showKey ? 'text' : 'password'}
            autoFocus
            autoComplete="current-password"
            value={passphrase}
            onChange={(e) => setPassphrase(e.target.value)}
            placeholder={t('vaultMasterKeyPlaceholder')}
            className="w-full rounded-lg border py-2 pr-9 pl-9 text-sm outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <button
            type="button"
            onClick={() => setShowKey((prev) => !prev)}
            aria-label={showKey ? 'Hide master key' : 'Show master key'}
            className="absolute top-2 right-2 rounded p-1 hover:opacity-80"
            style={{ color: 'var(--text-muted)' }}
          >
            {showKey ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
          </button>
        </div>

        <label className="mb-4 flex cursor-pointer items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
          <input
            type="checkbox"
            checked={rememberKeyring}
            onChange={(e) => setRememberKeyring(e.target.checked)}
          />
          {t('vaultRememberKeyring')}
        </label>

        {errMsg && (
          <div
            role="alert"
            className="mb-3 flex items-center justify-between gap-2 rounded-lg px-3 py-2 text-xs font-medium"
            style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
          >
            <span>{errMsg}</span>
            {cooldownSec > 0 && (
              <span className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold" style={{ background: 'var(--surface)', color: 'var(--danger)' }}>
                <Clock className="h-3 w-3" />
                {cooldownSec}s
              </span>
            )}
          </div>
        )}

        <button
          type="submit"
          disabled={busy || cooldownSec > 0 || !passphrase.trim()}
          className="flex w-full items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-medium text-white transition-opacity disabled:opacity-50"
          style={{ background: 'var(--accent)' }}
        >
          <ShieldCheck className="h-4 w-4" />
          {busy
            ? t('vaultUnlockChecking')
            : cooldownSec > 0
              ? `${t('vaultUnlockSubmit')} (${cooldownSec}s)`
              : t('vaultUnlockSubmit')}
        </button>
      </form>
    </div>
  );
}
