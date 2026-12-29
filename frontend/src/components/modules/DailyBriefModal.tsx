import { useCallback, useEffect, useState } from 'react';
import {
  Brain,
  Calendar,
  CheckSquare,
  ExternalLink,
  Loader2,
  RefreshCw,
  ScanEye,
  Sparkles,
} from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type {
  DailyBriefResponse,
  DocInnerTab,
  NotifyFn,
  TodoItem,
  VlmPageQueueItem,
} from '../../types';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  onClose: () => void;
  onOpenDoc: (docId: string, page?: number, innerTab?: DocInnerTab | 'preview') => void;
  onRefreshArchive: () => Promise<void>;
  notify: NotifyFn;
}

export function DailyBriefModal({ open, onClose, onOpenDoc, onRefreshArchive, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const [daysAhead, setDaysAhead] = useState<number>(14);
  const [loading, setLoading] = useState(false);
  const [brief, setBrief] = useState<DailyBriefResponse | null>(null);
  const [vlmPages, setVlmPages] = useState<VlmPageQueueItem[]>([]);
  const [busyTodoId, setBusyTodoId] = useState<number | null>(null);

  const loadBrief = useCallback(async () => {
    setLoading(true);
    try {
      const [briefRes, vlmRes] = await Promise.all([
        apiGet<DailyBriefResponse>(`/api/brief?days_ahead=${daysAhead}`),
        apiGet<VlmPageQueueItem[]>('/api/vlm-pages').catch(() => []),
      ]);
      setBrief(briefRes);
      const mergedVlm =
        Array.isArray(vlmRes) && vlmRes.length > 0
          ? vlmRes
          : briefRes?.needs_vlm_pages || [];
      setVlmPages(mergedVlm);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setLoading(false);
    }
  }, [daysAhead, notify]);

  useEffect(() => {
    if (open) {
      void loadBrief();
    }
  }, [open, loadBrief]);

  async function handleCompleteTodo(td: TodoItem) {
    if (busyTodoId !== null) return;
    setBusyTodoId(td.id);
    try {
      await apiPost(`/api/todos/${td.id}`, { done: true });
      await loadBrief();
      await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusyTodoId(null);
    }
  }

  async function handleCopyAiPrompt() {
    const docs = brief?.needs_review_docs || [];
    if (docs.length === 0) return;
    const ids = docs
      .slice(0, 12)
      .map((d) => d.doc_id)
      .join(', ');
    const prompt = t('aiReviewQueuePromptTemplate', { count: docs.length, ids });
    try {
      await navigator.clipboard.writeText(prompt);
      notify(t('aiReviewPromptCopiedOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  function jump(docId: string, page = 1, tab: DocInnerTab | 'preview' = 'overview') {
    onClose();
    onOpenDoc(docId, page, tab);
  }

  return (
    <Modal open={open} onClose={onClose} title={t('dailyBriefTitle')} maxWidth="max-w-3xl">
      <div className="space-y-4 p-4 text-xs sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <label className="inline-flex items-center gap-2" style={{ color: 'var(--text-muted)' }}>
            <span>{t('dailyBriefDaysLabel')}:</span>
            <select
              value={daysAhead}
              onChange={(e) => setDaysAhead(Number(e.target.value))}
              className="rounded-md border px-2 py-1 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            >
              <option value={7}>7d</option>
              <option value={14}>14d</option>
              <option value={30}>30d</option>
            </select>
          </label>
          <div className="flex items-center gap-1.5">
            {(brief?.needs_review_docs?.length ?? 0) > 0 && (
              <button
                type="button"
                onClick={() => void handleCopyAiPrompt()}
                className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium"
                style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
              >
                <Sparkles className="h-3.5 w-3.5" />
                {t('aiReviewCopyQueueBtn', { count: brief?.needs_review_docs?.length ?? 0 })}
              </button>
            )}
            <button
              type="button"
              disabled={loading}
              onClick={() => void loadBrief()}
              aria-label={t('dailyBriefTitle')}
              className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium disabled:opacity-40"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            </button>
          </div>
        </div>

        {loading && !brief ? (
          <div className="flex items-center justify-center py-10" style={{ color: 'var(--text-muted)' }}>
            <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
            {t('loadingDocDetail')}
          </div>
        ) : (
          <div className="grid gap-4 md:grid-cols-2">
            {/* Upcoming Events */}
            <section className="rounded-xl border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="mb-2 flex items-center gap-1.5 font-semibold">
                <Calendar className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                <span>{t('dailyBriefUpcomingEvents')}</span>
                <span className="ml-auto rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                  {brief?.upcoming_events?.length ?? 0}
                </span>
              </div>
              <div className="max-h-48 space-y-1.5 overflow-auto">
                {(brief?.upcoming_events || []).map((ev) => (
                  <div
                    key={ev.id}
                    className="rounded-lg border px-2.5 py-1.5"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <div className="flex items-center justify-between gap-2 font-medium">
                      <span className="truncate">{ev.title}</span>
                      <span className="shrink-0 font-mono text-[10px]" style={{ color: 'var(--accent)' }}>
                        {ev.event_date}
                        {ev.event_time ? ` ${ev.event_time}` : ''}
                      </span>
                    </div>
                    {ev.doc_id && (
                      <button
                        type="button"
                        onClick={() => jump(ev.doc_id, 1, 'overview')}
                        className="mt-0.5 inline-flex items-center gap-1 text-[10px] underline"
                        style={{ color: 'var(--accent)' }}
                      >
                        <ExternalLink className="h-2.5 w-2.5" />
                        {ev.doc_filename || ev.doc_id.slice(0, 10)}
                      </button>
                    )}
                  </div>
                ))}
                {(brief?.upcoming_events?.length ?? 0) === 0 && (
                  <div className="py-3 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('dailyBriefEmptySection')}
                  </div>
                )}
              </div>
            </section>

            {/* Open Todos */}
            <section className="rounded-xl border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="mb-2 flex items-center gap-1.5 font-semibold">
                <CheckSquare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                <span>{t('dailyBriefOpenTodos')}</span>
                <span className="ml-auto rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                  {brief?.open_todos?.length ?? 0}
                </span>
              </div>
              <div className="max-h-48 space-y-1.5 overflow-auto">
                {(brief?.open_todos || []).map((td) => (
                  <div
                    key={td.id}
                    className="flex items-start gap-2 rounded-lg border px-2.5 py-1.5"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <input
                      type="checkbox"
                      disabled={busyTodoId === td.id}
                      checked={false}
                      onChange={() => void handleCompleteTodo(td)}
                      aria-label={td.title}
                      className="mt-0.5 cursor-pointer"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{td.title}</div>
                      <div className="flex flex-wrap gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {td.priority === 'high' && <span style={{ color: 'var(--danger)' }}>{t('todoUrgent')}</span>}
                        {td.due_date && <span>{td.due_date}</span>}
                        {td.doc_id && (
                          <button
                            type="button"
                            onClick={() => jump(td.doc_id, 1, 'overview')}
                            className="underline"
                            style={{ color: 'var(--accent)' }}
                          >
                            {td.doc_filename || td.doc_id.slice(0, 8)}
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                ))}
                {(brief?.open_todos?.length ?? 0) === 0 && (
                  <div className="py-3 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('dailyBriefEmptySection')}
                  </div>
                )}
              </div>
            </section>

            {/* Needs AI Review */}
            <section className="rounded-xl border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="mb-2 flex items-center gap-1.5 font-semibold">
                <Sparkles className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                <span>{t('dailyBriefNeedsReview')}</span>
                <span className="ml-auto rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                  {brief?.needs_review_docs?.length ?? 0}
                </span>
              </div>
              <div className="max-h-48 space-y-1.5 overflow-auto">
                {(brief?.needs_review_docs || []).map((doc) => (
                  <button
                    key={doc.doc_id}
                    type="button"
                    onClick={() => jump(doc.doc_id, 1, 'overview')}
                    className="flex w-full items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-left transition-colors dv-hover"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{doc.display_title || doc.filename}</div>
                      <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {topicLabel(doc.topic)}
                      </div>
                    </div>
                    <ExternalLink className="h-3 w-3 shrink-0" style={{ color: 'var(--accent)' }} />
                  </button>
                ))}
                {(brief?.needs_review_docs?.length ?? 0) === 0 && (
                  <div className="py-3 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('dailyBriefEmptySection')}
                  </div>
                )}
              </div>
            </section>

            {/* Pages Needing VLM OCR */}
            <section className="rounded-xl border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="mb-2 flex items-center gap-1.5 font-semibold">
                <ScanEye className="h-3.5 w-3.5" style={{ color: 'var(--warn)' }} />
                <span>{t('dailyBriefVlmQueue')}</span>
                <span className="ml-auto rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                  {vlmPages.length}
                </span>
              </div>
              <div className="max-h-48 space-y-1.5 overflow-auto">
                {vlmPages.map((pg, idx) => (
                  <button
                    key={`${pg.doc_id}_${pg.page_num}_${idx}`}
                    type="button"
                    onClick={() => jump(pg.doc_id, pg.page_num, 'preview')}
                    className="flex w-full items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-left transition-colors dv-hover"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{pg.filename}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {t('pagePrefix', { num: pg.page_num })}
                        {pg.topic ? ` · ${topicLabel(pg.topic)}` : ''}
                      </div>
                    </div>
                    <span className="shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                      VLM
                    </span>
                  </button>
                ))}
                {vlmPages.length === 0 && (
                  <div className="py-3 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('dailyBriefEmptySection')}
                  </div>
                )}
              </div>
            </section>

            {/* Recent Memories */}
            <section className="rounded-xl border p-3 md:col-span-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="mb-2 flex items-center gap-1.5 font-semibold">
                <Brain className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                <span>{t('dailyBriefRecentMemories')}</span>
              </div>
              <div className="max-h-36 space-y-1.5 overflow-auto">
                {(brief?.recent_memories || []).slice(0, 6).map((m) => (
                  <div
                    key={m.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <span className="min-w-0 flex-1">{m.fact}</span>
                    {m.doc_id && (
                      <button
                        type="button"
                        onClick={() => jump(m.doc_id, 1, 'overview')}
                        className="shrink-0 text-[10px] underline"
                        style={{ color: 'var(--accent)' }}
                      >
                        {m.doc_filename || m.doc_id.slice(0, 8)}
                      </button>
                    )}
                  </div>
                ))}
                {(brief?.recent_memories?.length ?? 0) === 0 && (
                  <div className="py-2 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('dailyBriefEmptySection')}
                  </div>
                )}
              </div>
            </section>
          </div>
        )}
      </div>
    </Modal>
  );
}
