import { useState, type ComponentPropsWithoutRef } from 'react';
import { Eye, ShieldAlert } from 'lucide-react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { useI18n } from '../i18n';

interface Props {
  text: string;
}

function isLocalSafeImageSrc(src: string): boolean {
  if (!src) return false;
  if (/^\/api\/documents\/[0-9a-f]{64}\/pages\/\d+\/screenshot(?:\?.*)?$/i.test(src)) return true;
  if (/^data:image\/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=]+$/i.test(src)) return true;
  if (/^blob:(https?:\/\/|null\/)/i.test(src)) return true;
  return false;
}

function parseExternalHttpUrl(src: string): string | null {
  if (!/^https?:\/\//i.test(src)) return null;
  try {
    const parsed = new URL(src);
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.href;
    }
  } catch {
    return null;
  }
  return null;
}

function getSafeLinkHref(raw?: string): { href: string; external: boolean } | null {
  const s = (raw || '').trim();
  if (!s) return null;
  if (s.startsWith('#')) return { href: s, external: false };
  if (s.startsWith('/') && !s.startsWith('//')) return { href: s, external: false };
  try {
    const parsed = new URL(s, 'https://docvault.invalid');
    if (parsed.origin === 'https://docvault.invalid') {
      return !/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(s) ? { href: s, external: false } : null;
    }
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return { href: parsed.href, external: true };
    }
    if (parsed.protocol === 'mailto:') {
      return { href: parsed.href, external: false };
    }
  } catch {
    return null;
  }
  return null;
}

function ExternalImageGate({ url, alt }: { url: string; alt?: string }) {
  const { t } = useI18n();
  const [allowed, setAllowed] = useState(false);

  if (allowed) {
    return (
      <img
        src={url}
        alt={alt || ''}
        loading="lazy"
        referrerPolicy="no-referrer"
        className="my-2 max-h-96 rounded-lg border object-contain"
        style={{ borderColor: 'var(--border)' }}
      />
    );
  }

  let host = url;
  try {
    host = new URL(url).host;
  } catch {
    // Keep raw url fallback
  }

  return (
    <span
      className="my-1.5 inline-flex flex-wrap items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs"
      style={{
        borderColor: 'var(--border)',
        background: 'var(--surface-alt)',
        color: 'var(--text-muted)',
      }}
      title={url}
    >
      <ShieldAlert className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--warn)' }} />
      <span>{t('externalImageBlocked')}</span>
      <code className="rounded px-1 py-0.5 text-[11px]" style={{ background: 'var(--surface)', color: 'var(--text)' }}>
        {host}
      </code>
      <button
        type="button"
        onClick={() => setAllowed(true)}
        className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px] font-medium transition-colors hover:opacity-85"
        style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--accent)' }}
      >
        <Eye className="h-3 w-3" />
        {t('loadExternalImage')}
      </button>
    </span>
  );
}

function MarkdownImage({ src, alt }: ComponentPropsWithoutRef<'img'>) {
  const { t } = useI18n();
  const safeSrc = typeof src === 'string' ? src.trim() : '';

  if (isLocalSafeImageSrc(safeSrc)) {
    return (
      <img
        src={safeSrc}
        alt={alt || ''}
        loading="lazy"
        className="my-2 max-h-96 rounded-lg border object-contain"
        style={{ borderColor: 'var(--border)' }}
      />
    );
  }

  const extUrl = parseExternalHttpUrl(safeSrc);
  if (extUrl) {
    return <ExternalImageGate url={extUrl} alt={alt} />;
  }

  const rawName = (safeSrc.split('/').pop() || 'image').split('?')[0];
  const label = alt?.trim()
    ? t('imageAltLabel', { alt: alt.trim() })
    : t('imageInOriginalLabel', { name: rawName });

  return (
    <span
      className="my-1 inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px]"
      style={{
        borderColor: 'var(--border)',
        background: 'var(--surface-alt)',
        color: 'var(--text-muted)',
      }}
      title={t('localImageTooltip', { name: safeSrc || rawName })}
    >
      [{label}]
    </span>
  );
}

function parseInternalDocLink(href: string): { docId: string; page: number; bboxRaw: string | null } | null {
  if (!href.startsWith('/?')) return null;
  try {
    const u = new URL(href, 'https://docvault.invalid');
    const docId = (u.searchParams.get('doc') || '').trim();
    if (!/^[0-9a-f]{64}$/i.test(docId)) return null;
    const rawPage = Number(u.searchParams.get('page') || '1');
    const page = !Number.isNaN(rawPage) && rawPage > 0 ? Math.floor(rawPage) : 1;
    const bboxRaw = u.searchParams.get('bbox');
    return { docId, page, bboxRaw };
  } catch {
    return null;
  }
}

function MarkdownLink({ href, children }: ComponentPropsWithoutRef<'a'>) {
  const safe = getSafeLinkHref(href);
  if (!safe) {
    return <span>{children}</span>;
  }
  const internalDoc = !safe.external ? parseInternalDocLink(safe.href) : null;
  return (
    <a
      href={safe.href}
      target={safe.external ? '_blank' : undefined}
      rel={safe.external ? 'noopener noreferrer' : undefined}
      onClick={
        internalDoc
          ? (e) => {
              if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
              e.preventDefault();
              window.dispatchEvent(
                new CustomEvent('docvault:navigate', {
                  detail: {
                    docId: internalDoc.docId,
                    page: internalDoc.page,
                    bboxRaw: internalDoc.bboxRaw,
                  },
                }),
              );
            }
          : undefined
      }
    >
      {children}
    </a>
  );
}

function MarkdownTable({ children }: ComponentPropsWithoutRef<'table'>) {
  return (
    <div className="doc-table-scroll">
      <table>{children}</table>
    </div>
  );
}

const MARKDOWN_COMPONENTS: Components = {
  img: MarkdownImage,
  a: MarkdownLink,
  table: MarkdownTable,
};

export function SafeMarkdown({ text }: Props) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={MARKDOWN_COMPONENTS}>
      {text}
    </ReactMarkdown>
  );
}
