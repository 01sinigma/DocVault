import { ExternalLink, FolderInput, FolderOpen, Mic, ScanEye, Trash2 } from 'lucide-react';
import { useI18n } from '../../i18n';
import type { DocItem } from '../../types';
import { AUDIO_EXT_SET } from '../modules/AudioPlayerPane';
import { ReviewStatusBadge } from '../ReviewStatusBadge';

interface Props {
  doc: DocItem;
  active: boolean;
  checked: boolean;
  topicDisplay: string;
  onSelect: (docId: string) => void;
  onToggleCheck: (docId: string, shiftKey?: boolean) => void;
  onOpenNative: (docId: string) => void;
  onReveal: (docId: string) => void;
  onMoveEdit: (doc: DocItem) => void;
  onMoveToTrash?: (doc: DocItem) => void;
}

export function DocumentListRow({
  doc,
  active,
  checked,
  topicDisplay,
  onSelect,
  onToggleCheck,
  onOpenNative,
  onReveal,
  onMoveEdit,
  onMoveToTrash,
}: Props) {
  const { t } = useI18n();
  const vlmCount = doc.needs_vlm_pages_count ?? doc.needs_vlm_pages?.length ?? 0;
  const cleanDisplay = (doc.display_title || '').trim();
  const primaryTitle = cleanDisplay || doc.filename;
  const extDot = doc.filename.lastIndexOf('.');
  const isAudio = extDot >= 0 && AUDIO_EXT_SET.has(doc.filename.slice(extDot).toLowerCase());

  return (
    <div
      role="button"
      data-doc-row="1"
      tabIndex={0}
      aria-current={active ? 'true' : undefined}
      onClick={() => onSelect(doc.doc_id)}
      onDoubleClick={() => onOpenNative(doc.doc_id)}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onSelect(doc.doc_id);
        }
      }}
      title={t('docRowTitle')}
      className="group cursor-pointer p-3 transition-colors outline-none focus-visible:ring-1"
      style={{
        background: active ? 'var(--accent-soft)' : 'transparent',
        borderColor: 'var(--border)',
      }}
    >
      <div className="flex items-start justify-between gap-2">
        <input
          type="checkbox"
          checked={checked}
          onClick={(e) => {
            e.stopPropagation();
            if (e.shiftKey) {
              e.preventDefault();
              onToggleCheck(doc.doc_id, true);
            }
          }}
          onChange={() => onToggleCheck(doc.doc_id, false)}
          className="mt-1 shrink-0 cursor-pointer"
          aria-label={doc.filename}
        />
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-semibold">{primaryTitle}</div>
          {cleanDisplay && cleanDisplay !== doc.filename ? (
            <div className="truncate font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>
              {doc.filename}
            </div>
          ) : (
            doc.original_filename &&
            doc.original_filename !== doc.filename && (
              <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                {t('originalNamePrefix', { name: doc.original_filename })}
              </div>
            )
          )}
          <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
            <span className="truncate">{topicDisplay}</span>
            {doc.doc_date && <span>· {doc.doc_date}</span>}
            <span>· {t('pagesShort', { count: doc.page_count })}</span>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-0.5">
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onOpenNative(doc.doc_id);
            }}
            className="rounded p-1 opacity-85 hover:bg-black/10 hover:opacity-100"
            title={t('openOnPcTitle')}
            aria-label={`${t('openOnPcTitle')}: ${doc.filename}`}
          >
            <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
          </button>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onReveal(doc.doc_id);
            }}
            className={`dv-touch-reveal rounded p-1 hover:bg-black/10 hover:opacity-100 ${
              active ? 'opacity-100' : 'opacity-70 sm:opacity-0 sm:group-focus-within:opacity-100 sm:group-hover:opacity-100'
            }`}
            title={t('showInFolderTitle')}
            aria-label={`${t('showInFolderTitle')}: ${doc.filename}`}
          >
            <FolderOpen className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
          </button>
          <button
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onMoveEdit(doc);
            }}
            className={`dv-touch-reveal rounded p-1 hover:bg-black/10 hover:opacity-100 ${
              active ? 'opacity-100' : 'opacity-70 sm:opacity-0 sm:group-focus-within:opacity-100 sm:group-hover:opacity-100'
            }`}
            title={t('moveDocTitle')}
            aria-label={`${t('moveDocTitle')}: ${doc.filename}`}
          >
            <FolderInput className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
          </button>
          {onMoveToTrash && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onMoveToTrash(doc);
              }}
              className={`dv-touch-reveal rounded p-1 dv-hover hover:opacity-100 ${
                active ? 'opacity-100' : 'opacity-70 sm:opacity-0 sm:group-focus-within:opacity-100 sm:group-hover:opacity-100'
              }`}
              title={t('moveToTrashRowTitle')}
              aria-label={`${t('moveToTrashRowTitle')}: ${doc.filename}`}
            >
              <Trash2 className="h-3.5 w-3.5" style={{ color: 'var(--danger)' }} />
            </button>
          )}
        </div>
      </div>

      <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1.5 pl-5">
        <div className="flex flex-wrap items-center gap-1.5">
          <ReviewStatusBadge
            analysisStatus={doc.analysis_status}
            qualityTier={doc.quality_tier}
            compact
          />
          {isAudio && (
            <span
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              <Mic className="h-2.5 w-2.5" />
              {t('fmtGroupAudio')}
            </span>
          )}
          {Boolean(doc.is_standalone) && (
            <span
              className="inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
            >
              {t('orphanDiagStandalone')}
            </span>
          )}
          {vlmCount > 0 && (
            <span
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium"
              style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
              title={t('vlmNeedsReviewBadge')}
            >
              <ScanEye className="h-3 w-3" />
              VLM {vlmCount}
            </span>
          )}
        </div>
        {!doc.is_active && (
          <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
            {t('supersededBadge')}
          </span>
        )}
      </div>
    </div>
  );
}
