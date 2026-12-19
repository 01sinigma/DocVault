import { useMemo, useState } from 'react';
import { FileText, Search, X } from 'lucide-react';
import { useI18n } from '../i18n';
import type { DocItem } from '../types';

interface Props {
  documents: DocItem[];
  value: string;
  onChange: (docId: string) => void;
  placeholder?: string;
}

export function DocumentPicker({ documents, value, onChange, placeholder }: Props) {
  const { t, topicLabel } = useI18n();
  const [query, setQuery] = useState('');
  const [open, setOpen] = useState(false);

  const selected = useMemo(() => documents.find((d) => d.doc_id === value), [documents, value]);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return documents.slice(0, 30);
    return documents
      .filter(
        (d) =>
          d.filename.toLowerCase().includes(q) ||
          (d.original_filename || '').toLowerCase().includes(q) ||
          d.topic.toLowerCase().includes(q) ||
          topicLabel(d.topic).toLowerCase().includes(q),
      )
      .slice(0, 40);
  }, [documents, query, topicLabel]);

  return (
    <div className="relative">
      <div
        className="flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs"
        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
      >
        <Search className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
        {selected && !open ? (
          <button
            type="button"
            onClick={() => setOpen(true)}
            className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
          >
            <FileText className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
            <span className="truncate font-medium">{selected.filename}</span>
            <span className="truncate text-[11px]" style={{ color: 'var(--text-muted)' }}>({topicLabel(selected.topic)})</span>
          </button>
        ) : (
          <input
            type="text"
            value={query}
            onFocus={() => setOpen(true)}
            onBlur={() => setTimeout(() => setOpen(false), 180)}
            onChange={(e) => {
              setQuery(e.target.value);
              setOpen(true);
            }}
            placeholder={placeholder || t('docPickerPlaceholder')}
            className="w-full bg-transparent text-xs outline-none"
            style={{ color: 'var(--text)' }}
          />
        )}
        {(value || query) && (
          <button
            type="button"
            aria-label={t('docPickerClearAria')}
            onClick={() => {
              onChange('');
              setQuery('');
            }}
            className="rounded p-0.5 hover:bg-black/10"
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>

      {open && (
        <div
          className="absolute right-0 left-0 z-30 mt-1 max-h-56 overflow-auto rounded-lg border p-1 shadow-lg"
          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
        >
          <button
            type="button"
            onMouseDown={() => {
              onChange('');
              setQuery('');
              setOpen(false);
            }}
            className="w-full rounded px-2 py-1.5 text-left text-xs hover:bg-black/5"
            style={{ color: 'var(--text-muted)' }}
          >
            {t('docPickerNone')}
          </button>
          {filtered.map((d) => (
            <button
              key={d.doc_id}
              type="button"
              onMouseDown={() => {
                onChange(d.doc_id);
                setQuery('');
                setOpen(false);
              }}
              className="flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-black/5"
            >
              <span className="truncate font-medium">{d.filename}</span>
              <span className="shrink-0 text-[11px]" style={{ color: 'var(--text-muted)' }}>{topicLabel(d.topic)}</span>
            </button>
          ))}
          {filtered.length === 0 && (
            <div className="px-2 py-2 text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('docPickerNoMatch')}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
