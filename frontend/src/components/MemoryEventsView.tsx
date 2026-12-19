import { useState } from 'react';
import { Brain, Calendar, Download, Pencil, Plus, Trash2 } from 'lucide-react';
import { apiDelete, apiPost } from '../api';
import { useI18n } from '../i18n';
import type { DocItem, EventItem, MemoryItem } from '../types';
import { DocumentPicker } from './DocumentPicker';

interface Props {
  memories: MemoryItem[];
  events: EventItem[];
  documents: DocItem[];
  onOpenDoc: (docId: string, page?: number) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function MemoryEventsView({ memories, events, documents, onOpenDoc, onRefresh, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const [memTopic, setMemTopic] = useState('');
  const [memFact, setMemFact] = useState('');
  const [memDocId, setMemDocId] = useState('');
  const [editMem, setEditMem] = useState<MemoryItem | null>(null);

  const [evTitle, setEvTitle] = useState('');
  const [evDate, setEvDate] = useState('');
  const [evTime, setEvTime] = useState('');
  const [evCategory, setEvCategory] = useState('meeting');
  const [evDocId, setEvDocId] = useState('');
  const [evNotes, setEvNotes] = useState('');

  async function handleSaveMemory(e: React.FormEvent) {
    e.preventDefault();
    if (!memFact.trim()) return;
    const topicVal = memTopic.trim() || t('notesDefaultTopic');
    try {
      if (editMem) {
        await apiPost(`/api/memory/${editMem.id}`, { topic: topicVal, fact: memFact.trim() });
        notify(t('memoryUpdatedOk'), 'ok');
      } else {
        await apiPost('/api/memory', { topic: topicVal, fact: memFact.trim(), doc_id: memDocId });
        notify(t('memorySavedOk'), 'ok');
      }
      setEditMem(null);
      setMemTopic('');
      setMemFact('');
      setMemDocId('');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleAddEvent(e: React.FormEvent) {
    e.preventDefault();
    if (!evTitle.trim() || !evDate.trim()) return;
    try {
      await apiPost('/api/events', {
        title: evTitle.trim(),
        event_date: evDate,
        event_time: evTime,
        category: evCategory,
        notes: evNotes,
        doc_id: evDocId,
      });
      setEvTitle('');
      setEvDate('');
      setEvTime('');
      setEvNotes('');
      setEvDocId('');
      notify(t('eventAddedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  return (
    <div className="grid gap-5 lg:grid-cols-2">
      <section className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Brain className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('memoryHeader', { count: memories.length })}</h2>
          </div>
          {editMem && (
            <button
              type="button"
              onClick={() => {
                setEditMem(null);
                setMemTopic('');
                setMemFact('');
              }}
              className="text-xs underline"
              style={{ color: 'var(--accent)' }}
            >
              {t('cancelEditBtn')}
            </button>
          )}
        </div>

        <form onSubmit={handleSaveMemory} className="mb-4 space-y-2 rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
          <input
            type="text"
            value={memTopic}
            onChange={(e) => setMemTopic(e.target.value)}
            placeholder={t('memoryTopicPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          {!editMem && <DocumentPicker documents={documents} value={memDocId} onChange={setMemDocId} />}
          <textarea
            rows={2}
            value={memFact}
            onChange={(e) => setMemFact(e.target.value)}
            placeholder={t('memoryFactPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <button
            type="submit"
            disabled={!memFact.trim()}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            {editMem ? t('memoryUpdateBtn') : t('memorySaveBtn')}
          </button>
        </form>

        <div className="max-h-[480px] space-y-2 overflow-auto">
          {memories.map((m) => (
            <div key={m.id} className="rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="flex items-start justify-between gap-2">
                <span className="rounded px-1.5 py-0.5 text-[11px] font-medium" style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}>
                  {topicLabel(m.topic)}
                </span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    aria-label={t('editAria')}
                    onClick={() => {
                      setEditMem(m);
                      setMemTopic(m.topic);
                      setMemFact(m.fact);
                    }}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    aria-label={t('deleteFactAria')}
                    onClick={async () => {
                      await apiDelete(`/api/memory/${m.id}`);
                      await onRefresh();
                    }}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              <p className="mt-1.5 leading-relaxed">{m.fact}</p>
              <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                <span>{m.author_agent} · {m.created_at.slice(0, 10)}</span>
                {m.doc_id && (
                  <button
                    type="button"
                    onClick={() => onOpenDoc(m.doc_id)}
                    className="underline"
                    style={{ color: 'var(--accent)' }}
                  >
                    {m.doc_filename || m.doc_id.slice(0, 8)}
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      </section>

      <section className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Calendar className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('eventsHeaderTitle', { count: events.length })}</h2>
          </div>
          <a
            href="/api/events/calendar.ics"
            className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
          >
            <Download className="h-3.5 w-3.5" />
            {t('exportIcsBtn')}
          </a>
        </div>

        <form onSubmit={handleAddEvent} className="mb-4 space-y-2 rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
          <input
            type="text"
            value={evTitle}
            onChange={(e) => setEvTitle(e.target.value)}
            placeholder={t('eventTitlePlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <div className="grid gap-2 sm:grid-cols-3">
            <input
              type="date"
              value={evDate}
              onChange={(e) => setEvDate(e.target.value)}
              className="rounded-md border px-2 py-1.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <input
              type="time"
              value={evTime}
              onChange={(e) => setEvTime(e.target.value)}
              className="rounded-md border px-2 py-1.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <select
              value={evCategory}
              onChange={(e) => setEvCategory(e.target.value)}
              className="rounded-md border px-2 py-1.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            >
              <option value="meeting">{t('evCatMeeting')}</option>
              <option value="deadline">{t('evCatDeadline')}</option>
              <option value="doctor">{t('evCatDoctor')}</option>
              <option value="reminder">{t('evCatReminder')}</option>
            </select>
          </div>
          <DocumentPicker documents={documents} value={evDocId} onChange={setEvDocId} />
          <input
            type="text"
            value={evNotes}
            onChange={(e) => setEvNotes(e.target.value)}
            placeholder={t('evNotesPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <button
            type="submit"
            disabled={!evTitle.trim() || !evDate}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('addEventBtn')}
          </button>
        </form>

        <div className="max-h-[450px] space-y-2 overflow-auto">
          {events.map((ev) => (
            <div key={ev.id} className="rounded-lg border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="font-semibold">
                  {ev.event_date} {ev.event_time && `· ${ev.event_time}`} — {ev.title}
                </div>
                <select
                  value={ev.status}
                  onChange={async (e) => {
                    await apiPost(`/api/events/${ev.id}/status`, { status: e.target.value });
                    await onRefresh();
                  }}
                  className="rounded border px-1.5 py-0.5 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                >
                  <option value="planned">{t('evStatusPlanned')}</option>
                  <option value="done">{t('evStatusDone')}</option>
                  <option value="cancelled">{t('evStatusCancelled')}</option>
                </select>
              </div>
              {ev.notes && <p className="mt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>{ev.notes}</p>}
              {ev.doc_id && (
                <button
                  type="button"
                  onClick={() => onOpenDoc(ev.doc_id)}
                  className="mt-1 text-[11px] underline"
                  style={{ color: 'var(--accent)' }}
                >
                  {t('docLinkPrefix', { name: ev.doc_filename || ev.doc_id.slice(0, 8) })}
                </button>
              )}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
