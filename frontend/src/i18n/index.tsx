import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { apiPatch, getActiveLocaleHeader } from '../api';
import { en } from './en';
import { LOCALE_OPTIONS, SUPPORTED_LOCALES, type LocaleCode, type TranslationDict, type TranslationKey } from './types';

export { LOCALE_OPTIONS, SUPPORTED_LOCALES, type LocaleCode, type TranslationKey };

const LANG_STORAGE_KEY = 'docvault_lang';

const LOCALE_LOADERS: Partial<Record<LocaleCode, () => Promise<TranslationDict>>> = {
  ru: () => import('./locales/ru').then((m) => m.ru),
  de: () => import('./locales/de').then((m) => m.de),
  es: () => import('./locales/es').then((m) => m.es),
  fr: () => import('./locales/fr').then((m) => m.fr),
  zh: () => import('./locales/zh').then((m) => m.zh),
  ja: () => import('./locales/ja').then((m) => m.ja),
  pt: () => import('./locales/pt').then((m) => m.pt),
  ko: () => import('./locales/ko').then((m) => m.ko),
  it: () => import('./locales/it').then((m) => m.it),
};

const LOADED_DICTS: Partial<Record<LocaleCode, TranslationDict>> = {
  en,
};

const CANONICAL_TOPIC_KEY_MAP: Record<string, TranslationKey> = {
  Договоры: 'topic_contracts',
  Финансы: 'topic_finance',
  Госорганы_и_Справки: 'topic_gov',
  Техдокументация: 'topic_tech',
  Кадры: 'topic_hr',
  Переписка: 'topic_correspondence',
  Справочники: 'topic_references',
  Без_темы: 'topic_uncategorized',
  Медицина: 'topic_medical',
  Досье: 'topic_dossiers',
  Заметки: 'topic_notes',
  Задачи: 'topic_tasks',
};

export function normalizeLocaleCode(raw?: string | null): LocaleCode | '' {
  if (!raw || raw === 'auto') return '';
  const base = raw.trim().toLowerCase().split('.')[0].replace('_', '-').split('-')[0] as LocaleCode;
  return (SUPPORTED_LOCALES as readonly string[]).includes(base) ? base : '';
}

function interpolate(tpl: string, vars?: Record<string, string | number>): string {
  if (!vars) return tpl;
  return tpl.replace(/\{(\w+)\}/g, (_m, k: string) => (vars[k] !== undefined ? String(vars[k]) : `{${k}}`));
}

interface I18nContextValue {
  locale: LocaleCode;
  bcp47: string;
  setLocale: (next: LocaleCode, persistBackend?: boolean) => void;
  t: (key: TranslationKey, vars?: Record<string, string | number>) => string;
  topicLabel: (rawPath: string) => string;
  entityLabel: (entityType: string) => string;
  formatNumber: (n: number) => string;
}

const I18nContext = createContext<I18nContextValue | null>(null);

export function I18nProvider({ children, serverLanguage }: { children: ReactNode; serverLanguage?: string }) {
  const [locale, setLocaleState] = useState<LocaleCode>(() => {
    const cur = normalizeLocaleCode(getActiveLocaleHeader());
    return cur || 'en';
  });
  const [dict, setDict] = useState<TranslationDict>(() => LOADED_DICTS[locale] || en);

  useEffect(() => {
    const cached = LOADED_DICTS[locale];
    if (cached) {
      setDict(cached);
      return;
    }
    const loader = LOCALE_LOADERS[locale];
    if (!loader) {
      setDict(en);
      return;
    }
    let cancelled = false;
    void loader()
      .then((loaded) => {
        LOADED_DICTS[locale] = loaded;
        if (!cancelled) {
          setDict(loaded);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setDict(en);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [locale]);

  useEffect(() => {
    const srv = normalizeLocaleCode(serverLanguage);
    const saved = (() => {
      try {
        return normalizeLocaleCode(localStorage.getItem(LANG_STORAGE_KEY));
      } catch {
        return '';
      }
    })();
    if (!saved && srv && srv !== locale) {
      setLocaleState(srv);
    }
  }, [serverLanguage, locale]);

  const bcp47 = useMemo(
    () => LOCALE_OPTIONS.find((o) => o.code === locale)?.bcp47 || 'en-US',
    [locale],
  );

  const t = useCallback(
    (key: TranslationKey, vars?: Record<string, string | number>) => {
      const tpl = dict[key] || en[key] || key;
      return interpolate(tpl, vars);
    },
    [dict],
  );

  useEffect(() => {
    document.documentElement.lang = locale;
    document.documentElement.dir = 'ltr';
    document.title = t('appTitle');
  }, [locale, t]);

  const setLocale = useCallback((next: LocaleCode, persistBackend = true) => {
    try {
      localStorage.setItem(LANG_STORAGE_KEY, next);
    } catch {
      // Ignore storage failures
    }
    setLocaleState(next);
    if (persistBackend) {
      void apiPatch('/api/system/preferences', { language: next }).catch(() => undefined);
    }
  }, []);

  const topicLabel = useCallback(
    (rawPath: string) => {
      const clean = (rawPath || '').trim();
      if (!clean) return t('topic_uncategorized');
      return clean
        .split('/')
        .map((seg) => {
          const s = seg.trim();
          const key = CANONICAL_TOPIC_KEY_MAP[s];
          return key ? t(key) : s;
        })
        .join(' / ');
    },
    [t],
  );

  const entityLabel = useCallback(
    (entityType: string) => {
      const key = `entity_${entityType}` as TranslationKey;
      return dict[key] || en[key] || entityType;
    },
    [dict],
  );

  const formatNumber = useCallback(
    (n: number) => {
      try {
        return n.toLocaleString(bcp47);
      } catch {
        return String(n);
      }
    },
    [bcp47],
  );

  const value = useMemo<I18nContextValue>(
    () => ({ locale, bcp47, setLocale, t, topicLabel, entityLabel, formatNumber }),
    [locale, bcp47, setLocale, t, topicLabel, entityLabel, formatNumber],
  );

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>;
}

export function useI18n(): I18nContextValue {
  const ctx = useContext(I18nContext);
  if (!ctx) {
    throw new Error('useI18n must be used within I18nProvider');
  }
  return ctx;
}
