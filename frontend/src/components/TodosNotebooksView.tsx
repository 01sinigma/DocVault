import { useState } from 'react';
import { BookOpen, CheckSquare, Plus, Trash2 } from 'lucide-react';
import { apiDelete, apiPost } from '../api';
import type { DocItem, NotebookItem, TodoItem } from '../types';
import { DocumentPicker } from './DocumentPicker';

interface Props {
  todos: TodoItem[];
  notebooks: NotebookItem[];
  documents: DocItem[];
  onOpenDoc: (docId: string, page?: number) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function TodosNotebooksView({ todos, notebooks, documents, onOpenDoc, onRefresh, notify }: Props) {
  const [title, setTitle] = useState('');
  const [priority, setPriority] = useState<'low' | 'normal' | 'high'>('normal');
  const [dueDate, setDueDate] = useState('');
  const [todoDocId, setTodoDocId] = useState('');
  const [todoFilter, setTodoFilter] = useState<'all' | 'open' | 'done'>('all');

  const [nbTitle, setNbTitle] = useState('');
  const [nbTopic, setNbTopic] = useState('Заметки');
  const [nbContent, setNbContent] = useState('');
  const [nbDocId, setNbDocId] = useState('');
  const [activeNb, setActiveNb] = useState<NotebookItem | null>(null);

  const visibleTodos = todos.filter((t) =>
    todoFilter === 'all' ? true : todoFilter === 'open' ? t.done === 0 : t.done === 1,
  );
  const doneCount = todos.filter((t) => t.done === 1).length;
  const pct = todos.length ? Math.round((doneCount / todos.length) * 100) : 0;

  async function handleAddTodo(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim()) return;
    try {
      await apiPost('/api/todos', { title: title.trim(), priority, due_date: dueDate, doc_id: todoDocId });
      setTitle('');
      setDueDate('');
      setTodoDocId('');
      notify('Задача добавлена', 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleToggleTodo(t: TodoItem) {
    try {
      await apiPost(`/api/todos/${t.id}`, { done: t.done === 0 });
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveNotebook(e: React.FormEvent) {
    e.preventDefault();
    if (!nbTitle.trim()) return;
    try {
      if (activeNb) {
        await apiPost(`/api/notebooks/${activeNb.id}`, {
          title: nbTitle.trim(),
          topic: nbTopic.trim() || 'Заметки',
          content: nbContent,
          doc_id: nbDocId,
        });
        notify('Блокнот обновлён', 'ok');
      } else {
        await apiPost('/api/notebooks', {
          title: nbTitle.trim(),
          topic: nbTopic.trim() || 'Заметки',
          content: nbContent,
          doc_id: nbDocId,
        });
        notify('Блокнот создан', 'ok');
      }
      setActiveNb(null);
      setNbTitle('');
      setNbContent('');
      setNbDocId('');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  return (
    <div className="grid gap-5 lg:grid-cols-2">
      {/* To-Do Section */}
      <section className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CheckSquare className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">Задачи и чек-листы</h2>
            <span className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {doneCount}/{todos.length} ({pct}%)
            </span>
          </div>
          <div className="flex gap-1 text-xs">
            {(['all', 'open', 'done'] as const).map((f) => (
              <button
                key={f}
                type="button"
                onClick={() => setTodoFilter(f)}
                className="rounded px-2 py-1 font-medium"
                style={{
                  background: todoFilter === f ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  color: todoFilter === f ? 'var(--accent)' : 'var(--text-muted)',
                }}
              >
                {f === 'all' ? 'Все' : f === 'open' ? 'Открытые' : 'Готово'}
              </button>
            ))}
          </div>
        </div>

        <div className="mb-3 h-1.5 w-full overflow-hidden rounded-full" style={{ background: 'var(--surface-alt)' }}>
          <div className="h-full transition-all" style={{ width: `${pct}%`, background: 'var(--ok)' }} />
        </div>

        <form onSubmit={handleAddTodo} className="mb-4 space-y-2 rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
          <input
            type="text"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="Новая задача (например: Оплатить счёт до 15-го)..."
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <div className="grid gap-2 sm:grid-cols-2">
            <select
              value={priority}
              onChange={(e) => setPriority(e.target.value as 'low' | 'normal' | 'high')}
              className="rounded-md border px-2 py-1.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            >
              <option value="high">Высокий приоритет</option>
              <option value="normal">Обычный приоритет</option>
              <option value="low">Низкий приоритет</option>
            </select>
            <input
              type="date"
              value={dueDate}
              onChange={(e) => setDueDate(e.target.value)}
              className="rounded-md border px-2 py-1.5 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
          </div>
          <DocumentPicker documents={documents} value={todoDocId} onChange={setTodoDocId} />
          <button
            type="submit"
            disabled={!title.trim()}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            Добавить задачу
          </button>
        </form>

        <div className="max-h-[460px] space-y-1.5 overflow-auto">
          {visibleTodos.map((t) => (
            <div
              key={t.id}
              className="flex items-start justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <label className="flex min-w-0 flex-1 cursor-pointer items-start gap-2">
                <input
                  type="checkbox"
                  checked={t.done === 1}
                  onChange={() => void handleToggleTodo(t)}
                  className="mt-0.5"
                />
                <div className="min-w-0">
                  <div className={t.done === 1 ? 'line-through opacity-60' : 'font-medium'}>{t.title}</div>
                  <div className="mt-0.5 flex flex-wrap gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t.priority === 'high' && <span style={{ color: 'var(--danger)' }}>Срочно</span>}
                    {t.due_date && <span>Срок: {t.due_date}</span>}
                    {t.doc_id && (
                      <button
                        type="button"
                        onClick={(ev) => {
                          ev.preventDefault();
                          onOpenDoc(t.doc_id);
                        }}
                        className="underline"
                        style={{ color: 'var(--accent)' }}
                      >
                        {t.doc_filename || t.doc_id.slice(0, 8)}
                      </button>
                    )}
                  </div>
                </div>
              </label>
              <button
                type="button"
                aria-label="Удалить задачу"
                onClick={async () => {
                  await apiDelete(`/api/todos/${t.id}`);
                  await onRefresh();
                }}
                className="rounded p-1 hover:bg-black/10"
                style={{ color: 'var(--text-muted)' }}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
          ))}
          {visibleTodos.length === 0 && (
            <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              Задач по фильтру нет
            </div>
          )}
        </div>
      </section>

      {/* Notebooks Section */}
      <section className="rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex items-center justify-between">
          <div className="flex items-center gap-2">
            <BookOpen className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">Markdown-блокноты ({notebooks.length})</h2>
          </div>
          {activeNb && (
            <button
              type="button"
              onClick={() => {
                setActiveNb(null);
                setNbTitle('');
                setNbTopic('Заметки');
                setNbContent('');
                setNbDocId('');
              }}
              className="text-xs underline"
              style={{ color: 'var(--accent)' }}
            >
              Новый блокнот
            </button>
          )}
        </div>

        <form onSubmit={handleSaveNotebook} className="mb-4 space-y-2 rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
          <div className="grid gap-2 sm:grid-cols-2">
            <input
              type="text"
              value={nbTitle}
              onChange={(e) => setNbTitle(e.target.value)}
              placeholder="Название блокнота..."
              className="rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <input
              type="text"
              value={nbTopic}
              onChange={(e) => setNbTopic(e.target.value)}
              placeholder="Раздел (Заметки)"
              className="rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
          </div>
          <DocumentPicker documents={documents} value={nbDocId} onChange={setNbDocId} />
          <textarea
            rows={4}
            value={nbContent}
            onChange={(e) => setNbContent(e.target.value)}
            placeholder="# Заметки и выводы (Markdown)..."
            className="w-full rounded-md border px-2.5 py-1.5 text-xs outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          />
          <button
            type="submit"
            disabled={!nbTitle.trim()}
            className="rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent)' }}
          >
            {activeNb ? 'Сохранить изменения' : 'Создать блокнот'}
          </button>
        </form>

        <div className="max-h-[420px] space-y-2 overflow-auto">
          {notebooks.map((nb) => (
            <div
              key={nb.id}
              className="rounded-lg border p-3 text-xs"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <div className="flex items-start justify-between gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setActiveNb(nb);
                    setNbTitle(nb.title);
                    setNbTopic(nb.topic);
                    setNbContent(nb.content);
                    setNbDocId(nb.doc_id || '');
                  }}
                  className="text-left font-semibold hover:underline"
                >
                  {nb.title}
                </button>
                <div className="flex items-center gap-1.5">
                  <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                    {nb.topic}
                  </span>
                  <button
                    type="button"
                    aria-label="Удалить блокнот"
                    onClick={async () => {
                      await apiDelete(`/api/notebooks/${nb.id}`);
                      await onRefresh();
                    }}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              {nb.doc_id && (
                <button
                  type="button"
                  onClick={() => onOpenDoc(nb.doc_id)}
                  className="mt-1 block text-[11px] underline"
                  style={{ color: 'var(--accent)' }}
                >
                  Документ: {nb.doc_filename || nb.doc_id.slice(0, 8)}
                </button>
              )}
              {nb.content && (
                <p className="mt-1.5 line-clamp-3 whitespace-pre-wrap text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {nb.content}
                </p>
              )}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
