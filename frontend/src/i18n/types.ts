import type { en } from './en';

export const SUPPORTED_LOCALES = ['en', 'ru', 'de', 'es', 'fr', 'zh', 'ja', 'pt', 'ko', 'it'] as const;

export type LocaleCode = (typeof SUPPORTED_LOCALES)[number];

export type TranslationKey = keyof typeof en;
export type TranslationDict = Record<TranslationKey, string>;

export interface LocaleOption {
  code: LocaleCode;
  nativeName: string;
  bcp47: string;
}

export const LOCALE_OPTIONS: LocaleOption[] = [
  { code: 'en', nativeName: 'English', bcp47: 'en-US' },
  { code: 'ru', nativeName: 'Русский', bcp47: 'ru-RU' },
  { code: 'de', nativeName: 'Deutsch', bcp47: 'de-DE' },
  { code: 'es', nativeName: 'Español', bcp47: 'es-ES' },
  { code: 'fr', nativeName: 'Français', bcp47: 'fr-FR' },
  { code: 'zh', nativeName: '简体中文', bcp47: 'zh-CN' },
  { code: 'ja', nativeName: '日本語', bcp47: 'ja-JP' },
  { code: 'pt', nativeName: 'Português', bcp47: 'pt-BR' },
  { code: 'ko', nativeName: '한국어', bcp47: 'ko-KR' },
  { code: 'it', nativeName: 'Italiano', bcp47: 'it-IT' },
];
