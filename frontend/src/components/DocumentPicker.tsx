import { useEffect, useId, useMemo, useRef, useState } from 'react';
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
  const [activeIndex, setActiveIndex] = useState(0);
  const containerRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listboxId = useId();

  const selected = useMemo(() => documents.find((d) => d.doc_id === value), [documents, value]);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return documents.slice(0, 30);
    return documents
      .filter((d) => {
        const hay = `${d.display_title || ''} ${d.filename} ${d.original_filename || ''} ${d.topic} ${topicLabel(d.topic)} ${d.doc_date || ''}`.toLowerCase();
        return hay.includes(q);
      })
      .slice(0, 40);
  }, [documents, query, topicLabel]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query, open]);

  function openAndFocus() {
    setOpen(true);
    window.requestAnimationFrame(() => inputRef.current?.focus());
  }

  function selectOption(docId: string) {
    onChange(docId);
    setQuery('');
    setOpen(false);
  }

  function handleInputKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    const totalOptions = filtered.length + 1;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (!open) setOpen(true);
      setActiveIndex((prev) => (prev + 1) % totalOptions);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (!open) setOpen(true);
      setActiveIndex((prev) => (prev - 1 + totalOptions) % totalOptions);
    } else if (e.key === 'Home') {
      e.preventDefault();
      setActiveIndex(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      setActiveIndex(totalOptions - 1);
    } else if (e.key === 'Enter' && open) {
      e.preventDefault();
      if (activeIndex === 0) {
        selectOption('');
      } else {
        const item = filtered[activeIndex - 1];
        if (item) selectOption(item.doc_id);
      }
    } else if (e.key === 'Escape') {
      e.preventDefault();
      setOpen(false);
      setQuery('');
    }
  }

  return (
    <div
      ref={containerRef}
      className="relative"
      onBlur={(e) => {
        if (!containerRef.current?.contains(e.relatedTarget as Node | null)) {
          setOpen(false);
        }
      }}
    >
      <div
        className="flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs"
        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
      >
        <Search className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
        {selected && !open ? (
          <button
            type="button"
            aria-expanded={open}
            aria-haspopup="listbox"
            onClick={openAndFocus}
            onKeyDown={(e) => {
              if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                openAndFocus();
              }
            }}
            className="flex min-w-0 flex-1 items-center gap-1.5 text-left outline-none"
          >
            <FileText className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
            <span className="truncate font-medium">{selected.display_title?.trim() || selected.filename}</span>
            <span className="truncate text-[11px]" style={{ color: 'var(--text-muted)' }}>
              ({topicLabel(selected.topic)})
            </span>
          </button>
        ) : (
          <input
            ref={inputRef}
            type="text"
            role="combobox"
            aria-expanded={open}
            aria-controls={listboxId}
            aria-autocomplete="list"
            value={query}
            onFocus={() => setOpen(true)}
            onKeyDown={handleInputKeyDown}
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
              setOpen(false);
            }}
            className="rounded p-0.5 hover:bg-black/10"
          >
            <X className="h-3 w-3" />
          </button>
        )}
      </div>

      {open && (
        <div
          id={listboxId}
          role="listbox"
          className="absolute right-0 left-0 z-30 mt-1 max-h-56 overflow-auto rounded-lg border p-1 shadow-lg"
          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
        >
          <button
            type="button"
            role="option"
            aria-selected={value === ''}
            onPointerDown={(e) => {
              if (e.pointerType === 'mouse') {
                e.preventDefault();
                selectOption('');
              }
            }}
            onClick={() => selectOption('')}
            onMouseEnter={() => setActiveIndex(0)}
            className="w-full rounded px-2 py-1.5 text-left text-xs"
            style={{
              color: 'var(--text-muted)',
              background: activeIndex === 0 ? 'var(--accent-soft)' : 'transparent',
            }}
          >
            {t('docPickerNone')}
          </button>
          {filtered.map((d, idx) => {
            const optionIdx = idx + 1;
            const isActive = activeIndex === optionIdx;
            return (
              <button
                key={d.doc_id}
                type="button"
                role="option"
                aria-selected={value === d.doc_id}
                onPointerDown={(e) => {
                  if (e.pointerType === 'mouse') {
                    e.preventDefault();
                    selectOption(d.doc_id);
                  }
                }}
                onClick={() => selectOption(d.doc_id)}
                onMouseEnter={() => setActiveIndex(optionIdx)}
                className="flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs"
                style={{
                  background: isActive ? 'var(--accent-soft)' : 'transparent',
                }}
              >
                <span className="min-w-0 truncate font-medium">{d.display_title?.trim() || d.filename}</span>
                <span className="shrink-0 truncate text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {topicLabel(d.topic)}
                  {d.doc_date ? ` · ${d.doc_date}` : ''}
                </span>
              </button>
            );
          })}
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
