import { useMemo, useRef } from 'react';
import { Mic } from 'lucide-react';
import { useI18n } from '../../i18n';

interface TimestampEntry {
  label: string;
  sec: number;
  text: string;
}

const TS_LINE_RE = /\[(\d{1,2}):(\d{2})(?::(\d{2}))?\]\s*(.+)/;

function parseTranscriptTimestamps(markdown: string): TimestampEntry[] {
  const out: TimestampEntry[] = [];
  for (const rawLine of (markdown || '').split(/\r?\n/)) {
    const clean = rawLine.replace(/^[-*]\s*\*\*/, '').replace(/\*\*/g, '').trim();
    const m = clean.match(TS_LINE_RE);
    if (!m) continue;
    const hasHours = m[3] !== undefined;
    const hrs = hasHours ? Number(m[1]) : 0;
    const mins = hasHours ? Number(m[2]) : Number(m[1]);
    const secs = hasHours ? Number(m[3]) : Number(m[2]);
    const total = hrs * 3600 + mins * 60 + secs;
    const label = hasHours
      ? `${String(hrs).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
      : `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    out.push({ label, sec: total, text: m[4].trim() });
  }
  return out;
}

export const AUDIO_EXT_SET = new Set(['.mp3', '.wav', '.m4a', '.ogg', '.opus', '.flac', '.aac', '.webm']);

interface Props {
  docId: string;
  filename: string;
  markdown: string;
}

export function AudioPlayerPane({ docId, filename, markdown }: Props) {
  const { t } = useI18n();
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const timestamps = useMemo(() => parseTranscriptTimestamps(markdown), [markdown]);
  const streamUrl = `/api/documents/${encodeURIComponent(docId)}/original?inline=1`;

  function seekTo(sec: number) {
    const el = audioRef.current;
    if (!el) return;
    el.currentTime = Math.max(0, sec);
    void el.play().catch(() => {});
  }

  return (
    <div className="space-y-3 rounded-xl border p-3.5 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
      <div className="flex items-center gap-2 font-semibold">
        <Mic className="h-4 w-4 shrink-0" style={{ color: 'var(--accent)' }} />
        <span className="truncate">{t('audioPlayerTitle', { name: filename })}</span>
      </div>

      <audio
        ref={audioRef}
        controls
        preload="metadata"
        src={streamUrl}
        className="w-full"
      />

      {timestamps.length > 0 && (
        <div className="space-y-1.5 border-t pt-2.5" style={{ borderColor: 'var(--border)' }}>
          <div className="text-[11px] font-semibold" style={{ color: 'var(--text-muted)' }}>
            {t('audioTimestampsHeader', { count: timestamps.length })}
          </div>
          <div className="max-h-56 space-y-1 overflow-auto pr-1">
            {timestamps.map((entry, idx) => (
              <div key={`${entry.sec}-${idx}`} className="flex items-start gap-2 rounded-md border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                <button
                  type="button"
                  onClick={() => seekTo(entry.sec)}
                  className="shrink-0 rounded px-1.5 py-0.5 font-mono text-[10px] font-semibold"
                  style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                >
                  {entry.label}
                </button>
                <span className="min-w-0 flex-1 leading-snug">{entry.text}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
