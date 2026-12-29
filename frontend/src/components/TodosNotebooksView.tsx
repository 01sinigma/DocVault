import { useEffect, useMemo, useState } from 'react';
import { AlertTriangle, BookOpen, CheckSquare, Eye, FileStack, Pencil, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { apiDelete, apiGet, apiPost } from '../api';
import { usePersistedPaneSize } from '../hooks/usePaneSizes';
import { useI18n } from '../i18n';
import type { DocItem, DossierItem, NotebookItem, NotifyFn, TodoItem } from '../types';
import { DocumentPicker } from './DocumentPicker';
import { Modal } from './Modal';
import { ResizableHandle } from './ResizableHandle';
import { SafeMarkdown } from './SafeMarkdown';

interface Props {
  todos: TodoItem[];
  notebooks: NotebookItem[];
  documents: DocItem[];
  onOpenDoc: (docId: string, page?: number) => void;
  onRefresh: () => Promise<void>;
  notify: NotifyFn;
}

type PendingNotebookNav = { kind: 'select'; nb: NotebookItem } | { kind: 'new' } | null;

type DeleteTarget =
  | { kind: 'todo'; item: TodoItem }
  | { kind: 'notebook'; item: NotebookItem }
  | null;

function getLocalTodayIso(): string {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, '0');
  const d = String(now.getDate()).padStart(2, '0');
  return `${y}-${m}-${d}`;
}

