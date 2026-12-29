import { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, Brain, Calendar, Download, Pencil, Plus, Trash2 } from 'lucide-react';
import { apiDelete, apiDeleteEvent, apiDownloadFile, apiPost, apiUpdateEvent } from '../api';
import { usePersistedPaneSize } from '../hooks/usePaneSizes';
import { useI18n } from '../i18n';
import type { DocItem, EventItem, MemoryItem } from '../types';
import { DocumentPicker } from './DocumentPicker';
import { Modal } from './Modal';
import { ResizableHandle } from './ResizableHandle';

interface Props {
  memories: MemoryItem[];
  events: EventItem[];
  documents: DocItem[];
  onOpenDoc: (docId: string, page?: number) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

type DeleteTarget =
  | { kind: 'memory'; item: MemoryItem }
  | { kind: 'event'; item: EventItem }
  | null;

function getLocalTodayIso(): string {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, '0');
  const d = String(now.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

export function MemoryEventsView({ memories, events, documents, onOpenDoc, onRefresh, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const todayIso = useMemo(() => getLocalTodayIso(), []);
  const [busy, setBusy] = useState(false);

  const [memTopic, setMemTopic] = useState('');
  const [memFact, setMemFact] = useState('');
  const [memDocId, setMemDocId] = useState('');

  const [editingMemory, setEditingMemory] = useState<MemoryItem | null>(null);
  const [editMemTopic, setEditMemTopic] = useState('');
  const [editMemFact, setEditMemFact] = useState('');

  const [evTitle, setEvTitle] = useState('');
  const [evDate, setEvDate] = useState('');
  const [evTime, setEvTime] = useState('');
  const [evCategory, setEvCategory] = useState('meeting');
  const [evDocId, setEvDocId] = useState('');
  const [evNotes, setEvNotes] = useState('');

  const [editingEvent, setEditingEvent] = useState<EventItem | null>(null);
  const [editEvTitle, setEditEvTitle] = useState('');
  const [editEvDate, setEditEvDate] = useState('');
  const [editEvTime, setEditEvTime] = useState('');
  const [editEvCategory, setEditEvCategory] = useState('meeting');
  const [editEvStatus, setEditEvStatus] = useState<'planned' | 'done' | 'cancelled'>('planned');
  const [editEvDocId, setEditEvDocId] = useState('');
  const [editEvNotes, setEditEvNotes] = useState('');

  const [deleteTarget, setDeleteTarget] = useState<DeleteTarget>(null);
  const splitPane = usePersistedPaneSize('memory_split_pct', 50, 30, 70);
  const [isDesktopLg, setIsDesktopLg] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true,
  );

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)');
    const sync = () => setIsDesktopLg(mq.matches);
    sync();
    mq.addEventListener('change', sync);
    return () => mq.removeEventListener('change', sync);
  }, []);

  async function handleSaveMemory(e: React.FormEvent) {
    e.preventDefault();
    if (!memFact.trim() || busy) return;
    const topicVal = memTopic.trim() || t('notesDefaultTopic');
    setBusy(true);
    try {
      await apiPost('/api/memory', { topic: topicVal, fact: memFact.trim(), doc_id: memDocId });
      notify(t('memorySavedOk'), 'ok');
      setMemTopic('');
      setMemFact('');
      setMemDocId('');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  function openEditMemory(m: MemoryItem) {
    setEditingMemory(m);
    setEditMemTopic(m.topic);
    setEditMemFact(m.fact);
  }

  async function handleUpdateMemory(e: React.FormEvent) {
    e.preventDefault();
    if (!editingMemory || !editMemFact.trim() || busy) return;
    const topicVal = editMemTopic.trim() || t('notesDefaultTopic');
    setBusy(true);
    try {
      await apiPost(`/api/memory/${editingMemory.id}`, {
        topic: topicVal,
        fact: editMemFact.trim(),
      });
      setEditingMemory(null);
      notify(t('memoryUpdatedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleAddEvent(e: React.FormEvent) {
    e.preventDefault();
    if (!evTitle.trim() || !evDate.trim() || busy) return;
    setBusy(true);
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
    } finally {
      setBusy(false);
    }
  }

  function openEditEvent(ev: EventItem) {
    setEditingEvent(ev);
    setEditEvTitle(ev.title);
    setEditEvDate(ev.event_date);
    setEditEvTime(ev.event_time || '');
    setEditEvCategory(ev.category || 'meeting');
    setEditEvStatus(ev.status);
    setEditEvDocId(ev.doc_id || '');
    setEditEvNotes(ev.notes || '');
  }

  async function handleUpdateEvent(e: React.FormEvent) {
    e.preventDefault();
    if (!editingEvent || !editEvTitle.trim() || !editEvDate.trim() || busy) return;
    setBusy(true);
    try {
      await apiUpdateEvent(editingEvent.id, {
        title: editEvTitle.trim(),
        event_date: editEvDate,
        event_time: editEvTime,
        category: editEvCategory,
        status: editEvStatus,
        doc_id: editEvDocId,
        notes: editEvNotes.trim(),
      });
      const updatedTitle = editEvTitle.trim();
      setEditingEvent(null);
      notify(`${t('editItem')}: ${updatedTitle}`, 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmDelete() {
    if (!deleteTarget || busy) return;
    const target = deleteTarget;
    setDeleteTarget(null);
    setBusy(true);
    try {
      if (target.kind === 'memory') {
        await apiDelete(`/api/memory/${target.item.id}`);
      } else {
        await apiDeleteEvent(target.item.id);
      }
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleDownloadIcs() {
    setBusy(true);
    try {
      await apiDownloadFile('/api/events/calendar.ics', 'harness_events.ics');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-4 lg:flex-row lg:items-stretch lg:gap-0">
      <section
        className="min-w-0 shrink-0 rounded-xl border p-4"
        style={{
          background: 'var(--surface)',
          borderColor: 'var(--border)',
          width: isDesktopLg ? `${splitPane.size}%` : '100%',
        }}
      >
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Brain className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('memoryHeader', { count: memories.length })}</h2>
          </div>
        </div>

        <form
          onSubmit={handleSaveMemory}
          className="mb-4 space-y-2 rounded-lg border p-3"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
        >
          <input
            type="text"
            value={memTopic}
            onChange={(e) => setMemTopic(e.target.value)}
            placeholder={t('memoryTopicPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <DocumentPicker documents={documents} value={memDocId} onChange={setMemDocId} />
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
            disabled={busy || !memFact.trim()}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent-solid)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('memorySaveBtn')}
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
                    aria-label={t('editItem')}
                    title={t('editItem')}
                    onClick={() => openEditMemory(m)}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    aria-label={t('deleteItem')}
                    title={t('deleteItem')}
                    onClick={() => setDeleteTarget({ kind: 'memory', item: m })}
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

      {isDesktopLg && (
        <ResizableHandle
          orientation="vertical"
          unit="percent"
          value={splitPane.size}
          min={30}
          max={70}
          step={4}
          onChange={splitPane.setSize}
          onReset={splitPane.reset}
          ariaLabel={t('resizeSplitAria')}
        />
      )}

      <section className="min-w-0 flex-1 rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Calendar className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('eventsHeaderTitle', { count: events.length })}</h2>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleDownloadIcs()}
            className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium disabled:opacity-40"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
          >
            <Download className="h-3.5 w-3.5" />
            {t('exportIcsBtn')}
          </button>
        </div>

        <form
          onSubmit={handleAddEvent}
          className="mb-4 space-y-2 rounded-lg border p-3"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
        >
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
            disabled={busy || !evTitle.trim() || !evDate}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent-solid)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('addEventBtn')}
          </button>
        </form>

        <div className="max-h-[450px] space-y-2 overflow-auto">
          {events.map((ev) => {
            const isOverdue =
              ev.status !== 'done' &&
              ev.status !== 'cancelled' &&
              Boolean(ev.event_date) &&
              ev.event_date < todayIso;
            return (
              <div
                key={ev.id}
                className="rounded-lg border p-3 text-xs"
                style={{
                  borderColor: isOverdue ? 'var(--danger)' : 'var(--border)',
                  background: 'var(--bg)',
                }}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2 font-semibold">
                    <span>
                      {ev.event_date} {ev.event_time && `· ${ev.event_time}`} — {ev.title}
                    </span>
                    {isOverdue && (
                      <span
                        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                        style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                      >
                        <AlertTriangle className="h-3 w-3" />
                        {t('overdueBadge')}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1">
                    <select
                      value={ev.status}
                      disabled={busy}
                      onChange={async (e) => {
                        try {
                          await apiPost(`/api/events/${ev.id}/status`, { status: e.target.value });
                          await onRefresh();
                        } catch (err) {
                          notify(err instanceof Error ? err.message : String(err), 'err');
                        }
                      }}
                      className="rounded border px-1.5 py-0.5 text-[11px]"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                    >
                      <option value="planned">{t('evStatusPlanned')}</option>
                      <option value="done">{t('evStatusDone')}</option>
                      <option value="cancelled">{t('evStatusCancelled')}</option>
                    </select>
                    <button
                      type="button"
                      aria-label={t('editItem')}
                      title={t('editItem')}
                      onClick={() => openEditEvent(ev)}
                      className="rounded p-1 hover:bg-black/10"
                      style={{ color: 'var(--text-muted)' }}
                    >
                      <Pencil className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      aria-label={t('deleteItem')}
                      title={t('deleteItem')}
                      onClick={() => setDeleteTarget({ kind: 'event', item: ev })}
                      className="rounded p-1 hover:bg-black/10"
                      style={{ color: 'var(--text-muted)' }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
                {ev.notes && (
                  <p className="mt-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {ev.notes}
                  </p>
                )}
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
            );
          })}
        </div>
      </section>

      {/* Edit Memory Modal */}
      <Modal
        open={editingMemory !== null}
        onClose={() => setEditingMemory(null)}
        title={t('editItem')}
      >
        <form onSubmit={handleUpdateMemory} className="space-y-3 p-4 text-xs">
          <input
            type="text"
            value={editMemTopic}
            onChange={(e) => setEditMemTopic(e.target.value)}
            placeholder={t('memoryTopicPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          {editingMemory?.doc_id && (
            <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
              {t('docLinkPrefix', { name: editingMemory.doc_filename || editingMemory.doc_id.slice(0, 8) })}
            </div>
          )}
          <textarea
            rows={4}
            autoFocus
            value={editMemFact}
            onChange={(e) => setEditMemFact(e.target.value)}
            placeholder={t('memoryFactPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setEditingMemory(null)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={busy || !editMemFact.trim()}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('memoryUpdateBtn')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Edit Event Modal */}
      <Modal
        open={editingEvent !== null}
        onClose={() => setEditingEvent(null)}
        title={t('editItem')}
      >
        <form onSubmit={handleUpdateEvent} className="space-y-3 p-4 text-xs">
          <input
            type="text"
            autoFocus
            value={editEvTitle}
            onChange={(e) => setEditEvTitle(e.target.value)}
            placeholder={t('eventTitlePlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <div className="grid gap-2 sm:grid-cols-2">
            <input
              type="date"
              value={editEvDate}
              onChange={(e) => setEditEvDate(e.target.value)}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
            <input
              type="time"
              value={editEvTime}
              onChange={(e) => setEditEvTime(e.target.value)}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <div className="grid gap-2 sm:grid-cols-2">
            <select
              value={editEvCategory}
              onChange={(e) => setEditEvCategory(e.target.value)}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            >
              <option value="meeting">{t('evCatMeeting')}</option>
              <option value="deadline">{t('evCatDeadline')}</option>
              <option value="doctor">{t('evCatDoctor')}</option>
              <option value="reminder">{t('evCatReminder')}</option>
            </select>
            <select
              value={editEvStatus}
              onChange={(e) => setEditEvStatus(e.target.value as 'planned' | 'done' | 'cancelled')}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            >
              <option value="planned">{t('evStatusPlanned')}</option>
              <option value="done">{t('evStatusDone')}</option>
              <option value="cancelled">{t('evStatusCancelled')}</option>
            </select>
          </div>
          <DocumentPicker documents={documents} value={editEvDocId} onChange={setEditEvDocId} />
          <textarea
            rows={2}
            value={editEvNotes}
            onChange={(e) => setEditEvNotes(e.target.value)}
            placeholder={t('evNotesPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setEditingEvent(null)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={busy || !editEvTitle.trim() || !editEvDate}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('saveBtn')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Delete Confirmation Modal */}
      <Modal
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        title={t('deleteItem')}
        maxWidth="max-w-sm"
      >
        {deleteTarget && (
          <div className="space-y-4 p-4 text-xs">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {deleteTarget.kind === 'memory'
                ? deleteTarget.item.fact
                : `${deleteTarget.item.event_date} — ${deleteTarget.item.title}`}
            </p>
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setDeleteTarget(null)}
                className="rounded-lg border px-3 py-1.5"
                style={{ borderColor: 'var(--border)' }}
              >
                {t('cancelBtn')}
              </button>
              <button
                type="button"
                disabled={busy}
                onClick={() => void handleConfirmDelete()}
                className="inline-flex items-center gap-1 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--danger-solid)' }}
              >
                <Trash2 className="h-3.5 w-3.5" />
                {t('deleteItem')}
              </button>
            </div>
          </div>
        )}
      </Modal>
    </div>
  );
}
