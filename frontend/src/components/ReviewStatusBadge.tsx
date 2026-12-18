import { CheckCircle2, Clock, RefreshCw } from 'lucide-react';
import type { AnalysisStatus } from '../types';

interface Props {
  analysisStatus?: AnalysisStatus | string;
  qualityTier?: string;
  compact?: boolean;
}

export function ReviewStatusBadge({ analysisStatus, qualityTier, compact = false }: Props) {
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
        title="Документ проверен и рассортирован AI-агентом"
      >
        <CheckCircle2 className="h-3 w-3 shrink-0" />
        {compact ? 'AI ✓' : 'Проверено AI'}
      </span>
    );
  }
  if (effective === 'needs_recheck') {
    return (
      <span
        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
        style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
        title="Помечен к повторной проверке AI-агентом"
      >
        <RefreshCw className="h-3 w-3 shrink-0" />
        {compact ? 'Перепроверить' : 'Перепроверить AI'}
      </span>
    );
  }
  return (
    <span
      className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium"
      style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
      title="Черновик локального разбора — ожидает проверки AI-агентом по MCP"
    >
      <Clock className="h-3 w-3 shrink-0" />
      {compact ? 'Ожидает AI' : 'Черновик (ожидает AI)'}
    </span>
  );
}
