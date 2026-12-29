import { useEffect, useMemo, useRef, useState } from 'react';
import { Calendar, FileText, Folder, Loader2, Search, Sparkles, X } from 'lucide-react';
import { apiSearch } from '../api';
import { useI18n } from '../i18n';
import type { FolderNode, SearchHit } from '../types';
import { parseBbox, type BBox } from '../utils/bbox';
import { Modal } from './Modal';

type SearchMode = 'hybrid' | 'exact' | 'date';

interface Props {
  open: boolean;
  folders: FolderNode[];
  initialTopic?: string;
  onClose: () => void;
  onSelectHit: (docId: string, pageNum: number, bbox?: BBox | null) => void;
}

export function GlobalSearchModal({ open, folders, initialTopic = '', onClose, onSelectHit }: Props) {
  const { t, topicLabel } = useI18n();
  const [query, setQuery] = useState('');
  const [mode, setMode] = useState<SearchMode>('hybrid');
  const [topic, setTopic] = useState(initialTopic);
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [loading, setLoading] = useState(false);
  const [errMsg, setErrMsg] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);

  const inputRef = useRef<HTMLInputElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);

  useEffect(() => {
    if (open) {
      setTopic(initialTopic);
      setActiveIdx(0);
      globalThis.setTimeout(() => inputRef.current?.focus(), 20);
    }
  }, [open, initialTopic]);

  const sortedFolders = useMemo(
    () => [...folders].sort((a, b) => a.path.localeCompare(b.path)),
    [folders],
  );

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setHits([]);
      setLoading(false);
      setErrMsg('');
      setActiveIdx(0);
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    setErrMsg('');

    const timer = globalThis.setTimeout(() => {
      void apiSearch(
        {
          q: trimmed,
          mode,
          topic: topic || undefined,
          limit: 25,
          include_subfolders: true,
        },
        controller.signal,
      )
        .then((res) => {
          if (controller.signal.aborted) return;
          setHits(res.hits || []);
          setActiveIdx(0);
          setLoading(false);
        })
        .catch((err: unknown) => {
          if (controller.signal.aborted) return;
          if (err instanceof DOMException && err.name === 'AbortError') return;
          setHits([]);
          setLoading(false);
          setErrMsg(err instanceof Error ? err.message : String(err));
        });
    }, 180);

    return () => {
      globalThis.clearTimeout(timer);
      controller.abort();
    };
  }, [open, query, mode, topic]);

  useEffect(() => {
    const el = itemRefs.current[activeIdx];
    if (el) {
      el.scrollIntoView({ block: 'nearest' });
    }
  }, [activeIdx]);

  function handleChoose(hit: SearchHit) {
    if (!hit.doc_id) return;
    onSelectHit(hit.doc_id, Math.max(1, hit.page_num || 1), parseBbox(hit.bbox));
    onClose();
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'ArrowDown') {
      if (hits.length === 0) return;
      e.preventDefault();
      setActiveIdx((prev) => (prev + 1) % hits.length);
    } else if (e.key === 'ArrowUp') {
      if (hits.length === 0) return;
      e.preventDefault();
      setActiveIdx((prev) => (prev - 1 + hits.length) % hits.length);
    } else if (e.key === 'Enter') {
      const target = hits[activeIdx];
      if (target) {
        e.preventDefault();
        handleChoose(target);
      }
    }
  }

  const modes: Array<{ id: SearchMode; label: string }> = [
    { id: 'hybrid', label: t('searchModeHybrid') },
    { id: 'exact', label: t('searchModeExact') },
    { id: 'date', label: t('searchModeDate') },
  ];

  return (
    <Modal open={open} onClose={onClose} maxWidth="max-w-2xl">
      <div className="flex flex-col">
        {/* Search Header */}
        <div className="flex items-center gap-2 border-b px-3.5 py-2.5" style={{ borderColor: 'var(--border)' }}>
          <Search className="h-4 w-4 shrink-0" style={{ color: 'var(--text-muted)' }} />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={mode === 'date' ? 'YYYY-MM-DD / YYYY-MM-DD..YYYY-MM-DD' : t('searchGlobalPlaceholder')}
            aria-label={t('searchGlobalPlaceholder')}
            className="min-w-0 flex-1 bg-transparent text-sm outline-none"
            style={{ color: 'var(--text)' }}
          />
          {loading && <Loader2 className="h-4 w-4 shrink-0 animate-spin" style={{ color: 'var(--accent)' }} />}
          {query && (
            <button
              type="button"
              onClick={() => {
                setQuery('');
                inputRef.current?.focus();
              }}
              aria-label={t('bulkClearBtn')}
              className="rounded p-1 hover:opacity-80"
              style={{ color: 'var(--text-muted)' }}
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label={t('closeBtnAria')}
            className="rounded border px-1.5 py-0.5 text-[11px]"
            style={{ borderColor: 'var(--border)', color: 'var(--text-muted)', background: 'var(--surface-alt)' }}
          >
            Esc
          </button>
        </div>

        {/* Mode Tabs & Folder Filter */}
        <div
          className="flex flex-wrap items-center justify-between gap-2 border-b px-3.5 py-2"
          style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
        >
          <div className="flex items-center gap-1" role="tablist" aria-label="Search mode">
            {modes.map((m) => {
              const active = mode === m.id;
              return (
                <button
                  key={m.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  onClick={() => setMode(m.id)}
                  className="rounded-md px-2.5 py-1 text-xs font-medium transition-colors"
                  style={{
                    background: active ? 'var(--accent-solid)' : 'transparent',
                    color: active ? '#ffffff' : 'var(--text-muted)',
                  }}
                >
                  {m.label}
                </button>
              );
            })}
          </div>

          <label className="flex items-center gap-1.5 text-xs" style={{ color: 'var(--text-muted)' }}>
            <Folder className="h-3.5 w-3.5 shrink-0" />
            <select
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
              className="max-w-[210px] rounded-md border px-2 py-1 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            >
              <option value="">{t('allDocuments')}</option>
              {sortedFolders.map((f) => (
                <option key={f.path} value={f.path}>
                  {topicLabel(f.path)}
                </option>
              ))}
            </select>
          </label>
        </div>

        {/* Results */}
        <div className="max-h-[58vh] overflow-y-auto p-2">
          {errMsg && (
            <div
              className="m-2 rounded-lg px-3 py-2 text-xs"
              style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
            >
              {errMsg}
            </div>
          )}

          {!query.trim() && (
            <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('searchGlobalPlaceholder')}
            </div>
          )}

          {query.trim() && !loading && !errMsg && hits.length === 0 && (
            <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('searchNoResults')}
            </div>
          )}

          <div className="space-y-1">
            {hits.map((hit, idx) => {
              const selected = idx === activeIdx;
              return (
                <button
                  key={`${hit.doc_id}-${hit.page_num}-${idx}`}
                  ref={(el) => {
                    itemRefs.current[idx] = el;
                  }}
                  type="button"
                  onMouseEnter={() => setActiveIdx(idx)}
                  onClick={() => handleChoose(hit)}
                  className="flex w-full flex-col gap-1 rounded-lg border px-3 py-2 text-left transition-colors"
                  style={{
                    borderColor: selected ? 'var(--accent)' : 'transparent',
                    background: selected ? 'var(--accent-soft)' : 'transparent',
                  }}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-1.5">
                      <FileText className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      <span className="truncate text-xs font-semibold" style={{ color: 'var(--text)' }}>
                        {hit.filename || hit.doc_id}
                      </span>
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-1.5 text-[11px]">
                      {hit.reranked && (
                        <span
                          className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 font-medium"
                          style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
                        >
                          <Sparkles className="h-2.5 w-2.5" />
                          {t('searchRerankedBadge')}
                        </span>
                      )}
                      {hit.doc_date && (
                        <span className="inline-flex items-center gap-1" style={{ color: 'var(--text-muted)' }}>
                          <Calendar className="h-3 w-3" />
                          {hit.doc_date}
                        </span>
                      )}
                      {hit.topic && (
                        <span
                          className="rounded px-1.5 py-0.5"
                          style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                        >
                          {topicLabel(hit.topic)}
                        </span>
                      )}
                      <span
                        className="rounded px-1.5 py-0.5 font-medium"
                        style={{ background: 'var(--surface-alt)', color: 'var(--accent)' }}
                      >
                        {t('pagePrefix', { num: hit.page_num || 1 })}
                      </span>
                    </div>
                  </div>
                  {hit.snippet && (
                    <p className="line-clamp-2 text-xs leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                      {hit.snippet}
                    </p>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      </div>
    </Modal>
  );
}
