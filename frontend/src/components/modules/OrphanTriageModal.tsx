import { useCallback, useEffect, useState } from 'react';
import { CheckCircle2, Link2, Loader2, Sparkles, Trash2, Unlink } from 'lucide-react';
import { apiGet, apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type { OrphanItem, OrphanTriageResponse } from '../../types';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  onClose: () => void;
  onOpenDoc: (docId: string) => void;
  onRefreshArchive: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function OrphanTriageModal({ open, onClose, onOpenDoc, onRefreshArchive, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const [data, setData] = useState<OrphanTriageResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState('');
  const [showStandalone, setShowStandalone] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiGet<OrphanTriageResponse>(
        `/api/modules/orphans?include_standalone=${showStandalone ? '1' : '0'}`,
      );
      setData(res);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setLoading(false);
    }
  }, [notify, showStandalone]);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  async function handleLink(srcId: string, tgtId: string, reason: string) {
    setBusyId(`${srcId}:${tgtId}`);
    try {
      await apiPost('/api/relations', {
        source_doc_id: srcId,
        target_doc_id: tgtId,
        relation_type: 'agent_related',
        shared_value: reason.slice(0, 60) || 'orphan triage',
        evidence_note: 'Linked via Orphan Triage',
      });
      notify(t('orphanLinkedOk'), 'ok');
      await load();
      await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusyId('');
    }
  }

  async function handleStandalone(item: OrphanItem) {
    setBusyId(item.doc_id);
    try {
      await apiPost(`/api/modules/orphans/${encodeURIComponent(item.doc_id)}/standalone`, {
        is_standalone: !item.is_standalone,
      });
      notify(item.is_standalone ? t('orphanUnmarkedStandaloneOk') : t('orphanMarkedStandaloneOk'), 'ok');
      await load();
      await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusyId('');
    }
  }

  async function handleTrash(docId: string) {
    setBusyId(docId);
    try {
      await apiPost('/api/documents/bulk-action', {
        doc_ids: [docId],
        action: 'delete',
        delete_archive_files: true,
        delete_original_files: false,
        permanent: false,
      });
      notify(t('bulkMovedToTrashOk', { count: 1 }), 'ok');
      await load();
      await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusyId('');
    }
  }

  async function handleCopyPrompt(item: OrphanItem) {
    const prompt = t('orphanAiPromptTemplate', {
      name: item.display_title || item.filename,
      docId: item.doc_id,
    });
    try {
      await navigator.clipboard.writeText(prompt);
      notify(t('aiReviewPromptCopiedOk'), 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  function diagLabel(diag: string): { text: string; bg: string; color: string } {
    switch (diag) {
      case 'empty_or_low_text':
        return { text: t('orphanDiagEmpty'), bg: 'var(--danger-bg)', color: 'var(--danger)' };
      case 'has_link_candidates':
        return { text: t('orphanDiagCandidates'), bg: 'var(--accent-soft)', color: 'var(--accent)' };
      case 'unreviewed_raw':
        return { text: t('orphanDiagUnreviewed'), bg: 'var(--warn-bg)', color: 'var(--warn)' };
      default:
        return { text: t('orphanDiagStandalone'), bg: 'var(--ok-bg)', color: 'var(--ok)' };
    }
  }

  return (
    <Modal open={open} onClose={onClose} title={t('orphanModalTitle')} maxWidth="max-w-3xl">
      <div className="space-y-3 p-4 text-xs sm:p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 flex-1" style={{ color: 'var(--text-muted)' }}>
            {t('orphanModalDesc')}
          </p>
          <label className="flex shrink-0 cursor-pointer items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
            <input
              type="checkbox"
              checked={showStandalone}
              onChange={(e) => setShowStandalone(e.target.checked)}
            />
            <span>{t('orphanShowStandalone', { count: data?.standalone_count ?? 0 })}</span>
          </label>
        </div>

        {loading && (
          <div className="flex items-center justify-center py-8" style={{ color: 'var(--text-muted)' }}>
            <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
            {t('loadingDocDetail')}
          </div>
        )}

        {!loading && data && data.items.length === 0 && (
          <div
            className="flex items-center justify-center gap-2 rounded-xl border p-6 text-xs font-medium"
            style={{ borderColor: 'var(--ok)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
          >
            <CheckCircle2 className="h-4 w-4" />
            <span>{t('orphanEmptyState')}</span>
          </div>
        )}

        {!loading && data && data.items.length > 0 && (
          <div className="max-h-[60vh] space-y-2.5 overflow-auto pr-1">
            {data.items.map((item) => {
              const badge = diagLabel(item.diagnosis);
              const isBusy = busyId === item.doc_id || busyId.startsWith(`${item.doc_id}:`);
              return (
                <div
                  key={item.doc_id}
                  className="space-y-2 rounded-xl border p-3"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <button
                        type="button"
                        onClick={() => {
                          onOpenDoc(item.doc_id);
                          onClose();
                        }}
                        className="truncate text-left text-xs font-semibold hover:underline"
                        style={{ color: 'var(--text)' }}
                      >
                        {item.display_title || item.filename}
                      </button>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        <span className="truncate">{item.filename}</span>
                        <span>· {topicLabel(item.topic)}</span>
                        <span>· {item.chars_count} ch</span>
                        <span
                          className="rounded px-1.5 py-0.5 font-semibold"
                          style={{ background: badge.bg, color: badge.color }}
                        >
                          {badge.text}
                        </span>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-1">
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => void handleCopyPrompt(item)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                        style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                      >
                        <Sparkles className="h-3 w-3" />
                        {t('orphanAskAiBtn')}
                      </button>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => void handleStandalone(item)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--ok)' }}
                      >
                        <Unlink className="h-3 w-3" />
                        {item.is_standalone ? t('orphanUnmarkStandaloneBtn') : t('orphanKeepStandaloneBtn')}
                      </button>
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => void handleTrash(item.doc_id)}
                        className="inline-flex items-center rounded border p-1 dv-hover"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--danger)' }}
                        title={t('moveToTrashRowTitle')}
                        aria-label={`${t('moveToTrashRowTitle')}: ${item.filename}`}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>

                  {item.candidates.length > 0 && (
                    <div className="space-y-1 border-t pt-2" style={{ borderColor: 'var(--border)' }}>
                      {item.candidates.map((cand) => (
                        <div
                          key={cand.doc_id}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-[11px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          <div className="min-w-0 flex-1">
                            <span className="font-medium">{cand.display_title || cand.filename}</span>
                            <span className="ml-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              {Math.round(cand.score * 100)}% · {cand.reason}
                            </span>
                          </div>
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => void handleLink(item.doc_id, cand.doc_id, cand.reason)}
                            className="inline-flex shrink-0 items-center gap-1 rounded px-2 py-0.5 text-[11px] font-medium text-white disabled:opacity-40"
                            style={{ background: 'var(--accent-solid)' }}
                          >
                            <Link2 className="h-3 w-3" />
                            {t('orphanLinkBtn')}
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </Modal>
  );
}
