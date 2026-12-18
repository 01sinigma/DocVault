import { useEffect, useMemo, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  AlertTriangle,
  Calendar,
  Download,
  ExternalLink,
  FileText,
  FolderSync,
  Image as ImageIcon,
  Lock,
  Network,
  RefreshCw,
  ShieldCheck,
  Table as TableIcon,
  Upload,
} from 'lucide-react';
import { apiGet, apiPost, apiUpload } from '../api';
import type { DocumentDetail, DocumentSummary, QuarantineItem, StatusResponse } from '../types';

interface Props {
  status: StatusResponse | null;
  documents: DocumentSummary[];
  selectedDocId: string | null;
  focusPage: number | null;
  onSelectDoc: (docId: string | null) => void;
  onFocusInGraph: (docId: string) => void;
  onRefreshAll: () => Promise<void>;
  notify: (msg: string, isErr?: boolean) => void;
}

type DetailTab = 'markdown' | 'pages' | 'tables' | 'entities' | 'links';

export function DocumentsView({
  status,
  documents,
  selectedDocId,
  focusPage,
  onSelectDoc,
  onFocusInGraph,
  onRefreshAll,
  notify,
}: Props) {
  const [topicFilter, setTopicFilter] = useState<string>('');
  const [nameFilter, setNameFilter] = useState<string>('');
  const [privacyFilter, setPrivacyFilter] = useState<string>('');
  const [detail, setDetail] = useState<DocumentDetail | null>(null);
  const [detailTab, setDetailTab] = useState<DetailTab>(focusPage ? 'pages' : 'markdown');
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [uploadTopic, setUploadTopic] = useState('');
  const [showQuarantine, setShowQuarantine] = useState(false);
  const [quarantine, setQuarantine] = useState<QuarantineItem[]>([]);
  const [qPassMap, setQPassMap] = useState<Record<string, string>>({});
  const [renderedPages, setRenderedPages] = useState<Record<number, boolean>>({});
  const [editingPage, setEditingPage] = useState<Record<number, string>>({});
  const fileInputRef = useRef<HTMLInputElement>(null);

  const filteredDocs = useMemo(() => {
    const q = nameFilter.trim().toLowerCase();
    return documents.filter((d) => {
      if (topicFilter && d.topic !== topicFilter) return false;
      if (privacyFilter && d.privacy_level !== privacyFilter) return false;
      if (q && !d.filename.toLowerCase().includes(q) && !(d.summary || '').toLowerCase().includes(q)) return false;
      return true;
    });
  }, [documents, topicFilter, privacyFilter, nameFilter]);

  useEffect(() => {
    if (!selectedDocId) {
      setDetail(null);
      return;
    }
    let alive = true;
    setLoadingDetail(true);
    apiGet<DocumentDetail>(`/api/documents/${encodeURIComponent(selectedDocId)}`)
      .then((d) => {
        if (!alive) return;
        setDetail(d);
        const autoOpen: Record<number, boolean> = {};
        const edits: Record<number, string> = {};
        for (const p of d.pages || []) {
          if (p.screenshot_url) autoOpen[p.page_num] = true;
          edits[p.page_num] = p.text || '';
        }
        setRenderedPages(autoOpen);
        setEditingPage(edits);
        if (focusPage) setDetailTab('pages');
      })
      .catch((e) => alive && notify(String(e), true))
      .finally(() => alive && setLoadingDetail(false));
    return () => {
      alive = false;
    };
  }, [selectedDocId, focusPage, notify]);

  async function handleFiles(files: FileList | null) {
    if (!files || !files.length) return;
    setUploading(true);
    try {
      let ok = 0;
      for (const f of Array.from(files)) {
        const res = await apiUpload(f, uploadTopic, 'standard');
        if (res.doc_id) onSelectDoc(res.doc_id);
        ok += 1;
      }
      notify(`Загружено файлов: ${ok}`);
      await onRefreshAll();
    } catch (e) {
      notify(String(e), true);
    } finally {
      setUploading(false);
    }
  }

  async function handleScanInbox() {
    try {
      const res = await apiPost<{ processed: number }>('/api/inbox/scan');
      notify(`Обработано из INBOX: ${res.processed}`);
      await onRefreshAll();
    } catch (e) {
      notify(String(e), true);
    }
  }

  async function openQuarantine() {
    setShowQuarantine((v) => !v);
    try {
      const items = await apiGet<QuarantineItem[]>('/api/quarantine');
      setQuarantine(items);
    } catch (e) {
      notify(String(e), true);
    }
  }

  async function retryQuarantine(filename: string) {
    try {
      await apiPost('/api/quarantine/retry', { filename, password: qPassMap[filename] || '' });
      notify(`Повторная обработка: ${filename}`);
      setQuarantine(await apiGet<QuarantineItem[]>('/api/quarantine'));
      await onRefreshAll();
    } catch (e) {
      notify(String(e), true);
    }
  }

  async function togglePrivacy(doc: DocumentDetail) {
    const next = doc.privacy_level === 'local_only' ? 'standard' : 'local_only';
    try {
      await apiPost(`/api/documents/${encodeURIComponent(doc.doc_id)}/privacy`, { privacy_level: next });
      notify(`Приватность изменена на ${next}`);
      await onRefreshAll();
      const refreshed = await apiGet<DocumentDetail>(`/api/documents/${encodeURIComponent(doc.doc_id)}`);
      setDetail(refreshed);
    } catch (e) {
      notify(String(e), true);
    }
  }

  async function savePageText(docId: string, pageNum: number) {
    try {
      await apiPost(`/api/documents/${encodeURIComponent(docId)}/pages/${pageNum}/markdown`, {
        markdown_text: editingPage[pageNum] ?? '',
        clear_vlm_flag: true,
      });
      notify(`Страница ${pageNum} сохранена и переиндексирована`);
      const refreshed = await apiGet<DocumentDetail>(`/api/documents/${encodeURIComponent(docId)}`);
      setDetail(refreshed);
    } catch (e) {
      notify(String(e), true);
    }
  }

  return (
    <div className="flex flex-col h-full gap-4">
      {/* Compact Inbox Bar */}
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragOver(false);
          handleFiles(e.dataTransfer.files);
        }}
        className={`rounded-xl border p-3.5 transition-colors flex flex-wrap items-center justify-between gap-3 ${
          dragOver ? 'border-dashed' : ''
        }`}
        style={{
          background: dragOver ? 'var(--accent-soft)' : 'var(--surface)',
          borderColor: dragOver ? 'var(--accent)' : 'var(--border)',
        }}
      >
        <div className="flex flex-wrap items-center gap-2.5">
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => handleFiles(e.target.files)}
          />
          <button
            onClick={() => fileInputRef.current?.click()}
            disabled={uploading}
            className="inline-flex items-center gap-2 px-3.5 py-2 rounded-lg text-sm font-medium text-white cursor-pointer disabled:opacity-60"
            style={{ background: 'var(--accent)' }}
          >
            <Upload className="w-4 h-4" />
            {uploading ? 'Загрузка...' : 'Загрузить файлы'}
          </button>

          <select
            value={uploadTopic}
            onChange={(e) => setUploadTopic(e.target.value)}
            className="rounded-lg border px-2.5 py-2 text-sm"
            style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <option value="">Автосортировка</option>
            {(status?.topics || []).map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>

          <button
            onClick={handleScanInbox}
            className="inline-flex items-center gap-2 px-3 py-2 rounded-lg border text-sm font-medium cursor-pointer"
            style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <FolderSync className="w-4 h-4" />
            Сканировать INBOX
            {status && status.pending_inbox_files > 0 && (
              <span className="px-1.5 py-0.5 text-xs rounded-full" style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}>
                {status.pending_inbox_files}
              </span>
            )}
          </button>
        </div>

        <div className="flex items-center gap-2">
          <span className="text-xs hidden sm:inline" style={{ color: 'var(--text-muted)' }}>
            Перетащите PDF, Office, EML или ZIP
          </span>
          {(status?.quarantine_count || 0) > 0 && (
            <button
              onClick={openQuarantine}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
              style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}
            >
              <AlertTriangle className="w-3.5 h-3.5" />
              Карантин ({status?.quarantine_count})
            </button>
          )}
        </div>
      </div>

      {/* Quarantine Drawer */}
      {showQuarantine && (
        <div
          className="rounded-xl border p-4 space-y-2.5"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold">Файлы в карантине</h3>
            <button onClick={() => setShowQuarantine(false)} className="text-xs underline cursor-pointer" style={{ color: 'var(--text-muted)' }}>
              Скрыть
            </button>
          </div>
          {quarantine.length === 0 ? (
            <p className="text-sm" style={{ color: 'var(--text-muted)' }}>Карантин пуст.</p>
          ) : (
            quarantine.map((q) => (
              <div key={q.filename} className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-lg border" style={{ borderColor: 'var(--border)' }}>
                <div className="min-w-0">
                  <div className="text-sm font-medium truncate">{q.filename}</div>
                  {q.error && <div className="text-xs" style={{ color: 'var(--danger)' }}>{q.error}</div>}
                </div>
                <div className="flex items-center gap-2">
                  <input
                    type="password"
                    placeholder="Пароль PDF (если нужен)"
                    value={qPassMap[q.filename] || ''}
                    onChange={(e) => setQPassMap((prev) => ({ ...prev, [q.filename]: e.target.value }))}
                    className="rounded-lg border px-2.5 py-1 text-xs"
                    style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                  />
                  <button
                    onClick={() => retryQuarantine(q.filename)}
                    className="px-3 py-1 rounded-lg text-xs font-medium text-white cursor-pointer"
                    style={{ background: 'var(--accent)' }}
                  >
                    Повторить
                  </button>
                </div>
              </div>
            ))
          )}
        </div>
      )}

      {/* Split Pane: List + Inspector */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 flex-1 min-h-0">
        {/* Document List */}
        <div
          className="lg:col-span-5 rounded-xl border flex flex-col min-h-[420px] max-h-[calc(100vh-220px)]"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div className="p-3 border-b space-y-2" style={{ borderColor: 'var(--border)' }}>
            <div className="flex items-center gap-2">
              <input
                type="text"
                placeholder="Фильтр по имени или описанию..."
                value={nameFilter}
                onChange={(e) => setNameFilter(e.target.value)}
                className="flex-1 rounded-lg border px-3 py-1.5 text-sm outline-none"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              />
              <button
                onClick={onRefreshAll}
                title="Обновить список"
                className="p-2 rounded-lg border cursor-pointer"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
              >
                <RefreshCw className="w-4 h-4" />
              </button>
            </div>
            <div className="flex items-center gap-2">
              <select
                value={topicFilter}
                onChange={(e) => setTopicFilter(e.target.value)}
                className="flex-1 rounded-lg border px-2.5 py-1.5 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <option value="">Все темы ({documents.length})</option>
                {(status?.topics || []).map((t) => (
                  <option key={t} value={t}>{t}</option>
                ))}
              </select>
              <select
                value={privacyFilter}
                onChange={(e) => setPrivacyFilter(e.target.value)}
                className="rounded-lg border px-2.5 py-1.5 text-xs"
                style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <option value="">Любой доступ</option>
                <option value="standard">standard</option>
                <option value="local_only">local_only</option>
              </select>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto divide-y" style={{ borderColor: 'var(--border)' }}>
            {filteredDocs.length === 0 ? (
              <div className="p-6 text-center text-sm" style={{ color: 'var(--text-muted)' }}>
                Документы не найдены. Загрузите файлы выше или проверьте фильтр.
              </div>
            ) : (
              filteredDocs.map((d) => {
                const active = d.doc_id === selectedDocId;
                return (
                  <button
                    key={d.doc_id}
                    onClick={() => onSelectDoc(d.doc_id)}
                    className="w-full text-left p-3.5 transition-colors cursor-pointer block"
                    style={{
                      background: active ? 'var(--accent-soft)' : 'transparent',
                      borderColor: 'var(--border)',
                    }}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <span className="text-sm font-medium break-words leading-snug">{d.filename}</span>
                      {d.privacy_level === 'local_only' && (
                        <span
                          className="shrink-0 inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium"
                          style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                        >
                          <Lock className="w-3 h-3" />
                          local_only
                        </span>
                      )}
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <span>{d.topic}</span>
                      <span>·</span>
                      <span>{d.page_count} стр.</span>
                      <span>·</span>
                      <span>{d.quality_tier}</span>
                    </div>
                    {d.summary && (
                      <p className="mt-1.5 text-xs line-clamp-2" style={{ color: 'var(--text-muted)' }}>
                        {d.summary}
                      </p>
                    )}
                  </button>
                );
              })
            )}
          </div>
        </div>

        {/* Document Detail Inspector */}
        <div
          className="lg:col-span-7 rounded-xl border flex flex-col min-h-[420px] max-h-[calc(100vh-220px)] overflow-hidden"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {!selectedDocId ? (
            <div className="flex-1 flex flex-col items-center justify-center p-8 text-center" style={{ color: 'var(--text-muted)' }}>
              <FileText className="w-10 h-10 mb-3 opacity-50" />
              <p className="text-sm font-medium">Выберите документ слева</p>
              <p className="text-xs mt-1">Здесь откроются Markdown, страницы со сканами, таблицы, память и связи.</p>
            </div>
          ) : loadingDetail || !detail ? (
            <div className="flex-1 flex items-center justify-center text-sm" style={{ color: 'var(--text-muted)' }}>
              Загрузка карточки документа...
            </div>
          ) : (
            <>
              {/* Inspector Header */}
              <div className="p-4 border-b space-y-3" style={{ borderColor: 'var(--border)' }}>
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h2 className="text-base font-semibold break-words">{detail.filename}</h2>
                    <div className="text-xs mt-0.5 flex flex-wrap items-center gap-2" style={{ color: 'var(--text-muted)' }}>
                      <span>Тема: {detail.topic}</span>
                      <span>·</span>
                      <span>ID: <code>{detail.doc_id.slice(0, 12)}</code></span>
                      <span>·</span>
                      <span>{detail.quality_tier}</span>
                    </div>
                    {detail.summary && (
                      <p className="text-xs mt-2 leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                        {detail.summary}
                      </p>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <a
                      href={`/api/documents/${encodeURIComponent(detail.doc_id)}/original?inline=1`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border text-xs font-medium"
                      style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                      Оригинал
                    </a>
                    <button
                      onClick={() => onFocusInGraph(detail.doc_id)}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
                      style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
                    >
                      <Network className="w-3.5 h-3.5" />
                      В графе
                    </button>
                    <button
                      onClick={() => togglePrivacy(detail)}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs font-medium cursor-pointer"
                      style={{
                        background: detail.privacy_level === 'local_only' ? 'var(--danger-bg)' : 'var(--ok-bg)',
                        color: detail.privacy_level === 'local_only' ? 'var(--danger)' : 'var(--ok)',
                      }}
                    >
                      {detail.privacy_level === 'local_only' ? <Lock className="w-3.5 h-3.5" /> : <ShieldCheck className="w-3.5 h-3.5" />}
                      {detail.privacy_level}
                    </button>
                  </div>
                </div>

                {/* Sub-tabs */}
                <div className="flex flex-wrap gap-1.5">
                  {([
                    ['markdown', 'Markdown'],
                    ['pages', `Страницы (${detail.pages?.length || 0})`],
                    ['tables', `Таблицы (${detail.tables?.length || 0})`],
                    ['entities', `Сущности и теги (${(detail.entities?.length || 0) + (detail.tags?.length || 0)})`],
                    ['links', `Память и связи (${(detail.memories?.length || 0) + (detail.events?.length || 0) + (detail.relations?.length || 0)})`],
                  ] as const).map(([key, label]) => (
                    <button
                      key={key}
                      onClick={() => setDetailTab(key)}
                      className="px-3 py-1.5 rounded-lg text-xs font-medium cursor-pointer transition-colors"
                      style={{
                        background: detailTab === key ? 'var(--accent)' : 'var(--surface-alt)',
                        color: detailTab === key ? '#fff' : 'var(--text)',
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              {/* Inspector Body */}
              <div className="flex-1 overflow-y-auto p-4 space-y-4">
                {detailTab === 'markdown' && (
                  <div className="doc-prose">
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>
                      {detail.full_markdown || '_Текст документа отсутствует._'}
                    </ReactMarkdown>
                  </div>
                )}

                {detailTab === 'pages' && (
                  <div className="space-y-4">
                    {(detail.pages || []).map((p) => (
                      <div
                        key={p.page_num}
                        className="rounded-xl border p-3.5 space-y-2.5"
                        style={{
                          background: 'var(--surface-alt)',
                          borderColor: focusPage === p.page_num ? 'var(--accent)' : 'var(--border)',
                        }}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <span className="text-sm font-semibold">Страница {p.page_num}</span>
                            {p.needs_vlm_ocr === 1 && (
                              <span className="px-2 py-0.5 rounded text-xs font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                                Требует VLM-проверки
                              </span>
                            )}
                          </div>
                          <button
                            onClick={() => setRenderedPages((prev) => ({ ...prev, [p.page_num]: !prev[p.page_num] }))}
                            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-xs font-medium cursor-pointer"
                            style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
                          >
                            <ImageIcon className="w-3.5 h-3.5" />
                            {renderedPages[p.page_num] ? 'Скрыть скан PNG' : 'Показать скан PNG'}
                          </button>
                        </div>

                        {renderedPages[p.page_num] && (
                          <div className="rounded-lg border overflow-hidden" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                            <img
                              src={p.screenshot_url || `/api/documents/${encodeURIComponent(detail.doc_id)}/pages/${p.page_num}/render`}
                              alt={`Страница ${p.page_num}`}
                              className="max-w-full h-auto block"
                            />
                          </div>
                        )}

                        <div className="doc-prose">
                          <ReactMarkdown remarkPlugins={[remarkGfm]}>{p.text || '_Пусто_'}</ReactMarkdown>
                        </div>

                        <details className="text-xs">
                          <summary className="cursor-pointer font-medium" style={{ color: 'var(--text-muted)' }}>
                            Редактировать текст страницы
                          </summary>
                          <div className="mt-2 space-y-2">
                            <textarea
                              rows={5}
                              value={editingPage[p.page_num] ?? ''}
                              onChange={(e) => setEditingPage((prev) => ({ ...prev, [p.page_num]: e.target.value }))}
                              className="w-full rounded-lg border p-2.5 text-xs font-mono"
                              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
                            />
                            <button
                              onClick={() => savePageText(detail.doc_id, p.page_num)}
                              className="px-3 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
                              style={{ background: 'var(--accent)' }}
                            >
                              Сохранить и переиндексировать
                            </button>
                          </div>
                        </details>
                      </div>
                    ))}
                  </div>
                )}

                {detailTab === 'tables' && (
                  <div className="space-y-4">
                    {(detail.tables || []).length === 0 ? (
                      <p className="text-sm" style={{ color: 'var(--text-muted)' }}>Таблицы не найдены.</p>
                    ) : (
                      detail.tables.map((t, idx) => (
                        <div key={`${t.page_num}-${t.table_idx}-${idx}`} className="rounded-xl border p-3.5 space-y-2" style={{ borderColor: 'var(--border)' }}>
                          <div className="flex items-center justify-between">
                            <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
                              <TableIcon className="w-3.5 h-3.5" />
                              Таблица #{idx + 1} (стр. {t.page_num})
                            </span>
                            <a
                              href={`/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${t.table_idx}/csv?page_num=${t.page_num}`}
                              className="inline-flex items-center gap-1 text-xs font-medium"
                              style={{ color: 'var(--accent)' }}
                            >
                              <Download className="w-3.5 h-3.5" />
                              CSV
                            </a>
                          </div>
                          <div className="doc-prose overflow-x-auto">
                            <ReactMarkdown remarkPlugins={[remarkGfm]}>{t.markdown}</ReactMarkdown>
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                )}

                {detailTab === 'entities' && (
                  <div className="space-y-5">
                    <section className="space-y-2">
                      <h3 className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>
                        Извлечённые сущности ({detail.entities?.length || 0})
                      </h3>
                      {(detail.entities || []).length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Сущности не найдены.</p>
                      ) : (
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                          {(detail.entities || []).map((ent, idx) => (
                            <div
                              key={`${ent.entity_type}-${ent.value}-${idx}`}
                              className="p-2.5 rounded-lg border text-xs flex items-center justify-between gap-2"
                              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                            >
                              <div className="min-w-0">
                                <span className="font-semibold">{ent.entity_type}</span>
                                <div className="truncate font-mono mt-0.5">{ent.value}</div>
                              </div>
                              {ent.page_num && (
                                <span className="shrink-0" style={{ color: 'var(--text-muted)' }}>стр. {ent.page_num}</span>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </section>

                    <section className="space-y-2">
                      <h3 className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>
                        Теги документа ({detail.tags?.length || 0})
                      </h3>
                      {(detail.tags || []).length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Теги не найдены.</p>
                      ) : (
                        <div className="space-y-1.5">
                          {(detail.tags || []).map((t) => (
                            <div
                              key={t.id}
                              className="p-2.5 rounded-lg border text-xs flex flex-wrap items-center justify-between gap-2"
                              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                            >
                              <div className="min-w-0">
                                <span className="font-semibold">{t.label || t.tag_type}</span>
                                <span className="mx-1.5" style={{ color: 'var(--text-muted)' }}>·</span>
                                <span className="font-mono">{t.value}</span>
                              </div>
                              <div className="flex items-center gap-2 shrink-0" style={{ color: 'var(--text-muted)' }}>
                                <span>{t.status}</span>
                                {t.page_num && <span>стр. {t.page_num}</span>}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </section>

                    <section className="space-y-1.5 text-xs" style={{ color: 'var(--text-muted)' }}>
                      <h3 className="font-semibold">Файлы на диске</h3>
                      {detail.archive_path && <div>Архив: <code>{detail.archive_path}</code></div>}
                      {detail.original_path && <div>Оригинал: <code>{detail.original_path}</code></div>}
                      {detail.md_path && <div>Markdown: <code>{detail.md_path}</code></div>}
                    </section>
                  </div>
                )}

                {detailTab === 'links' && (
                  <div className="space-y-5">
                    <section className="space-y-2">
                      <h3 className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>Факты памяти</h3>
                      {(detail.memories || []).length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Связанных фактов пока нет.</p>
                      ) : (
                        detail.memories.map((m) => (
                          <div key={m.id} className="p-3 rounded-lg border text-sm" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                            <div className="flex items-center justify-between text-xs mb-1" style={{ color: 'var(--text-muted)' }}>
                              <span>{m.topic}</span>
                              <span>{m.privacy_level}</span>
                            </div>
                            <p>{m.fact}</p>
                          </div>
                        ))
                      )}
                    </section>

                    <section className="space-y-2">
                      <h3 className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>События и дедлайны</h3>
                      {(detail.events || []).length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Событий нет.</p>
                      ) : (
                        detail.events.map((ev) => (
                          <div key={ev.id} className="p-3 rounded-lg border flex items-center justify-between text-sm" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                            <div>
                              <div className="font-medium">{ev.title}</div>
                              {ev.notes && <div className="text-xs mt-0.5" style={{ color: 'var(--text-muted)' }}>{ev.notes}</div>}
                            </div>
                            <span className="inline-flex items-center gap-1 text-xs font-medium" style={{ color: 'var(--accent)' }}>
                              <Calendar className="w-3.5 h-3.5" />
                              {ev.event_date}
                            </span>
                          </div>
                        ))
                      )}
                    </section>

                    <section className="space-y-2">
                      <h3 className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>Связанные документы</h3>
                      {(detail.relations || []).length === 0 ? (
                        <p className="text-xs" style={{ color: 'var(--text-muted)' }}>Связей не найдено.</p>
                      ) : (
                        detail.relations.map((rel, idx) => {
                          const targetId = rel.doc_id || rel.related_doc_id || '';
                          return (
                            <button
                              key={`${targetId}-${idx}`}
                              onClick={() => targetId && onSelectDoc(targetId)}
                              className="w-full text-left p-3 rounded-lg border flex items-center justify-between text-sm cursor-pointer"
                              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                            >
                              <span className="font-medium truncate">{rel.filename}</span>
                              <span className="text-xs shrink-0 ml-2" style={{ color: 'var(--text-muted)' }}>
                                {rel.relation_type}{rel.shared_value ? `: ${rel.shared_value}` : ''}
                              </span>
                            </button>
                          );
                        })
                      )}
                    </section>
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
