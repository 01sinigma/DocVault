import { useRef, useState } from 'react';
import { Calendar, Check, Download, FileText, Lock, ShieldAlert, Square, Upload } from 'lucide-react';
import { apiPost, apiUpload } from '../api';
import type { DocumentSummary, EventItem, MemoryItem, NotebookItem, TodoItem } from '../types';

interface Props {
  documents: DocumentSummary[];
  memories: MemoryItem[];
  events: EventItem[];
  todos: TodoItem[];
  notebooks: NotebookItem[];
  onOpenDoc: (docId: string) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, isErr?: boolean) => void;
}

export function PrivateVaultView({ documents, memories, events, todos, notebooks, onOpenDoc, onRefresh, notify }: Props) {
  const privDocs = documents.filter((d) => d.privacy_level === 'local_only');
  const privMemories = memories.filter((m) => m.privacy_level === 'local_only');
  const privEvents = events.filter((e) => e.privacy_level === 'local_only');
  const privTodos = todos.filter((t) => t.privacy_level === 'local_only');
  const privNotebooks = notebooks.filter((n) => n.privacy_level === 'local_only');

  async function togglePrivTodo(t: TodoItem) {
    try {
      await apiPost(`/api/todos/${t.id}`, { done: !t.done });
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  const [noteTitle, setNoteTitle] = useState('');
  const [noteContent, setNoteContent] = useState('');
  const [noteDate, setNoteDate] = useState('');
  const fileRef = useRef<HTMLInputElement>(null);

  async function uploadPrivate(files: FileList | null) {
    if (!files || !files.length) return;
    try {
      for (const f of Array.from(files)) {
        await apiUpload(f, 'Личное', 'local_only');
      }
      notify(`Загружено в личный раздел: ${files.length}`);
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function createPrivateNote(e: React.FormEvent) {
    e.preventDefault();
    if (!noteTitle.trim() || !noteContent.trim()) return;
    try {
      await apiPost('/api/notes/quick', {
        title: noteTitle.trim(),
        content: noteContent.trim(),
        topic: 'Личное',
        event_date: noteDate.trim(),
        privacy_level: 'local_only',
      });
      setNoteTitle('');
      setNoteContent('');
      setNoteDate('');
      notify('Личная заметка сохранена (local_only)');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  return (
    <div className="space-y-4">
      <div
        className="rounded-xl border p-4 flex flex-wrap items-center justify-between gap-3"
        style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)' }}
      >
        <div className="flex items-start gap-3">
          <ShieldAlert className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
          <div>
            <h2 className="text-sm font-semibold" style={{ color: 'var(--text)' }}>
              Изолированный раздел (local_only)
            </h2>
            <p className="text-xs mt-0.5" style={{ color: 'var(--text-muted)' }}>
              Эти документы, факты и события полностью скрыты от облачного MCP-сервера. Доступны только локально или через доверенный оффлайн-MCP.
            </p>
          </div>
        </div>
        <div>
          <input ref={fileRef} type="file" multiple className="hidden" onChange={(e) => uploadPrivate(e.target.files)} />
          <button
            onClick={() => fileRef.current?.click()}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-sm font-medium text-white cursor-pointer"
            style={{ background: 'var(--danger)' }}
          >
            <Upload className="w-4 h-4" />
            Загрузить как local_only
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {/* Private docs */}
        <section className="rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h3 className="text-sm font-semibold">Документы ({privDocs.length})</h3>
          {privDocs.length === 0 ? (
            <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Личных документов нет.</p>
          ) : (
            <div className="space-y-2">
              {privDocs.map((d) => (
                <div
                  key={d.doc_id}
                  className="p-2.5 rounded-lg border flex items-center justify-between gap-2"
                  style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                >
                  <button
                    onClick={() => onOpenDoc(d.doc_id)}
                    className="flex-1 min-w-0 text-left cursor-pointer"
                  >
                    <div className="text-sm font-medium truncate">{d.filename}</div>
                    <div className="text-xs mt-0.5" style={{ color: 'var(--text-muted)' }}>{d.topic}</div>
                  </button>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <a
                      href={`/api/documents/${encodeURIComponent(d.doc_id)}/download?kind=original`}
                      title="Скачать оригинал"
                      className="p-1.5 rounded border"
                      style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    >
                      <Download className="w-3.5 h-3.5" />
                    </a>
                    <Lock className="w-3.5 h-3.5" style={{ color: 'var(--danger)' }} />
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Private memory + events + todos + notebooks */}
        <section className="rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h3 className="text-sm font-semibold">
            Память, задачи и события ({privMemories.length + privEvents.length + privTodos.length + privNotebooks.length})
          </h3>
          <div className="space-y-2 max-h-[380px] overflow-y-auto">
            {privTodos.map((t) => (
              <div key={`pt-${t.id}`} className="p-2.5 rounded-lg border text-xs flex items-center gap-2" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <button onClick={() => togglePrivTodo(t)} className="cursor-pointer shrink-0" style={{ color: t.done ? 'var(--ok)' : 'var(--text-muted)' }}>
                  {t.done ? <Check className="w-4 h-4" /> : <Square className="w-4 h-4" />}
                </button>
                <span className={`text-sm ${t.done ? 'line-through opacity-60' : ''}`}>{t.title}</span>
              </div>
            ))}
            {privNotebooks.map((nb) => (
              <div key={`pnb-${nb.id}`} className="p-2.5 rounded-lg border text-xs space-y-1" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div className="font-semibold text-sm">{nb.title} (блокнот)</div>
                {nb.content && <p className="line-clamp-2" style={{ color: 'var(--text-muted)' }}>{nb.content}</p>}
              </div>
            ))}
            {privMemories.map((m) => (
              <div key={`pm-${m.id}`} className="p-2.5 rounded-lg border text-xs space-y-1" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div className="font-semibold">{m.topic}</div>
                <p className="text-sm">{m.fact}</p>
                {m.doc_id && (
                  <button onClick={() => onOpenDoc(m.doc_id!)} className="inline-flex items-center gap-1 cursor-pointer" style={{ color: 'var(--accent)' }}>
                    <FileText className="w-3 h-3" />
                    {m.doc_filename || m.doc_id.slice(0, 10)}
                  </button>
                )}
              </div>
            ))}
            {privEvents.map((ev) => (
              <div key={`pe-${ev.id}`} className="p-2.5 rounded-lg border text-xs space-y-1" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-sm">{ev.title}</span>
                  <span className="inline-flex items-center gap-1 shrink-0 whitespace-nowrap" style={{ color: 'var(--accent)' }}>
                    <Calendar className="w-3 h-3" />
                    {ev.event_date}
                  </span>
                </div>
                {ev.notes && <p style={{ color: 'var(--text-muted)' }}>{ev.notes}</p>}
              </div>
            ))}
            {privMemories.length === 0 && privEvents.length === 0 && privTodos.length === 0 && privNotebooks.length === 0 && (
              <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Приватных фактов, задач и событий нет.</p>
            )}
          </div>
        </section>

        {/* Quick Private Note */}
        <section className="rounded-xl border p-4 space-y-3" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
          <h3 className="text-sm font-semibold">Быстрая личная заметка</h3>
          <form onSubmit={createPrivateNote} className="space-y-2.5">
            <input
              type="text"
              value={noteTitle}
              onChange={(e) => setNoteTitle(e.target.value)}
              placeholder="Заголовок (например: Визит к врачу)"
              className="w-full rounded-lg border px-3 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <input
              type="date"
              value={noteDate}
              onChange={(e) => setNoteDate(e.target.value)}
              className="w-full rounded-lg border px-3 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <textarea
              rows={4}
              value={noteContent}
              onChange={(e) => setNoteContent(e.target.value)}
              placeholder="Текст заметки (индексируется сразу как local_only)..."
              className="w-full rounded-lg border px-3 py-2 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <button
              type="submit"
              className="w-full px-3 py-2 rounded-lg text-sm font-medium text-white cursor-pointer"
              style={{ background: 'var(--accent)' }}
            >
              Сохранить в личный архив
            </button>
          </form>
        </section>
      </div>
    </div>
  );
}
