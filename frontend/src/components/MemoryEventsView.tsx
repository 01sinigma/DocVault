import { useState } from 'react';
import { Calendar, Check, Edit2, FileText, Lock, Plus, Trash2 } from 'lucide-react';
import { apiDelete, apiPost } from '../api';
import type { DocumentSummary, EventItem, MemoryItem } from '../types';

interface Props {
  memories: MemoryItem[];
  events: EventItem[];
  documents: DocumentSummary[];
  onOpenDoc: (docId: string) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, isErr?: boolean) => void;
}

export function MemoryEventsView({ memories, events, documents, onOpenDoc, onRefresh, notify }: Props) {
  const [memTopic, setMemTopic] = useState('Заметки');
  const [memFact, setMemFact] = useState('');
  const [memDocId, setMemDocId] = useState('');
  const [memPrivacy, setMemPrivacy] = useState<'standard' | 'local_only'>('standard');
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editFact, setEditFact] = useState('');

  const [evTitle, setEvTitle] = useState('');
  const [evDate, setEvDate] = useState('');
  const [evCategory, setEvCategory] = useState('meeting');
  const [evDocId, setEvDocId] = useState('');
  const [evNotes, setEvNotes] = useState('');
  const [evPrivacy, setEvPrivacy] = useState<'standard' | 'local_only'>('standard');

  async function handleAddMemory(e: React.FormEvent) {
    e.preventDefault();
    if (!memFact.trim()) return;
    try {
      await apiPost('/api/memory', {
        topic: memTopic.trim() || 'Заметки',
        fact: memFact.trim(),
        doc_id: memDocId,
        privacy_level: memPrivacy,
      });
      setMemFact('');
      setMemDocId('');
      notify('Факт сохранён в память');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function handleSaveEdit(m: MemoryItem) {
    if (!editFact.trim()) return;
    try {
      await apiPost(`/api/memory/${m.id}`, { topic: m.topic, fact: editFact.trim(), privacy_level: m.privacy_level });
      setEditingId(null);
      notify('Факт обновлён');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function handleDeleteMemory(id: number) {
    try {
      await apiDelete(`/api/memory/${id}`);
      notify('Факт удалён');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function handleAddEvent(e: React.FormEvent) {
    e.preventDefault();
    if (!evTitle.trim() || !evDate.trim()) return;
    try {
      await apiPost('/api/events', {
        title: evTitle.trim(),
        event_date: evDate.trim(),
        category: evCategory,
        doc_id: evDocId,
        notes: evNotes.trim(),
        privacy_level: evPrivacy,
      });
      setEvTitle('');
      setEvNotes('');
      setEvDocId('');
      notify('Событие добавлено');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function toggleEventStatus(ev: EventItem) {
    const next = ev.status === 'done' ? 'planned' : 'done';
    try {
      await apiPost(`/api/events/${ev.id}/status`, { status: next });
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
      {/* Memories Panel */}
      <section className="rounded-xl border p-4 space-y-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold">Общая память ({memories.length})</h2>
        </div>

        <form onSubmit={handleAddMemory} className="space-y-2.5 p-3 rounded-xl border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
          <div className="flex flex-wrap gap-2">
            <input
              type="text"
              value={memTopic}
              onChange={(e) => setMemTopic(e.target.value)}
              placeholder="Тема"
              className="flex-1 min-w-[120px] rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <select
              value={memPrivacy}
              onChange={(e) => setMemPrivacy(e.target.value as 'standard' | 'local_only')}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="standard">standard</option>
              <option value="local_only">local_only</option>
            </select>
          </div>
          <textarea
            rows={2}
            value={memFact}
            onChange={(e) => setMemFact(e.target.value)}
            placeholder="Новый факт, решение или контакт..."
            className="w-full rounded-lg border px-3 py-2 text-sm"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          />
          <select
            value={memDocId}
            onChange={(e) => setMemDocId(e.target.value)}
            className="w-full rounded-lg border px-2.5 py-1.5 text-xs"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <option value="">Без привязки к документу</option>
            {documents.map((d) => (
              <option key={d.doc_id} value={d.doc_id}>{d.filename}</option>
            ))}
          </select>
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium text-white cursor-pointer"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="w-4 h-4" />
            Сохранить факт
          </button>
        </form>

        <div className="space-y-2.5 max-h-[540px] overflow-y-auto">
          {memories.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--text-muted)' }}>Записей памяти пока нет.</p>
          ) : (
            memories.map((m) => (
              <div key={m.id} className="p-3 rounded-xl border space-y-2" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div className="flex items-center justify-between gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                  <div className="flex items-center gap-2">
                    <span className="font-medium" style={{ color: 'var(--text)' }}>{m.topic}</span>
                    {m.privacy_level === 'local_only' && (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px]" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                        <Lock className="w-3 h-3" />
                        local_only
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      onClick={() => {
                        setEditingId(m.id);
                        setEditFact(m.fact);
                      }}
                      title="Редактировать"
                      className="p-1 rounded hover:opacity-80 cursor-pointer"
                    >
                      <Edit2 className="w-3.5 h-3.5" />
                    </button>
                    <button
                      onClick={() => handleDeleteMemory(m.id)}
                      title="Удалить"
                      className="p-1 rounded hover:opacity-80 cursor-pointer"
                      style={{ color: 'var(--danger)' }}
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                </div>

                {editingId === m.id ? (
                  <div className="space-y-2">
                    <textarea
                      rows={2}
                      value={editFact}
                      onChange={(e) => setEditFact(e.target.value)}
                      className="w-full rounded-lg border p-2 text-sm"
                      style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    />
                    <div className="flex gap-2">
                      <button
                        onClick={() => handleSaveEdit(m)}
                        className="px-2.5 py-1 rounded-lg text-xs font-medium text-white cursor-pointer"
                        style={{ background: 'var(--accent)' }}
                      >
                        Сохранить
                      </button>
                      <button
                        onClick={() => setEditingId(null)}
                        className="px-2.5 py-1 rounded-lg border text-xs cursor-pointer"
                        style={{ borderColor: 'var(--border)' }}
                      >
                        Отмена
                      </button>
                    </div>
                  </div>
                ) : (
                  <p className="text-sm">{m.fact}</p>
                )}

                {m.doc_id && (
                  <button
                    onClick={() => onOpenDoc(m.doc_id!)}
                    className="inline-flex items-center gap-1.5 text-xs font-medium cursor-pointer"
                    style={{ color: 'var(--accent)' }}
                  >
                    <FileText className="w-3.5 h-3.5" />
                    {m.doc_filename || m.doc_id.slice(0, 12)}
                  </button>
                )}
              </div>
            ))
          )}
        </div>
      </section>

      {/* Events Panel */}
      <section className="rounded-xl border p-4 space-y-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold">События и дедлайны ({events.length})</h2>
          <a
            href="/api/events/calendar.ics"
            className="text-xs font-medium"
            style={{ color: 'var(--accent)' }}
          >
            Скачать .ics
          </a>
        </div>

        <form onSubmit={handleAddEvent} className="space-y-2.5 p-3 rounded-xl border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
          <input
            type="text"
            value={evTitle}
            onChange={(e) => setEvTitle(e.target.value)}
            placeholder="Название визита, встречи или дедлайна"
            className="w-full rounded-lg border px-3 py-1.5 text-sm"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          />
          <div className="flex flex-wrap gap-2">
            <input
              type="date"
              value={evDate}
              onChange={(e) => setEvDate(e.target.value)}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <select
              value={evCategory}
              onChange={(e) => setEvCategory(e.target.value)}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="meeting">Встреча</option>
              <option value="doctor_visit">Врач</option>
              <option value="deadline">Дедлайн</option>
              <option value="payment">Платёж</option>
            </select>
            <select
              value={evPrivacy}
              onChange={(e) => setEvPrivacy(e.target.value as 'standard' | 'local_only')}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="standard">standard</option>
              <option value="local_only">local_only</option>
            </select>
          </div>
          <input
            type="text"
            value={evNotes}
            onChange={(e) => setEvNotes(e.target.value)}
            placeholder="Заметка (необязательно)"
            className="w-full rounded-lg border px-3 py-1.5 text-sm"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          />
          <select
            value={evDocId}
            onChange={(e) => setEvDocId(e.target.value)}
            className="w-full rounded-lg border px-2.5 py-1.5 text-xs"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <option value="">Без привязки к документу</option>
            {documents.map((d) => (
              <option key={d.doc_id} value={d.doc_id}>{d.filename}</option>
            ))}
          </select>
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium text-white cursor-pointer"
            style={{ background: 'var(--accent)' }}
          >
            <Calendar className="w-4 h-4" />
            Добавить событие
          </button>
        </form>

        <div className="space-y-2.5 max-h-[540px] overflow-y-auto">
          {events.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--text-muted)' }}>Событий пока нет.</p>
          ) : (
            events.map((ev) => (
              <div key={ev.id} className="p-3 rounded-xl border flex items-start justify-between gap-3" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div className="space-y-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={`text-sm font-medium ${ev.status === 'done' ? 'line-through opacity-60' : ''}`}>
                      {ev.title}
                    </span>
                    {ev.privacy_level === 'local_only' && (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px]" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                        <Lock className="w-3 h-3" />
                        local_only
                      </span>
                    )}
                  </div>
                  <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
                    {ev.event_date} · {ev.category}
                  </div>
                  {ev.notes && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{ev.notes}</p>}
                  {ev.doc_id && (
                    <button
                      onClick={() => onOpenDoc(ev.doc_id!)}
                      className="inline-flex items-center gap-1 text-xs font-medium cursor-pointer"
                      style={{ color: 'var(--accent)' }}
                    >
                      <FileText className="w-3.5 h-3.5" />
                      {ev.doc_filename || ev.doc_id.slice(0, 12)}
                    </button>
                  )}
                </div>
                <button
                  onClick={() => toggleEventStatus(ev)}
                  title={ev.status === 'done' ? 'Вернуть в план' : 'Отметить выполненным'}
                  className="p-1.5 rounded-lg border cursor-pointer shrink-0"
                  style={{
                    background: ev.status === 'done' ? 'var(--ok-bg)' : 'var(--surface)',
                    borderColor: 'var(--border)',
                    color: ev.status === 'done' ? 'var(--ok)' : 'var(--text-muted)',
                  }}
                >
                  <Check className="w-4 h-4" />
                </button>
              </div>
            ))
          )}
        </div>
      </section>
    </div>
  );
}
