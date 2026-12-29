import { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  Calendar,
  Check,
  CheckCircle2,
  CheckSquare,
  ChevronLeft,
  ChevronRight,
  Download,
  ExternalLink,
  Eye,
  FileSearch,
  FolderOpen,
  GitCompare,
  Layers,
  Loader2,
  Lock,
  MoreHorizontal,
  Network,
  Pencil,
  RefreshCw,
  RotateCw,
  Scissors,
  Search,
  ShieldAlert,
  Sparkles,
  Table2,
  Tag,
  Trash2,
  Unlock,
  X,
  ZoomIn,
  ZoomOut,
} from 'lucide-react';
import { apiDownloadFile, apiGet, apiPost, getActiveLocaleHeader } from '../../api';
import { usePersistedPaneSize } from '../../hooks/usePaneSizes';
import { useI18n } from '../../i18n';
import type { CompareOcrResult, DocDetail, DocInnerTab, NotifyFn, StatusInfo, TagDefinition } from '../../types';
import { parseBbox, type BBox } from '../../utils/bbox';
import { formatBytes, readSessionTokenCookie } from '../../utils/upload';
import { Modal } from '../Modal';
import { ResizableHandle } from '../ResizableHandle';
import { ReviewStatusBadge } from '../ReviewStatusBadge';
import { SafeMarkdown } from '../SafeMarkdown';
import { AUDIO_EXT_SET, AudioPlayerPane } from '../modules/AudioPlayerPane';

export type DetailSubTab = DocInnerTab | 'preview';

const RENDERABLE_PAGE_EXTS = new Set([
  '.pdf',
  '.png',
  '.jpg',
  '.jpeg',
  '.webp',
  '.tif',
  '.tiff',
  '.bmp',
  '.gif',
  '.heic',
  '.heif',
]);

function getFileExt(nameOrPath: string): string {
  const idx = (nameOrPath || '').lastIndexOf('.');
  return idx >= 0 ? nameOrPath.slice(idx).toLowerCase() : '';
}

interface ProtectedPageImageProps {
  src: string;
  alt: string;
  className?: string;
  highlightBbox?: BBox | null;
  onClearHighlight?: () => void;
  onUnavailable?: () => void;
}