export function TodosNotebooksView({ todos, notebooks, documents, onOpenDoc, onRefresh, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const todayIso = useMemo(() => getLocalTodayIso(), []);
  const [busy, setBusy] = useState(false);

  const [title, setTitle] = useState('');
  const [priority, setPriority] = useState<'low' | 'normal' | 'high'>('normal');
  const [dueDate, setDueDate] = useState('');
  const [todoDocId, setTodoDocId] = useState('');
  const [todoFilter, setTodoFilter] = useState<'all' | 'open' | 'done'>('all');

  const [editingTodo, setEditingTodo] = useState<TodoItem | null>(null);
  const [editTodoTitle, setEditTodoTitle] = useState('');
  const [editTodoPriority, setEditTodoPriority] = useState<'low' | 'normal' | 'high'>('normal');
  const [editTodoDueDate, setEditTodoDueDate] = useState('');
  const [editTodoDocId, setEditTodoDocId] = useState('');
  const [editTodoNotes, setEditTodoNotes] = useState('');

  const [nbTitle, setNbTitle] = useState('');
  const [nbTopic, setNbTopic] = useState('');
  const [nbContent, setNbContent] = useState('');
  const [nbDocId, setNbDocId] = useState('');
  const [activeNb, setActiveNb] = useState<NotebookItem | null>(null);
  const [editorMode, setEditorMode] = useState<'write' | 'preview' | 'split'>('write');
  const [pendingNav, setPendingNav] = useState<PendingNotebookNav>(null);
  const [nbKindFilter, setNbKindFilter] = useState<'all' | 'note' | 'dossier'>('all');
  const [extraDossiers, setExtraDossiers] = useState<NotebookItem[]>([]);
  const [compileOpen, setCompileOpen] = useState(false);
  const [compileEntityKey, setCompileEntityKey] = useState('');
  const [compileTitle, setCompileTitle] = useState('');
  const [compileBusy, setCompileBusy] = useState(false);
  const [recompilingId, setRecompilingId] = useState<number | null>(null);

  const [deleteTarget, setDeleteTarget] = useState<DeleteTarget>(null);
  const splitPane = usePersistedPaneSize('tasks_split_pct', 50, 30, 70);
  const nbEditorSplit = usePersistedPaneSize('nb_editor_split_pct', 50, 30, 70);
  const [isDesktopLg, setIsDesktopLg] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true,
  );
  const [isDesktopXl, setIsDesktopXl] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1280 : true,
  );

  useEffect(() => {
    const mqLg = window.matchMedia('(min-width: 1024px)');
    const mqXl = window.matchMedia('(min-width: 1280px)');
    const sync = () => {
      setIsDesktopLg(mqLg.matches);
      setIsDesktopXl(mqXl.matches);
    };
    sync();
    mqLg.addEventListener('change', sync);
    mqXl.addEventListener('change', sync);
    return () => {
      mqLg.removeEventListener('change', sync);
      mqXl.removeEventListener('change', sync);
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    void apiGet<DossierItem[] | { dossiers?: DossierItem[]; items?: DossierItem[] }>('/api/dossiers')
      .then((res) => {
        if (cancelled) return;
        const arr = Array.isArray(res) ? res : res?.dossiers || res?.items || [];
        setExtraDossiers(
          arr.map((d) => ({
            id: d.id,
            title: d.title,
            topic: d.topic || '',
            content: d.content || '',
            doc_id: '',
            pinned: 0,
            created_by: 'agent',
            kind: 'dossier',
            entity_key: d.entity_key,
            source_doc_ids_json: d.source_doc_ids_json,
            source_hash: d.source_hash,
            is_stale: d.is_stale,
            created_at: d.created_at || '',
            updated_at: d.updated_at || '',
          })),
        );
      })
      .catch(() => {
        if (!cancelled) setExtraDossiers([]);
      });
    return () => {
      cancelled = true;
    };
  }, [notebooks]);

  const allNotebooks = useMemo(() => {
    const byId = new Map<number, NotebookItem>();
    for (const nb of notebooks) byId.set(nb.id, nb);
    for (const ds of extraDossiers) {
      if (!byId.has(ds.id)) {
        byId.set(ds.id, ds);
      } else {
        const cur = byId.get(ds.id)!;
        byId.set(ds.id, {
          ...cur,
          kind: cur.kind || 'dossier',
          entity_key: cur.entity_key || ds.entity_key,
          is_stale: cur.is_stale ?? ds.is_stale,
        });
      }
    }
    return Array.from(byId.values());
  }, [notebooks, extraDossiers]);

  const visibleNotebooks = useMemo(() => {
    if (nbKindFilter === 'all') return allNotebooks;
    if (nbKindFilter === 'dossier') return allNotebooks.filter((nb) => nb.kind === 'dossier');
    return allNotebooks.filter((nb) => nb.kind !== 'dossier');
  }, [allNotebooks, nbKindFilter]);

  const visibleTodos = todos.filter((td) =>
    todoFilter === 'all' ? true : todoFilter === 'open' ? td.done === 0 : td.done === 1,
  );
  const doneCount = todos.filter((td) => td.done === 1).length;
  const pct = todos.length ? Math.round((doneCount / todos.length) * 100) : 0;

  const isNotebookDirty = useMemo(() => {
    const baseTitle = activeNb ? activeNb.title : '';
    const baseTopic = activeNb ? activeNb.topic : '';
    const baseContent = activeNb ? activeNb.content : '';
    const baseDocId = activeNb ? activeNb.doc_id || '' : '';
    return (
      nbTitle !== baseTitle ||
      nbTopic !== baseTopic ||
      nbContent !== baseContent ||
      nbDocId !== baseDocId
    );
  }, [activeNb, nbTitle, nbTopic, nbContent, nbDocId]);

  async function handleAddTodo(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim() || busy) return;
    setBusy(true);
    try {
      await apiPost('/api/todos', { title: title.trim(), priority, due_date: dueDate, doc_id: todoDocId });
      setTitle('');
      setDueDate('');
      setTodoDocId('');
      notify(t('todoAddedOk'), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleTodo(td: TodoItem) {
    try {
      await apiPost(`/api/todos/${td.id}`, { done: td.done === 0 });
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  function openEditTodo(td: TodoItem) {
    setEditingTodo(td);
    setEditTodoTitle(td.title);
    setEditTodoPriority(td.priority);
    setEditTodoDueDate(td.due_date || '');
    setEditTodoDocId(td.doc_id || '');
    setEditTodoNotes(td.notes || '');
  }

  async function handleUpdateTodo(e: React.FormEvent) {
    e.preventDefault();
    if (!editingTodo || !editTodoTitle.trim() || busy) return;
    setBusy(true);
    try {
      await apiPost(`/api/todos/${editingTodo.id}`, {
        title: editTodoTitle.trim(),
        priority: editTodoPriority,
        due_date: editTodoDueDate,
        doc_id: editTodoDocId,
        notes: editTodoNotes.trim(),
      });
      const updatedTitle = editTodoTitle.trim();
      setEditingTodo(null);
      notify(`${t('editItem')}: ${updatedTitle}`, 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  async function saveNotebookCore(): Promise<boolean> {
    if (!nbTitle.trim()) return false;
    const topicVal = nbTopic.trim() || t('notesDefaultTopic');
    setBusy(true);
    try {
      if (activeNb) {
        await apiPost(`/api/notebooks/${activeNb.id}`, {
          title: nbTitle.trim(),
          topic: topicVal,
          content: nbContent,
          doc_id: nbDocId,
        });
        notify(t('notebookUpdatedOk'), 'ok');
      } else {
        await apiPost('/api/notebooks', {
          title: nbTitle.trim(),
          topic: topicVal,
          content: nbContent,
          doc_id: nbDocId,
        });
        notify(t('notebookCreatedOk'), 'ok');
      }
      resetNotebookEditor();
      await onRefresh();
      return true;
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveNotebook(e: React.FormEvent) {
    e.preventDefault();
    if (busy) return;
    await saveNotebookCore();
  }

  function resetNotebookEditor() {
    setActiveNb(null);
    setNbTitle('');
    setNbTopic('');
    setNbContent('');
    setNbDocId('');
  }

  function applyNotebookNav(nav: PendingNotebookNav) {
    if (!nav) return;
    if (nav.kind === 'new') {
      resetNotebookEditor();
    } else {
      setActiveNb(nav.nb);
      setNbTitle(nav.nb.title);
      setNbTopic(nav.nb.topic);
      setNbContent(nav.nb.content);
      setNbDocId(nav.nb.doc_id || '');
    }
  }

  function requestNotebookSwitch(nav: Exclude<PendingNotebookNav, null>) {
    if (nav.kind === 'select' && activeNb?.id === nav.nb.id) return;
    if (isNotebookDirty) {
      setPendingNav(nav);
      return;
    }
    applyNotebookNav(nav);
  }

  async function handleCompileDossier(e: React.FormEvent) {
    e.preventDefault();
    if (!compileEntityKey.trim() || compileBusy) return;
    setCompileBusy(true);
    try {
      const res = await apiPost<Partial<DossierItem> & { ok?: boolean; dossier?: Partial<DossierItem> }>(
        '/api/dossiers/compile',
        {
          entity_key: compileEntityKey.trim(),
          title: compileTitle.trim() || undefined,
          save: true,
        },
      );
      const compiledTitle = res.title || res.dossier?.title || compileTitle.trim() || compileEntityKey.trim();
      setCompileOpen(false);
      setCompileEntityKey('');
      setCompileTitle('');
      notify(t('dossierCompiledOk', { title: compiledTitle }), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setCompileBusy(false);
    }
  }

  async function handleRecompileDossier(nb: NotebookItem) {
    const key = (nb.entity_key || nb.title || '').trim();
    if (!key || recompilingId !== null) return;
    setRecompilingId(nb.id);
    try {
      const res = await apiPost<Partial<DossierItem> & { ok?: boolean; dossier?: Partial<DossierItem> }>(
        '/api/dossiers/compile',
        {
          entity_key: key,
          title: nb.title || undefined,
          save: true,
        },
      );
      const compiledTitle = res.title || res.dossier?.title || nb.title || key;
      notify(t('dossierCompiledOk', { title: compiledTitle }), 'ok');
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setRecompilingId(null);
    }
  }

  async function handleConfirmDelete() {
    if (!deleteTarget || busy) return;
    const target = deleteTarget;
    setDeleteTarget(null);
    setBusy(true);
    try {
      if (target.kind === 'todo') {
        await apiDelete(`/api/todos/${target.item.id}`);
      } else {
        await apiDelete(`/api/notebooks/${target.item.id}`);
        if (activeNb?.id === target.item.id) {
          resetNotebookEditor();
        }
      }
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-4 lg:flex-row lg:items-stretch lg:gap-0">
      {/* Tasks / Todos Panel */}
      <section
        className="min-w-0 shrink-0 rounded-xl border p-4"
        style={{
          background: 'var(--surface)',
          borderColor: 'var(--border)',
          width: isDesktopLg ? `${splitPane.size}%` : '100%',
        }}
      >
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CheckSquare className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('todosHeader')}</h2>
            <span className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {doneCount}/{todos.length} ({pct}%)
            </span>
          </div>
          <div className="flex gap-1 text-xs">
            {([
              ['all', t('filterAll')],
              ['open', t('filterOpen')],
              ['done', t('filterDone')],
            ] as const).map(([f, lbl]) => (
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
                {lbl}
              </button>
            ))}
          </div>
        </div>

        <div className="mb-3 h-1.5 w-full overflow-hidden rounded-full" style={{ background: 'var(--surface-alt)' }}>
          <div className="h-full transition-all" style={{ width: `${pct}%`, background: 'var(--ok)' }} />
        </div>

        <form
          onSubmit={handleAddTodo}
          className="mb-4 space-y-2 rounded-lg border p-3"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
        >
          <input
            type="text"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={t('todoPlaceholder')}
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
              <option value="high">{t('priorityHigh')}</option>
              <option value="normal">{t('priorityNormal')}</option>
              <option value="low">{t('priorityLow')}</option>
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
            disabled={busy || !title.trim()}
            className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent-solid)' }}
          >
            <Plus className="h-3.5 w-3.5" />
            {t('addTodoBtn')}
          </button>
        </form>

        <div className="max-h-[460px] space-y-1.5 overflow-auto">
          {visibleTodos.map((td) => {
            const isOverdue = td.done === 0 && Boolean(td.due_date) && td.due_date < todayIso;
            return (
              <div
                key={td.id}
                className="flex items-start justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                style={{
                  borderColor: isOverdue ? 'var(--danger)' : 'var(--border)',
                  background: 'var(--bg)',
                }}
              >
                <div className="flex min-w-0 flex-1 items-start gap-2">
                  <input
                    type="checkbox"
                    checked={td.done === 1}
                    onChange={() => void handleToggleTodo(td)}
                    className="mt-0.5 cursor-pointer"
                  />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span
                        onClick={() => void handleToggleTodo(td)}
                        className={`cursor-pointer ${td.done === 1 ? 'line-through opacity-60' : 'font-medium'}`}
                      >
                        {td.title}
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
                    <div className="mt-0.5 flex flex-wrap gap-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                      {td.priority === 'high' && <span style={{ color: 'var(--danger)' }}>{t('todoUrgent')}</span>}
                      {td.due_date && <span>{t('todoDuePrefix', { date: td.due_date })}</span>}
                      {td.doc_id && (
                        <button
                          type="button"
                          onClick={() => onOpenDoc(td.doc_id)}
                          className="underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          {td.doc_filename || td.doc_id.slice(0, 8)}
                        </button>
                      )}
                    </div>
                    {td.notes && (
                      <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                        {td.notes}
                      </div>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    aria-label={t('editItem')}
                    title={t('editItem')}
                    onClick={() => openEditTodo(td)}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                  </button>
                  <button
                    type="button"
                    aria-label={t('deleteItem')}
                    title={t('deleteItem')}
                    onClick={() => setDeleteTarget({ kind: 'todo', item: td })}
                    className="rounded p-1 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            );
          })}
          {visibleTodos.length === 0 && (
            <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('noTodosMatch')}
            </div>
          )}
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

      {/* Notebooks Panel */}
      <section className="min-w-0 flex-1 rounded-xl border p-4" style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <BookOpen className="h-4 w-4" style={{ color: 'var(--accent)' }} />
            <h2 className="text-sm font-semibold">{t('notebooksHeader', { count: allNotebooks.length })}</h2>
            {isNotebookDirty && (
              <span
                className="h-2 w-2 rounded-full"
                style={{ background: 'var(--warn)' }}
                title={t('unsavedChangesConfirm')}
              />
            )}
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="flex gap-1 text-[11px]">
              {([
                ['all', t('filterAll')],
                ['note', t('notebooksFilterNotes')],
                ['dossier', t('notebooksFilterDossiers')],
              ] as const).map(([f, lbl]) => (
                <button
                  key={f}
                  type="button"
                  onClick={() => setNbKindFilter(f)}
                  className="rounded px-2 py-1 font-medium"
                  style={{
                    background: nbKindFilter === f ? 'var(--accent-soft)' : 'var(--surface-alt)',
                    color: nbKindFilter === f ? 'var(--accent)' : 'var(--text-muted)',
                  }}
                >
                  {lbl}
                </button>
              ))}
            </div>
            <button
              type="button"
              onClick={() => setCompileOpen(true)}
              className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--accent)' }}
            >
              <FileStack className="h-3 w-3" />
              {t('compileDossierBtn')}
            </button>
            {activeNb && (
              <button
                type="button"
                onClick={() => requestNotebookSwitch({ kind: 'new' })}
                className="text-xs underline"
                style={{ color: 'var(--accent)' }}
              >
                {t('newNotebookBtn')}
              </button>
            )}
          </div>
        </div>

        <form
          onSubmit={handleSaveNotebook}
          className="mb-4 space-y-2 rounded-lg border p-3"
          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
        >
          <div className="grid gap-2 sm:grid-cols-2">
            <input
              type="text"
              value={nbTitle}
              onChange={(e) => setNbTitle(e.target.value)}
              placeholder={t('notebookTitlePlaceholder')}
              className="rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
            <input
              type="text"
              value={nbTopic}
              onChange={(e) => setNbTopic(e.target.value)}
              placeholder={t('notebookTopicPlaceholder')}
              className="rounded-md border px-2.5 py-1.5 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
            />
          </div>
          <DocumentPicker documents={documents} value={nbDocId} onChange={setNbDocId} />

          {/* Write / Preview / Split Mode Bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
            <div className="flex items-center gap-1 text-[11px]">
              <button
                type="button"
                onClick={() => setEditorMode('write')}
                className="inline-flex items-center gap-1 rounded px-2 py-1 font-medium"
                style={{
                  background: editorMode === 'write' ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  color: editorMode === 'write' ? 'var(--accent)' : 'var(--text-muted)',
                }}
              >
                <Pencil className="h-3 w-3" />
                {t('writeTab')}
              </button>
              <button
                type="button"
                onClick={() => setEditorMode('preview')}
                className="inline-flex items-center gap-1 rounded px-2 py-1 font-medium"
                style={{
                  background: editorMode === 'preview' ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  color: editorMode === 'preview' ? 'var(--accent)' : 'var(--text-muted)',
                }}
              >
                <Eye className="h-3 w-3" />
                {t('previewMode')}
              </button>
              <button
                type="button"
                onClick={() => setEditorMode('split')}
                className="hidden items-center gap-1 rounded px-2 py-1 font-medium xl:inline-flex"
                style={{
                  background: editorMode === 'split' ? 'var(--accent-soft)' : 'var(--surface-alt)',
                  color: editorMode === 'split' ? 'var(--accent)' : 'var(--text-muted)',
                }}
              >
                {t('splitView')}
              </button>
            </div>
          </div>

          <div className={editorMode === 'split' && isDesktopXl ? 'flex items-stretch gap-0' : 'space-y-2'}>
            {(editorMode === 'write' || editorMode === 'split') && (
              <textarea
                rows={6}
                value={nbContent}
                onChange={(e) => setNbContent(e.target.value)}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
                    e.preventDefault();
                    if (!busy && nbTitle.trim()) {
                      void saveNotebookCore();
                    }
                  }
                }}
                placeholder={t('notebookContentPlaceholder')}
                className="min-w-0 shrink-0 rounded-md border px-2.5 py-1.5 font-mono text-xs outline-none"
                style={{
                  borderColor: 'var(--border)',
                  background: 'var(--surface)',
                  color: 'var(--text)',
                  width: editorMode === 'split' && isDesktopXl ? `${nbEditorSplit.size}%` : '100%',
                }}
              />
            )}
            {editorMode === 'split' && isDesktopXl && (
              <ResizableHandle
                orientation="vertical"
                unit="percent"
                value={nbEditorSplit.size}
                min={30}
                max={70}
                step={5}
                onChange={nbEditorSplit.setSize}
                onReset={nbEditorSplit.reset}
                ariaLabel={t('resizeSplitAria')}
              />
            )}
            {(editorMode === 'preview' || editorMode === 'split') && (
              <div
                className="doc-prose min-h-[138px] min-w-0 flex-1 max-h-64 overflow-auto rounded-md border p-3 text-xs"
                style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
              >
                <SafeMarkdown text={nbContent.trim() ? nbContent : t('noTextDetected')} />
              </div>
            )}
          </div>

          <button
            type="submit"
            disabled={busy || !nbTitle.trim()}
            className="rounded-lg px-3 py-1.5 text-xs font-medium text-white disabled:opacity-40"
            style={{ background: 'var(--accent-solid)' }}
          >
            {activeNb ? t('notebookSaveChanges') : t('notebookCreateBtn')}
          </button>
        </form>

        <div className="max-h-[420px] space-y-2 overflow-auto">
          {visibleNotebooks.map((nb) => {
            const isDossier = nb.kind === 'dossier';
            const isStale = Boolean(nb.is_stale);
            return (
              <div
                key={nb.id}
                className="rounded-lg border p-3 text-xs"
                style={{
                  borderColor: activeNb?.id === nb.id ? 'var(--accent)' : 'var(--border)',
                  background: 'var(--bg)',
                }}
              >
                <div className="flex items-start justify-between gap-2">
                  <button
                    type="button"
                    onClick={() => requestNotebookSwitch({ kind: 'select', nb })}
                    className="text-left font-semibold hover:underline"
                  >
                    {nb.title}
                  </button>
                  <div className="flex flex-wrap items-center justify-end gap-1">
                    {isDossier && (
                      <span
                        className="rounded px-1.5 py-0.5 text-[10px] font-semibold"
                        style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                      >
                        {t('dossierBadge')}
                      </span>
                    )}
                    {isDossier && isStale && (
                      <>
                        <span
                          className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                          style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
                        >
                          <AlertTriangle className="h-2.5 w-2.5" />
                          {t('dossierStaleBadge')}
                        </span>
                        <button
                          type="button"
                          disabled={recompilingId !== null}
                          onClick={() => void handleRecompileDossier(nb)}
                          className="inline-flex items-center gap-0.5 rounded border px-1.5 py-0.5 text-[10px] font-medium disabled:opacity-40"
                          style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
                          <RefreshCw className={`h-2.5 w-2.5 ${recompilingId === nb.id ? 'animate-spin' : ''}`} />
                          {t('dossierRecompileBtn')}
                        </button>
                      </>
                    )}
                    <span
                      className="rounded px-1.5 py-0.5 text-[10px]"
                      style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                    >
                      {topicLabel(nb.topic)}
                    </span>
                    <button
                      type="button"
                      aria-label={t('deleteItem')}
                      title={t('deleteItem')}
                      onClick={() => setDeleteTarget({ kind: 'notebook', item: nb })}
                      className="rounded p-1 hover:bg-black/10"
                      style={{ color: 'var(--text-muted)' }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
                {isDossier && nb.entity_key && (
                  <div className="mt-0.5 font-mono text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {nb.entity_key}
                  </div>
                )}
                {nb.doc_id && (
                  <button
                    type="button"
                    onClick={() => onOpenDoc(nb.doc_id)}
                    className="mt-1 block text-[11px] underline"
                    style={{ color: 'var(--accent)' }}
                  >
                    {t('docLinkPrefix', { name: nb.doc_filename || nb.doc_id.slice(0, 8) })}
                  </button>
                )}
                {nb.content && (
                  <p className="mt-1.5 line-clamp-3 whitespace-pre-wrap text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {nb.content}
                  </p>
                )}
              </div>
            );
          })}
          {visibleNotebooks.length === 0 && (
            <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              {t('notebooksEmptyHint')}
            </div>
          )}
        </div>
      </section>

      {/* Edit Todo Modal */}
      <Modal
        open={editingTodo !== null}
        onClose={() => setEditingTodo(null)}
        title={t('editItem')}
      >
        <form onSubmit={handleUpdateTodo} className="space-y-3 p-4 text-xs">
          <input
            type="text"
            autoFocus
            value={editTodoTitle}
            onChange={(e) => setEditTodoTitle(e.target.value)}
            placeholder={t('todoPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <div className="grid gap-2 sm:grid-cols-2">
            <select
              value={editTodoPriority}
              onChange={(e) => setEditTodoPriority(e.target.value as 'low' | 'normal' | 'high')}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            >
              <option value="high">{t('priorityHigh')}</option>
              <option value="normal">{t('priorityNormal')}</option>
              <option value="low">{t('priorityLow')}</option>
            </select>
            <input
              type="date"
              value={editTodoDueDate}
              onChange={(e) => setEditTodoDueDate(e.target.value)}
              className="rounded-md border px-2 py-1.5"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <DocumentPicker documents={documents} value={editTodoDocId} onChange={setEditTodoDocId} />
          <textarea
            rows={2}
            value={editTodoNotes}
            onChange={(e) => setEditTodoNotes(e.target.value)}
            placeholder={t('evNotesPlaceholder')}
            className="w-full rounded-md border px-2.5 py-1.5 outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setEditingTodo(null)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={busy || !editTodoTitle.trim()}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('saveBtn')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Unsaved Notebook Changes Confirmation Modal */}
      <Modal
        open={pendingNav !== null}
        onClose={() => setPendingNav(null)}
        title={t('notebooksHeader', { count: notebooks.length })}
        maxWidth="max-w-md"
      >
        <div className="space-y-4 p-4 text-xs">
          <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
            {t('unsavedChangesConfirm')}
          </p>
          <div className="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              onClick={() => setPendingNav(null)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            {nbTitle.trim() && (
              <button
                type="button"
                disabled={busy}
                onClick={async () => {
                  const nav = pendingNav;
                  const ok = await saveNotebookCore();
                  if (ok) {
                    setPendingNav(null);
                    applyNotebookNav(nav);
                  }
                }}
                className="rounded-lg px-3 py-1.5 font-medium text-white disabled:opacity-40"
                style={{ background: 'var(--accent-solid)' }}
              >
                {t('saveBtn')}
              </button>
            )}
            <button
              type="button"
              onClick={() => {
                const nav = pendingNav;
                setPendingNav(null);
                applyNotebookNav(nav);
              }}
              className="rounded-lg px-3 py-1.5 font-medium text-white"
              style={{ background: 'var(--danger-solid)' }}
            >
              {t('cancelEditBtn')}
            </button>
          </div>
        </div>
      </Modal>

      {/* Compile Dossier Modal */}
      <Modal
        open={compileOpen}
        onClose={() => setCompileOpen(false)}
        title={t('compileDossierTitle')}
        maxWidth="max-w-md"
      >
        <form onSubmit={handleCompileDossier} className="space-y-3 p-4 text-xs">
          <div>
            <label className="mb-1 block font-medium">{t('dossierEntityKeyLabel')}</label>
            <input
              type="text"
              autoFocus
              value={compileEntityKey}
              onChange={(e) => setCompileEntityKey(e.target.value)}
              placeholder={t('dossierEntityKeyPlaceholder')}
              className="w-full rounded-md border px-2.5 py-1.5 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <div>
            <label className="mb-1 block font-medium">{t('dossierTitleOptionalLabel')}</label>
            <input
              type="text"
              value={compileTitle}
              onChange={(e) => setCompileTitle(e.target.value)}
              placeholder={t('notebookTitlePlaceholder')}
              className="w-full rounded-md border px-2.5 py-1.5 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setCompileOpen(false)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={compileBusy || !compileEntityKey.trim()}
              className="rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {t('compileDossierBtn')}
            </button>
          </div>
        </form>
      </Modal>

      {/* Delete Todo / Notebook Confirmation Modal */}
      <Modal
        open={deleteTarget !== null}
        onClose={() => setDeleteTarget(null)}
        title={t('deleteItem')}
        maxWidth="max-w-sm"
      >
        {deleteTarget && (
          <div className="space-y-4 p-4 text-xs">
            <p className="leading-relaxed" style={{ color: 'var(--text-muted)' }}>
              {deleteTarget.item.title}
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
