import { useEffect, useState } from 'react';
import { ArrowDown, ArrowUp, Loader2, Merge } from 'lucide-react';
import { apiPost } from '../../api';
import { useI18n } from '../../i18n';
import type { DocItem, NotifyFn } from '../../types';
import { Modal } from '../Modal';

interface Props {
  open: boolean;
  docs: DocItem[];
  onClose: () => void;
  onMerged: (newDocId?: string) => Promise<void>;
  notify: NotifyFn;
}

export function PdfMergeModal({ open, docs, onClose, onMerged, notify }: Props) {
  const { t } = useI18n();
  const [orderedDocs, setOrderedDocs] = useState<DocItem[]>(docs);
  const [duplex, setDuplex] = useState(false);
  const [reverseBack, setReverseBack] = useState(false);
  const [busy, setBusy] = useState(false);

  const docsKey = docs.map((d) => d.doc_id).join(',');
  useEffect(() => {
    if (open) {
      setOrderedDocs(docs);
    }
  }, [open, docsKey]);

  function moveDoc(idx: number, delta: -1 | 1) {
    setOrderedDocs((prev) => {
      const nextIdx = idx + delta;
      if (nextIdx < 0 || nextIdx >= prev.length) return prev;
      const copy = [...prev];
      const [item] = copy.splice(idx, 1);
      copy.splice(nextIdx, 0, item);
      return copy;
    });
  }

  async function handleMerge(e: React.FormEvent) {
    e.preventDefault();
    if (orderedDocs.length < 2 || busy) return;
    setBusy(true);
    try {
      const res = await apiPost<{
        ok: boolean;
        result?: { doc_id?: string; status?: string; reason?: string; error?: string };
      }>('/api/documents/merge', {
        doc_ids: orderedDocs.map((d) => d.doc_id),
        duplex_interleave: duplex,
        reverse_back: reverseBack,
      });
      const st = res.result?.status;
      if (st === 'quarantined' || st === 'error') {
        notify(res.result?.reason || res.result?.error || st, 'err');
        onClose();
        await onMerged(undefined);
        return;
      }
      notify(t('pdfMergeOk', { count: orderedDocs.length }), 'ok');
      onClose();
      await onMerged(res.result?.doc_id);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  return (
    <Modal open={open} onClose={onClose} title={t('pdfMergeModalTitle', { count: orderedDocs.length })} maxWidth="max-w-md">
      <form onSubmit={handleMerge} className="space-y-3 p-4 text-xs sm:p-5">
        <p style={{ color: 'var(--text-muted)' }}>{t('pdfMergeModalDesc')}</p>
        <ul className="max-h-48 space-y-1 overflow-auto rounded-lg border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
          {orderedDocs.map((d, i) => (
            <li key={d.doc_id} className="flex items-center justify-between gap-2 rounded px-1 py-0.5">
              <span className="min-w-0 flex-1 truncate font-medium">
                {i + 1}. {d.display_title || d.filename}
              </span>
              <span className="flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  disabled={i === 0 || busy}
                  onClick={() => moveDoc(i, -1)}
                  aria-label={t('pdfMoveUpAria')}
                  title={t('pdfMoveUpAria')}
                  className="rounded border p-0.5 dv-hover disabled:opacity-30"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                >
                  <ArrowUp className="h-3 w-3" />
                </button>
                <button
                  type="button"
                  disabled={i === orderedDocs.length - 1 || busy}
                  onClick={() => moveDoc(i, 1)}
                  aria-label={t('pdfMoveDownAria')}
                  title={t('pdfMoveDownAria')}
                  className="rounded border p-0.5 dv-hover disabled:opacity-30"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                >
                  <ArrowDown className="h-3 w-3" />
                </button>
              </span>
            </li>
          ))}
        </ul>
        <label className="flex cursor-pointer items-center gap-2">
          <input type="checkbox" checked={duplex} onChange={(e) => setDuplex(e.target.checked)} />
          <span>{t('pdfMergeDuplexLabel')}</span>
        </label>
        {duplex && (
          <label className="flex cursor-pointer items-center gap-2 pl-5">
            <input type="checkbox" checked={reverseBack} onChange={(e) => setReverseBack(e.target.checked)} />
            <span>{t('pdfMergeReverseBackLabel')}</span>
          </label>
        )}
        <div className="flex justify-end gap-2 pt-1">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border px-3 py-1.5"
            style={{ borderColor: 'var(--border)' }}
          >
            {t('cancelBtn')}
          </button>
          <button
            type="submit"
            disabled={busy || orderedDocs.length < 2}
            className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent-solid)' }}
          >
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Merge className="h-3.5 w-3.5" />}
            {t('pdfMergeBtn')}
          </button>
        </div>
      </form>
    </Modal>
  );
}
