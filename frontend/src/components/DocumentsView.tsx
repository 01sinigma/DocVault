import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertCircle,
  BookOpen,
  Calendar,
  Check,
  CheckSquare,
  Download,
  ExternalLink,
  Eye,
  FileArchive,
  FilePlus2,
  FileSearch,
  FolderInput,
  FolderOpen,
  FolderPlus,
  Lock,
  Network,
  Pencil,
  RefreshCw,
  Search,
  Sparkles,
  Table2,
  Tag,
  Upload,
  X,
} from 'lucide-react';
import { apiDownloadZip, apiGet, apiOpenNative, apiPatch, apiPost, apiRevealInOs } from '../api';
import type {
  DocDetail,
  DocInnerTab,
  DocItem,
  FolderNode,
  QuarantineItem,
  StatusInfo,
  TagDefinition,
} from '../types';
import { collectFileList, formatBytes, SUPPORTED_FORMAT_GROUPS, type RawUploadItem } from '../utils/upload';
import { FolderTreePicker } from './FolderTreePicker';
import { ReviewStatusBadge } from './ReviewStatusBadge';
import { SafeMarkdown } from './SafeMarkdown';

interface Props {
  docs: DocItem[];
  folders: FolderNode[];
  tagDefs: TagDefinition[];
  quarantine: QuarantineItem[];
  status: StatusInfo | null;
  supportedExtensions: string[];
  selectedDocId: string;
  focusPageNum: number;
  initialInnerTab?: DocInnerTab;
  activeFolderPath: string;
  onSelectFolder: (path: string) => void;
  onSelectDoc: (docId: string, page?: number) => void;
  onOpenUpload: (initial?: RawUploadItem[]) => void;
  onRefresh: () => Promise<void>;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

const ENTITY_TYPE_LABELS: Record<string, string> = {
  date: 'Даты',
  email: 'Email-адреса',
  phone: 'Телефоны',
  inn: 'ИНН',
  kpp: 'КПП',
  ogrn: 'ОГРН',
  iban: 'IBAN / Счета',
  amount: 'Суммы и валюты',
  doc_number: 'Номера документов',
  url: 'Ссылки / URL',
  organization: 'Организации',
  person: 'Персоны',
};

export function DocumentsView({
  docs,
  folders,
  tagDefs,
  quarantine,
  status,
  supportedExtensions,
  selectedDocId,
  focusPageNum,
  initialInnerTab = 'overview',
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
  const [innerTab, setInnerTab] = useState<DocInnerTab>(initialInnerTab);
  const [brokenImgPages, setBrokenImgPages] = useState<Record<number, boolean>>({});
  const [pageSearchQ, setPageSearchQ] = useState('');
  const [dropHover, setDropHover] = useState(false);

  const inlineFileInputRef = useRef<HTMLInputElement>(null);
  const inlineFolderInputRef = useRef<HTMLInputElement>(null);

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
    setPageSearchQ('');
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
    if (focusPageNum > 1) {
      setInnerTab('markdown');
    } else if (initialInnerTab) {
      setInnerTab(initialInnerTab);
    }
  }, [effectiveDocId, focusPageNum, initialInnerTab]);