function ProtectedPageImage({
  src,
  alt,
  className = '',
  highlightBbox = null,
  onClearHighlight,
  onUnavailable,
}: ProtectedPageImageProps) {
  const { t } = useI18n();
  const [objectUrl, setObjectUrl] = useState<string>('');
  const [loading, setLoading] = useState<boolean>(true);
  const [failed, setFailed] = useState<boolean>(false);
  const onUnavailableRef = useRef(onUnavailable);
  onUnavailableRef.current = onUnavailable;

  useEffect(() => {
    const controller = new AbortController();
    let createdUrl = '';
    setLoading(true);
    setFailed(false);
    setObjectUrl('');

    const headers: Record<string, string> = {
      'Accept-Language': getActiveLocaleHeader(),
    };
    const tok = readSessionTokenCookie();
    if (tok) {
      headers['X-DocVault-Token'] = tok;
    }

    fetch(src, {
      credentials: 'same-origin',
      cache: 'no-cache',
      headers,
      signal: controller.signal,
    })
      .then(async (res) => {
        if (res.status === 423) {
          window.dispatchEvent(new CustomEvent('docvault:locked'));
          throw new Error('Vault locked');
        }
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        const blob = await res.blob();
        if (controller.signal.aborted) return;
        createdUrl = URL.createObjectURL(blob);
        setObjectUrl(createdUrl);
        setLoading(false);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        if (err instanceof DOMException && err.name === 'AbortError') return;
        setFailed(true);
        setLoading(false);
        onUnavailableRef.current?.();
      });

    return () => {
      controller.abort();
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [src]);

  if (loading) {
    return (
      <div className="flex min-h-48 items-center justify-center rounded-lg border p-6 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
        <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
        <span style={{ color: 'var(--text-muted)' }}>{t('loadingDocDetail')}</span>
      </div>
    );
  }

  if (failed || !objectUrl) {
    return null;
  }

  return (
    <div className="relative inline-block max-w-full align-top">
      <img
        src={objectUrl}
        alt={alt}
        className={className}
        onError={() => {
          setFailed(true);
          onUnavailableRef.current?.();
        }}
      />
      {highlightBbox && (
        <div
          className="pointer-events-none absolute rounded-sm border-2"
          style={{
            left: `${highlightBbox[0] * 100}%`,
            top: `${highlightBbox[1] * 100}%`,
            width: `${(highlightBbox[2] - highlightBbox[0]) * 100}%`,
            height: `${(highlightBbox[3] - highlightBbox[1]) * 100}%`,
            borderColor: 'var(--accent)',
            background: 'rgba(37, 99, 235, 0.18)',
          }}
        >
          {onClearHighlight && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onClearHighlight();
              }}
              aria-label={t('clearHighlightAria')}
              title={t('clearHighlightAria')}
              className="pointer-events-auto absolute -top-2.5 -right-2.5 flex h-5 w-5 items-center justify-center rounded-full border shadow-sm"
              style={{ borderColor: 'var(--accent)', background: 'var(--surface)', color: 'var(--accent)' }}
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      )}
    </div>
  );
}

interface Props {
  detail: DocDetail | null;
  loadingDetail: boolean;
  loadingMarkdown: boolean;
  markdownLoaded: boolean;
  status: StatusInfo | null;
  tagDefs: TagDefinition[];
  innerTab: DetailSubTab;
  focusPageNum: number;
  focusBbox?: BBox | null;
  showBackButton?: boolean;
  onBackToList?: () => void;
  onChangeInnerTab: (tab: DetailSubTab) => void;
  onSelectDoc: (docId: string, page?: number, bbox?: BBox | null) => void;
  onShowInGraph?: (docId: string) => void;
  onOpenNative: (docId: string, prefer?: 'archive' | 'original') => Promise<void>;
  onReveal: (docId: string, prefer?: 'archive' | 'original') => Promise<void>;
  onOpenMoveModal: (detail: DocDetail) => void;
  onMarkVerified: (docId: string) => Promise<void>;
  onRequestRecheck: (docId: string) => Promise<void>;
  onUnlockFields?: (docId: string, fields?: string[]) => Promise<void>;
  onCompareDoc?: (docId: string) => void;
  onRequestDelete: (docId: string) => void;
  onSavePageOcr: (docId: string, pageNum: number, markdownText: string, clearVlmFlag: boolean) => Promise<boolean>;
  onReloadDetail: (docId: string) => Promise<void>;
  onRefreshArchive?: () => Promise<void>;
  onEnsureMarkdownLoaded: (docId: string) => void;
  notify: NotifyFn;
}

export function DocumentPreviewPane({
  detail,
  loadingDetail,
  loadingMarkdown,
  markdownLoaded,
  status,
  tagDefs,
  innerTab,
  focusPageNum,
  focusBbox = null,
  showBackButton = false,
  onBackToList,
  onChangeInnerTab,
  onSelectDoc,
  onShowInGraph,
  onOpenNative,
  onReveal,
  onOpenMoveModal,
  onMarkVerified,
  onRequestRecheck,
  onUnlockFields,
  onCompareDoc,
  onRequestDelete,
  onSavePageOcr,
  onReloadDetail,
  onRefreshArchive,
  onEnsureMarkdownLoaded,
  notify,
}: Props) {
  const { t, topicLabel, entityLabel, formatNumber } = useI18n();
  const [pageSearchQ, setPageSearchQ] = useState('');
  const [newTagType, setNewTagType] = useState('doc_number');
  const [newTagVal, setNewTagVal] = useState('');
  const [menuOpen, setMenuOpen] = useState(false);
  const [locksOpen, setLocksOpen] = useState(false);
  const [unlockBusy, setUnlockBusy] = useState(false);
  const [verifyBusy, setVerifyBusy] = useState(false);
  const [recheckBusy, setRecheckBusy] = useState(false);
  const [supersedeBusy, setSupersedeBusy] = useState(false);
  const [tagActionBusy, setTagActionBusy] = useState(false);
  const [relActionBusy, setRelActionBusy] = useState<number | null>(null);
  const [splitModalOpen, setSplitModalOpen] = useState(false);
  const [splitMode, setSplitMode] = useState<'blank' | 'ranges'>('blank');
  const [splitRangesText, setSplitRangesText] = useState('');
  const [splitRangesErr, setSplitRangesErr] = useState('');

  const [previewPageNum, setPreviewPageNum] = useState(1);
  const [previewZoom, setPreviewZoom] = useState<number>(0); // 0 = Fit, 0.5..3.0 = zoom factor
  const [previewDragging, setPreviewDragging] = useState(false);
  const [isXlDesktop, setIsXlDesktop] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1280 : true,
  );
  const previewSplit = usePersistedPaneSize('preview_split_pct', 50, 28, 72);
  const [previewRenderUnavailable, setPreviewRenderUnavailable] = useState(false);
  const previewScrollRef = useRef<HTMLDivElement>(null);
  const activePointersRef = useRef<Map<number, { x: number; y: number }>>(new Map());
  const pinchStartRef = useRef<{ dist: number; zoom: number } | null>(null);
  const panStartRef = useRef<{ x: number; y: number; scrollLeft: number; scrollTop: number; moved: boolean } | null>(null);
  const swipeStartRef = useRef<{ x: number; y: number } | null>(null);
  const [bboxHighlight, setBboxHighlight] = useState<{ page: number; bbox: BBox } | null>(() =>
    focusBbox ? { page: Math.max(1, focusPageNum || 1), bbox: focusBbox } : null,
  );
  const [renderRev, setRenderRev] = useState(0);
  const [scanOpBusy, setScanOpBusy] = useState<'rotate' | 'split' | 'searchable' | null>(null);
  const [compareOcrOpen, setCompareOcrOpen] = useState(false);
  const [compareOcrLoading, setCompareOcrLoading] = useState(false);
  const [compareOcrData, setCompareOcrData] = useState<CompareOcrResult | null>(null);
  const [compareOcrError, setCompareOcrError] = useState('');

  const [editingOcrPage, setEditingOcrPage] = useState<number | null>(null);
  const [ocrDraft, setOcrDraft] = useState('');
  const [ocrDirty, setOcrDirty] = useState(false);
  const [ocrSaving, setOcrSaving] = useState(false);

  const pageRefs = useRef<Record<number, HTMLDivElement | null>>({});
  const menuRef = useRef<HTMLDivElement>(null);
  const locksRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setPageSearchQ('');
    setMenuOpen(false);
    setLocksOpen(false);
    setEditingOcrPage(null);
    setOcrDraft('');
    setOcrDirty(false);
    setPreviewRenderUnavailable(false);
    setCompareOcrOpen(false);
    setCompareOcrData(null);
    setCompareOcrError('');
  }, [detail?.doc_id]);

  useEffect(() => {
    const pg = Math.max(1, focusPageNum || 1);
    setPreviewPageNum(pg);
    setPreviewRenderUnavailable(false);
    setBboxHighlight(focusBbox ? { page: pg, bbox: focusBbox } : null);
  }, [detail?.doc_id, focusPageNum, focusBbox]);

  useEffect(() => {
    setCompareOcrOpen(false);
    setCompareOcrData(null);
    setCompareOcrError('');
  }, [previewPageNum]);

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1280px)');
    const onChange = () => setIsXlDesktop(mq.matches);
    onChange();
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

  useEffect(() => {
    if (!menuOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!menuRef.current?.contains(e.target as Node | null)) {
        setMenuOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMenuOpen(false);
    };
    window.addEventListener('pointerdown', onPointerDown);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown);
      window.removeEventListener('keydown', onKey);
    };
  }, [menuOpen]);

  useEffect(() => {
    if (!locksOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!locksRef.current?.contains(e.target as Node | null)) {
        setLocksOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setLocksOpen(false);
    };
    window.addEventListener('pointerdown', onPointerDown);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('pointerdown', onPointerDown);
      window.removeEventListener('keydown', onKey);
    };
  }, [locksOpen]);

  const totalPages = Math.max(1, detail?.pages?.length || detail?.page_count || 1);
  const clampedPreviewPage = Math.min(totalPages, Math.max(1, previewPageNum));

  // Keyboard shortcuts when Preview tab is active
  useEffect(() => {
    if (innerTab !== 'preview' || !detail) return;
    const onKeyDown = (e: KeyboardEvent) => {
      const el = document.activeElement as HTMLElement | null;
      if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable)) {
        return;
      }
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        setPreviewRenderUnavailable(false);
        setPreviewPageNum((p) => Math.max(1, p - 1));
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        setPreviewRenderUnavailable(false);
        setPreviewPageNum((p) => Math.min(totalPages, p + 1));
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        setPreviewZoom((z) => Math.min(3, Math.round(((z === 0 ? 1 : z) + 0.25) * 100) / 100));
      } else if (e.key === '-') {
        e.preventDefault();
        setPreviewZoom((z) => {
          const next = Math.round(((z === 0 ? 1 : z) - 0.25) * 100) / 100;
          return next <= 0.5 ? 0.5 : next;
        });
      } else if (e.key === '0') {
        e.preventDefault();
        setPreviewZoom(0);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [innerTab, detail, totalPages]);

  useEffect(() => {
    if (!detail || focusPageNum <= 1 || innerTab !== 'markdown') return;
    const el = pageRefs.current[focusPageNum];
    if (el) {
      window.setTimeout(() => el.scrollIntoView({ behavior: 'smooth', block: 'start' }), 120);
    }
  }, [detail?.doc_id, focusPageNum, innerTab, markdownLoaded]);

  useEffect(() => {
    if (!detail || editingOcrPage === null || ocrDirty) return;
    const pageObj = (detail.pages || []).find((p) => p.page_num === editingOcrPage);
    if (pageObj && pageObj.text !== undefined) {
      setOcrDraft(pageObj.text);
    }
  }, [detail, editingOcrPage, ocrDirty, markdownLoaded]);

  function startOcrEdit(pageNum: number, currentText?: string) {
    if (!detail) return;
    setEditingOcrPage(pageNum);
    setOcrDraft(currentText ?? '');
    setOcrDirty(false);
    if (!markdownLoaded) {
      onEnsureMarkdownLoaded(detail.doc_id);
    }
  }

  async function submitOcrEdit(pageNum: number) {
    if (!detail || ocrSaving) return;
    setOcrSaving(true);
    try {
      const ok = await onSavePageOcr(detail.doc_id, pageNum, ocrDraft, true);
      if (ok) {
        setEditingOcrPage(null);
        setOcrDirty(false);
      }
    } finally {
      setOcrSaving(false);
    }
  }

  function jumpToPage(pageNum: number) {
    if (!detail) return;
    setPreviewPageNum(pageNum);
    setBboxHighlight(null);
    onChangeInnerTab('markdown');
    onSelectDoc(detail.doc_id, pageNum, null);
    window.setTimeout(() => {
      const el = pageRefs.current[pageNum];
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 80);
  }

  function jumpToPreviewRegion(pageNum: number, rawBbox: unknown) {
    if (!detail) return;
    const pg = Math.max(1, pageNum || 1);
    const parsed = parseBbox(rawBbox);
    setPreviewRenderUnavailable(false);
    setPreviewPageNum(pg);
    setBboxHighlight(parsed ? { page: pg, bbox: parsed } : null);
    onChangeInnerTab('preview');
    onSelectDoc(detail.doc_id, pg, parsed);
  }

  async function handleRotatePage(pageNum: number) {
    if (!detail || scanOpBusy) return;
    setScanOpBusy('rotate');
    try {
      await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/rotate`, {
        rotations: { [String(pageNum)]: 90 },
      });
      setRenderRev((r) => r + 1);
      setPreviewRenderUnavailable(false);
      notify(t('rotatedOk'), 'ok');
      await onReloadDetail(detail.doc_id);
      if (markdownLoaded) onEnsureMarkdownLoaded(detail.doc_id);
      if (onRefreshArchive) await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanOpBusy(null);
    }
  }

  function parseSplitRanges(raw: string, maxPages: number): Array<[number, number]> | null {
    const parts = raw
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    if (parts.length === 0) return null;
    const out: Array<[number, number]> = [];
    for (const part of parts) {
      const m = part.match(/^(\d+)(?:\s*-\s*(\d+))?$/);
      if (!m) return null;
      const start = Number(m[1]);
      const end = m[2] ? Number(m[2]) : start;
      if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > maxPages) {
        return null;
      }
      out.push([start, end]);
    }
    return out;
  }

  async function handleSplitPdfSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!detail || scanOpBusy) return;
    let payload: { auto_blank_split: boolean; ranges?: Array<[number, number]> };
    if (splitMode === 'ranges') {
      const parsed = parseSplitRanges(splitRangesText, totalPages);
      if (!parsed) {
        setSplitRangesErr(t('splitPdfRangesInvalid', { total: totalPages }));
        return;
      }
      payload = { auto_blank_split: false, ranges: parsed };
    } else {
      payload = { auto_blank_split: true };
    }
    setSplitRangesErr('');
    setScanOpBusy('split');
    try {
      const res = await apiPost<{
        ok?: boolean;
        parts_count?: number;
        results?: unknown[];
        created_doc_ids?: string[];
        parts?: unknown[];
        count?: number;
        split_count?: number;
      }>(`/api/documents/${encodeURIComponent(detail.doc_id)}/split`, payload);
      const count =
        res.parts_count ??
        res.results?.length ??
        res.created_doc_ids?.length ??
        res.parts?.length ??
        res.split_count ??
        res.count ??
        0;
      setSplitModalOpen(false);
      notify(count > 0 ? t('splitPdfOk', { count }) : t('splitPdfNoBlank'), count > 0 ? 'ok' : 'info');
      await onReloadDetail(detail.doc_id);
      if (onRefreshArchive) await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanOpBusy(null);
    }
  }

  async function handleClearSuperseded() {
    if (!detail || supersedeBusy) return;
    setSupersedeBusy(true);
    try {
      await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/supersede`, {
        clear: true,
      });
      notify(t('supersededClearedOk'), 'ok');
      await onReloadDetail(detail.doc_id);
      if (onRefreshArchive) await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setSupersedeBusy(false);
    }
  }

  async function handleMakeSearchable() {
    if (!detail || scanOpBusy) return;
    setScanOpBusy('searchable');
    try {
      await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/make-searchable`, {});
      setRenderRev((r) => r + 1);
      notify(t('makeSearchableOk'), 'ok');
      await onReloadDetail(detail.doc_id);
      if (markdownLoaded) onEnsureMarkdownLoaded(detail.doc_id);
      if (onRefreshArchive) await onRefreshArchive();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setScanOpBusy(null);
    }
  }

  async function handleToggleCompareOcr(pageNum: number) {
    if (!detail) return;
    if (compareOcrOpen) {
      setCompareOcrOpen(false);
      return;
    }
    setCompareOcrOpen(true);
    setCompareOcrLoading(true);
    setCompareOcrError('');
    setCompareOcrData(null);
    try {
      const res = await apiGet<CompareOcrResult>(
        `/api/documents/${encodeURIComponent(detail.doc_id)}/pages/${pageNum}/compare-ocr`,
      );
      setCompareOcrData(res);
    } catch (err) {
      setCompareOcrError(err instanceof Error ? err.message : String(err));
    } finally {
      setCompareOcrLoading(false);
    }
  }

  async function triggerDownload(url: string, filename?: string) {
    try {
      await apiDownloadFile(url, filename);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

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
      label: entityLabel(entityType),
      items: items.map((it) => ({
        value: it.value,
        pages: Array.from(seen.get(`${entityType}::${it.value}`) || []).sort((a, b) => a - b),
      })),
    }));
  }, [detail?.entities, entityLabel]);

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
    return detail.pages.filter((p) => (p.text || '').toLowerCase().includes(q) || String(p.page_num) === q);
  }, [detail?.pages, pageSearchQ]);

  const es = detail?.extraction_stats;
  const textSnippet = useMemo(() => {
    if (!detail) return '';
    const firstNonEmpty = (detail.pages || []).find((p) => (p.text || '').trim().length > 0)?.text || detail.full_markdown || '';
    const cleaned = firstNonEmpty
      .replace(/<!--\s*Page\s+\d+\s*-->/g, '')
      .replace(
        /!\[([^\]]*)\]\((?!https?:\/\/|\/api\/|data:)([^)\s]+?\.(?:png|jpe?g|webp|gif|bmp|svg))\)/gi,
        (_m, alt: string, imgPath: string) =>
          alt?.trim() ? `[${alt.trim()}]` : `[${(imgPath || 'image').split('/').pop() || 'image'}]`,
      )
      .trim();
    return cleaned.length > 560 ? `${cleaned.slice(0, 560)}…` : cleaned;
  }, [detail]);

  const activePreviewPageObj = (detail?.pages || []).find((p) => p.page_num === clampedPreviewPage);
  const docExt = detail ? getFileExt(detail.archive_path || detail.filename) : '';
  const isAudioDoc = Boolean(detail && AUDIO_EXT_SET.has(docExt));
  const audioEnabled = status?.modules?.audio_local !== false;
  const displayTitleClean = (detail?.display_title || '').trim();
  useEffect(() => {
    if (isAudioDoc && audioEnabled && innerTab === 'preview' && detail && !markdownLoaded && !loadingMarkdown) {
      onEnsureMarkdownLoaded(detail.doc_id);
    }
  }, [isAudioDoc, audioEnabled, innerTab, detail, markdownLoaded, loadingMarkdown, onEnsureMarkdownLoaded]);
  const canRenderPage = Boolean(
    detail && (activePreviewPageObj?.screenshot_url || RENDERABLE_PAGE_EXTS.has(docExt)),
  );
  const baseRenderUrl = detail
    ? activePreviewPageObj?.screenshot_url ||
      `/api/documents/${encodeURIComponent(detail.doc_id)}/pages/${clampedPreviewPage}/render`
    : '';
  const activeRenderUrl = baseRenderUrl
    ? renderRev > 0
      ? `${baseRenderUrl}${baseRenderUrl.includes('?') ? '&' : '?'}v=${renderRev}`
      : baseRenderUrl
    : '';
  const vlmPagesList = useMemo(() => {
    if (!detail) return [];
    const fromPages = (detail.pages || []).filter((p) => p.needs_vlm_ocr).map((p) => p.page_num);
    const fromMeta = Array.isArray(detail.needs_vlm_pages) ? detail.needs_vlm_pages : [];
    return Array.from(new Set([...fromPages, ...fromMeta])).sort((a, b) => a - b);
  }, [detail]);

  const nextVlmPage = useMemo(() => {
    if (vlmPagesList.length === 0) return null;
    const higher = vlmPagesList.find((p) => p > clampedPreviewPage);
    return higher ?? vlmPagesList[0];
  }, [vlmPagesList, clampedPreviewPage]);

  const activeHighlightBbox =
    bboxHighlight && bboxHighlight.page === clampedPreviewPage ? bboxHighlight.bbox : null;
  const injectionRisk = (detail?.prompt_injection_risk || '').toLowerCase();
  const showInjectionWarn = injectionRisk === 'medium' || injectionRisk === 'high';

  return (
    <section
      className="min-w-0 rounded-xl border p-4"
      style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
    >
      {showBackButton && onBackToList && (
        <div className="mb-3 flex items-center justify-between border-b pb-2" style={{ borderColor: 'var(--border)' }}>
          <button
            type="button"
            onClick={onBackToList}
            className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs font-medium"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
          >
            <ChevronLeft className="h-3.5 w-3.5" />
            {t('backToList')}
          </button>
        </div>
      )}

      {loadingDetail && !detail && (
        <div className="py-10 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
          {t('loadingDocDetail')}
        </div>
      )}

      {!loadingDetail && !detail && (
        <div className="py-12 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
          {t('selectDocEmptyHint')}
        </div>
      )}

      {detail && (
        <div className="space-y-4">
          <div className="space-y-3 border-b pb-4" style={{ borderColor: 'var(--border)' }}>
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div className="min-w-0 flex-1">
                <h1
                  onDoubleClick={() => void onOpenNative(detail.doc_id, 'archive')}
                  className="cursor-pointer break-words text-base font-semibold hover:underline"
                  title={t('docHeadlineTitle')}
                >
                  {displayTitleClean || detail.filename}
                </h1>
                {displayTitleClean && displayTitleClean !== detail.filename && (
                  <div className="mt-0.5 break-all font-mono text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {detail.filename}
                  </div>
                )}
                {detail.original_filename && detail.original_filename !== detail.filename && (
                  <div className="mt-0.5 break-words text-xs" style={{ color: 'var(--text-muted)' }}>
                    {t('origFileLine')} <strong style={{ color: 'var(--text)' }}>{detail.original_filename}</strong>
                  </div>
                )}
                <div className="mt-1 flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
                  <span className="font-medium" style={{ color: 'var(--text)' }}>{topicLabel(detail.topic)}</span>
                  {detail.doc_date && <span>· {t('dateLabel')} {detail.doc_date}</span>}
                  <span>· {t('pagesShort', { count: detail.page_count })}</span>
                  <span>· {t('tablesShort', { count: detail.table_count })}</span>
                  {es && es.file_size_bytes > 0 && <span>· {formatBytes(es.file_size_bytes)}</span>}
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <ReviewStatusBadge
                  analysisStatus={detail.analysis_status}
                  qualityTier={detail.quality_tier}
                />
                {showInjectionWarn && (
                  <span
                    role="alert"
                    className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-semibold"
                    style={{
                      background: injectionRisk === 'high' ? 'var(--danger-bg)' : 'var(--warn-bg)',
                      color: injectionRisk === 'high' ? 'var(--danger)' : 'var(--warn)',
                    }}
                  >
                    <ShieldAlert className="h-3 w-3" />
                    {t('promptInjectionWarn', { level: injectionRisk })}
                  </span>
                )}
                {detail.locked_fields && detail.locked_fields.length > 0 && (
                  <div ref={locksRef} className="relative">
                    <button
                      type="button"
                      aria-expanded={locksOpen}
                      aria-haspopup="dialog"
                      onClick={() => setLocksOpen((v) => !v)}
                      className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-medium transition-colors"
                      style={{
                        borderColor: locksOpen ? 'var(--accent)' : 'var(--border)',
                        background: locksOpen ? 'var(--accent-soft)' : 'var(--surface-alt)',
                        color: locksOpen ? 'var(--accent)' : 'var(--text-muted)',
                      }}
                      title={t('lockedBadgeTitle', { fields: detail.locked_fields.join(', ') })}
                    >
                      <Lock className="h-3 w-3" />
                      {t('lockedBadge', { count: detail.locked_fields.length })}
                    </button>
                    {locksOpen && (
                      <div
                        className="absolute right-0 z-30 mt-1 w-60 rounded-xl border p-2.5 text-xs shadow-xl"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <div className="mb-1.5 text-[11px] font-semibold" style={{ color: 'var(--text)' }}>
                          {t('lockedFieldsSectionLabel')}
                        </div>
                        <div className="space-y-1">
                          {detail.locked_fields.map((field) => (
                            <div
                              key={field}
                              className="flex items-center justify-between gap-2 rounded border px-2 py-1"
                              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                            >
                              <code className="text-[11px]">{field}</code>
                              {onUnlockFields && (
                                <button
                                  type="button"
                                  disabled={unlockBusy}
                                  onClick={async () => {
                                    setUnlockBusy(true);
                                    try {
                                      await onUnlockFields(detail.doc_id, [field]);
                                      if ((detail.locked_fields?.length ?? 0) <= 1) setLocksOpen(false);
                                    } finally {
                                      setUnlockBusy(false);
                                    }
                                  }}
                                  className="inline-flex items-center gap-0.5 text-[11px] font-medium underline disabled:opacity-40"
                                  style={{ color: 'var(--accent)' }}
                                >
                                  <Unlock className="h-3 w-3" />
                                  {t('unlockFieldBtn')}
                                </button>
                              )}
                            </div>
                          ))}
                        </div>
                        {onUnlockFields && detail.locked_fields.length > 1 && (
                          <button
                            type="button"
                            disabled={unlockBusy}
                            onClick={async () => {
                              setUnlockBusy(true);
                              try {
                                await onUnlockFields(detail.doc_id, detail.locked_fields);
                                setLocksOpen(false);
                              } finally {
                                setUnlockBusy(false);
                              }
                            }}
                            className="mt-2 inline-flex w-full items-center justify-center gap-1 rounded-lg border px-2 py-1 text-[11px] font-medium disabled:opacity-40"
                            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                          >
                            <Unlock className="h-3 w-3" />
                            {t('unlockAllFieldsBtn')}
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <button
                type="button"
                onClick={() => void onOpenNative(detail.doc_id, 'archive')}
                className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 font-medium text-white"
                style={{ background: 'var(--accent-solid)' }}
                title={t('openOnPcBtnTitle')}
              >
                <ExternalLink className="h-3.5 w-3.5" />
                {t('openOnPcBtn')}
              </button>

              {detail.analysis_status !== 'verified_agent' && (
                <button
                  type="button"
                  disabled={verifyBusy}
                  onClick={async () => {
                    setVerifyBusy(true);
                    try {
                      await onMarkVerified(detail.doc_id);
                    } finally {
                      setVerifyBusy(false);
                    }
                  }}
                  className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-50"
                  style={{ borderColor: 'var(--ok)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                >
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  {t('markVerified')}
                </button>
              )}

              <button
                type="button"
                disabled={recheckBusy}
                onClick={async () => {
                  const isVerified = detail.analysis_status === 'verified_agent';
                  if (isVerified) {
                    setRecheckBusy(true);
                    try {
                      await onRequestRecheck(detail.doc_id);
                    } finally {
                      setRecheckBusy(false);
                    }
                  }
                  const prompt = t('aiReviewSinglePromptTemplate', {
                    name: detail.filename,
                    docId: detail.doc_id,
                  });
                  try {
                    await navigator.clipboard.writeText(prompt);
                    notify(t('aiReviewPromptCopiedOk'), 'ok');
                  } catch (err) {
                    notify(err instanceof Error ? err.message : String(err), 'err');
                  }
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-50"
                style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                title={t('aiReviewCopyQueueTitle')}
              >
                <Sparkles className="h-3.5 w-3.5" />
                {detail.analysis_status === 'verified_agent' ? t('aiReviewRecheckCopyBtn') : t('aiReviewCopyDocBtn')}
              </button>

              <button
                type="button"
                onClick={() => onOpenMoveModal(detail)}
                className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                style={{ borderColor: 'var(--border)' }}
              >
                <Pencil className="h-3.5 w-3.5" />
                {t('folderSummaryBtn')}
              </button>

              {onCompareDoc && (
                <button
                  type="button"
                  onClick={() => onCompareDoc(detail.doc_id)}
                  className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                  title={t('compareModalTitle')}
                >
                  <GitCompare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                  {t('compareVersionsBtn')}
                </button>
              )}

              {onShowInGraph && (
                <button
                  type="button"
                  onClick={() => onShowInGraph(detail.doc_id)}
                  className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--accent)' }}
                  title={t('showInGraphBtn')}
                >
                  <Network className="h-3.5 w-3.5" />
                  {t('showInGraphBtn')}
                </button>
              )}

              <div ref={menuRef} className="relative">
                <button
                  type="button"
                  aria-haspopup="menu"
                  aria-expanded={menuOpen}
                  onClick={() => setMenuOpen((v) => !v)}
                  className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                  style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                >
                  <MoreHorizontal className="h-3.5 w-3.5" />
                  {t('moreActions')}
                </button>

                {menuOpen && (
                  <div
                    role="menu"
                    className="absolute right-0 z-30 mt-1 w-52 rounded-xl border p-1 shadow-xl"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    {es?.original_file_exists && (
                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setMenuOpen(false);
                          void onOpenNative(detail.doc_id, 'original');
                        }}
                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                      >
                        <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        {t('openOriginalOnPcBtn')}
                      </button>
                    )}

                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        void onReveal(detail.doc_id, 'archive');
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                    >
                      <FolderOpen className="h-3.5 w-3.5" />
                      {t('showInFolderTitle')}
                    </button>

                    {detail.can_preview_in_browser && (
                      <a
                        role="menuitem"
                        href={`/api/documents/${encodeURIComponent(detail.doc_id)}/original?inline=1`}
                        target="_blank"
                        rel="noopener noreferrer"
                        onClick={() => setMenuOpen(false)}
                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                      >
                        <Eye className="h-3.5 w-3.5" />
                        {t('inBrowserBtn')}
                      </a>
                    )}

                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        void triggerDownload(
                          `/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=original`,
                          detail.original_filename || detail.filename,
                        );
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                    >
                      <Download className="h-3.5 w-3.5" />
                      {t('downloadOriginalBtn')}
                    </button>

                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        const base = (detail.original_filename || detail.filename || detail.doc_id).replace(/\.[^.]+$/, '');
                        void triggerDownload(
                          `/api/documents/${encodeURIComponent(detail.doc_id)}/download?kind=markdown`,
                          `${base}.md`,
                        );
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                    >
                      <Download className="h-3.5 w-3.5" />
                      {t('downloadMdBtn')}
                    </button>

                    <button
                      type="button"
                      role="menuitem"
                      disabled={recheckBusy}
                      onClick={async () => {
                        setMenuOpen(false);
                        setRecheckBusy(true);
                        try {
                          await onRequestRecheck(detail.doc_id);
                        } finally {
                          setRecheckBusy(false);
                        }
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5 disabled:opacity-40"
                    >
                      <RefreshCw className="h-3.5 w-3.5" />
                      {t('recheckAiBtn')}
                    </button>

                    <div className="my-1 border-t" style={{ borderColor: 'var(--border)' }} />

                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setMenuOpen(false);
                        onRequestDelete(detail.doc_id);
                      }}
                      className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs hover:bg-black/5"
                      style={{ color: 'var(--danger)' }}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      {t('bulkDeleteBtn')}
                    </button>
                  </div>
                )}
              </div>
            </div>

            {(!detail.is_active || Boolean(detail.superseded_by)) && (
              <div
                role="status"
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs"
                style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}
              >
                <div className="flex items-center gap-1.5 font-medium">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  <span>{t('supersededBannerText')}</span>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {detail.superseded_by && (
                    <button
                      type="button"
                      onClick={() => onSelectDoc(detail.superseded_by!, 1, null)}
                      className="rounded-md px-2.5 py-1 text-[11px] font-medium text-white"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      {t('openNewerVersionBtn')}
                    </button>
                  )}
                  <button
                    type="button"
                    disabled={supersedeBusy}
                    onClick={() => void handleClearSuperseded()}
                    className="rounded-md border px-2.5 py-1 text-[11px] font-medium disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                  >
                    {t('restoreActiveVersionBtn')}
                  </button>
                </div>
              </div>
            )}

            {detail.summary && (
              <p className="rounded-lg border p-2.5 text-xs leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                {detail.summary}
              </p>
            )}

            {detail.last_ai_diff && (() => {
              const diff = detail.last_ai_diff;
              const cf = new Set(diff.changed_fields || []);
              const rows: Array<{ label: string; before: string; after: string }> = [];
              if (cf.has('topic') || (diff.prev_topic && diff.prev_topic !== diff.topic)) {
                rows.push({
                  label: t('aiDiffFieldFolder'),
                  before: diff.prev_topic ? topicLabel(diff.prev_topic) : '—',
                  after: diff.topic ? topicLabel(diff.topic) : '—',
                });
              }
              if (cf.has('filename') || (diff.prev_filename && diff.prev_filename !== diff.filename)) {
                rows.push({
                  label: t('aiDiffFieldFilename'),
                  before: diff.prev_filename || '—',
                  after: diff.filename || '—',
                });
              }
              if (cf.has('doc_date') || (diff.prev_doc_date !== diff.doc_date && (diff.prev_doc_date || diff.doc_date))) {
                rows.push({
                  label: t('aiDiffFieldDate'),
                  before: diff.prev_doc_date || '—',
                  after: diff.doc_date || '—',
                });
              }
              if (cf.has('summary') || (diff.prev_summary !== diff.summary && diff.summary)) {
                rows.push({
                  label: t('aiDiffFieldSummary'),
                  before: diff.prev_summary ? `${diff.prev_summary.slice(0, 90)}${diff.prev_summary.length > 90 ? '…' : ''}` : '—',
                  after: diff.summary ? `${diff.summary.slice(0, 120)}${diff.summary.length > 120 ? '…' : ''}` : '—',
                });
              }
              if (cf.has('analysis_status') && diff.prev_analysis_status !== diff.analysis_status) {
                rows.push({
                  label: t('aiDiffFieldStatus'),
                  before: diff.prev_analysis_status || 'raw',
                  after: diff.analysis_status || 'verified_agent',
                });
              }
              return (
                <div
                  className="rounded-lg border p-2.5 text-[11px]"
                  style={{ borderColor: 'var(--ok)', background: 'var(--ok-bg)' }}
                >
                  <div className="mb-1 flex flex-wrap items-center justify-between gap-2 font-semibold" style={{ color: 'var(--ok)' }}>
                    <span className="inline-flex items-center gap-1.5">
                      <Sparkles className="h-3.5 w-3.5" />
                      {t('aiDiffCardTitle')}
                    </span>
                    <span className="font-mono text-[10px] font-normal" style={{ color: 'var(--text-muted)' }}>
                      {diff.actor} · {(diff.checked_at || '').slice(0, 16).replace('T', ' ')}
                    </span>
                  </div>
                  {rows.length === 0 ? (
                    <div style={{ color: 'var(--text-muted)' }}>{t('aiDiffNoMetaChanges')}</div>
                  ) : (
                    <div className="space-y-1">
                      {rows.map((r) => (
                        <div key={r.label} className="flex flex-wrap items-baseline gap-1.5 leading-snug">
                          <span className="font-semibold" style={{ color: 'var(--text)' }}>{r.label}:</span>
                          <span className="line-through opacity-75" style={{ color: 'var(--text-muted)' }}>{r.before}</span>
                          <span style={{ color: 'var(--ok)' }}>→</span>
                          <span className="font-medium" style={{ color: 'var(--text)' }}>{r.after}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              );
            })()}
          </div>

          <div className="flex flex-wrap gap-1 border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
            {([
              ['overview', t('subtabOverview')],
              ['preview', t('previewTab')],
              ['markdown', `${t('markdownTab')} (${detail.pages.length})`],
              ['tables', t('subtabTables', { count: detail.tables.length })],
              ['tags', t('subtabTags', { count: detail.tags.length + detail.entities.length })],
              ['links', t('subtabLinks', { count: detail.relations.length })],
            ] as Array<[DetailSubTab, string]>).map(([id, label]) => (
              <button
                key={id}
                type="button"
                onClick={() => onChangeInnerTab(id)}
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

          {innerTab === 'overview' && (
            <div className="space-y-4 text-xs">
              <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 lg:grid-cols-6">
                <button
                  type="button"
                  onClick={() => onChangeInnerTab('markdown')}
                  className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiParsed')}</div>
                  <div className="mt-0.5 text-sm font-bold">{t('pagesShort', { count: detail.page_count })}</div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('kpiWordsCount', { count: formatNumber(es?.words_count ?? 0) })}
                  </div>
                </button>

                <div
                  className="rounded-lg border p-2.5 text-left"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiSearchIndex')}</div>
                  <div className="mt-0.5 text-sm font-bold">
                    {t('kpiChunksCount', { count: es?.chunks_count ?? detail.analysis_stages?.indexed_chunks ?? 0 })}
                  </div>
                  <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('kpiCharsCount', { count: formatNumber(es?.chars_count ?? 0) })}
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => onChangeInnerTab('tables')}
                  className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiTables')}</div>
                  <div className="mt-0.5 text-sm font-bold">{detail.tables.length}</div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>CSV + Markdown</div>
                </button>

                <button
                  type="button"
                  onClick={() => onChangeInnerTab('tags')}
                  className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiEntitiesTags')}</div>
                  <div className="mt-0.5 text-sm font-bold">{detail.tags.length + detail.entities.length}</div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('kpiTagsEntitiesSub', { tags: detail.tags.length, entities: detail.entities.length })}
                  </div>
                </button>

                <button
                  type="button"
                  onClick={() => onChangeInnerTab('links')}
                  className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiGraphLinks')}</div>
                  <div className="mt-0.5 text-sm font-bold">{detail.relations.length}</div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {detail.proposed_relations_count ? t('kpiProposedSuffix', { count: detail.proposed_relations_count }) : t('kpiActiveLinks')}
                  </div>
                </button>

                <button
                  type="button"
                  onClick={() => onChangeInnerTab('links')}
                  className="rounded-lg border p-2.5 text-left transition-colors hover:border-blue-500"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('kpiMemoryTasks')}</div>
                  <div className="mt-0.5 text-sm font-bold">
                    {(detail.memories?.length || 0) + (detail.events?.length || 0) + (detail.todos?.length || 0)}
                  </div>
                  <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    {t('kpiMemoryTasksSub', {
                      mem: detail.memories?.length || 0,
                      todo: detail.todos?.length || 0,
                      ev: detail.events?.length || 0,
                    })}
                  </div>
                </button>
              </div>

              {detail.quality_warning && (
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                  <strong>{t('parsingWarningLabel')}</strong> {detail.quality_warning}
                </div>
              )}

              {detail.recheck_requested && (
                <div className="rounded-lg border p-2.5" style={{ borderColor: 'var(--danger)', background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                  <strong>{t('recheckBannerLabel')}</strong> {detail.recheck_reason || t('recheckManualDefault')}
                </div>
              )}

              <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                <div className="mb-2 flex items-center gap-1.5 font-semibold">
                  <FileSearch className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                  {t('passportHeader')}
                </div>
                <dl className="grid gap-x-4 gap-y-1.5 sm:grid-cols-2">
                  <div>
                    <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportTypeDate')}</dt>
                    <dd className="font-medium">
                      {detail.doc_type || 'document'} · {detail.doc_date || t('dateUnknown')}{' '}
                      {detail.doc_date_source && (
                        <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          ({detail.doc_date_source === 'content' ? t('passportDateFromText') : t('passportDateFromFile')})
                        </span>
                      )}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportOcrVlm')}</dt>
                    <dd className="flex flex-wrap items-center gap-2 font-medium">
                      <span>
                        {es?.ocr_backend || status?.ocr_backend || 'ocria-nano'} ·{' '}
                        {detail.needs_vlm_pages_count > 0
                          ? t('passportVlmCount', { count: detail.needs_vlm_pages_count })
                          : t('passportTextComplete')}
                      </span>
                      {nextVlmPage !== null && (
                        <button
                          type="button"
                          onClick={() => jumpToPreviewRegion(nextVlmPage, null)}
                          className="rounded border px-1.5 py-0.5 text-[10px] font-medium"
                          style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}
                        >
                          {t('nextVlmPageBtn', { page: nextVlmPage })}
                        </button>
                      )}
                    </dd>
                  </div>
                  {detail.sender && (
                    <div>
                      <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportSender')}</dt>
                      <dd className="break-words font-medium">{detail.sender}</dd>
                    </div>
                  )}
                  {detail.recipient && (
                    <div>
                      <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportRecipient')}</dt>
                      <dd className="break-words font-medium">{detail.recipient}</dd>
                    </div>
                  )}
                  {detail.subject && (
                    <div className="sm:col-span-2">
                      <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportSubject')}</dt>
                      <dd className="break-words font-medium">{detail.subject}</dd>
                    </div>
                  )}
                  <div>
                    <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportArchiveFile')}</dt>
                    <dd className="break-all font-mono text-[11px]">{detail.archive_path || '—'}</dd>
                  </div>
                  <div>
                    <dt className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('passportOriginalId')}</dt>
                    <dd className="break-all font-mono text-[11px]">
                      {detail.original_path || detail.original_filename || '—'} · id:{detail.doc_id.slice(0, 12)}
                    </dd>
                  </div>
                </dl>
              </div>

              {detail.outline && detail.outline.length > 0 && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center gap-1.5 font-semibold">
                    <BookOpen className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                    {t('outlineHeader', { count: detail.outline.length })}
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
                          {t('pagePrefix', { num: h.page })}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {detail.sections && detail.sections.length > 0 && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center gap-1.5 font-semibold">
                    <Layers className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                    {t('sectionsHeader', { count: detail.sections.length })}
                  </div>
                  <div className="flex max-h-44 flex-col gap-1 overflow-auto">
                    {detail.sections.slice(0, 40).map((sec, i) => {
                      const pg = sec.page_num || sec.start_page || 1;
                      const label = sec.title || sec.heading || sec.section_path || `#${i + 1}`;
                      return (
                        <button
                          key={sec.id ?? sec.section_id ?? i}
                          type="button"
                          onClick={() => jumpToPreviewRegion(pg, sec.bbox)}
                          className="flex items-center justify-between gap-2 rounded px-2 py-1 text-left hover:bg-black/5"
                          style={{ paddingLeft: `${8 + Math.max(0, (sec.level || 1) - 1) * 12}px` }}
                        >
                          <span className="truncate font-medium">{label}</span>
                          <span className="shrink-0 rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--surface-alt)', color: 'var(--accent)' }}>
                            {t('pagePrefix', { num: pg })}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {detail.exhibits && detail.exhibits.length > 0 && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center gap-1.5 font-semibold">
                    <Eye className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                    {t('exhibitsHeader', { count: detail.exhibits.length })}
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {detail.exhibits.slice(0, 32).map((ex, i) => {
                      const pg = ex.page_num || 1;
                      const label = ex.label || ex.title || ex.kind || `#${i + 1}`;
                      return (
                        <button
                          key={ex.id ?? ex.exhibit_id ?? i}
                          type="button"
                          onClick={() => jumpToPreviewRegion(pg, ex.bbox)}
                          title={ex.caption || label}
                          className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium hover:underline"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                        >
                          <span className="truncate max-w-44">{label}</span>
                          <span className="text-[10px]" style={{ color: 'var(--accent)' }}>
                            {t('pagePrefix', { num: pg })}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {(groupedTags.length > 0 || groupedEntities.length > 0) && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2.5 flex items-center justify-between">
                    <span className="flex items-center gap-1.5 font-semibold">
                      <Tag className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('extractedTagsEntitiesHeader')}
                    </span>
                    <button
                      type="button"
                      onClick={() => onChangeInnerTab('tags')}
                      className="text-[11px] font-medium underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      {t('viewAllLink', { count: detail.tags.length + detail.entities.length })}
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
                              title={t('tagStatusTooltip', { status: tg.status, page: tg.page_num })}
                            >
                              {tg.value} <span style={{ color: 'var(--text-muted)' }}>· {t('pagePrefix', { num: tg.page_num })}</span>
                            </button>
                          ))}
                          {g.items.length > 8 && (
                            <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {t('moreItemsCount', { count: g.items.length - 8 })}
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
                              title={t('seenOnPagesTooltip', { pages: it.pages.join(', ') })}
                            >
                              {it.value}{' '}
                              <span style={{ color: 'var(--text-muted)' }}>· {t('pagePrefix', { num: it.pages.slice(0, 2).join(',') })}</span>
                            </button>
                          ))}
                          {eg.items.length > 8 && (
                            <span className="px-1 py-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                              {t('moreItemsCount', { count: eg.items.length - 8 })}
                            </span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {detail.tables.length > 0 && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center justify-between">
                    <span className="flex items-center gap-1.5 font-semibold">
                      <Table2 className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('extractedTablesHeader', { count: detail.tables.length })}
                    </span>
                    <button
                      type="button"
                      onClick={() => onChangeInnerTab('tables')}
                      className="text-[11px] font-medium underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      {t('openAllTablesLink')}
                    </button>
                  </div>
                  <div className="grid gap-1.5 sm:grid-cols-2">
                    {detail.tables.slice(0, 8).map((tbl) => (
                      <div
                        key={tbl.id}
                        className="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <button
                          type="button"
                          onClick={() => onChangeInnerTab('tables')}
                          className="truncate text-left font-medium hover:underline"
                        >
                          {t('tableRowLabel', { idx: tbl.table_idx, page: tbl.page_num, rows: tbl.row_count, cols: tbl.col_count })}
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            void triggerDownload(
                              `/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${tbl.table_idx}/csv?page_num=${tbl.page_num}`,
                              `table_${tbl.table_idx}_p${tbl.page_num}.csv`,
                            )
                          }
                          className="shrink-0 rounded border px-1.5 py-0.5 text-[10px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                        >
                          CSV
                        </button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {((detail.memories && detail.memories.length > 0) ||
                (detail.events && detail.events.length > 0) ||
                detail.relations.length > 0) && (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center justify-between">
                    <span className="flex items-center gap-1.5 font-semibold">
                      <Network className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('linksSnapshotHeader')}
                    </span>
                    <button
                      type="button"
                      onClick={() => onChangeInnerTab('links')}
                      className="text-[11px] font-medium underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      {t('detailsArrow')}
                    </button>
                  </div>
                  <div className="space-y-1.5">
                    {detail.memories.slice(0, 3).map((m) => (
                      <div key={m.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                        <span className="font-semibold">{t('memoryPrefix')}</span> {m.fact}
                      </div>
                    ))}
                    {detail.events.slice(0, 3).map((ev) => (
                      <div key={ev.id} className="rounded border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                        <span className="font-semibold">{t('eventPrefix', { date: ev.event_date })}</span> {ev.title}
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

              {textSnippet ? (
                <div className="rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold">{t('textPreviewHeader')}</span>
                    <button
                      type="button"
                      onClick={() => onChangeInnerTab('markdown')}
                      className="text-[11px] font-medium underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      {t('readAllPagesLink', { count: detail.pages.length })}
                    </button>
                  </div>
                  <pre className="whitespace-pre-wrap text-[11px] leading-relaxed" style={{ color: 'var(--text-muted)' }}>
                    {textSnippet}
                  </pre>
                </div>
              ) : (
                detail.pages.length > 0 && (
                  <div className="flex items-center justify-between rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <span className="font-semibold">{t('textPreviewHeader')}</span>
                    <button
                      type="button"
                      onClick={() => onChangeInnerTab('markdown')}
                      className="text-[11px] font-medium underline"
                      style={{ color: 'var(--accent)' }}
                    >
                      {t('readAllPagesLink', { count: detail.pages.length })}
                    </button>
                  </div>
                )
              )}
            </div>
          )}

          {innerTab === 'preview' && (
            <div className="space-y-3 text-xs">
              <div
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    disabled={clampedPreviewPage <= 1}
                    onClick={() => {
                      setPreviewRenderUnavailable(false);
                      setPreviewPageNum((p) => Math.max(1, p - 1));
                    }}
                    className="rounded border p-1 disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                    aria-label={t('pageOptionLabel', { num: Math.max(1, clampedPreviewPage - 1) })}
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                  </button>
                  <select
                    value={clampedPreviewPage}
                    onChange={(e) => {
                      setPreviewRenderUnavailable(false);
                      setPreviewPageNum(Number(e.target.value));
                    }}
                    className="rounded border px-2 py-1 text-xs"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                  >
                    {Array.from({ length: totalPages }, (_, i) => i + 1).map((pNum) => (
                      <option key={pNum} value={pNum}>
                        {t('pageOptionLabel', { num: pNum })}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    disabled={clampedPreviewPage >= totalPages}
                    onClick={() => {
                      setPreviewRenderUnavailable(false);
                      setPreviewPageNum((p) => Math.min(totalPages, p + 1));
                    }}
                    className="rounded border p-1 disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                    aria-label={t('pageOptionLabel', { num: Math.min(totalPages, clampedPreviewPage + 1) })}
                  >
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                  <span className="ml-1 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {clampedPreviewPage} / {totalPages}
                  </span>
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  {activePreviewPageObj?.needs_vlm_ocr && (
                    <span className="rounded px-2 py-0.5 text-[11px] font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                      {t('vlmNeedsReviewBadge')}
                    </span>
                  )}
                  {nextVlmPage !== null && (vlmPagesList.length > 1 || nextVlmPage !== clampedPreviewPage) && (
                    <button
                      type="button"
                      onClick={() => {
                        setPreviewRenderUnavailable(false);
                        setPreviewPageNum(nextVlmPage);
                      }}
                      className="rounded border px-2 py-0.5 text-[11px] font-medium"
                      style={{ borderColor: 'var(--warn)', background: 'var(--warn-bg)', color: 'var(--warn)' }}
                    >
                      {t('nextVlmPageBtn', { page: nextVlmPage })}
                    </button>
                  )}
                  {typeof activePreviewPageObj?.ocr_quality_score === 'number' && activePreviewPageObj.ocr_quality_score >= 0 && (
                    <span
                      className="rounded px-2 py-0.5 text-[11px] font-medium"
                      style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                    >
                      {t('ocrQualityBadge', {
                        score: Math.round(
                          activePreviewPageObj.ocr_quality_score <= 1
                            ? activePreviewPageObj.ocr_quality_score * 100
                            : activePreviewPageObj.ocr_quality_score,
                        ),
                      })}
                    </span>
                  )}
                  {activePreviewPageObj?.ocr_loop_detected && (
                    <span
                      className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold"
                      style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                    >
                      <AlertTriangle className="h-3 w-3" />
                      {t('ocrLoopWarning')}
                    </span>
                  )}
                  {docExt === '.pdf' && (
                    <>
                      <button
                        type="button"
                        disabled={scanOpBusy !== null}
                        onClick={() => void handleRotatePage(clampedPreviewPage)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-50"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <RotateCw className={`h-3 w-3 ${scanOpBusy === 'rotate' ? 'animate-spin' : ''}`} />
                        {t('rotate90Btn')}
                      </button>
                      <button
                        type="button"
                        disabled={scanOpBusy !== null}
                        onClick={() => {
                          setSplitRangesErr('');
                          setSplitModalOpen(true);
                        }}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-50"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <Scissors className="h-3 w-3" />
                        {t('splitPdfBtn')}
                      </button>
                      <button
                        type="button"
                        disabled={scanOpBusy !== null}
                        onClick={() => void handleMakeSearchable()}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium disabled:opacity-50"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <Sparkles className="h-3 w-3" />
                        {t('makeSearchableBtn')}
                      </button>
                      <button
                        type="button"
                        aria-pressed={compareOcrOpen}
                        onClick={() => void handleToggleCompareOcr(clampedPreviewPage)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-1 text-[11px] font-medium"
                        style={{
                          borderColor: compareOcrOpen ? 'var(--accent)' : 'var(--border)',
                          background: compareOcrOpen ? 'var(--accent-soft)' : 'var(--surface)',
                          color: compareOcrOpen ? 'var(--accent)' : 'var(--text)',
                        }}
                      >
                        <GitCompare className="h-3 w-3" />
                        {t('compareOcrBtn')}
                      </button>
                    </>
                  )}
                  <div className="inline-flex items-center gap-0.5 rounded border p-0.5" style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}>
                    <button
                      type="button"
                      onClick={() =>
                        setPreviewZoom((z) => {
                          const base = z === 0 ? 1 : z;
                          return Math.max(0.5, Math.round((base - 0.25) * 100) / 100);
                        })
                      }
                      aria-label={t('zoomOutAria')}
                      title={t('zoomOutAria')}
                      className="rounded p-1 hover:bg-black/10"
                    >
                      <ZoomOut className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => setPreviewZoom(0)}
                      aria-label={t('zoomResetAria')}
                      title={t('zoomResetAria')}
                      className="min-w-11 rounded px-1.5 py-0.5 text-[11px] font-medium hover:bg-black/10"
                      style={{ color: 'var(--text)' }}
                    >
                      {previewZoom === 0 ? 'Fit' : `${Math.round(previewZoom * 100)}%`}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        setPreviewZoom((z) => {
                          const base = z === 0 ? 1 : z;
                          return Math.min(3, Math.round((base + 0.25) * 100) / 100);
                        })
                      }
                      aria-label={t('zoomInAria')}
                      title={t('zoomInAria')}
                      className="rounded p-1 hover:bg-black/10"
                    >
                      <ZoomIn className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={() => startOcrEdit(clampedPreviewPage, activePreviewPageObj?.text)}
                    className="inline-flex items-center gap-1 rounded border px-2.5 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                  >
                    <Pencil className="h-3 w-3" />
                    {t('editPageOcr')}
                  </button>
                  {detail.can_preview_in_browser && (
                    <a
                      href={`/api/documents/${encodeURIComponent(detail.doc_id)}/original?inline=1`}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 rounded border px-2.5 py-1 text-[11px] font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                    >
                      <Eye className="h-3 w-3" />
                      {t('inBrowserBtn')}
                    </a>
                  )}
                </div>
              </div>

              {((detail.sections && detail.sections.length > 0) || (detail.exhibits && detail.exhibits.length > 0)) && (
                <div
                  className="flex flex-wrap items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px]"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  {(detail.sections || []).slice(0, 12).map((sec, i) => {
                    const pg = sec.page_num || sec.start_page || 1;
                    const label = sec.title || sec.heading || sec.section_path || `#${i + 1}`;
                    return (
                      <button
                        key={`sec-${sec.id ?? sec.section_id ?? i}`}
                        type="button"
                        onClick={() => jumpToPreviewRegion(pg, sec.bbox)}
                        className="inline-flex items-center gap-1 rounded px-2 py-0.5 font-medium hover:underline"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text)' }}
                      >
                        <span className="max-w-36 truncate">{label}</span>
                        <span className="text-[10px]" style={{ color: 'var(--accent)' }}>
                          p.{pg}
                        </span>
                      </button>
                    );
                  })}
                  {(detail.exhibits || []).slice(0, 12).map((ex, i) => {
                    const pg = ex.page_num || 1;
                    const label = ex.label || ex.title || ex.kind || `#${i + 1}`;
                    return (
                      <button
                        key={`ex-${ex.id ?? ex.exhibit_id ?? i}`}
                        type="button"
                        onClick={() => jumpToPreviewRegion(pg, ex.bbox)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-0.5 font-medium hover:underline"
                        style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
                      >
                        <span className="max-w-32 truncate">{label}</span>
                        <span className="text-[10px]">p.{pg}</span>
                      </button>
                    );
                  })}
                </div>
              )}

              {compareOcrOpen && (
                <div
                  className="rounded-xl border p-3 text-xs"
                  style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                >
                  <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2 font-semibold">
                      <GitCompare className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      <span>{t('compareOcrBtn')}</span>
                      {compareOcrData && compareOcrData.ocr_quality_score >= 0 && (
                        <>
                          <span
                            className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                            style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                          >
                            {t('ocrQualityBadge', {
                              score: Math.round(
                                compareOcrData.ocr_quality_score <= 1
                                  ? compareOcrData.ocr_quality_score * 100
                                  : compareOcrData.ocr_quality_score,
                              ),
                            })}
                          </span>
                          {compareOcrData.text_source && (
                            <span
                              className="rounded px-1.5 py-0.5 font-mono text-[10px]"
                              style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                            >
                              {compareOcrData.text_source}
                            </span>
                          )}
                          {compareOcrData.ocr_loop_detected && (
                            <span
                              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold"
                              style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                            >
                              <AlertTriangle className="h-3 w-3" />
                              {t('ocrLoopWarning')}
                            </span>
                          )}
                        </>
                      )}
                    </div>
                    <button
                      type="button"
                      onClick={() => setCompareOcrOpen(false)}
                      aria-label={t('closeBtnAria')}
                      className="rounded p-0.5 hover:bg-black/10"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  {compareOcrLoading && (
                    <div className="flex items-center gap-2 py-3" style={{ color: 'var(--text-muted)' }}>
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      <span>{t('loadingDocDetail')}</span>
                    </div>
                  )}
                  {compareOcrError && (
                    <div className="rounded p-2" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                      {compareOcrError}
                    </div>
                  )}
                  {compareOcrData && (
                    <div className="grid gap-3 md:grid-cols-2">
                      <div>
                        <div className="mb-1 text-[10px] font-semibold uppercase" style={{ color: 'var(--text-muted)' }}>
                          {t('compareOcrNative')}
                        </div>
                        <pre
                          className="max-h-56 overflow-auto whitespace-pre-wrap rounded-lg border p-2 font-mono text-[11px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          {compareOcrData.native_text || t('noTextDetected')}
                        </pre>
                      </div>
                      <div>
                        <div className="mb-1 text-[10px] font-semibold uppercase" style={{ color: 'var(--text-muted)' }}>
                          {t('compareOcrExtracted')}
                        </div>
                        <pre
                          className="max-h-56 overflow-auto whitespace-pre-wrap rounded-lg border p-2 font-mono text-[11px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          {compareOcrData.ocr_text || t('noTextDetected')}
                        </pre>
                      </div>
                    </div>
                  )}
                </div>
              )}

              <div className="flex flex-col gap-3 xl:flex-row xl:items-stretch xl:gap-0">
                <div
                  ref={previewScrollRef}
                  onWheel={(e) => {
                    if (!e.ctrlKey && !e.metaKey) return;
                    e.preventDefault();
                    const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
                    setPreviewZoom((z) => {
                      const base = z === 0 ? 1 : z;
                      const next = Math.max(0.5, Math.min(3, Math.round(base * factor * 100) / 100));
                      return next;
                    });
                  }}
                  onDoubleClick={() => {
                    setPreviewZoom((z) => (z === 0 ? 1.75 : 0));
                  }}
                  onPointerDown={(e) => {
                    activePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
                    if (activePointersRef.current.size === 2) {
                      const pts = Array.from(activePointersRef.current.values());
                      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
                      pinchStartRef.current = { dist, zoom: previewZoom === 0 ? 1 : previewZoom };
                      panStartRef.current = null;
                      swipeStartRef.current = null;
                      setPreviewDragging(false);
                      return;
                    }
                    if (previewZoom > 0 && previewScrollRef.current) {
                      e.currentTarget.setPointerCapture(e.pointerId);
                      panStartRef.current = {
                        x: e.clientX,
                        y: e.clientY,
                        scrollLeft: previewScrollRef.current.scrollLeft,
                        scrollTop: previewScrollRef.current.scrollTop,
                        moved: false,
                      };
                      setPreviewDragging(true);
                    } else if (previewZoom === 0 && e.pointerType === 'touch') {
                      swipeStartRef.current = { x: e.clientX, y: e.clientY };
                    }
                  }}
                  onPointerMove={(e) => {
                    if (activePointersRef.current.has(e.pointerId)) {
                      activePointersRef.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
                    }
                    if (activePointersRef.current.size === 2 && pinchStartRef.current) {
                      const pts = Array.from(activePointersRef.current.values());
                      const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y);
                      if (pinchStartRef.current.dist > 10) {
                        const nextZoom = Math.max(
                          0.5,
                          Math.min(3, Math.round(pinchStartRef.current.zoom * (dist / pinchStartRef.current.dist) * 100) / 100),
                        );
                        setPreviewZoom(nextZoom);
                      }
                      return;
                    }
                    if (panStartRef.current && previewScrollRef.current) {
                      const dx = e.clientX - panStartRef.current.x;
                      const dy = e.clientY - panStartRef.current.y;
                      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) panStartRef.current.moved = true;
                      previewScrollRef.current.scrollLeft = panStartRef.current.scrollLeft - dx;
                      previewScrollRef.current.scrollTop = panStartRef.current.scrollTop - dy;
                    }
                  }}
                  onPointerUp={(e) => {
                    activePointersRef.current.delete(e.pointerId);
                    if (activePointersRef.current.size < 2) {
                      pinchStartRef.current = null;
                    }
                    if (panStartRef.current) {
                      try {
                        e.currentTarget.releasePointerCapture(e.pointerId);
                      } catch {
                        // Already released
                      }
                      panStartRef.current = null;
                      setPreviewDragging(false);
                    }
                    if (swipeStartRef.current && previewZoom === 0) {
                      const dx = e.clientX - swipeStartRef.current.x;
                      const dy = e.clientY - swipeStartRef.current.y;
                      if (Math.abs(dx) > 64 && Math.abs(dx) > Math.abs(dy) * 1.4) {
                        setPreviewRenderUnavailable(false);
                        if (dx < 0) setPreviewPageNum((p) => Math.min(totalPages, p + 1));
                        else setPreviewPageNum((p) => Math.max(1, p - 1));
                      }
                      swipeStartRef.current = null;
                    }
                  }}
                  onPointerCancel={(e) => {
                    activePointersRef.current.delete(e.pointerId);
                    pinchStartRef.current = null;
                    panStartRef.current = null;
                    swipeStartRef.current = null;
                    setPreviewDragging(false);
                  }}
                  className={`min-w-0 overflow-auto rounded-xl border p-2 select-none ${
                    previewZoom > 0 ? (previewDragging ? 'cursor-grabbing' : 'cursor-grab') : ''
                  }`}
                  style={{
                    borderColor: 'var(--border)',
                    background: 'var(--bg)',
                    width: isXlDesktop ? `${previewSplit.size}%` : '100%',
                    touchAction: previewZoom > 0 ? 'none' : 'pan-y',
                  }}
                >
                  {isAudioDoc && audioEnabled ? (
                    <AudioPlayerPane
                      docId={detail.doc_id}
                      filename={detail.filename}
                      markdown={detail.full_markdown || ''}
                    />
                  ) : canRenderPage && !previewRenderUnavailable ? (
                    <div className={previewZoom > 0 ? 'inline-block min-w-full' : 'flex justify-center'}>
                      <div
                        style={
                          previewZoom > 0
                            ? { width: `${Math.round(previewZoom * 100)}%`, maxWidth: 'none' }
                            : undefined
                        }
                      >
                        <ProtectedPageImage
                          src={activeRenderUrl}
                          alt={t('pageCardHeader', { num: clampedPreviewPage })}
                          highlightBbox={activeHighlightBbox}
                          onClearHighlight={() => setBboxHighlight(null)}
                          onUnavailable={() => setPreviewRenderUnavailable(true)}
                          className={
                            previewZoom > 0
                              ? 'block h-auto w-full max-w-none bg-white pointer-events-none'
                              : 'block max-h-[640px] w-auto max-w-full bg-white pointer-events-none'
                          }
                        />
                      </div>
                    </div>
                  ) : (
                    <div className="flex min-h-56 flex-col items-center justify-center gap-2 p-6 text-center" style={{ color: 'var(--text-muted)' }}>
                      <p>{t('previewUnavailableHint')}</p>
                      <button
                        type="button"
                        onClick={() => void onOpenNative(detail.doc_id, 'archive')}
                        className="inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium text-white"
                        style={{ background: 'var(--accent-solid)' }}
                      >
                        <ExternalLink className="h-3.5 w-3.5" />
                        {t('openOnPcBtn')}
                      </button>
                    </div>
                  )}
                </div>

                {isXlDesktop && (
                  <ResizableHandle
                    orientation="vertical"
                    unit="percent"
                    value={previewSplit.size}
                    min={28}
                    max={72}
                    step={4}
                    onChange={previewSplit.setSize}
                    onReset={previewSplit.reset}
                    ariaLabel={t('resizePreviewSplitAria')}
                  />
                )}

                <div className="min-w-0 flex-1 rounded-xl border p-3.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center justify-between border-b pb-2" style={{ borderColor: 'var(--border)' }}>
                    <span className="font-semibold">{t('pageCardHeader', { num: clampedPreviewPage })}</span>
                    {editingOcrPage !== clampedPreviewPage && (
                      <button
                        type="button"
                        onClick={() => startOcrEdit(clampedPreviewPage, activePreviewPageObj?.text)}
                        className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px]"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                      >
                        <Pencil className="h-3 w-3" />
                        {t('editPageOcr')}
                      </button>
                    )}
                  </div>

                  {editingOcrPage === clampedPreviewPage ? (
                    <div className="space-y-2">
                      {loadingMarkdown && !markdownLoaded && !ocrDirty && (
                        <div className="flex items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          {t('loadingDocDetail')}
                        </div>
                      )}
                      <textarea
                        rows={16}
                        value={ocrDraft}
                        onChange={(e) => {
                          setOcrDraft(e.target.value);
                          setOcrDirty(true);
                        }}
                        className="w-full rounded-lg border p-2.5 font-mono text-xs outline-none"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                      />
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          disabled={ocrSaving}
                          onClick={() => {
                            setEditingOcrPage(null);
                            setOcrDirty(false);
                          }}
                          className="rounded-lg border px-3 py-1.5 text-xs"
                          style={{ borderColor: 'var(--border)' }}
                        >
                          {t('cancelBtn')}
                        </button>
                        <button
                          type="button"
                          disabled={ocrSaving}
                          onClick={() => void submitOcrEdit(clampedPreviewPage)}
                          className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-medium text-white disabled:opacity-50"
                          style={{ background: 'var(--accent-solid)' }}
                        >
                          {ocrSaving && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                          {t('savePageOcr')}
                        </button>
                      </div>
                    </div>
                  ) : markdownLoaded ? (
                    <div className="doc-prose max-h-[600px] overflow-auto">
                      <SafeMarkdown text={activePreviewPageObj?.text || t('noTextDetected')} />
                    </div>
                  ) : (
                    <button
                      type="button"
                      onClick={() => onEnsureMarkdownLoaded(detail.doc_id)}
                      className="rounded-lg border px-3 py-2 text-xs font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                    >
                      {t('readAllPagesLink', { count: totalPages })}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          {innerTab === 'markdown' && (
            <div className="space-y-4">
              {loadingMarkdown && !markdownLoaded && (
                <div className="flex items-center justify-center rounded-lg border p-4 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text-muted)' }}>
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" style={{ color: 'var(--accent)' }} />
                  {t('loadingDocDetail')}
                </div>
              )}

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
                      placeholder={t('pageSearchPlaceholder', { count: detail.pages.length })}
                      className="w-full rounded-md border py-1 pr-7 pl-8 text-xs outline-none"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                    />
                    {pageSearchQ && (
                      <button
                        type="button"
                        onClick={() => setPageSearchQ('')}
                        aria-label={t('docPickerClearAria')}
                        className="absolute top-1.5 right-2 rounded p-0.5 hover:bg-black/10"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span style={{ color: 'var(--text-muted)' }}>{t('jumpToPageLabel')}</span>
                    <select
                      value={focusPageNum}
                      onChange={(e) => jumpToPage(Number(e.target.value))}
                      className="rounded border px-2 py-1 text-xs"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                    >
                      {detail.pages.map((p) => (
                        <option key={p.page_num} value={p.page_num}>
                          {t('pageOptionLabel', { num: p.page_num })}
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
                  <div className="mb-2 flex flex-wrap items-center justify-between gap-2 border-b pb-2 text-xs" style={{ borderColor: 'var(--border)' }}>
                    <span className="font-semibold">{t('pageCardHeader', { num: p.page_num })}</span>
                    <div className="flex flex-wrap items-center gap-2">
                      {p.needs_vlm_ocr && (
                        <span className="rounded px-2 py-0.5 text-[11px] font-medium" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                          {t('vlmNeedsReviewBadge')}
                        </span>
                      )}
                      {typeof p.ocr_quality_score === 'number' && p.ocr_quality_score >= 0 && (
                        <span
                          className="rounded px-2 py-0.5 text-[11px] font-medium"
                          style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                        >
                          {t('ocrQualityBadge', {
                            score: Math.round(
                              p.ocr_quality_score <= 1 ? p.ocr_quality_score * 100 : p.ocr_quality_score,
                            ),
                          })}
                        </span>
                      )}
                      {p.ocr_loop_detected && (
                        <span
                          className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] font-semibold"
                          style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}
                        >
                          <AlertTriangle className="h-3 w-3" />
                          {t('ocrLoopWarning')}
                        </span>
                      )}
                      {editingOcrPage !== p.page_num && (
                        <button
                          type="button"
                          onClick={() => startOcrEdit(p.page_num, p.text)}
                          className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px] font-medium"
                          style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                        >
                          <Pencil className="h-3 w-3" />
                          {t('editPageOcr')}
                        </button>
                      )}
                    </div>
                  </div>

                  {p.screenshot_url && (
                    <button
                      type="button"
                      onClick={() => jumpToPreviewRegion(p.page_num, null)}
                      title={t('previewTab')}
                      aria-label={t('openScreenshotPreviewAria', { num: p.page_num })}
                      className="mb-3 block w-full overflow-hidden rounded-lg border transition-opacity hover:opacity-95"
                      style={{ borderColor: 'var(--border)' }}
                    >
                      <ProtectedPageImage
                        src={p.screenshot_url}
                        alt={t('pageCardHeader', { num: p.page_num })}
                        className="max-h-72 w-full bg-white object-contain"
                      />
                    </button>
                  )}

                  {editingOcrPage === p.page_num ? (
                    <div className="space-y-2">
                      <textarea
                        rows={10}
                        value={ocrDraft}
                        onChange={(e) => {
                          setOcrDraft(e.target.value);
                          setOcrDirty(true);
                        }}
                        className="w-full rounded-lg border p-2.5 font-mono text-xs outline-none"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface)', color: 'var(--text)' }}
                      />
                      <div className="flex justify-end gap-2 text-xs">
                        <button
                          type="button"
                          disabled={ocrSaving}
                          onClick={() => {
                            setEditingOcrPage(null);
                            setOcrDirty(false);
                          }}
                          className="rounded-lg border px-3 py-1.5"
                          style={{ borderColor: 'var(--border)' }}
                        >
                          {t('cancelBtn')}
                        </button>
                        <button
                          type="button"
                          disabled={ocrSaving}
                          onClick={() => void submitOcrEdit(p.page_num)}
                          className="inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 font-medium text-white disabled:opacity-50"
                          style={{ background: 'var(--accent-solid)' }}
                        >
                          {ocrSaving && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
                          {t('savePageOcr')}
                        </button>
                      </div>
                    </div>
                  ) : (
                    <div className="doc-prose">
                      <SafeMarkdown text={p.text || t('noTextDetected')} />
                    </div>
                  )}
                </div>
              ))}

              {visiblePages.length === 0 && (
                <div className="py-8 text-center text-xs" style={{ color: 'var(--text-muted)' }}>
                  {t('noPageMatches', { query: pageSearchQ })}
                </div>
              )}
            </div>
          )}

          {innerTab === 'tables' && (
            <div className="space-y-3">
              {detail.tables.map((tbl) => (
                <div key={tbl.id} className="rounded-xl border p-3 text-xs" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold">
                      {t('tableRowLabel', { idx: tbl.table_idx, page: tbl.page_num, rows: tbl.row_count, cols: tbl.col_count })}
                    </span>
                    <button
                      type="button"
                      onClick={() =>
                        void triggerDownload(
                          `/api/documents/${encodeURIComponent(detail.doc_id)}/tables/${tbl.table_idx}/csv?page_num=${tbl.page_num}`,
                          `table_${tbl.table_idx}_p${tbl.page_num}.csv`,
                        )
                      }
                      className="inline-flex items-center gap-1 rounded border px-2 py-1 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface)' }}
                    >
                      <Download className="h-3 w-3" />
                      CSV
                    </button>
                  </div>
                  <div className="doc-prose">
                    <SafeMarkdown text={tbl.markdown} />
                  </div>
                </div>
              ))}
              {detail.tables.length === 0 && (
                <div className="py-6 text-center text-xs" style={{ color: 'var(--text-muted)' }}>{t('noTablesFound')}</div>
              )}
            </div>
          )}

          {innerTab === 'tags' && (
            <div className="space-y-5 text-xs">
              <div className="space-y-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <form
                    onSubmit={async (e) => {
                      e.preventDefault();
                      if (!newTagVal.trim() || tagActionBusy) return;
                      setTagActionBusy(true);
                      try {
                        await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags`, {
                          tag_type: newTagType,
                          value: newTagVal.trim(),
                          status: 'verified',
                        });
                        setNewTagVal('');
                        await onReloadDetail(detail.doc_id);
                      } catch (err) {
                        notify(err instanceof Error ? err.message : String(err), 'err');
                      } finally {
                        setTagActionBusy(false);
                      }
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
                        <option key={td.tag_type} value={td.tag_type}>{td.display_label || td.label}</option>
                      ))}
                    </select>
                    <input
                      type="text"
                      value={newTagVal}
                      onChange={(e) => setNewTagVal(e.target.value)}
                      placeholder={t('addTagPlaceholder')}
                      className="rounded border px-2 py-1 outline-none"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                    />
                    <button
                      type="submit"
                      disabled={tagActionBusy || !newTagVal.trim()}
                      className="rounded px-2.5 py-1 font-medium text-white disabled:opacity-40"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      {t('addBtn')}
                    </button>
                  </form>

                  <button
                    type="button"
                    disabled={tagActionBusy}
                    onClick={async () => {
                      if (tagActionBusy) return;
                      setTagActionBusy(true);
                      try {
                        await apiPost(`/api/documents/${encodeURIComponent(detail.doc_id)}/tags/verify-all`);
                        await onReloadDetail(detail.doc_id);
                      } catch (err) {
                        notify(err instanceof Error ? err.message : String(err), 'err');
                      } finally {
                        setTagActionBusy(false);
                      }
                    }}
                    className="inline-flex items-center gap-1 rounded border px-2.5 py-1 font-medium disabled:opacity-40"
                    style={{ borderColor: 'var(--border)', background: 'var(--ok-bg)', color: 'var(--ok)' }}
                  >
                    <Check className="h-3.5 w-3.5" />
                    {t('verifyAllBtn')}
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
                          ({tg.status}, {t('pagePrefix', { num: tg.page_num })})
                        </button>
                      </div>
                      <div className="flex shrink-0 gap-1">
                        {tg.status !== 'verified' && (
                          <button
                            type="button"
                            disabled={tagActionBusy}
                            onClick={async () => {
                              if (tagActionBusy) return;
                              setTagActionBusy(true);
                              try {
                                await apiPost(`/api/tags/${tg.id}/review`, { status: 'verified' });
                                await onReloadDetail(detail.doc_id);
                              } catch (err) {
                                notify(err instanceof Error ? err.message : String(err), 'err');
                              } finally {
                                setTagActionBusy(false);
                              }
                            }}
                            className="rounded border px-2 py-0.5 text-[11px] disabled:opacity-40"
                            style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                            aria-label={t('verifyBtn')}
                          >
                            ✓
                          </button>
                        )}
                        {tg.status !== 'rejected' && (
                          <button
                            type="button"
                            disabled={tagActionBusy}
                            onClick={async () => {
                              if (tagActionBusy) return;
                              setTagActionBusy(true);
                              try {
                                await apiPost(`/api/tags/${tg.id}/review`, { status: 'rejected' });
                                await onReloadDetail(detail.doc_id);
                              } catch (err) {
                                notify(err instanceof Error ? err.message : String(err), 'err');
                              } finally {
                                setTagActionBusy(false);
                              }
                            }}
                            className="rounded border px-2 py-0.5 text-[11px] disabled:opacity-40"
                            style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                            aria-label={t('rejectBtn')}
                          >
                            ✕
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                  {detail.tags.length === 0 && (
                    <div className="py-3" style={{ color: 'var(--text-muted)' }}>{t('noDynamicTags')}</div>
                  )}
                </div>
              </div>

              <div className="border-t pt-4" style={{ borderColor: 'var(--border)' }}>
                <h3 className="mb-2.5 font-semibold">
                  {t('autoEntitiesHeader', { count: detail.entities.length })}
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
                                {t('pagePrefix', { num: it.pages.slice(0, 3).join(', ') })}
                              </button>
                            </div>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div style={{ color: 'var(--text-muted)' }}>{t('noEntitiesFound')}</div>
                )}
              </div>
            </div>
          )}

          {innerTab === 'links' && (
            <div className="space-y-4 text-xs">
              <div>
                <h3 className="mb-2 font-semibold">{t('docRelationsHeader', { count: detail.relations.length })}</h3>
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
                          {rel.relation_type} · <code>{rel.shared_value}</code> · {t('relationStatusPrefix')} <strong>{rel.status || 'auto'}</strong>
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
                              disabled={relActionBusy !== null}
                              onClick={async () => {
                                if (relActionBusy !== null) return;
                                setRelActionBusy(rel.relation_id!);
                                try {
                                  await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'verify' });
                                  await onReloadDetail(detail.doc_id);
                                } catch (err) {
                                  notify(err instanceof Error ? err.message : String(err), 'err');
                                } finally {
                                  setRelActionBusy(null);
                                }
                              }}
                              className="inline-flex items-center gap-1 rounded border px-2 py-0.5 disabled:opacity-40"
                              style={{ borderColor: 'var(--border)', color: 'var(--ok)' }}
                            >
                              <Sparkles className="h-3 w-3" />
                              {t('verifyBtn')}
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={relActionBusy !== null}
                            onClick={async () => {
                              if (relActionBusy !== null) return;
                              setRelActionBusy(rel.relation_id!);
                              try {
                                await apiPost(`/api/relations/${rel.relation_id}/review`, { action: 'reject' });
                                await onReloadDetail(detail.doc_id);
                              } catch (err) {
                                notify(err instanceof Error ? err.message : String(err), 'err');
                              } finally {
                                setRelActionBusy(null);
                              }
                            }}
                            className="rounded border px-2 py-0.5 disabled:opacity-40"
                            style={{ borderColor: 'var(--border)', color: 'var(--danger)' }}
                          >
                            {t('rejectBtn')}
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                  {detail.relations.length === 0 && (
                    <div style={{ color: 'var(--text-muted)' }}>{t('noRelationsYet')}</div>
                  )}
                </div>
              </div>

              {detail.memories && detail.memories.length > 0 && (
                <div>
                  <h3 className="mb-1.5 font-semibold">{t('memoriesHeader', { count: detail.memories.length })}</h3>
                  <div className="space-y-1.5">
                    {detail.memories.map((m) => (
                      <div key={m.id} className="rounded-lg border p-2.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <div>{m.fact}</div>
                        <div className="mt-1 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          {m.author_agent} · {topicLabel(m.topic)}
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
                    {t('eventsHeader', { count: detail.events.length })}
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
                  <h3 className="mb-1.5 font-semibold">{t('linkedNotebooksHeader', { count: detail.notebooks.length })}</h3>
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
                    {t('linkedTodosHeader', { count: detail.todos.length })}
                  </h3>
                  <div className="space-y-1">
                    {detail.todos.map((td) => (
                      <div key={td.id} className="rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        {td.done ? '☑' : '☐'} {td.title} {td.due_date && t('duePrefix', { date: td.due_date })}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}
      {/* Split PDF Options Modal */}
      <Modal
        open={splitModalOpen}
        onClose={() => setSplitModalOpen(false)}
        title={t('splitPdfModalTitle')}
        maxWidth="max-w-md"
      >
        <form onSubmit={handleSplitPdfSubmit} className="space-y-3 p-4 text-xs sm:p-5">
          <div className="space-y-2">
            <label className="flex cursor-pointer items-center gap-2 font-medium">
              <input
                type="radio"
                name="split-mode"
                checked={splitMode === 'blank'}
                onChange={() => {
                  setSplitMode('blank');
                  setSplitRangesErr('');
                }}
              />
              <span>{t('splitPdfAutoBlankOpt')}</span>
            </label>
            <label className="flex cursor-pointer items-center gap-2 font-medium">
              <input
                type="radio"
                name="split-mode"
                checked={splitMode === 'ranges'}
                onChange={() => setSplitMode('ranges')}
              />
              <span>{t('splitPdfCustomRangesOpt')}</span>
            </label>
          </div>
          {splitMode === 'ranges' && (
            <div className="space-y-1.5 pl-5">
              <input
                type="text"
                autoFocus
                value={splitRangesText}
                onChange={(e) => {
                  setSplitRangesText(e.target.value);
                  setSplitRangesErr('');
                }}
                placeholder={t('splitPdfRangesPlaceholder')}
                className="w-full rounded-lg border px-3 py-1.5 font-mono text-xs outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
              <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                {t('splitPdfRangesHint', { total: totalPages })}
              </p>
              {splitRangesErr && (
                <div role="alert" className="rounded px-2 py-1 text-[11px] font-medium" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                  {splitRangesErr}
                </div>
              )}
            </div>
          )}
          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setSplitModalOpen(false)}
              className="rounded-lg border px-3 py-1.5"
              style={{ borderColor: 'var(--border)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={scanOpBusy !== null}
              className="inline-flex items-center gap-1.5 rounded-lg px-4 py-1.5 font-medium text-white disabled:opacity-40"
              style={{ background: 'var(--accent-solid)' }}
            >
              {scanOpBusy === 'split' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Scissors className="h-3.5 w-3.5" />}
              {t('splitPdfBtn')}
            </button>
          </div>
        </form>
      </Modal>
    </section>
  );
}
