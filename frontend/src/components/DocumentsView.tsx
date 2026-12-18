import { useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertCircle,
  Check,
  Download,
  ExternalLink,
  Eye,
  FileArchive,
  FolderInput,
  FolderOpen,
  FolderPlus,
  Lock,
  Pencil,
  RefreshCw,
  Search,
  Sparkles,
  Tag,
  Upload,
  X,
} from 'lucide-react';
import { apiDownloadZip, apiGet, apiOpenNative, apiPatch, apiPost, apiRevealInOs } from '../api';
import type {
  DocDetail,
  DocItem,
  FolderNode,
  QuarantineItem,
  StatusInfo,
  TagDefinition,
} from '../types';
import { FolderTreePicker } from './FolderTreePicker';
import { ReviewStatusBadge } from './ReviewStatusBadge';

interface Props {
  docs: DocItem[];
  folders: FolderNode[];
  tagDefs: TagDefinition[];
  quarantine: QuarantineItem[];
  status: StatusInfo | null;
  selectedDocId: string;
  focusPageNum: number;
  activeFolderPath: string;
  onSelectFolder: (path: string) => void;
  onSelectDoc: (docId: string, page?: number) => void;
  onOpenUpload: (initial?: Array<{ file: File; relativePath: string }>) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

export function DocumentsView({
  docs,
  folders,
  tagDefs,
  quarantine,
  status,
  selectedDocId,
  focusPageNum,
  activeFolderPath,
  onSelectFolder,
  onSelectDoc,
  onOpenUpload,
  onRefresh,
  notify,
}: Props) {
  const [searchQ, setSearchQ] = useState('');
  const [reviewFilter, setReviewFilter] = useState<'all' | 'pending' | 'verified' | 'recheck'>('all');
  const [detail, setDetail] = useState<DocDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [innerTab, setInnerTab] = useState<'markdown' | 'tables' | 'tags' | 'links'>('markdown');
  const [brokenImgPages, setBrokenImgPages] = useState<Record<number, boolean>>({});

  // Folder create / rename modal
  const [folderModal, setFolderModal] = useState<{ mode: 'create' | 'rename'; path: string; input: string } | null>(null);

  // Move / Metadata modal
  const [moveModal, setMoveModal] = useState<{
    docId: string;
    filename: string;
    topic: string;
    summary: string;
    docDate: string;
  } | null>(null);

  // Tag add form
  const [newTagType, setNewTagType] = useState('doc_number');
  const [newTagVal, setNewTagVal] = useState('');
  const [zipBusy, setZipBusy] = useState(false);

  const pageRefs = useRef<Record<number, HTMLDivElement | null>>({});

  const filteredDocs = useMemo(() => {
    const q = searchQ.trim().toLowerCase();
    const prefix = activeFolderPath ? `${activeFolderPath}/` : '';
    return docs.filter((d) => {
      if (activeFolderPath && d.topic !== activeFolderPath && !d.topic.startsWith(prefix)) {
        return false;
      }
      const ast = d.analysis_status || (d.quality_tier?.startsWith('high:') && d.quality_tier.includes('agent') ? 'verified_agent' : 'raw');
      if (reviewFilter === 'pending' && ast === 'verified_agent') return false;
      if (reviewFilter === 'verified' && ast !== 'verified_agent') return false;
      if (reviewFilter === 'recheck' && ast !== 'needs_recheck' && !d.recheck_requested) return false;
      if (q) {
        const hay = `${d.filename} ${d.original_filename || ''} ${d.topic} ${d.summary}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [docs, activeFolderPath, reviewFilter, searchQ]);

  const effectiveDocId = useMemo(() => {
    if (selectedDocId && docs.some((d) => d.doc_id === selectedDocId)) return selectedDocId;
    return filteredDocs[0]?.doc_id || docs[0]?.doc_id || '';
  }, [selectedDocId, docs, filteredDocs]);

  async function loadDetail(docId: string) {
    if (!docId) {
      setDetail(null);
      return;
    }
    setLoadingDetail(true);
    setBrokenImgPages({});
    try {
      const res = await apiGet<DocDetail>(`/api/documents/${encodeURIComponent(docId)}`);
      setDetail(res);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setLoadingDetail(false);
    }
  }

  useEffect(() => {
    void loadDetail(effectiveDocId);
  }, [effectiveDocId]);

  useEffect(() => {
    if (!detail || focusPageNum <= 1) return;
    const el = pageRefs.current[focusPageNum];
    if (el) {
      window.setTimeout(() => el.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
    }
  }, [detail?.doc_id, focusPageNum]);

  async function handleOpenNative(docId: string) {
    try {
      const res = await apiOpenNative(docId, 'archive');
      notify(`Открыт файл: ${res.filename}`, 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleReveal(docId: string) {
    try {
      const res = await apiRevealInOs(docId, 'archive');
      notify(`Показан в папке: ${res.filename}`, 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveFolderModal(e: React.FormEvent) {
    e.preventDefault();
    if (!folderModal || !folderModal.input.trim()) return;
    try {
      if (folderModal.mode === 'create') {
        const fullPath = folderModal.path ? `${folderModal.path}/${folderModal.input.trim()}` : folderModal.input.trim();
        await apiPost('/api/folders', { path: fullPath });
        onSelectFolder(fullPath);
        notify(`Папка «${fullPath}» создана`, 'ok');
      } else {
        await apiPatch('/api/folders', { old_path: folderModal.path, new_path: folderModal.input.trim() });
        onSelectFolder(folderModal.input.trim());
        notify('Папка переименована', 'ok');
      }
      setFolderModal(null);
      await onRefresh();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleSaveMoveModal(e: React.FormEvent) {
    e.preventDefault();
    if (!moveModal) return;
    try {
      await apiPatch(`/api/documents/${encodeURIComponent(moveModal.docId)}/metadata`, {
        topic: moveModal.topic.trim() || undefined,
        summary: moveModal.summary,
        doc_date: moveModal.docDate.trim(),
        lock_edited_fields: true,
      });
      notify('Метаданные и папка сохранены (защищено от перезаписи AI)', 'ok');
      const curId = moveModal.docId;
      setMoveModal(null);
      await onRefresh();
      await loadDetail(curId);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleDownloadZip() {
    if (zipBusy || filteredDocs.length === 0) return;
    setZipBusy(true);
    try {
      await apiDownloadZip(
        filteredDocs.map((d) => d.doc_id),
        activeFolderPath,
        true,
      );
      notify('ZIP-архив скачан', 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setZipBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      {/* Top Quarantine alert */}
      {quarantine.length > 0 && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-4 py-2.5 text-xs"
          style={{ background: 'var(--danger-bg)', borderColor: 'var(--border)', color: 'var(--danger)' }}
        >
          <span className="flex items-center gap-2 font-medium">
            <AlertCircle className="h-4 w-4 shrink-0" />
            В карантине {quarantine.length} файл(ов): {quarantine.map((q) => q.filename).join(', ')}
          </span>
          <button
            type="button"
            onClick={async () => {
              for (const q of quarantine) {
                await apiPost('/api/quarantine/retry', { filename: q.filename, password: '' });
              }
              await onRefresh();
            }}
            className="rounded-md border px-2.5 py-1 font-medium"
            style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
          >
            Повторить разбор
          </button>
        </div>
      )}

      {/* 3-pane responsive layout */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[240px_330px_1fr]">
        {/* Pane 1: Nested Folder Tree */}
        <aside
          className="rounded-xl border p-3"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="mb-2 flex items-center justify-between">
            <span className="text-xs font-semibold">Папки архива</span>
            <button
              type="button"
              onClick={() => setFolderModal({ mode: 'create', path: activeFolderPath, input: '' })}
              className="inline-flex items-center gap-1 rounded px-1.5 py-1 text-[11px] font-medium hover:bg-black/5"
              style={{ color: 'var(--accent)' }}
              title="Создать папку или подпапку"
            >
              <FolderPlus className="h-3.5 w-3.5" />
              Новая
            </button>
          </div>
          <div className="max-h-[420px] overflow-auto">
            <FolderTreePicker
              folders={folders}
              selectedPath={activeFolderPath}
              onSelect={onSelectFolder}
              totalDocumentsCount={status?.stats?.documents ?? docs.length}
              onCreateFolder={(parent) => setFolderModal({ mode: 'create', path: parent, input: '' })}
              onRenameFolder={(p) => setFolderModal({ mode: 'rename', path: p, input: p })}
            />
          </div>
        </aside>

        {/* Pane 2: Document List */}
        <section
          className="flex flex-col rounded-xl border"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="space-y-2 border-b p-3" style={{ borderColor: 'var(--border)' }}>
            <div className="relative">
              <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
              <input
                type="text"
                value={searchQ}
                onChange={(e) => setSearchQ(e.target.value)}
                placeholder="Фильтр по названию, описанию..."
                className="w-full rounded-lg border py-1.5 pr-7 pl-8 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
              {searchQ && (
                <button
                  type="button"
                  onClick={() => setSearchQ('')}
                  className="absolute top-1.5 right-2 rounded p-0.5 hover:bg-black/10"
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-1.5">
              <div className="flex flex-wrap gap-1 text-[11px]">
                {([
                  ['all', 'Все'],
                  ['pending', 'Ожидают AI'],
                  ['verified', 'Проверено'],
                  ['recheck', 'Перепроверить'],
                ] as const).map(([val, lbl]) => (
                  <button
                    key={val}
                    type="button"
                    onClick={() => setReviewFilter(val)}
                    className="rounded px-2 py-1 font-medium"
                    style={{
                      background: reviewFilter === val ? 'var(--accent-soft)' : 'var(--surface-alt)',
                      color: reviewFilter === val ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
              <button
                type="button"
                disabled={zipBusy || filteredDocs.length === 0}
                onClick={() => void handleDownloadZip()}
                className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                title="Скачать текущую выборку одним ZIP-архивом"
              >
                <FileArchive className="h-3 w-3" />
                ZIP ({filteredDocs.length})
              </button>
            </div>
          </div>

          <div className="max-h-[640px] flex-1 divide-y overflow-auto" style={{ borderColor: 'var(--border)' }}>
            {filteredDocs.map((d) => {
              const active = d.doc_id === effectiveDocId;
              return (
                <div
                  key={d.doc_id}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSelectDoc(d.doc_id, 1)}
                  onDoubleClick={() => void handleOpenNative(d.doc_id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') onSelectDoc(d.doc_id, 1);
                  }}
                  title="Клик — предпросмотр · Двойной клик — открыть в программе на ПК"
                  className="group cursor-pointer p-3 transition-colors outline-none"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    borderColor: 'var(--border)',
                  }}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-semibold">{d.filename}</div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                        <span className="truncate">{d.topic}</span>
                        {d.doc_date && <span>· {d.doc_date}</span>}
                        <span>· {d.page_count} стр.</span>
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-0.5 opacity-90 sm:opacity-0 sm:group-hover:opacity-100">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleOpenNative(d.doc_id);
                        }}
                        className="rounded p-1 hover:bg-black/10"
                        title="Открыть на ПК"
                      >
                        <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleReveal(d.doc_id);
                        }}
                        className="rounded p-1 hover:bg-black/10"
                        title="Показать в папке"
                      >
                        <FolderOpen className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          setMoveModal({
                            docId: d.doc_id,
                            filename: d.filename,
                            topic: d.topic,
                            summary: d.summary || '',
                            docDate: d.doc_date || '',
                          });
                        }}
                        className="rounded p-1 hover:bg-black/10"
                        title="Перенести в другую папку"
                      >
                        <FolderInput className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      </button>
                    </div>
                  </div>

                  <div className="mt-1.5 flex flex-wrap items-center justify-between gap-1.5">
                    <ReviewStatusBadge
                      analysisStatus={d.analysis_status}
                      qualityTier={d.quality_tier}
                      compact
                    />
                    {!d.is_active && (
                      <span className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                        Устаревшая версия
                      </span>
                    )}
                  </div>
                </div>
              );
            })}

            {filteredDocs.length === 0 && (
              <div className="p-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                <p className="mb-2">Документов по текущему фильтру не найдено.</p>
                <button
                  type="button"
                  onClick={() => onOpenUpload([])}
                  className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                  style={{ background: 'var(--accent)' }}
                >
                  <Upload className="h-3.5 w-3.5" />
                  Загрузить файлы
                </button>
              </div>
            )}
          </div>
        </section>

        {/* Pane 3: Document Detail Card */}
        <section
          className="min-w-0 rounded-xl border p-4"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {loadingDetail && !detail && (
            <div className="py-10 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              Загрузка документа...
            </div>
          )}

          {!loadingDetail && !detail && (
            <div className="py-12 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              Выберите документ слева или перетащите файлы/папки в окно браузера
            </div>
          )}

          {detail && (
            <div className="space-y-4">
              {/* Header + Primary OS Actions (Arch Change #2) */}
              <div className="space-y-3 border-b pb-4" style={{ borderColor: 'var(--border)' }}>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h1 className="break-words text-base font-semibold">{detail.filename}</h1>
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <span className="font-medium" style={{ color: 'var(--text)' }}>{detail.topic}</span>
                      {detail.doc_date && <span>· Дата: {detail.doc_date}</span>}
                      <span>· {detail.page_count} стр.</span>
                      <span>· {detail.table_count} табл.</span>
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <ReviewStatusBadge
                      analysisStatus={detail.analysis_status}
                      qualityTier={detail.quality_tier}
                    />
                    {detail.locked_fields && detail.locked_fields.length > 0 && (
                      <span
                        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px]"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                        title={`Поля защищены от перезаписи AI: ${detail.locked_fields.join(', ')}`}
                      >
                        <Lock className="h-3 w-3" />
                        Защищено ({detail.locked_fields.length})
                      </span>
                    )}
                  </div>
                </div>

                {/* 5 Explicit User Action Buttons */}
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <button
                    type="button"
                    onClick={() => void handleOpenNative(detail.doc_id)}
                    className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent)' }}
                    title="Открыть файл на компьютере в программе по умолчанию"
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    Открыть на ПК
                  </button>

                  <button
                    type="button"
                    onClick={() => void handleReveal(detail.doc_id)}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                    Показать в папке
                  </button>

                  {detail.can_preview_in_browser && (
                    <a
                      href={`/api/documents/${encodeURIComponent(detail.doc_id)}/original?inline=1`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                    >
                      <Eye className="h-3.5 w-3.5" />
                      В браузере
                    </a>
                  )}

                  <a
                    href={`/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=original`}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <Download className="h-3.5 w-3.5" />
                    Скачать файл
                  </a>

                  <a
                    href={`/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=markdown`}
                    className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <Download className="h-3.5 w-3.5" />
                    Скачать .md
                  </a>

                  <button
                    type="button"
                    onClick={() =>
                      setMoveModal({
                        docId: detail.doc_id,
                        filename: detail.filename,
                        topic: detail.topic,
                        summary: detail.summary || '',
                        docDate: detail.doc_date || '',
                      })
                    }
                    className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                    Папка / Описание
                  </button>

                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/recheck`, {
                        reason: 'Запрошено пользователем в Web UI',
                      });
                      notify('Документ добавлен в очередь перепроверки AI', 'ok');
                      await onRefresh();
                      await loadDetail(detail.doc_id);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    <RefreshCw className="h-3.5 w-3.5" />
                    Перепроверить AI
                  </button>
                </div>

                {detail.summary && (
                  <p className="rounded-lg border p-2.5 text-xs leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    {detail.summary}
                  </p>
                )}
              </div>

              {/* Inner Subtabs */}
              <div className="flex flex-wrap gap-1 border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
                {([
                  ['markdown', `Текст и страницы (${detail.pages.length})`],
                  ['tables', `Таблицы (${detail.tables.length})`],
                  ['tags', `Теги и реквизиты (${detail.tags.length})`],
                  ['links', `Связи, заметки и задачи (${detail.relations.length})`],
                ] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => setInnerTab(id)}
                    className="rounded-md px-3 py-1.5 font-medium"
                    style={{
                      background: innerTab === id ? 'var(--accent-soft)' : 'transparent',
                      color: innerTab === id ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {/* Markdown & Pages View */}
              {innerTab === 'markdown' && (
                <div className="space-y-4">
                  {detail.pages.map((p) => (
                    <div
                      key={p.page_num}
                      ref={(el) => {
                        pageRefs.current[p.page_num] = el;
                      }}
                      className="rounded-xl border p-4"
                      style={{
                        borderColor: focusPageNum === p.page_num ? 'var(--accent)' : 'var(--border)',
                        background: 'var(--bg)',
                      }}
                    >
                      <div className="mb-2 flex items-center justify-between border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
                        <span className="font-semibold">Страница {p.page_num}</span>
                        {p.needs_vlm_ocr && (
                          <span className="rounded px-2 py-0.5 text-[11px] font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                            Требуется VLM-просмотр скана
                          </span>
                        )}
                      </div>

                      {p.screenshot_url && !brokenImgPages[p.page_num] && (
                        <div className="mb-3 overflow-hidden rounded-lg border" style={{ borderColor: 'var(--border)' }}>
                          <img
                            src={p.screenshot_url}
                            alt={`Страница ${p.page_num}`}
                            loading="lazy"
                            onError={() => setBrokenImgPages((prev) => ({ ...prev, [p.page_num]: true }))}
                            className="max-h-72 w-full bg-white object-contain"
                          />
                        </div>
                      )}

                      <div className="doc-prose">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>{p.text || '_Текст не обнаружен_'}</ReactMarkdown>
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {/* Tables View */}
              {innerTab === 'tables' && (
                <div className="space-y-3">
                  {detail.tables.map((t) => (
                    <div key={t.id} className="rounded-xl border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="font-semibold">
                          Таблица #{t.table_idx} · Стр. {t.page_num} ({t.row_count}×{t.col_count})
                        </span>
                        <a
                          href={`/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${t.table_idx}/csv?page_num=${t.page_num}`}
                          className="inline-flex items-center gap-1 rounded border px-2 py-1 font-medium"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          <Download className="h-3 w-3" />
                          CSV
                        </a>
                      </div>
                      <div className="doc-prose overflow-x-auto">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>{t.markdown}</ReactMarkdown>
                      </div>
                    </div>
                  ))}
                  {detail.tables.length === 0 && (
                    <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>Таблицы не найдены</div>
                  )}
                </div>
              )}

              {/* Tags Inspector */}
              {innerTab === 'tags' && (
                <div className="space-y-3 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <form
                      onSubmit={async (e) => {
                        e.preventDefault();
                        if (!newTagVal.trim()) return;
                        await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags`, {
                          tag_type: newTagType,
                          value: newTagVal.trim(),
                          status: 'verified',
                        });
                        setNewTagVal('');
                        await loadDetail(detail.doc_id);
                      }}
                      className="flex flex-wrap items-center gap-2"
                    >
                      <Tag className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      <select
                        value={newTagType}
                        onChange={(e) => setNewTagType(e.target.value)}
                        className="rounded border px-2 py-1"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                      >
                        {tagDefs.map((td) => (
                          <option key={td.tag_type} value={td.tag_type}>{td.label}</option>
                        ))}
                      </select>
                      <input
                        type="text"
                        value={newTagVal}
                        onChange={(e) => setNewTagVal(e.target.value)}
                        placeholder="Значение..."
                        className="rounded border px-2 py-1 outline-none"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                      />
                      <button
                        type="submit"
                        disabled={!newTagVal.trim()}
                        className="rounded px-2.5 py-1 font-medium text-white disabled:opacity-40"
                        style={{ background: 'var(--accent)' }}
                      >
                        Добавить
                      </button>
                    </form>

                    <button
                      type="button"
                      onClick={async () => {
                        await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags/verify-all`);
                        await loadDetail(detail.doc_id);
                      }}
                      className="inline-flex items-center gap-1 rounded border px-2.5 py-1 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                    >
                      <Check className="h-3.5 w-3.5" />
                      Подтвердить все
                    </button>
                  </div>

                  <div className="space-y-1.5">
                    {detail.tags.map((tg) => (
                      <div
                        key={tg.id}
                        className="flex items-center justify-between gap-2 rounded-lg border px-3 py-2"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                      >
                        <div>
                          <span className="font-semibold">{tg.label || tg.tag_type}:</span>{' '}
                          <span>{tg.value}</span>{' '}
                          <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                            ({tg.status}, стр. {tg.page_num})
                          </span>
                        </div>
                        <div className="flex gap-1">
                          {tg.status !== 'verified' && (
                            <button
                              type="button"
                              onClick={async () => {
                                await apiPost(`/api/tags/${tg.id}/review`, { status: 'verified' });
                                await loadDetail(detail.doc_id);
                              }}
                              className="rounded border px-2 py-0.5 text-[11px]"
                              style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                            >
                              ✓
                            </button>
                          )}
                          {tg.status !== 'rejected' && (
                            <button
                              type="button"
                              onClick={async () => {
                                await apiPost(`/api/tags/${tg.id}/review`, { status: 'rejected' });
                                await loadDetail(detail.doc_id);
                              }}
                              className="rounded border px-2 py-0.5 text-[11px]"
                              style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                            >
                              ✕
                            </button>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Relations, Memories, Notebooks & Todos */}
              {innerTab === 'links' && (
                <div className="space-y-4 text-xs">
                  <div>
                    <h3 className="mb-2 font-semibold">Связи документа ({detail.relations.length})</h3>
                    <div className="space-y-1.5">
                      {detail.relations.map((rel, idx) => (
                        <div
                          key={`${rel.doc_id}_${rel.relation_type}_${idx}`}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <div className="min-w-0">
                            <button
                              type="button"
                              onClick={() => onSelectDoc(rel.doc_id, 1)}
                              className="font-semibold underline"
                              style={{ color: 'var(--accent)' }}
                            >
                              {rel.filename}
                            </button>
                            <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {rel.relation_type} · <code>{rel.shared_value}</code> · статус: <strong>{rel.status || 'auto'}</strong>
                            </div>
                          </div>
                          {rel.relation_id && (
                            <div className="flex gap-1">
                              {rel.status !== 'verified' && (
                                <button
                                  type="button"
                                  onClick={async () => {
                                    await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'verify' });
                                    await loadDetail(detail.doc_id);
                                  }}
                                  className="inline-flex items-center gap-1 rounded border px-2 py-0.5"
                                  style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                                >
                                  <Sparkles className="h-3 w-3" />
                                  Подтвердить
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={async () => {
                                  await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'reject' });
                                  await loadDetail(detail.doc_id);
                                }}
                                className="rounded border px-2 py-0.5"
                                style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                              >
                                Отклонить
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                      {detail.relations.length === 0 && (
                        <div style={{ color: 'var(--text-muted)' }}>Связей пока нет</div>
                      )}
                    </div>
                  </div>

                  {detail.notebooks && detail.notebooks.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 font-semibold">Связанные блокноты ({detail.notebooks.length})</h3>
                      <div className="space-y-1">
                        {detail.notebooks.map((nb) => (
                          <div key={nb.id} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="font-medium">{nb.title}</div>
                            {nb.content && <p className="mt-1 line-clamp-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>{nb.content}</p>}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.todos && detail.todos.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 font-semibold">Задачи по документу ({detail.todos.length})</h3>
                      <div className="space-y-1">
                        {detail.todos.map((td) => (
                          <div key={td.id} className="rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            {td.done ? '☑' : '☐'} {td.title} {td.due_date && `(до ${td.due_date})`}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Folder Create / Rename Modal */}
      {folderModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4">
          <form
            onSubmit={handleSaveFolderModal}
            className="w-full max-w-md rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="mb-2 text-sm font-semibold">
              {folderModal.mode === 'create'
                ? folderModal.path
                  ? `Новая подпапка внутри «${folderModal.path}»`
                  : 'Новая корневая папка'
                : `Переименовать папку «${folderModal.path}»`}
            </h3>
            <input
              type="text"
              autoFocus
              value={folderModal.input}
              onChange={(e) => setFolderModal({ ...folderModal, input: e.target.value })}
              placeholder={folderModal.mode === 'create' ? 'Например: Jobcenter или Налоги/2026' : 'Новый путь папки'}
              className="mb-4 w-full rounded-lg border px-3 py-2 text-xs outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setFolderModal(null)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                Отмена
              </button>
              <button type="submit" className="rounded-lg px-4 py-1.5 font-medium text-white" style={{ background: 'var(--accent)' }}>
                Сохранить
              </button>
            </div>
          </form>
        </div>
      )}

      {/* Safe Document Move & Metadata Modal */}
      {moveModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4">
          <form
            onSubmit={handleSaveMoveModal}
            className="w-full max-w-lg space-y-3 rounded-xl border p-5 shadow-xl"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
          >
            <h3 className="text-sm font-semibold">Перенести и отредактировать: {moveModal.filename}</h3>
            <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
              Ручной перенос сохраняет статус очереди AI (<code>raw</code>) и защищает изменённые поля от перезаписи агентом.
            </p>
            <div>
              <label className="mb-1 block text-xs font-medium">Папка / подпапка (через /)</label>
              <input
                type="text"
                value={moveModal.topic}
                onChange={(e) => setMoveModal({ ...moveModal, topic: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium">Дата документа (YYYY-MM-DD)</label>
              <input
                type="date"
                value={moveModal.docDate}
                onChange={(e) => setMoveModal({ ...moveModal, docDate: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium">Краткое описание</label>
              <textarea
                rows={3}
                value={moveModal.summary}
                onChange={(e) => setMoveModal({ ...moveModal, summary: e.target.value })}
                className="w-full rounded-lg border px-3 py-1.5 text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
            <div className="flex justify-end gap-2 text-xs">
              <button type="button" onClick={() => setMoveModal(null)} className="rounded-lg border px-3 py-1.5" style={{ borderColor: 'var(--border)' }}>
                Отмена
              </button>
              <button type="submit" className="rounded-lg px-4 py-1.5 font-medium text-white" style={{ background: 'var(--accent)' }}>
                Применить
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