  useEffect(() => {
    if (!detail || focusPageNum <= 1 || innerTab !== 'markdown') return;
    const el = pageRefs.current[focusPageNum];
    if (el) {
      window.setTimeout(() => el.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
    }
  }, [detail?.doc_id, focusPageNum, innerTab]);

  function jumpToPage(pageNum: number) {
    setInnerTab('markdown');
    onSelectDoc(effectiveDocId, pageNum);
    window.setTimeout(() => {
      const el = pageRefs.current[pageNum];
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 80);
  }

  async function handleOpenNative(docId: string, prefer: 'archive' | 'original' = 'archive') {
    try {
      const res = await apiOpenNative(docId, prefer);
      notify(`Открыт файл: ${res.filename}`, 'ok');
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  async function handleReveal(docId: string, prefer: 'archive' | 'original' = 'archive') {
    try {
      const res = await apiRevealInOs(docId, prefer);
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

  // Group extracted entities & tags cleanly for the Overview + Tags tabs
  const groupedEntities = useMemo(() => {
    if (!detail?.entities?.length) return [];
    const groups = new Map<string, Array<{ value: string; pages: number[] }>>();
    const seen = new Map<string, Set<number>>();
    for (const ent of detail.entities) {
      const k = `${ent.entity_type}::${ent.value}`;
      if (!seen.has(k)) {
        seen.set(k, new Set([ent.page_num]));
        const arr = groups.get(ent.entity_type) || [];
        arr.push({ value: ent.value, pages: [] });
        groups.set(ent.entity_type, arr);
      } else {
        seen.get(k)!.add(ent.page_num);
      }
    }
    return Array.from(groups.entries()).map(([entityType, items]) => ({
      entityType,
      label: ENTITY_TYPE_LABELS[entityType] || entityType,
      items: items.map((it) => ({
        value: it.value,
        pages: Array.from(seen.get(`${entityType}::${it.value}`) || []).sort((a, b) => a - b),
      })),
    }));
  }, [detail?.entities]);

  const groupedTags = useMemo(() => {
    if (!detail?.tags?.length) return [];
    const groups = new Map<string, { label: string; items: DocDetail['tags'] }>();
    for (const tg of detail.tags) {
      if (tg.status === 'rejected') continue;
      const g = groups.get(tg.tag_type) || { label: tg.label || tg.tag_type, items: [] };
      g.items.push(tg);
      groups.set(tg.tag_type, g);
    }
    return Array.from(groups.entries()).map(([tagType, val]) => ({ tagType, ...val }));
  }, [detail?.tags]);

  const visiblePages = useMemo(() => {
    if (!detail?.pages) return [];
    const q = pageSearchQ.trim().toLowerCase();
    if (!q) return detail.pages;
    return detail.pages.filter((p) => (p.text || '').toLowerCase().includes(q) || `страница ${p.page_num}`.includes(q));
  }, [detail?.pages, pageSearchQ]);

  const es = detail?.extraction_stats;
  const textSnippet = useMemo(() => {
    if (!detail) return '';
    const firstNonEmpty = detail.pages.find((p) => (p.text || '').trim().length > 0)?.text || detail.full_markdown || '';
    const cleaned = firstNonEmpty
      .replace(/<!--\s*Page\s+\d+\s*-->/g, '')
      .replace(
        /!\[([^\]]*)\]\((?!https?:\/\/|\/api\/|data:)([^)\s]+?\.(?:png|jpe?g|webp|gif|bmp|svg))\)/gi,
        (_m, alt: string, imgPath: string) =>
          alt?.trim()
            ? `[Иллюстрация: ${alt.trim()}]`
            : `[Иллюстрация в оригинале: ${(imgPath || 'image').split('/').pop() || 'image'}]`,
      )
      .trim();
    return cleaned.length > 560 ? `${cleaned.slice(0, 560)}…` : cleaned;
  }, [detail]);

  return (
    <div className="space-y-4">
      {/* Top Direct Multi-File / Folder Dropzone Banner */}
      <div
        onDragEnter={(e) => {
          if (e.dataTransfer?.types?.includes('Files')) setDropHover(true);
        }}
        onDragOver={(e) => {
          if (e.dataTransfer?.types?.includes('Files')) {
            e.preventDefault();
            setDropHover(true);
          }
        }}
        onDragLeave={() => setDropHover(false)}
        onDrop={() => setDropHover(false)}
        className="rounded-xl border-2 border-dashed px-4 py-3 transition-colors"
        style={{
          borderColor: dropHover ? 'var(--accent)' : 'var(--border)',
          background: dropHover ? 'var(--accent-soft)' : 'var(--surface)',
        }}
      >
        <div className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 text-xs font-semibold">
              <Upload className="h-4 w-4 shrink-0" style={{ color: 'var(--accent)' }} />
              <span>Перетащите сюда сразу много файлов или целые папки с документами (или нажмите Ctrl+V)</span>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
              <span>Принимаются только поддерживаемые форматы — перед сканированием откроется перечень:</span>
              {SUPPORTED_FORMAT_GROUPS.map((g) => (
                <span key={g.label} className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)' }}>
                  {g.exts.join(' ')}
                </span>
              ))}
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <input
              ref={inlineFileInputRef}
              type="file"
              multiple
              accept={supportedExtensions.join(',')}
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) onOpenUpload(collectFileList(e.target.files));
                e.target.value = '';
              }}
            />
            <input
              ref={inlineFolderInputRef}
              type="file"
              multiple
              {...({ webkitdirectory: '', directory: '' } as Record<string, string>)}
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) onOpenUpload(collectFileList(e.target.files));
                e.target.value = '';
              }}
            />
            <button
              type="button"
              onClick={() => inlineFileInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium text-white"
              style={{ background: 'var(--accent)' }}
            >
              <FilePlus2 className="h-3.5 w-3.5" />
              Выбрать файлы
            </button>
            <button
              type="button"
              onClick={() => inlineFolderInputRef.current?.click()}
              className="inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
            >
              <FolderPlus className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
              Выбрать папку
            </button>
          </div>
        </div>
      </div>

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

          <div className="max-h-[680px] flex-1 divide-y overflow-auto" style={{ borderColor: 'var(--border)' }}>
            {filteredDocs.map((d) => {
              const active = d.doc_id === effectiveDocId;
              return (
                <div
                  key={d.doc_id}
                  role="button"
                  tabIndex={0}
                  onClick={() => onSelectDoc(d.doc_id, 1)}
                  onDoubleClick={() => void handleOpenNative(d.doc_id, 'archive')}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') onSelectDoc(d.doc_id, 1);
                  }}
                  title="Клик — предпросмотр · Двойной клик или кнопка справа — открыть файл на ПК"
                  className="group cursor-pointer p-3 transition-colors outline-none"
                  style={{
                    background: active ? 'var(--accent-soft)' : 'transparent',
                    borderColor: 'var(--border)',
                  }}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-xs font-semibold">{d.filename}</div>
                      {d.original_filename && d.original_filename !== d.filename && (
                        <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          Исходник: {d.original_filename}
                        </div>
                      )}
                      <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                        <span className="truncate">{d.topic}</span>
                        {d.doc_date && <span>· {d.doc_date}</span>}
                        <span>· {d.page_count} стр.</span>
                      </div>
                    </div>

                    <div className="flex shrink-0 items-center gap-0.5">
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleOpenNative(d.doc_id, 'archive');
                        }}
                        className="rounded p-1 opacity-85 hover:bg-black/10 hover:opacity-100"
                        title="Открыть файл на ПК"
                        aria-label={`Открыть ${d.filename} на ПК`}
                      >
                        <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleReveal(d.doc_id, 'archive');
                        }}
                        className="rounded p-1 opacity-70 hover:bg-black/10 hover:opacity-100 sm:opacity-0 sm:group-hover:opacity-100"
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
                        className="rounded p-1 opacity-70 hover:bg-black/10 hover:opacity-100 sm:opacity-0 sm:group-hover:opacity-100"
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

        {/* Pane 3: Document Detail Card & Extraction Inspector */}
        <section
          className="min-w-0 rounded-xl border p-4"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {loadingDetail && !detail && (
            <div className="py-10 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              Загрузка документа и извлечённых данных...
            </div>
          )}

          {!loadingDetail && !detail && (
            <div className="py-12 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
              Выберите документ слева или перетащите файлы/папки в окно браузера
            </div>
          )}

          {detail && (
            <div className="space-y-4">
              {/* Header + Primary OS Actions */}
              <div className="space-y-3 border-b pb-4" style={{ borderColor: 'var(--border)' }}>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <h1
                      onDoubleClick={() => void handleOpenNative(detail.doc_id, 'archive')}
                      className="cursor-pointer break-words text-base font-semibold hover:underline"
                      title="Двойной клик — открыть файл в системной программе"
                    >
                      {detail.filename}
                    </h1>
                    {detail.original_filename && detail.original_filename !== detail.filename && (
                      <div className="mt-0.5 break-words text-xs" style={{ color: 'var(--text-muted)' }}>
                        Оригинальное имя: <strong style={{ color: 'var(--text)' }}>{detail.original_filename}</strong>
                      </div>
                    )}
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <span className="font-medium" style={{ color: 'var(--text)' }}>{detail.topic}</span>
                      {detail.doc_date && <span>· Дата: {detail.doc_date}</span>}
                      <span>· {detail.page_count} стр.</span>
                      <span>· {detail.table_count} табл.</span>
                      {es && es.file_size_bytes > 0 && <span>· {formatBytes(es.file_size_bytes)}</span>}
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

                {/* Explicit User Action Buttons for Original / Archived File */}
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <button
                    type="button"
                    onClick={() => void handleOpenNative(detail.doc_id, 'archive')}
                    className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent)' }}
                    title="Открыть файл из data/archive/ в программе ОС по умолчанию"
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    Открыть на ПК
                  </button>

                  {es?.original_file_exists && (
                    <button
                      type="button"
                      onClick={() => void handleOpenNative(detail.doc_id, 'original')}
                      className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                      title="Открыть неизменённый файл из data/originals/ в программе ОС"
                    >
                      <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      Оригинал на ПК
                    </button>
                  )}

                  <button
                    type="button"
                    onClick={() => void handleReveal(detail.doc_id, 'archive')}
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
                    Скачать оригинал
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
                  ['overview', 'Что извлечено'],
                  ['markdown', `Текст и страницы (${detail.pages.length})`],
                  ['tables', `Таблицы (${detail.tables.length})`],
                  ['tags', `Теги и сущности (${detail.tags.length + detail.entities.length})`],
                  ['links', `Связи, память и задачи (${detail.relations.length})`],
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

              {/* Tab 1: Structured Extraction Breakdown ("Что извлечено") */}
              {innerTab === 'overview' && (
                <div className="space-y-4 text-xs">
                  {/* KPI Cards */}
                  <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
                    <button
                      type="button"
                      onClick={() => setInnerTab('markdown')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Распарсено</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.page_count} стр.</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {(es?.words_count ?? 0).toLocaleString('ru-RU')} слов
                      </div>
                    </button>

                    <div
                      className="rounded-lg border p-2.5 text-left"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Индекс поиска</div>
                      <div className="mt-0.5 text-sm font-bold">
                        {es?.chunks_count ?? detail.analysis_stages?.indexed_chunks ?? 0} чанк.
                      </div>
                      <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {(es?.chars_count ?? 0).toLocaleString('ru-RU')} симв.
                      </div>
                    </div>

                    <button
                      type="button"
                      onClick={() => setInnerTab('tables')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Таблицы</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.tables.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>CSV + Markdown</div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('tags')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Реквизиты и сущн.</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.tags.length + detail.entities.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {detail.tags.length} тег. · {detail.entities.length} сущн.
                      </div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('links')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Связи графа</div>
                      <div className="mt-0.5 text-sm font-bold">{detail.relations.length}</div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {detail.proposed_relations_count ? `+${detail.proposed_relations_count} предл.` : 'Активные'}
                      </div>
                    </button>

                    <button
                      type="button"
                      onClick={() => setInnerTab('links')}
                      className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Память и дела</div>
                      <div className="mt-0.5 text-sm font-bold">
                        {(detail.memories?.length || 0) + (detail.events?.length || 0) + (detail.todos?.length || 0)}
                      </div>
                      <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        {detail.memories?.length || 0}ф · {detail.todos?.length || 0}з · {detail.events?.length || 0}с
                      </div>
                    </button>
                  </div>

                  {detail.quality_warning && (
                    <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                      <strong>Примечание разбора:</strong> {detail.quality_warning}
                    </div>
                  )}

                  {detail.recheck_requested && (
                    <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                      <strong>Запрошена перепроверка AI:</strong> {detail.recheck_reason || 'Помечено вручную'}
                    </div>
                  )}

                  {/* File & Parser Metadata Card */}
                  <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <div className="mb-2 flex items-center gap-1.5 font-semibold">
                      <FileSearch className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      Паспорт и расположение файла
                    </div>
                    <dl className="grid gap-x-4 gap-y-1.5 sm:grid-cols-2">
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Тип и дата</dt>
                        <dd className="font-medium">
                          {detail.doc_type || 'document'} · {detail.doc_date || 'не определена'}{' '}
                          {detail.doc_date_source && (
                            <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              ({detail.doc_date_source === 'content' ? 'извлечена из текста' : 'по дате файла'})
                            </span>
                          )}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>OCR / Парсер и VLM-очередь</dt>
                        <dd className="font-medium">
                          {es?.ocr_backend || status?.ocr_backend || 'ocria-nano'} ·{' '}
                          {detail.needs_vlm_pages_count > 0 ? `${detail.needs_vlm_pages_count} стр. требуют VLM` : 'Текст извлечён полностью'}
                        </dd>
                      </div>
                      {detail.sender && (
                        <div>
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Отправитель</dt>
                          <dd className="break-words font-medium">{detail.sender}</dd>
                        </div>
                      )}
                      {detail.recipient && (
                        <div>
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Получатель</dt>
                          <dd className="break-words font-medium">{detail.recipient}</dd>
                        </div>
                      )}
                      {detail.subject && (
                        <div className="sm:col-span-2">
                          <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Тема сообщения</dt>
                          <dd className="break-words font-medium">{detail.subject}</dd>
                        </div>
                      )}
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Открытый файл в архиве</dt>
                        <dd className="break-all font-mono text-[11px]">{detail.archive_path || '—'}</dd>
                      </div>
                      <div>
                        <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>Исходник и ID</dt>
                        <dd className="break-all font-mono text-[11px]">
                          {detail.original_path || detail.original_filename || '—'} · id:{detail.doc_id.slice(0, 12)}
                        </dd>
                      </div>
                    </dl>
                  </div>

                  {/* Document Outline / Structure */}
                  {detail.outline && detail.outline.length > 0 && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center gap-1.5 font-semibold">
                        <BookOpen className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        Извлечённая структура и заголовки ({detail.outline.length})
                      </div>
                      <div className="flex max-h-44 flex-col gap-1 overflow-auto">
                        {detail.outline.slice(0, 40).map((h, i) => (
                          <button
                            key={i}
                            type="button"
                            onClick={() => jumpToPage(h.page)}
                            className="flex items-center justify-between gap-2 rounded px-2 py-1 text-left hover:bg-black/5"
                            style={{ paddingLeft: `${8 + Math.max(0, h.level - 1) * 12}px` }}
                          >
                            <span className="truncate font-medium">{h.title}</span>
                            <span className="shrink-0 rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                              стр. {h.page}
                            </span>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Grouped Extracted Tags & Entities */}
                  {(groupedTags.length > 0 || groupedEntities.length > 0) && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2.5 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Tag className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          Вытащенные теги, даты и сущности
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('tags')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          Все ({detail.tags.length + detail.entities.length}) →
                        </button>
                      </div>

                      <div className="grid gap-3 md:grid-cols-2">
                        {groupedTags.map((g) => (
                          <div key={g.tagType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <div className="mb-1.5 font-semibold">
                              {g.label} <span style={{ color: 'var(--text-muted)' }}>({g.items.length})</span>
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {g.items.slice(0, 8).map((tg) => (
                                <button
                                  key={tg.id}
                                  type="button"
                                  onClick={() => jumpToPage(tg.page_num || 1)}
                                  className="rounded px-1.5 py-0.5 text-[11px] hover:underline"
                                  style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                                  title={`Статус: ${tg.status}, стр. ${tg.page_num}`}
                                >
                                  {tg.value} <span style={{ color: 'var(--text-muted)' }}>· с.{tg.page_num}</span>
                                </button>
                              ))}
                              {g.items.length > 8 && (
                                <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                  +{g.items.length - 8} ещё
                                </span>
                              )}
                            </div>
                          </div>
                        ))}

                        {groupedEntities.map((eg) => (
                          <div key={eg.entityType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <div className="mb-1.5 font-semibold">
                              {eg.label} <span style={{ color: 'var(--text-muted)' }}>({eg.items.length})</span>
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {eg.items.slice(0, 8).map((it, idx) => (
                                <button
                                  key={idx}
                                  type="button"
                                  onClick={() => jumpToPage(it.pages[0] || 1)}
                                  className="rounded px-1.5 py-0.5 text-[11px] hover:underline"
                                  style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                                  title={`Встречается на стр.: ${it.pages.join(', ')}`}
                                >
                                  {it.value}{' '}
                                  <span style={{ color: 'var(--text-muted)' }}>· с.{it.pages.slice(0, 2).join(',')}</span>
                                </button>
                              ))}
                              {eg.items.length > 8 && (
                                <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                  +{eg.items.length - 8} ещё
                                </span>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Extracted Tables Summary */}
                  {detail.tables.length > 0 && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Table2 className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          Извлечённые таблицы ({detail.tables.length})
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('tables')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          Открыть все таблицы →
                        </button>
                      </div>
                      <div className="grid gap-1.5 sm:grid-cols-2">
                        {detail.tables.slice(0, 8).map((t) => (
                          <div
                            key={t.id}
                            className="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5"
                            style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                          >
                            <button
                              type="button"
                              onClick={() => setInnerTab('tables')}
                              className="truncate text-left font-medium hover:underline"
                            >
                              Таблица #{t.table_idx} · Стр. {t.page_num} ({t.row_count}×{t.col_count})
                            </button>
                            <a
                              href={`/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${t.table_idx}/csv?page_num=${t.page_num}`}
                              className="shrink-0 rounded border px-1.5 py-0.5 text-[10px]"
                              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                            >
                              CSV
                            </a>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Memories / Events / Relations Snapshot */}
                  {((detail.memories && detail.memories.length > 0) ||
                    (detail.events && detail.events.length > 0) ||
                    detail.relations.length > 0) && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="flex items-center gap-1.5 font-semibold">
                          <Network className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          Выводы памяти, события и связи графа
                        </span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('links')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          Подробнее →
                        </button>
                      </div>
                      <div className="space-y-1.5">
                        {detail.memories.slice(0, 3).map((m) => (
                          <div key={m.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <span className="font-semibold">Память:</span> {m.fact}
                          </div>
                        ))}
                        {detail.events.slice(0, 3).map((ev) => (
                          <div key={ev.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <span className="font-semibold">Событие ({ev.event_date}):</span> {ev.title}
                          </div>
                        ))}
                        {detail.relations.slice(0, 4).map((rel, i) => (
                          <div key={i} className="flex flex-wrap items-center justify-between gap-2 rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <button
                              type="button"
                              onClick={() => onSelectDoc(rel.doc_id, 1)}
                              className="min-w-0 truncate font-medium underline"
                              style={{ color: 'var(--accent)' }}
                            >
                              {rel.filename}
                            </button>
                            <span className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {rel.relation_type} · {rel.status || 'auto'}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Text Preview */}
                  {textSnippet && (
                    <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      <div className="mb-2 flex items-center justify-between">
                        <span className="font-semibold">Фрагмент извлечённого текста</span>
                        <button
                          type="button"
                          onClick={() => setInnerTab('markdown')}
                          className="text-[11px] font-medium underline"
                          style={{ color: 'var(--accent)' }}
                        >
                          Читать все {detail.pages.length} стр. →
                        </button>
                      </div>
                      <pre className="whitespace-pre-wrap text-[11px] leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                        {textSnippet}
                      </pre>
                    </div>
                  )}
                </div>
              )}

              {/* Tab 2: Markdown & Pages View */}
              {innerTab === 'markdown' && (
                <div className="space-y-4">
                  {detail.pages.length > 1 && (
                    <div
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="relative min-w-48 flex-1">
                        <Search className="pointer-events-none absolute top-2 left-2.5 h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                        <input
                          type="text"
                          value={pageSearchQ}
                          onChange={(e) => setPageSearchQ(e.target.value)}
                          placeholder={`Поиск по тексту ${detail.pages.length} страниц...`}
                          className="w-full rounded-md border py-1 pr-7 pl-8 text-xs outline-none"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                        />
                        {pageSearchQ && (
                          <button
                            type="button"
                            onClick={() => setPageSearchQ('')}
                            className="absolute top-1.5 right-2 rounded p-0.5 hover:bg-black/10"
                          >
                            <X className="h-3 w-3" />
                          </button>
                        )}
                      </div>
                      <div className="flex items-center gap-1.5">
                        <span style={{ color: 'var(--text-muted)' }}>Перейти:</span>
                        <select
                          value={focusPageNum}
                          onChange={(e) => jumpToPage(Number(e.target.value))}
                          className="rounded border px-2 py-1 text-xs"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                        >
                          {detail.pages.map((p) => (
                            <option key={p.page_num} value={p.page_num}>
                              Стр. {p.page_num}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                  )}

                  {visiblePages.map((p) => (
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
                        <SafeMarkdown text={p.text || '_Текст не обнаружен_'} />
                      </div>
                    </div>
                  ))}

                  {visiblePages.length === 0 && (
                    <div className="py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                      По запросу «{pageSearchQ}» совпадений на страницах не найдено.
                    </div>
                  )}
                </div>
              )}

              {/* Tab 3: Tables View */}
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
                      <div className="doc-prose">
                        <SafeMarkdown text={t.markdown} />
                      </div>
                    </div>
                  ))}
                  {detail.tables.length === 0 && (
                    <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>Таблицы не найдены</div>
                  )}
                </div>
              )}

              {/* Tab 4: Tags & Entities Inspector */}
              {innerTab === 'tags' && (
                <div className="space-y-5 text-xs">
                  <div className="space-y-3">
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
                          <div className="min-w-0">
                            <span className="font-semibold">{tg.label || tg.tag_type}:</span>{' '}
                            <span className="break-words">{tg.value}</span>{' '}
                            <button
                              type="button"
                              onClick={() => jumpToPage(tg.page_num || 1)}
                              className="text-[10px] underline"
                              style={{ color: 'var(--text-muted)' }}
                            >
                              ({tg.status}, стр. {tg.page_num})
                            </button>
                          </div>
                          <div className="flex shrink-0 gap-1">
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
                      {detail.tags.length === 0 && (
                        <div className="py-3" style={{ color: 'var(--text-muted)' }}>Динамических тегов пока нет</div>
                      )}
                    </div>
                  </div>

                  {/* Extracted Regex/NER Entities Section */}
                  <div className="border-t pt-4" style={{ borderColor: 'var(--border)' }}>
                    <h3 className="mb-2.5 font-semibold">
                      Автоматически извлечённые сущности ({detail.entities.length})
                    </h3>
                    {groupedEntities.length > 0 ? (
                      <div className="grid gap-2.5 md:grid-cols-2">
                        {groupedEntities.map((eg) => (
                          <div key={eg.entityType} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="mb-1.5 font-semibold">
                              {eg.label} ({eg.items.length})
                            </div>
                            <div className="max-h-40 space-y-1 overflow-auto">
                              {eg.items.map((it, idx) => (
                                <div key={idx} className="flex items-center justify-between gap-2 text-[11px]">
                                  <span className="min-w-0 break-words">{it.value}</span>
                                  <button
                                    type="button"
                                    onClick={() => jumpToPage(it.pages[0] || 1)}
                                    className="shrink-0 rounded px-1.5 py-0.5 text-[10px] hover:underline"
                                    style={{ background: 'var(--surface-alt)', color: 'var(--accent)' }}
                                  >
                                    стр. {it.pages.slice(0, 3).join(', ')}
                                  </button>
                                </div>
                              ))}
                            </div>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div style={{ color: 'var(--text-muted)' }}>Сущности не найдены</div>
                    )}
                  </div>
                </div>
              )}

              {/* Tab 5: Relations, Memories, Events, Notebooks & Todos */}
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
                          <div className="min-w-0 flex-1">
                            <button
                              type="button"
                              onClick={() => onSelectDoc(rel.doc_id, 1)}
                              className="break-words text-left font-semibold underline"
                              style={{ color: 'var(--accent)' }}
                            >
                              {rel.filename}
                            </button>
                            <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {rel.relation_type} · <code>{rel.shared_value}</code> · статус: <strong>{rel.status || 'auto'}</strong>
                            </div>
                            {rel.evidence_note && (
                              <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                                {rel.evidence_note}
                              </div>
                            )}
                          </div>
                          {rel.relation_id && (
                            <div className="flex shrink-0 gap-1">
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

                  {detail.memories && detail.memories.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 font-semibold">Записи памяти ({detail.memories.length})</h3>
                      <div className="space-y-1.5">
                        {detail.memories.map((m) => (
                          <div key={m.id} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div>{m.fact}</div>
                            <div className="mt-1 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              {m.author_agent} · {m.topic}
                            </div>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {detail.events && detail.events.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 flex items-center gap-1.5 font-semibold">
                        <Calendar className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        События ({detail.events.length})
                      </h3>
                      <div className="space-y-1.5">
                        {detail.events.map((ev) => (
                          <div key={ev.id} className="rounded-lg border px-2.5 py-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                            <div className="font-medium">
                              {ev.event_date} {ev.event_time && `(${ev.event_time})`} — {ev.title}
                            </div>
                            {ev.notes && <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>{ev.notes}</div>}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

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
                      <h3 className="mb-1.5 flex items-center gap-1.5 font-semibold">
                        <CheckSquare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        Задачи по документу ({detail.todos.length})
                      </h3>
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
            <h3 className="break-words text-sm font-semibold">Перенести и отредактировать: {moveModal.filename}</h3>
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
