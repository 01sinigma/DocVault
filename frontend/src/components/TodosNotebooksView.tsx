import { useEffect, useMemo, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  BookOpen,
  Check,
  CheckSquare,
  Download,
  FileText,
  Lock,
  Pin,
  Plus,
  Square,
  Trash2,
} from 'lucide-react';
import { apiDelete, apiPost } from '../api';
import type { DocumentSummary, NotebookItem, TodoItem } from '../types';

interface Props {
  todos: TodoItem[];
  notebooks: NotebookItem[];
  documents: DocumentSummary[];
  onOpenDoc: (docId: string) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, isErr?: boolean) => void;
}

export function TodosNotebooksView({ todos, notebooks, documents, onOpenDoc, onRefresh, notify }: Props) {
  const [todoFilter, setTodoFilter] = useState<'all' | 'open' | 'done'>('all');
  const [privacyFilter, setPrivacyFilter] = useState<string>('');
  const [newTitle, setNewTitle] = useState('');
  const [newPriority, setNewPriority] = useState<'low' | 'normal' | 'high'>('normal');
  const [newDue, setNewDue] = useState('');
  const [newTopic, setNewTopic] = useState('Задачи');
  const [newDocId, setNewDocId] = useState('');
  const [newPrivacy, setNewPrivacy] = useState<'standard' | 'local_only'>('standard');

  const [selectedNbId, setSelectedNbId] = useState<number | null>(notebooks[0]?.id ?? null);
  const [nbPreview, setNbPreview] = useState(false);
  const [nbTitle, setNbTitle] = useState('');
  const [nbTopic, setNbTopic] = useState('Заметки');
  const [nbContent, setNbContent] = useState('');
  const [nbDocId, setNbDocId] = useState('');
  const [nbPrivacy, setNbPrivacy] = useState<'standard' | 'local_only'>('standard');
  const [creatingNb, setCreatingNb] = useState(false);

  const filteredTodos = useMemo(() => {
    return todos.filter((t) => {
      if (todoFilter === 'open' && t.done) return false;
      if (todoFilter === 'done' && !t.done) return false;
      if (privacyFilter && t.privacy_level !== privacyFilter) return false;
      return true;
    });
  }, [todos, todoFilter, privacyFilter]);

  const doneCount = todos.filter((t) => t.done === 1).length;
  const pct = todos.length > 0 ? Math.round((doneCount / todos.length) * 100) : 0;

  const activeNb = notebooks.find((n) => n.id === selectedNbId) || null;

  useEffect(() => {
    if (creatingNb) return;
    if (selectedNbId === null && notebooks.length > 0) {
      const first = notebooks[0];
      setSelectedNbId(first.id);
      setNbTitle(first.title);
      setNbTopic(first.topic || 'Заметки');
      setNbContent(first.content || '');
      setNbDocId(first.doc_id || '');
      setNbPrivacy(first.privacy_level);
    } else if (activeNb) {
      setNbTitle(activeNb.title);
      setNbTopic(activeNb.topic || 'Заметки');
      setNbContent(activeNb.content || '');
      setNbDocId(activeNb.doc_id || '');
      setNbPrivacy(activeNb.privacy_level);
    }
  }, [creatingNb, selectedNbId, activeNb?.id, notebooks.length]);

  function selectNotebook(nb: NotebookItem) {
    setCreatingNb(false);
    setSelectedNbId(nb.id);
    setNbTitle(nb.title);
    setNbTopic(nb.topic || 'Заметки');
    setNbContent(nb.content || '');
    setNbDocId(nb.doc_id || '');
    setNbPrivacy(nb.privacy_level);
  }

  function startNewNotebook() {
    setCreatingNb(true);
    setSelectedNbId(null);
    setNbTitle('');
    setNbTopic('Заметки');
    setNbContent('');
    setNbDocId('');
    setNbPrivacy('standard');
    setNbPreview(false);
  }

  async function handleAddTodo(e: React.FormEvent) {
    e.preventDefault();
    if (!newTitle.trim()) return;
    try {
      await apiPost('/api/todos', {
        title: newTitle.trim(),
        priority: newPriority,
        due_date: newDue.trim(),
        topic: newTopic.trim() || 'Задачи',
        doc_id: newDocId,
        notebook_id: activeNb?.id || 0,
        privacy_level: newPrivacy,
      });
      setNewTitle('');
      setNewDue('');
      notify('Задача добавлена');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function toggleTodo(t: TodoItem) {
    try {
      await apiPost(`/api/todos/${t.id}`, { done: !t.done });
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function deleteTodo(id: number) {
    try {
      await apiDelete(`/api/todos/${id}`);
      notify('Задача удалена');
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function saveNotebook(e: React.FormEvent) {
    e.preventDefault();
    if (!nbTitle.trim()) return;
    try {
      if (creatingNb || !activeNb) {
        const res = await apiPost<{ ok: boolean; notebook?: NotebookItem }>('/api/notebooks', {
          title: nbTitle.trim(),
          topic: nbTopic.trim() || 'Заметки',
          content: nbContent,
          doc_id: nbDocId,
          privacy_level: nbPrivacy,
        });
        notify('Блокнот создан');
        await onRefresh();
        if (res.notebook) selectNotebook(res.notebook);
      } else {
        await apiPost(`/api/notebooks/${activeNb.id}`, {
          title: nbTitle.trim(),
          topic: nbTopic.trim() || 'Заметки',
          content: nbContent,
          doc_id: nbDocId,
          privacy_level: nbPrivacy,
        });
        notify('Блокнот сохранён');
        await onRefresh();
      }
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function togglePinNotebook(nb: NotebookItem) {
    try {
      await apiPost(`/api/notebooks/${nb.id}`, { pinned: !nb.pinned });
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  async function deleteNotebook(id: number) {
    try {
      await apiDelete(`/api/notebooks/${id}`);
      notify('Блокнот удалён');
      setSelectedNbId(null);
      await onRefresh();
    } catch (err) {
      notify(String(err), true);
    }
  }

  function downloadNotebookMd(nb: NotebookItem) {
    const blob = new Blob([`# ${nb.title}\n\n${nb.content || ''}`], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${nb.title.replace(/[^\wа-яА-ЯёЁ\-]+/g, '_')}.md`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
      {/* Left: To-Do Checklists */}
      <section
        className="lg:col-span-6 rounded-xl border p-4 space-y-4 flex flex-col"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-base font-semibold inline-flex items-center gap-2">
              <CheckSquare className="w-4 h-4" />
              Чек-листы и задачи ({doneCount}/{todos.length})
            </h2>
            <div className="flex items-center gap-1.5 text-xs">
              {([
                ['all', 'Все'],
                ['open', 'Активные'],
                ['done', 'Выполненные'],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  onClick={() => setTodoFilter(k)}
                  className="px-2.5 py-1 rounded-lg cursor-pointer font-medium"
                  style={{
                    background: todoFilter === k ? 'var(--accent)' : 'var(--surface-alt)',
                    color: todoFilter === k ? '#fff' : 'var(--text)',
                  }}
                >
                  {lbl}
                </button>
              ))}
              <select
                value={privacyFilter}
                onChange={(e) => setPrivacyFilter(e.target.value)}
                className="rounded-lg border px-2 py-1 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <option value="">Все</option>
                <option value="standard">standard</option>
                <option value="local_only">local_only</option>
              </select>
            </div>
          </div>

          <div className="space-y-1">
            <div className="flex items-center justify-between text-xs" style={{ color: 'var(--text-muted)' }}>
              <span>Прогресс выполнения</span>
              <span>{pct}%</span>
            </div>
            <div className="w-full h-2 rounded-full overflow-hidden" style={{ background: 'var(--surface-alt)' }}>
              <div
                className="h-full transition-all"
                style={{ width: `${pct}%`, background: 'var(--ok)' }}
              />
            </div>
          </div>
        </div>

        <form
          onSubmit={handleAddTodo}
          className="space-y-2.5 p-3 rounded-xl border"
          style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
        >
          <input
            type="text"
            value={newTitle}
            onChange={(e) => setNewTitle(e.target.value)}
            placeholder="Новая задача (например: Подать документы до 25 числа)..."
            className="w-full rounded-lg border px-3 py-1.5 text-sm"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
          />
          <div className="flex flex-wrap gap-2">
            <select
              value={newPriority}
              onChange={(e) => setNewPriority(e.target.value as 'low' | 'normal' | 'high')}
              className="rounded-lg border px-2 py-1 text-xs"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="normal">Обычная</option>
              <option value="high">Срочно</option>
              <option value="low">Низкая</option>
            </select>
            <input
              type="date"
              value={newDue}
              onChange={(e) => setNewDue(e.target.value)}
              className="rounded-lg border px-2 py-1 text-xs"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <input
              type="text"
              value={newTopic}
              onChange={(e) => setNewTopic(e.target.value)}
              placeholder="Раздел"
              className="w-28 rounded-lg border px-2 py-1 text-xs"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            />
            <select
              value={newDocId}
              onChange={(e) => setNewDocId(e.target.value)}
              className="flex-1 min-w-[140px] rounded-lg border px-2 py-1 text-xs"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="">Без привязки к файлу</option>
              {documents.map((d) => (
                <option key={d.doc_id} value={d.doc_id}>{d.filename}</option>
              ))}
            </select>
            <select
              value={newPrivacy}
              onChange={(e) => setNewPrivacy(e.target.value as 'standard' | 'local_only')}
              className="rounded-lg border px-2 py-1 text-xs"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="standard">standard</option>
              <option value="local_only">local_only</option>
            </select>
          </div>
          <button
            type="submit"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="w-3.5 h-3.5" />
            Добавить задачу
          </button>
        </form>

        <div className="space-y-2 max-h-[540px] overflow-y-auto">
          {filteredTodos.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--text-muted)' }}>Задач по фильтру нет.</p>
          ) : (
            filteredTodos.map((t) => (
              <div
                key={t.id}
                className="p-3 rounded-xl border flex items-start justify-between gap-3"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
              >
                <button
                  onClick={() => toggleTodo(t)}
                  aria-label={t.done ? 'Снять отметку выполнения' : 'Отметить выполненным'}
                  className="mt-0.5 cursor-pointer shrink-0"
                  style={{ color: t.done ? 'var(--ok)' : 'var(--text-muted)' }}
                >
                  {t.done ? <Check className="w-5 h-5" /> : <Square className="w-5 h-5" />}
                </button>
                <div className="flex-1 min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={`text-sm font-medium ${t.done ? 'line-through opacity-60' : ''}`}>
                      {t.title}
                    </span>
                    {t.priority === 'high' && !t.done && (
                      <span className="px-1.5 py-0.5 rounded text-[11px] font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                        срочно
                      </span>
                    )}
                    {t.privacy_level === 'local_only' && (
                      <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px]" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                        <Lock className="w-3 h-3" />
                        local_only
                      </span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                    <span>{t.topic}</span>
                    {t.due_date && <span>· до {t.due_date}</span>}
                    {t.doc_id && (
                      <button
                        onClick={() => onOpenDoc(t.doc_id!)}
                        className="inline-flex items-center gap-1 cursor-pointer"
                        style={{ color: 'var(--accent)' }}
                      >
                        <FileText className="w-3 h-3" />
                        {t.doc_filename || t.doc_id.slice(0, 10)}
                      </button>
                    )}
                  </div>
                </div>
                <button
                  onClick={() => deleteTodo(t.id)}
                  title="Удалить задачу"
                  className="p-1 rounded hover:opacity-80 cursor-pointer shrink-0"
                  style={{ color: 'var(--danger)' }}
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ))
          )}
        </div>
      </section>

      {/* Right: Markdown Notebooks */}
      <section
        className="lg:col-span-6 rounded-xl border p-4 space-y-4 flex flex-col"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-base font-semibold inline-flex items-center gap-2">
            <BookOpen className="w-4 h-4" />
            Блокноты ({notebooks.length})
          </h2>
          <button
            onClick={startNewNotebook}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
            style={{ background: 'var(--accent)' }}
          >
            <Plus className="w-3.5 h-3.5" />
            Новый блокнот
          </button>
        </div>

        <div className="flex flex-wrap gap-1.5">
          {notebooks.map((nb) => {
            const active = !creatingNb && activeNb?.id === nb.id;
            return (
              <button
                key={nb.id}
                onClick={() => selectNotebook(nb)}
                className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
                style={{
                  background: active ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  borderColor: active ? 'var(--accent)' : 'var(--border)',
                  color: 'var(--text)',
                }}
              >
                {nb.pinned === 1 && <Pin className="w-3 h-3" style={{ color: 'var(--accent)' }} />}
                {nb.privacy_level === 'local_only' && <Lock className="w-3 h-3" style={{ color: 'var(--danger)' }} />}
                <span className="truncate max-w-[160px]">{nb.title}</span>
              </button>
            );
          })}
        </div>

        {(creatingNb || activeNb) ? (
          <form onSubmit={saveNotebook} className="space-y-3 flex-1 flex flex-col">
            <div className="flex flex-wrap gap-2">
              <input
                type="text"
                value={nbTitle}
                onChange={(e) => setNbTitle(e.target.value)}
                placeholder="Название блокнота..."
                className="flex-1 min-w-[180px] rounded-lg border px-3 py-1.5 text-sm font-medium"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              />
              <input
                type="text"
                value={nbTopic}
                onChange={(e) => setNbTopic(e.target.value)}
                placeholder="Раздел"
                className="w-32 rounded-lg border px-2.5 py-1.5 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              />
              <select
                value={nbPrivacy}
                onChange={(e) => setNbPrivacy(e.target.value as 'standard' | 'local_only')}
                className="rounded-lg border px-2.5 py-1.5 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <option value="standard">standard</option>
                <option value="local_only">local_only</option>
              </select>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2">
              <select
                value={nbDocId}
                onChange={(e) => setNbDocId(e.target.value)}
                className="flex-1 min-w-[160px] rounded-lg border px-2.5 py-1 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <option value="">Без привязки к документу</option>
                {documents.map((d) => (
                  <option key={d.doc_id} value={d.doc_id}>{d.filename}</option>
                ))}
              </select>
              <button
                type="button"
                onClick={() => setNbPreview((v) => !v)}
                className="px-2.5 py-1 rounded-lg border text-xs font-medium cursor-pointer"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                {nbPreview ? 'Редактировать' : 'Просмотр Markdown'}
              </button>
            </div>

            {nbPreview ? (
              <div
                className="doc-prose flex-1 min-h-[260px] max-h-[380px] overflow-y-auto p-3.5 rounded-xl border"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
              >
                <ReactMarkdown remarkPlugins={[remarkGfm]}>{nbContent || '_Блокнот пуст._'}</ReactMarkdown>
              </div>
            ) : (
              <textarea
                rows={12}
                value={nbContent}
                onChange={(e) => setNbContent(e.target.value)}
                placeholder="Заметки в Markdown, выводы по документам, реквизиты, шаги..."
                className="w-full flex-1 min-h-[260px] rounded-xl border p-3 text-sm font-mono"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              />
            )}

            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  type="submit"
                  className="px-3.5 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
                  style={{ background: 'var(--accent)' }}
                >
                  {creatingNb ? 'Создать блокнот' : 'Сохранить изменения'}
                </button>
                {activeNb && (
                  <>
                    <button
                      type="button"
                      onClick={() => togglePinNotebook(activeNb)}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-xs cursor-pointer"
                      style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    >
                      <Pin className="w-3.5 h-3.5" />
                      {activeNb.pinned ? 'Открепить' : 'Закрепить'}
                    </button>
                    <button
                      type="button"
                      onClick={() => downloadNotebookMd(activeNb)}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border text-xs cursor-pointer"
                      style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    >
                      <Download className="w-3.5 h-3.5" />
                      Скачать .md
                    </button>
                  </>
                )}
              </div>
              {activeNb && (
                <button
                  type="button"
                  onClick={() => deleteNotebook(activeNb.id)}
                  className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs cursor-pointer"
                  style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                >
                  <Trash2 className="w-3.5 h-3.5" />
                  Удалить
                </button>
              )}
            </div>
          </form>
        ) : (
          <div className="flex-1 flex flex-col items-center justify-center p-8 text-center text-sm" style={{ color: 'var(--text-muted)' }}>
            <BookOpen className="w-8 h-8 mb-2 opacity-50" />
            <p>Создайте первый блокнот или выберите существующий сверху.</p>
          </div>
        )}
      </section>
    </div>
  );
}
