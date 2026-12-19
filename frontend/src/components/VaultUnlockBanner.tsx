import { useState } from 'react';
import { KeyRound, Lock, ShieldCheck } from 'lucide-react';
import { apiPost } from '../api';
import { useI18n } from '../i18n';

interface Props {
  onUnlocked: () => Promise<void> | void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function VaultUnlockBanner({ onUnlocked, notify }: Props) {
  const { t } = useI18n();
  const [passphrase, setPassphrase] = useState('');
  const [rememberKeyring, setRememberKeyring] = useState(true);
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState('');

  async function handleUnlock(e: React.FormEvent) {
    e.preventDefault();
    if (!passphrase.trim() || busy) return;
    setBusy(true);
    setErrMsg('');
    try {
      await apiPost('/api/vault/unlock', {
        passphrase: passphrase.trim(),
        remember_keyring: rememberKeyring,
      });
      setPassphrase('');
      notify(t('vaultUnlockedOk'), 'ok');
      await onUnlocked();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-xs">
      <form
        onSubmit={handleUnlock}
        className="w-full max-w-md rounded-xl border p-6 shadow-xl"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="mb-3 flex items-center gap-3">
          <div
            className="flex h-10 w-10 items-center justify-center rounded-lg"
            style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
          >
            <Lock className="h-5 w-5" />
          </div>
          <div>
            <h2 className="text-base font-semibold">{t('vaultUnlockTitle')}</h2>
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('vaultUnlockSub')}
            </p>
          </div>
        </div>

        <p className="mb-3 rounded-lg border p-2.5 text-xs leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
          {t('vaultUnlockInfo')}
        </p>

        <label className="mb-1 block text-xs font-medium">{t('vaultMasterKeyLabel')}</label>
        <div className="relative mb-3">
          <KeyRound className="pointer-events-none absolute top-2.5 left-3 h-4 w-4" style={{ color: 'var(--text-muted)' }} />
          <input
            type="password"
            autoFocus
            value={passphrase}
            onChange={(e) => setPassphrase(e.target.value)}
            placeholder={t('vaultMasterKeyPlaceholder')}
            className="w-full rounded-lg border py-2 pr-3 pl-9 text-sm outline-none focus:ring-2"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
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
          <div className="mb-3 rounded-lg px-3 py-2 text-xs font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
            {errMsg}
          </div>
        )}

        <button
          type="submit"
          disabled={busy || !passphrase.trim()}
          className="flex w-full items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-50"
          style={{ background: 'var(--accent)' }}
        >
          <ShieldCheck className="h-4 w-4" />
          {busy ? t('vaultUnlockChecking') : t('vaultUnlockSubmit')}
        </button>
      </form>
    </div>
  );
}
