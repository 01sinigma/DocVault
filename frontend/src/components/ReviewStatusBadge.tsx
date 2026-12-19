import { CheckCircle2, Clock, RefreshCw } from 'lucide-react';
import { useI18n } from '../i18n';
import type { AnalysisStatus } from '../types';

interface Props {
  analysisStatus?: AnalysisStatus | string;
  qualityTier?: string;
  compact?: boolean;
}

export function ReviewStatusBadge({ analysisStatus, qualityTier, compact = false }: Props) {
  const { t } = useI18n();
  const effective: AnalysisStatus =
    analysisStatus === 'verified_agent' || analysisStatus === 'needs_recheck' || analysisStatus === 'raw'
      ? analysisStatus
      : qualityTier?.startsWith('high:') && qualityTier.includes('agent')
        ? 'verified_agent'
        : 'raw';

  if (effective === 'verified_agent') {
    return (
      <span
        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
        style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}
        title={t('badgeVerifiedTitle')}
      >
        <CheckCircle2 className="h-3 w-3 shrink-0" />
        {compact ? t('badgeVerifiedCompact') : t('badgeVerifiedFull')}
      </span>
    );
  }
  if (effective === 'needs_recheck') {
    return (
      <span
        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
        style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
        title={t('badgeRecheckTitle')}
      >
        <RefreshCw className="h-3 w-3 shrink-0" />
        {compact ? t('badgeRecheckCompact') : t('badgeRecheckFull')}
      </span>
    );
  }
  return (
    <span
      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
      style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
      title={t('badgeRawTitle')}
    >
      <Clock className="h-3 w-3 shrink-0" />
      {compact ? t('badgeRawCompact') : t('badgeRawFull')}
    </span>
  );
}
