import type { ComponentPropsWithoutRef } from 'react';
import ReactMarkdown from 'react-markdown';
import type { Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';

interface Props {
  text: string;
}

function isSafeRenderableImageSrc(src?: string): boolean {
  const s = (src || '').trim();
  if (!s) return false;
  return (
    s.startsWith('/api/') ||
    s.startsWith('data:image/') ||
    s.startsWith('blob:') ||
    /^https?:\/\//i.test(s)
  );
}

const MARKDOWN_COMPONENTS: Components = {
  img({ src, alt }: ComponentPropsWithoutRef<'img'>) {
    const safeSrc = typeof src === 'string' ? src.trim() : '';
    if (isSafeRenderableImageSrc(safeSrc)) {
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
    const rawName = (safeSrc.split('/').pop() || 'image').split('?')[0];
    const label = alt?.trim() ? `Иллюстрация: ${alt.trim()}` : `Иллюстрация в оригинале: ${rawName}`;
    return (
      <span
        className="my-1 inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px]"
        style={{
          borderColor: 'var(--border)',
          background: 'var(--surface-alt)',
          color: 'var(--text-muted)',
        }}
        title={`Локальный тег картинки «${safeSrc || rawName}» из текста PDF`}
      >
        [{label}]
      </span>
    );
  },
  table({ children }: ComponentPropsWithoutRef<'table'>) {
    return (
      <div className="doc-table-scroll">
        <table>{children}</table>
      </div>
    );
  },
};

export function SafeMarkdown({ text }: Props) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={MARKDOWN_COMPONENTS}>
      {text}
    </ReactMarkdown>
  );
}
