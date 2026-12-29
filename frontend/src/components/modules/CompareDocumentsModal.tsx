import { useEffect, useState } from 'react';
import { ArrowLeftRight, CheckCircle2, GitCompare, Loader2 } from 'lucide-react';
import { apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type { CompareDocsResponse, DocItem, NotifyFn } from '../../types';
import { DocumentPicker } from '../DocumentPicker';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  documents: DocItem[];
  initialOldDocId?: string;
  initialNewDocId?: string;
  onClose: () => void;
  onSuperseded?: (oldDocId: string, newDocId: string) => Promise<void> | void;
  notify: NotifyFn;
}

export function CompareDocumentsModal({
  open,
  documents,
  initialOldDocId = '',
  initialNewDocId = '',
  onClose,
  onSuperseded,
  notify,
}: Props) {
  const { t } = useI18n();
  const [oldDocId, setOldDocId] = useState(initialOldDocId);
  const [newDocId, setNewDocId] = useState(initialNewDocId);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<CompareDocsResponse | null>(null);
  const [err, setErr] = useState('');
  const [evidenceNote, setEvidenceNote] = useState('');
  const [superseding, setSuperseding] = useState(false);

  useEffect(() => {
    if (open) {
      setOldDocId(initialOldDocId);
      setNewDocId(initialNewDocId);
      setResult(null);
      setErr('');
      setEvidenceNote('');
    }
  }, [open, initialOldDocId, initialNewDocId]);

  useEffect(() => {
    if (!open || !oldDocId || !newDocId || oldDocId === newDocId) {
      setResult(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErr('');
    void apiPost<CompareDocsResponse>('/api/documents/compare', {
      old_doc_id: oldDocId,
      new_doc_id: newDocId,
      max_diff_chars: 12000,
    })
      .then((res) => {
        if (!cancelled) setResult(res);
      })
      .catch((e) => {
        if (!cancelled) {
          setResult(null);
          setErr(e instanceof Error ? e.message : String(e));
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, oldDocId, newDocId]);

  async function handleMarkSuperseded() {
    if (!result || superseding) return;
    setSuperseding(true);
    try {
      await apiPost(`/api/documents/${encodeURIComponent(result.old_doc_id)}/supersede`, {
        new_doc_id: result.new_doc_id,
        evidence_note: evidenceNote.trim(),
      });
      notify(
        t('compareSupersededOk', {
          oldName: result.old_display_title || result.old_filename,
          newName: result.new_display_title || result.new_filename,
        }),
        'ok',
      );
      if (onSuperseded) {
        await onSuperseded(result.old_doc_id, result.new_doc_id);
      }
      onClose();
    } catch (e) {
      notify(e instanceof Error ? e.message : String(e), 'err');
    } finally {
      setSuperseding(false);
    }
  }

  const diffLines = (result?.diff || '').split('\n');

  return (
    <Modal open={open} onClose={onClose} title={t('compareModalTitle')} maxWidth="max-w-4xl">
      <div className="space-y-4 p-4 text-xs sm:p-5">
        <div className="grid gap-3 md:grid-cols-[1fr_auto_1fr] md:items-end">
          <div>
            <label className="mb-1 block font-medium">{t('compareOldDocLabel')}</label>
            <DocumentPicker documents={documents} value={oldDocId} onChange={setOldDocId} />
          </div>
          <div className="flex justify-center">
            <button
              type="button"
              disabled={!oldDocId && !newDocId}
              onClick={() => {
                setOldDocId(newDocId);
                setNewDocId(oldDocId);
              }}
              aria-label={t('compareSwapBtn')}
              title={t('compareSwapBtn')}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-40"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <ArrowLeftRight className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
              <span className="md:hidden">{t('compareSwapBtn')}</span>
            </button>
          </div>
          <div>
            <label className="mb-1 block font-medium">{t('compareNewDocLabel')}</label>
            <DocumentPicker documents={documents} value={newDocId} onChange={setNewDocId} />
          </div>
        </div>

        {loading && (
          <div className="flex items-center justify-center py-8" style={{ color: 'var(--text-muted)' }}>
            <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
            {t('loadingDocDetail')}
          </div>
        )}

        {err && (
          <div role="alert" className="rounded-lg px-3 py-2 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
            {err}
          </div>
        )}

        {!loading && result && (
          <div className="space-y-4">
            {/* Metadata & Money Summary */}
            <div className="grid gap-2.5 sm:grid-cols-3">
              <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                  {t('compareDateDiffLabel')}
                </div>
                <div className="mt-1 font-medium">
                  <span style={{ color: 'var(--text-muted)' }}>{result.doc_date_diff.old || '—'}</span>{' '}
                  →{' '}
                  <span style={{ color: result.doc_date_diff.changed ? 'var(--accent)' : 'var(--text)' }}>
                    {result.doc_date_diff.new || '—'}
                  </span>
                </div>
              </div>
              <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                  {t('compareTablesDiffLabel')}
                </div>
                <div className="mt-1 font-medium">
                  {result.table_count_diff.old} → {result.table_count_diff.new}{' '}
                  {result.table_count_diff.delta !== 0 && (
                    <span style={{ color: result.table_count_diff.delta > 0 ? 'var(--ok)' : 'var(--danger)' }}>
                      ({result.table_count_diff.delta > 0 ? '+' : ''}
                      {result.table_count_diff.delta})
                    </span>
                  )}
                </div>
              </div>
              <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                  {t('compareMoneyAddedLabel')} / {t('compareMoneyRemovedLabel')}
                </div>
                <div className="mt-1 flex flex-wrap gap-1 text-[11px]">
                  {result.money_tags_diff.added.map((m) => (
                    <span key={`add-${m}`} className="rounded px-1.5 py-0.5 font-medium" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
                      +{m}
                    </span>
                  ))}
                  {result.money_tags_diff.removed.map((m) => (
                    <span key={`rm-${m}`} className="rounded px-1.5 py-0.5 font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                      -{m}
                    </span>
                  ))}
                  {result.money_tags_diff.added.length === 0 && result.money_tags_diff.removed.length === 0 && (
                    <span style={{ color: 'var(--text-muted)' }}>
                      {result.money_tags_diff.unchanged.length > 0
                        ? `${t('compareMoneySameLabel')}: ${result.money_tags_diff.unchanged.slice(0, 3).join(', ')}`
                        : '—'}
                    </span>
                  )}
                </div>
              </div>
            </div>

            {/* Unified Text Diff */}
            <div className="rounded-xl border" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div
                className="flex items-center justify-between gap-2 border-b px-3 py-2 text-[11px] font-semibold"
                style={{ borderColor: 'var(--border)' }}
              >
                <span className="inline-flex items-center gap-1.5">
                  <GitCompare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                  {result.old_filename} → {result.new_filename}
                </span>
                {result.diff_truncated && (
                  <span style={{ color: 'var(--warn)' }}>{t('compareDiffTruncated')}</span>
                )}
              </div>
              {!result.diff.trim() ? (
                <div className="p-4 text-center" style={{ color: 'var(--text-muted)' }}>
                  {t('compareNoTextDiff')}
                </div>
              ) : (
                <div className="max-h-72 overflow-auto p-2 font-mono text-[11px] leading-relaxed">
                  {diffLines.map((line, i) => {
                    const isAdd = line.startsWith('+') && !line.startsWith('+++');
                    const isDel = line.startsWith('-') && !line.startsWith('---');
                    const isHunk = line.startsWith('@@');
                    return (
                      <div
                        key={i}
                        className="whitespace-pre-wrap px-2 py-0.5"
                        style={{
                          background: isAdd
                            ? 'var(--ok-bg)'
                            : isDel
                              ? 'var(--danger-bg)'
                              : isHunk
                                ? 'var(--accent-soft)'
                                : 'transparent',
                          color: isAdd
                            ? 'var(--ok)'
                            : isDel
                              ? 'var(--danger)'
                              : isHunk
                                ? 'var(--accent)'
                                : 'var(--text)',
                        }}
                      >
                        {line || ' '}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Mark Older as Superseded Action */}
            <div
              className="flex flex-col gap-2 rounded-xl border p-3 sm:flex-row sm:items-center"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <input
                type="text"
                value={evidenceNote}
                onChange={(e) => setEvidenceNote(e.target.value)}
                placeholder={t('compareSupersededNotePlaceholder')}
                className="min-w-0 flex-1 rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
              />
              <button
                type="button"
                disabled={superseding}
                onClick={() => void handleMarkSuperseded()}
                className="inline-flex shrink-0 items-center justify-center gap-1.5 rounded-lg px-3.5 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
                {superseding ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
                {t('compareMarkSupersededBtn')}
              </button>
            </div>
          </div>
        )}
      </div>
    </Modal>
  );
}
