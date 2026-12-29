import { useCallback, useEffect, useState } from 'react';
import { Mic, Puzzle, Sparkles } from 'lucide-react';
import { apiGet, apiPatch, apiPost, VaultLockedError } from '../../api';
import { useI18n } from '../../i18n';
import type { ModulesFlags, ModulesStatusResponse } from '../../types';

interface Props {
  vaultLocked?: boolean;
  onChanged: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

const MODULE_ORDER: Array<keyof ModulesFlags> = [
  'smart_titles',
  'orphan_triage',
  'semantic_graph',
  'audio_local',
  'github_update_modal',
];

export function ModulesSettingsCard({ vaultLocked, onChanged, notify }: Props) {
  const { t } = useI18n();
  const [info, setInfo] = useState<ModulesStatusResponse | null>(null);
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    if (vaultLocked) return;
    try {
      const res = await apiGet<ModulesStatusResponse>('/api/system/modules');
      setInfo(res);
    } catch (err) {
      if (!(err instanceof VaultLockedError)) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    }
  }, [notify, vaultLocked]);

  useEffect(() => {
    void load();
  }, [load]);

  async function patchModules(payload: {
    modules?: Partial<ModulesFlags>;
    audio?: Record<string, unknown>;
    ner_enabled?: boolean;
  }) {
    if (saving) return;
    setSaving(true);
    try {
      const res = await apiPatch<ModulesStatusResponse>('/api/system/modules', payload);
      setInfo(res);
      notify(t('modulesSavedOk'), 'ok');
      await onChanged();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setSaving(false);
    }
  }

  async function handleAutoFillTitles() {
    if (saving) return;
    setSaving(true);
    try {
      const res = await apiPost<{ updated_count?: number }>('/api/modules/titles/auto-fill', {});
      notify(t('smartTitlesBackfillOk', { count: res.updated_count ?? 0 }), 'ok');
      await onChanged();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setSaving(false);
    }
  }

  function moduleLabel(id: keyof ModulesFlags): string {
    switch (id) {
      case 'smart_titles':
        return t('modSmartTitlesLabel');
      case 'orphan_triage':
        return t('modOrphanTriageLabel');
      case 'semantic_graph':
        return t('modSemanticGraphLabel');
      case 'audio_local':
        return t('modAudioLocalLabel');
      case 'github_update_modal':
        return t('modGithubModalLabel');
    }
  }

  if (!info) return null;

  return (
    <div className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <h3 className="flex items-center gap-2 text-sm font-semibold">
            <Puzzle className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <span>{t('modulesSectionTitle')}</span>
          </h3>
          <p className="text-xs" style={{ color: 'var(--text-muted)' }}>
            {t('modulesSectionDesc')}
          </p>
        </div>
        {info.modules.smart_titles && (
          <button
            type="button"
            disabled={saving}
            onClick={() => void handleAutoFillTitles()}
            className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs font-medium disabled:opacity-40"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
          >
            <Sparkles className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
            {t('smartTitlesBackfillBtn')}
          </button>
        )}
      </div>

      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {MODULE_ORDER.map((id) => {
          const enabled = Boolean(info.modules[id]);
          return (
            <label
              key={id}
              className="flex cursor-pointer items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
              style={{
                borderColor: enabled ? 'var(--accent)' : 'var(--border)',
                background: enabled ? 'var(--accent-soft)' : 'var(--bg)',
              }}
            >
              <span className="font-medium">{moduleLabel(id)}</span>
              <input
                type="checkbox"
                checked={enabled}
                disabled={saving}
                onChange={(e) => void patchModules({ modules: { [id]: e.target.checked } })}
              />
            </label>
          );
        })}

        <label
          className="flex cursor-pointer items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
          style={{
            borderColor: info.ner.enabled ? 'var(--ok)' : 'var(--border)',
            background: info.ner.enabled ? 'var(--ok-bg)' : 'var(--bg)',
          }}
        >
          <span className="min-w-0">
            <span className="block truncate font-medium">{t('modLocalNerLabel')}</span>
            <span className="block text-[10px]" style={{ color: 'var(--text-muted)' }}>
              {info.ner.installed ? t('modRuntimeReady') : t('modRuntimeOptional')}
            </span>
          </span>
          <input
            type="checkbox"
            checked={info.ner.enabled}
            disabled={saving}
            onChange={(e) => void patchModules({ ner_enabled: e.target.checked })}
          />
        </label>
      </div>

      {info.modules.audio_local && (
        <div
          className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
        >
          <div className="flex flex-wrap items-center gap-2">
            <Mic className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
            <span className="font-medium">{t('modAudioLocalLabel')}</span>
            <span
              className="rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{
                background: info.audio.runtime.whisper_available ? 'var(--ok-bg)' : 'var(--warn-bg)',
                color: info.audio.runtime.whisper_available ? 'var(--ok)' : 'var(--warn)',
              }}
            >
              {info.audio.runtime.whisper_available
                ? info.audio.runtime.preferred_backend
                : t('audioMetadataOnlyBadge')}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-[11px]">
            <select
              value={info.audio.model_size}
              disabled={saving}
              onChange={(e) => void patchModules({ audio: { model_size: e.target.value } })}
              aria-label={t('audioModelSizeLabel')}
              className="rounded border px-2 py-1 text-[11px]"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            >
              {['tiny', 'base', 'small', 'medium', 'large-v3', 'turbo'].map((m) => (
                <option key={m} value={m}>
                  whisper-{m}
                </option>
              ))}
            </select>
            <select
              value={info.audio.language}
              disabled={saving}
              onChange={(e) => void patchModules({ audio: { language: e.target.value } })}
              aria-label={t('audioLanguageLabel')}
              className="rounded border px-2 py-1 text-[11px]"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            >
              {['auto', 'ru', 'en', 'de', 'es', 'fr', 'zh', 'ja', 'pt', 'ko', 'it'].map((lng) => (
                <option key={lng} value={lng}>
                  {lng}
                </option>
              ))}
            </select>
          </div>
        </div>
      )}
    </div>
  );
}
