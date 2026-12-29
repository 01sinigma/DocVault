import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import cytoscape from 'cytoscape';
import {
  ArrowLeft,
  BookOpen,
  Check,
  ChevronDown,
  ChevronUp,
  Crosshair,
  ExternalLink,
  Eye,
  FileSearch,
  Focus,
  FolderOpen,
  GitBranch,
  Info,
  Layers,
  Loader2,
  Maximize2,
  Minimize2,
  Minus,
  PanelRightClose,
  PanelRightOpen,
  Pin,
  PinOff,
  Plus,
  RefreshCw,
  RotateCcw,
  Scan,
  Search,
  SlidersHorizontal,
  Unlink,
  X,
  ZoomIn,
} from 'lucide-react';
import { ApiError, apiGet, apiOpenNative, apiPost, apiRevealInOs, getActiveLocaleHeader } from '../api';
import { usePersistedBool, usePersistedPaneSize } from '../hooks/usePaneSizes';
import { useI18n } from '../i18n';
import type { DocDetail, DocInnerTab, DocItem, FolderNode, GraphData, GraphEdge, GraphNode, NotifyFn, StatusInfo } from '../types';
import { computeVisibleLabelIds, extractFileExtBadge, formatGraphNodeLabel, type LabelCandidate } from '../utils/graphLabels';
import {
  buildNodeSubgraphLookup,
  computeConnectedSubgraphs,
  computeFocusNeighborhood,
  computeFolderSubgraphs,
  getGraphEdgeElementId,
} from '../utils/graphSubgraphs';
import { readSessionTokenCookie } from '../utils/upload';
import { DocumentPicker } from './DocumentPicker';
import { Modal } from './Modal';
import { OrphanTriageModal } from './modules/OrphanTriageModal';
import { ResizableHandle } from './ResizableHandle';
import { ReviewStatusBadge } from './ReviewStatusBadge';

interface Props {
  status: StatusInfo | null;
  folders: FolderNode[];
  focusDocId: string;
  theme: 'light' | 'dark';
  onOpenDoc: (docId: string, page?: number, tab?: DocInnerTab | 'preview') => void;
  notify: NotifyFn;
}

type EdgeCategory = 'exact' | 'wikilink' | 'version' | 'attachment' | 'semantic' | 'entity_hub' | 'topic_hub';
type EdgeStatusFilter = '' | 'verified' | 'auto' | 'proposed';
type ReviewAction = 'verify' | 'reject' | 'reset';
type LabelMode = 'smart' | 'all' | 'focus';
type LayoutMode = 'cose' | 'concentric' | 'grid' | 'breadthfirst' | 'circle';
type GraphPreset = 'documents' | 'entities' | 'meanings';
type NodeLabelType = 'meaning' | 'filename';

const LABEL_MODE_KEY = 'docvault_graph_label_mode';
const PINNED_POSITIONS_KEY = 'docvault_graph_pinned_positions';
const MAX_PINNED_POSITIONS = 500;

function loadPinnedPositions(): Record<string, { x: number; y: number }> {
  try {
    const raw = localStorage.getItem(PINNED_POSITIONS_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object') return {};
    const out: Record<string, { x: number; y: number }> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (v && typeof v === 'object') {
        const x = Number((v as { x?: unknown }).x);
        const y = Number((v as { y?: unknown }).y);
        if (Number.isFinite(x) && Number.isFinite(y)) {
          out[k] = { x, y };
        }
      }
    }
    return out;
  } catch {
    return {};
  }
}

function savePinnedPositions(map: Map<string, cytoscape.Position>): void {
  try {
    const obj: Record<string, { x: number; y: number }> = {};
    let count = 0;
    for (const [k, pos] of map.entries()) {
      if (count >= MAX_PINNED_POSITIONS) break;
      if (Number.isFinite(pos.x) && Number.isFinite(pos.y)) {
        obj[k] = { x: Math.round(pos.x * 10) / 10, y: Math.round(pos.y * 10) / 10 };
        count += 1;
      }
    }
    localStorage.setItem(PINNED_POSITIONS_KEY, JSON.stringify(obj));
  } catch {
    // Ignore storage errors
  }
}
const RENDERABLE_THUMB_EXTS = new Set([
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

function readInitialLabelMode(): LabelMode {
  try {
    const saved = localStorage.getItem(LABEL_MODE_KEY);
    if (saved === 'smart' || saved === 'all' || saved === 'focus') return saved;
  } catch {
    // Ignore storage errors
  }
  return 'smart';
}

function getFileExtLower(name: string): string {
  const idx = (name || '').lastIndexOf('.');
  return idx >= 0 ? name.slice(idx).toLowerCase() : '';
}

function isEditableFocused(): boolean {
  const el = document.activeElement as HTMLElement | null;
  if (!el) return false;
  const tag = el.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  return Boolean(el.isContentEditable);
}

interface CyThemePalette {
  canvasBg: string;
  textFg: string;
  labelBg: string;
  labelBorder: string;
  nodeBorder: string;
  docFill: string;
  verifiedFill: string;
  recheckFill: string;
  entityFill: string;
  topicFill: string;
  dossierFill: string;
  eventFill: string;
  selectedBorder: string;
  searchMatchBorder: string;
  categoryColors: Record<EdgeCategory, string>;
}

const LIGHT_CY_PALETTE: CyThemePalette = {
  canvasBg: '#ffffff',
  textFg: '#0f172a',
  labelBg: '#ffffff',
  labelBorder: '#cbd5e1',
  nodeBorder: '#94a3b8',
  docFill: '#2563eb',
  verifiedFill: '#059669',
  recheckFill: '#d97706',
  entityFill: '#be185d',
  topicFill: '#0f766e',
  dossierFill: '#7c3aed',
  eventFill: '#0891b2',
  selectedBorder: '#f59e0b',
  searchMatchBorder: '#0284c7',
  categoryColors: {
    exact: '#1d4ed8',
    wikilink: '#6d28d9',
    version: '#b45309',
    attachment: '#047857',
    semantic: '#475569',
    entity_hub: '#be185d',
    topic_hub: '#0f766e',
  },
};

const DARK_CY_PALETTE: CyThemePalette = {
  canvasBg: '#111827',
  textFg: '#f8fafc',
  labelBg: '#0f172a',
  labelBorder: '#334155',
  nodeBorder: '#475569',
  docFill: '#3b82f6',
  verifiedFill: '#10b981',
  recheckFill: '#f59e0b',
  entityFill: '#ec4899',
  topicFill: '#14b8a6',
  dossierFill: '#8b5cf6',
  eventFill: '#22d3ee',
  selectedBorder: '#fbbf24',
  searchMatchBorder: '#38bdf8',
  categoryColors: {
    exact: '#60a5fa',
    wikilink: '#a78bfa',
    version: '#fbbf24',
    attachment: '#34d399',
    semantic: '#94a3b8',
    entity_hub: '#f472b6',
    topic_hub: '#2dd4bf',
  },
};

const CATEGORY_ORDER: EdgeCategory[] = [
  'exact',
  'wikilink',
  'version',
  'attachment',
  'semantic',
  'entity_hub',
  'topic_hub',
];

const CANONICAL_RELATION_TYPES = [
  'agent_related',
  'supersedes',
  'has_attachment',
  'wikilink',
  'shared_doc_number',
  'shared_counterparty',
  'shared_organization',
  'shared_person',
  'shared_project_code',
  'email_thread',
];

const CONFIDENCE_PRESETS = [0, 0.7, 0.85] as const;

function getCyPalette(theme: 'light' | 'dark'): CyThemePalette {
  return theme === 'dark' ? DARK_CY_PALETTE : LIGHT_CY_PALETTE;
}

function buildCyStylesheet(
  theme: 'light' | 'dark',
  edgeCount: number,
  colorBySubgraph: boolean,
  baseFontPx = 11.5,
): cytoscape.StylesheetStyle[] {
  const isDark = theme === 'dark';
  const p = getCyPalette(theme);
  const edgeOpacity = edgeCount > 300 ? 0.5 : 0.78;
  const fontPx = `${baseFontPx.toFixed(1)}px`;
  const entityFontPx = `${Math.max(8, baseFontPx - 1).toFixed(1)}px`;
  const selectedFontPx = `${Math.max(11, Math.min(18, baseFontPx + 1.2)).toFixed(1)}px`;

  const categoryRules: cytoscape.StylesheetStyle[] = CATEGORY_ORDER.map((cat) => ({
    selector: `edge[category = "${cat}"]`,
    style: {
      'line-color': p.categoryColors[cat],
      'target-arrow-color': p.categoryColors[cat],
    },
  }));

  return [
    {
      selector: 'node',
      style: {
        label: 'data(shortLabel)',
        color: p.textFg,
        'font-size': fontPx,
        'font-weight': 600,
        'text-valign': 'bottom',
        'text-halign': 'center',
        'text-margin-y': 7,
        'text-wrap': 'wrap',
        'text-max-width': '150px',
        'text-outline-width': 2.5,
        'text-outline-color': p.canvasBg,
        'text-outline-opacity': 0.92,
        'text-background-color': p.labelBg,
        'text-background-opacity': 0.72,
        'text-background-padding': '2.5px',
        'text-background-shape': 'roundrectangle',
        'text-border-width': 0,
        'background-color': p.docFill,
        width: 'mapData(degree, 0, 12, 26, 48)',
        height: 'mapData(degree, 0, 12, 26, 48)',
        'border-width': colorBySubgraph ? 3 : 2,
        'border-color': colorBySubgraph ? 'data(subgraphColor)' : p.nodeBorder,
        'z-index': 10,
      },
    },
    {
      selector: 'node[analysis_status = "verified_agent"]',
      style: { 'background-color': p.verifiedFill },
    },
    {
      selector: 'node[analysis_status = "needs_recheck"]',
      style: { 'background-color': p.recheckFill },
    },
    {
      selector: 'node[?isSuperseded]',
      style: { 'border-style': 'dashed', opacity: 0.78 },
    },
    {
      selector: 'node[node_type = "entity"]',
      style: {
        shape: 'diamond',
        'background-color': p.entityFill,
        width: 28,
        height: 28,
        'font-size': entityFontPx,
      },
    },
    {
      selector: 'node[node_type = "topic"]',
      style: {
        shape: 'round-hexagon',
        'background-color': p.topicFill,
        width: 34,
        height: 34,
      },
    },
    {
      selector: 'node[node_type = "dossier"]',
      style: {
        shape: 'round-rectangle',
        'background-color': p.dossierFill,
        width: 34,
        height: 34,
      },
    },
    {
      selector: 'node[node_type = "event"]',
      style: {
        shape: 'triangle',
        'background-color': p.eventFill,
        width: 30,
        height: 30,
      },
    },
    {
      selector: 'node.search-match',
      style: {
        'border-width': 4,
        'border-color': p.searchMatchBorder,
        'underlay-color': p.searchMatchBorder,
        'underlay-opacity': isDark ? 0.28 : 0.18,
        'underlay-padding': 6,
        'z-index': 200,
      },
    },
    {
      selector: 'node.neighbor-highlight',
      style: {
        opacity: 1,
        'z-index': 500,
        'border-width': 3.5,
      },
    },
    {
      selector: 'node.hovered',
      style: {
        label: 'data(fullLabel)',
        'text-max-width': '210px',
        'text-background-opacity': 0.98,
        'text-border-width': 1.5,
        'text-border-color': p.searchMatchBorder,
        'text-border-opacity': 0.95,
        'font-size': selectedFontPx,
        'underlay-color': p.searchMatchBorder,
        'underlay-opacity': isDark ? 0.3 : 0.2,
        'underlay-padding': 7,
        'z-index': 999,
      },
    },
    {
      selector: 'node:selected',
      style: {
        label: 'data(fullLabel)',
        'text-max-width': '210px',
        'text-background-opacity': 0.98,
        'text-border-width': 1.5,
        'text-border-color': p.selectedBorder,
        'text-border-opacity': 0.95,
        'border-width': 4,
        'border-color': p.selectedBorder,
        'underlay-color': p.selectedBorder,
        'underlay-opacity': isDark ? 0.32 : 0.22,
        'underlay-padding': 8,
        'font-size': selectedFontPx,
        'z-index': 999,
      },
    },
    {
      selector: 'edge',
      style: {
        'curve-style': edgeCount > 400 ? 'haystack' : 'bezier',
        width: 'mapData(confidence, 0.5, 1.0, 1.5, 3.6)',
        'line-color': p.categoryColors.semantic,
        'target-arrow-color': p.categoryColors.semantic,
        'target-arrow-shape': 'none',
        opacity: edgeOpacity,
        label: '',
        color: p.textFg,
        'font-size': '9.5px',
        'text-background-color': p.labelBg,
        'text-background-opacity': 0.94,
        'text-background-padding': '2.5px',
        'text-background-shape': 'roundrectangle',
        'z-index': 1,
      },
    },
    ...categoryRules,
    {
      selector: 'edge[?directed]',
      style: { 'target-arrow-shape': 'triangle', 'arrow-scale': 0.85 },
    },
    {
      selector: 'edge[status = "verified"]',
      style: { opacity: 0.94 },
    },
    {
      selector: 'edge[status = "proposed"]',
      style: { 'line-style': 'dashed', opacity: isDark ? 0.72 : 0.65 },
    },
    {
      selector: 'edge.edge-highlight',
      style: {
        width: 3.2,
        opacity: 1,
        'z-index': 400,
      },
    },
    {
      selector: 'edge.hovered-edge',
      style: {
        label: 'data(relation_label)',
        width: 3.6,
        opacity: 1,
        'text-border-width': 1,
        'text-border-color': p.labelBorder,
        'text-border-opacity': 0.85,
        'z-index': 600,
      },
    },
    {
      selector: 'edge:selected',
      style: {
        label: 'data(relation_label)',
        width: 4,
        opacity: 1,
        'line-color': p.selectedBorder,
        'target-arrow-color': p.selectedBorder,
        'text-border-width': 1.5,
        'text-border-color': p.selectedBorder,
        'z-index': 800,
      },
    },
    {
      selector: '.lod-hidden-label',
      style: {
        label: '',
        'text-background-opacity': 0,
        'text-border-opacity': 0,
        'text-outline-width': 0,
      },
    },
    {
      selector: '.hover-dimmed',
      style: { opacity: 0.22 },
    },
    {
      selector: '.dimmed',
      style: { opacity: 0.14 },
    },
    {
      selector: '.filtered-hidden',
      style: { display: 'none' },
    },
  ];
}

function toNodeElementData(
  n: GraphNode,
  subgraphColor: string,
  labelType: NodeLabelType = 'meaning',
): GraphNode & { shortLabel: string; fullLabel: string; isSuperseded: boolean; subgraphColor: string } {
  const isDoc = (n.node_type || 'document') === 'document';
  const rawLabel = labelType === 'meaning' && isDoc ? n.display_title?.trim() || n.label : n.label;
  return {
    ...n,
    shortLabel: formatGraphNodeLabel(rawLabel, n.node_type, 36),
    fullLabel: formatGraphNodeLabel(rawLabel, n.node_type, 72),
    isSuperseded: !n.is_active,
    subgraphColor,
  };
}

function buildLayoutOptions(mode: LayoutMode, nodeCount: number): cytoscape.LayoutOptions {
  if (mode === 'concentric') {
    return {
      name: 'concentric',
      animate: false,
      padding: 44,
      minNodeSpacing: 44,
      avoidOverlap: true,
      nodeDimensionsIncludeLabels: true,
      concentric: (node: cytoscape.NodeSingular) => Number(node.data('degree') || 0),
      levelWidth: () => 2,
    } as cytoscape.LayoutOptions;
  }
  if (mode === 'grid') {
    return {
      name: 'grid',
      animate: false,
      padding: 44,
      avoidOverlap: true,
      avoidOverlapPadding: 28,
      nodeDimensionsIncludeLabels: true,
      condense: false,
    } as cytoscape.LayoutOptions;
  }
  if (mode === 'breadthfirst') {
    return {
      name: 'breadthfirst',
      animate: false,
      directed: false,
      padding: 44,
      spacingFactor: 1.35,
      avoidOverlap: true,
      nodeDimensionsIncludeLabels: true,
    } as cytoscape.LayoutOptions;
  }
  if (mode === 'circle' || (mode === 'cose' && nodeCount > 180)) {
    return {
      name: 'circle',
      animate: false,
      padding: 44,
      avoidOverlap: true,
      nodeDimensionsIncludeLabels: true,
    } as cytoscape.LayoutOptions;
  }
  return {
    name: 'cose',
    animate: false,
    nodeDimensionsIncludeLabels: true,
    padding: 40,
    idealEdgeLength: 155,
    nodeRepulsion: 18000,
    nodeOverlap: 40,
    componentSpacing: 90,
    gravity: 0.25,
  } as cytoscape.LayoutOptions;
}

interface ProtectedThumbProps {
  src: string;
  alt: string;
  onClick: () => void;
  title: string;
}

function GraphNodeThumbnail({ src, alt, onClick, title }: ProtectedThumbProps) {
  const [objectUrl, setObjectUrl] = useState('');
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const ctrl = new AbortController();
    let created = '';
    setObjectUrl('');
    setFailed(false);

    const headers: Record<string, string> = {
      'Accept-Language': getActiveLocaleHeader(),
    };
    const tok = readSessionTokenCookie();
    if (tok) headers['X-DocVault-Token'] = tok;

    fetch(src, { credentials: 'same-origin', cache: 'no-cache', headers, signal: ctrl.signal })
      .then(async (res) => {
        if (res.status === 423) {
          window.dispatchEvent(new CustomEvent('docvault:locked'));
          throw new Error('Vault locked');
        }
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const blob = await res.blob();
        if (ctrl.signal.aborted) return;
        created = URL.createObjectURL(blob);
        setObjectUrl(created);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setFailed(true);
      });

    return () => {
      ctrl.abort();
      if (created) URL.revokeObjectURL(created);
    };
  }, [src]);

  if (failed) return null;
  if (!objectUrl) {
    return (
      <div
        className="flex h-28 w-full items-center justify-center rounded-lg border"
        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
      >
        <Loader2 className="h-4 w-4 animate-spin" style={{ color: 'var(--text-muted)' }} />
      </div>
    );
  }

  return (
    <button
      type="button"
      onClick={onClick}
      title={title}
      className="group relative block w-full overflow-hidden rounded-lg border transition-opacity hover:opacity-95"
      style={{ borderColor: 'var(--border)', background: '#ffffff' }}
    >
      <img src={objectUrl} alt={alt} className="max-h-40 w-full object-contain" onError={() => setFailed(true)} />
      <span
        className="pointer-events-none absolute right-1.5 bottom-1.5 inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium opacity-90"
        style={{ background: 'var(--surface)', color: 'var(--accent)', border: '1px solid var(--border)' }}
      >
        <Eye className="h-3 w-3" />
      </span>
    </button>
  );
}

interface TooltipState {
  kind: 'node' | 'edge';
  x: number;
  y: number;
  node?: GraphNode;
  edge?: GraphEdge;
}

export function GraphView({ status, folders, focusDocId, theme, onOpenDoc, notify }: Props) {
  const { t, topicLabel, entityLabel } = useI18n();
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasCardRef = useRef<HTMLDivElement>(null);
  const inspectorAsideRef = useRef<HTMLElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const layoutRef = useRef<cytoscape.Layouts | null>(null);
  const positionsRef = useRef<Map<string, cytoscape.Position>>(new Map());
  const prevNodeSetKeyRef = useRef<string>('');
  const prevLayoutModeRef = useRef<LayoutMode>('cose');
  const appliedFocusDocRef = useRef<string>('');
  const fetchSeqRef = useRef(0);
  const fetchAbortRef = useRef<AbortController | null>(null);
  const initialFetchDoneRef = useRef(false);
  const labelRafRef = useRef<number | null>(null);
  const lastFontPxRef = useRef<number>(11.5);
  const hoverNodeIdRef = useRef<string | null>(null);
  const hoverEdgeIdRef = useRef<string | null>(null);
  const draggingNodeRef = useRef(false);
  const detailCacheRef = useRef<Map<string, DocDetail>>(new Map());
  const egoFitPendingRef = useRef(false);

  const [graph, setGraph] = useState<GraphData | null>(null);
  const [loading, setLoading] = useState(false);

  const [topicFilter, setTopicFilter] = useState('');
  const [relationFilter, setRelationFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState<EdgeStatusFilter>('');
  const [includeEntities, setIncludeEntities] = useState(false);
  const [includeTopics, setIncludeTopics] = useState(false);
  const [hideSemantic, setHideSemantic] = useState(false);
  const [includeProposed, setIncludeProposed] = useState(false);

  const [searchQuery, setSearchQuery] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [minConfidence, setMinConfidence] = useState<number>(0);
  const [categoryFilter, setCategoryFilter] = useState<EdgeCategory | ''>('');

  const [labelMode, setLabelMode] = useState<LabelMode>(readInitialLabelMode);
  const [layoutMode, setLayoutMode] = useState<LayoutMode>('cose');
  const [graphPreset, setGraphPreset] = useState<GraphPreset>('documents');
  const [nodeLabelType, setNodeLabelType] = useState<NodeLabelType>('meaning');
  const [orphanModalOpen, setOrphanModalOpen] = useState(false);
  const [compilingDossier, setCompilingDossier] = useState(false);
  const [filtersExpanded, setFiltersExpanded] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [zoomPct, setZoomPct] = useState(100);
  const [tooltip, setTooltip] = useState<TooltipState | null>(null);
  const [contextMenu, setContextMenu] = useState<{ x: number; y: number; node: GraphNode } | null>(null);
  const contextMenuRef = useRef<HTMLDivElement>(null);
  const [searchMatchIdx, setSearchMatchIdx] = useState(0);
  const [pinnedLayout, setPinnedLayout] = usePersistedBool('graph_pin_layout', false);
  const pinnedLayoutRef = useRef(pinnedLayout);
  pinnedLayoutRef.current = pinnedLayout;
  const [isDesktopLg, setIsDesktopLg] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth >= 1024 : true,
  );

  const inspectorSize = usePersistedPaneSize('graph_inspector_w', 360, 280, 580);
  const canvasHeightSize = usePersistedPaneSize('graph_height', 520, 360, 1100);
  const [inspectorCollapsed, setInspectorCollapsed] = usePersistedBool('graph_inspector_collapsed', false);

  const [egoFocus, setEgoFocus] = useState(false);
  const [focusDepth, setFocusDepth] = useState<1 | 2 | 3>(1);

  const [subgraphMode, setSubgraphMode] = useState<'component' | 'folder'>('component');
  const [activeSubgraphId, setActiveSubgraphId] = useState<string | null>(null);
  const [colorBySubgraph, setColorBySubgraph] = useState(true);
  const [showLegend, setShowLegend] = useState(true);
  const [showAllSubgraphs, setShowAllSubgraphs] = useState(false);

  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<GraphEdge | null>(null);
  const [selectedNodeDetail, setSelectedNodeDetail] = useState<DocDetail | null>(null);
  const [loadingNodeDetail, setLoadingNodeDetail] = useState(false);
  const [edgeNoteDraft, setEdgeNoteDraft] = useState('');
  const [auditingEdge, setAuditingEdge] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);

  const [addModalOpen, setAddModalOpen] = useState(false);
  const [pickerDocs, setPickerDocs] = useState<DocItem[]>([]);
  const [pickerLoading, setPickerLoading] = useState(false);
  const [relSourceId, setRelSourceId] = useState('');
  const [relTargetId, setRelTargetId] = useState('');
  const [relType, setRelType] = useState('agent_related');
  const [relSharedValue, setRelSharedValue] = useState('');
  const [relEvidenceNote, setRelEvidenceNote] = useState('');
  const [creatingRel, setCreatingRel] = useState(false);

  const palette = useMemo(() => getCyPalette(theme), [theme]);

  useEffect(() => {
    try {
      localStorage.setItem(LABEL_MODE_KEY, labelMode);
    } catch {
      // Ignore storage errors
    }
  }, [labelMode]);

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)');
    const onChange = () => setIsDesktopLg(mq.matches);
    onChange();
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim());
    }, 220);
    return () => window.clearTimeout(timer);
  }, [searchQuery]);

  useEffect(() => {
    setEdgeNoteDraft(selectedEdge?.evidence_note || '');
  }, [selectedEdge?.relation_id, selectedEdge?.evidence_note]);

  // Lazily fetch metadata + tags/entities preview for selected document node
  useEffect(() => {
    if (!selectedNode || (selectedNode.node_type || 'document') !== 'document') {
      setSelectedNodeDetail(null);
      setLoadingNodeDetail(false);
      return;
    }
    const cached = detailCacheRef.current.get(selectedNode.id);
    if (cached) {
      setSelectedNodeDetail(cached);
      setLoadingNodeDetail(false);
      return;
    }
    const ctrl = new AbortController();
    setLoadingNodeDetail(true);
    setSelectedNodeDetail(null);
    apiGet<DocDetail>(
      `/api/documents/${encodeURIComponent(selectedNode.id)}?include_markdown=0&include_blocks=0`,
      { signal: ctrl.signal },
    )
      .then((res) => {
        if (ctrl.signal.aborted) return;
        detailCacheRef.current.set(selectedNode.id, res);
        setSelectedNodeDetail(res);
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setSelectedNodeDetail(null);
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoadingNodeDetail(false);
      });

    return () => ctrl.abort();
  }, [selectedNode?.id, selectedNode?.node_type]);

  const loadGraph = useCallback(async (): Promise<GraphData | null> => {
    const seq = ++fetchSeqRef.current;
    fetchAbortRef.current?.abort();
    const ctrl = new AbortController();
    fetchAbortRef.current = ctrl;
    setLoading(true);
    try {
      const qs = new URLSearchParams();
      if (topicFilter) qs.set('topic', topicFilter);
      if (relationFilter) qs.set('relation_type', relationFilter);
      if (statusFilter) qs.set('status', statusFilter);
      if (includeEntities) qs.set('include_entities', 'true');
      if (includeTopics) qs.set('include_topics', 'true');
      if (hideSemantic) qs.set('hide_semantic', 'true');
      if (includeProposed || statusFilter === 'proposed') qs.set('include_proposed', 'true');
      const useSemanticModule = status?.modules?.semantic_graph !== false;
      let data: GraphData;
      if (useSemanticModule) {
        const mqs = new URLSearchParams(qs);
        mqs.set('preset', graphPreset);
        if (statusFilter) {
          mqs.delete('status');
          mqs.set('status_filter', statusFilter);
        }
        try {
          data = await apiGet<GraphData>(`/api/modules/graph?${mqs.toString()}`, { signal: ctrl.signal });
        } catch (modErr) {
          if (modErr instanceof ApiError && modErr.status === 409) {
            data = await apiGet<GraphData>(`/api/graph?${qs.toString()}`, { signal: ctrl.signal });
          } else {
            throw modErr;
          }
        }
      } else {
        data = await apiGet<GraphData>(`/api/graph?${qs.toString()}`, { signal: ctrl.signal });
      }
      if (seq !== fetchSeqRef.current) return null;
      setGraph(data);
      return data;
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return null;
      if (seq === fetchSeqRef.current) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
      return null;
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false);
      }
    }
  }, [
    topicFilter,
    relationFilter,
    statusFilter,
    includeEntities,
    includeTopics,
    hideSemantic,
    includeProposed,
    graphPreset,
    status?.modules?.semantic_graph,
    notify,
  ]);

  useEffect(() => {
    if (!initialFetchDoneRef.current) {
      initialFetchDoneRef.current = true;
      void loadGraph();
      return;
    }
    const timer = window.setTimeout(() => {
      void loadGraph();
    }, 100);
    return () => window.clearTimeout(timer);
  }, [loadGraph]);

  const subgraphs = useMemo(() => {
    if (!graph) return [];
    return subgraphMode === 'component'
      ? computeConnectedSubgraphs(
          graph.nodes,
          graph.edges,
          {
            subgraphTitle: (idx) => t('subgraphIndexedTitle', { idx }),
            isolatedTitle: t('subgraphIsolatedTitle'),
            topicLabel,
          },
          theme,
        )
      : computeFolderSubgraphs(graph.nodes, graph.edges, topicLabel, theme);
  }, [graph, subgraphMode, t, topicLabel, theme]);

  const nodeSubgraphMap = useMemo(() => buildNodeSubgraphLookup(subgraphs), [subgraphs]);

  const activeSubgraph = useMemo(
    () => (activeSubgraphId ? subgraphs.find((s) => s.id === activeSubgraphId) || null : null),
    [subgraphs, activeSubgraphId],
  );

  useEffect(() => {
    if (activeSubgraphId && !subgraphs.some((s) => s.id === activeSubgraphId)) {
      setActiveSubgraphId(null);
    }
  }, [subgraphs, activeSubgraphId]);

  const visibleGraph = useMemo(() => {
    if (!graph) return null;
    if (!activeSubgraph) return graph;
    const allowed = new Set(activeSubgraph.nodeIds);
    return {
      ...graph,
      nodes: graph.nodes.filter((n) => allowed.has(n.id)),
      edges: graph.edges.filter((e) => allowed.has(e.source) && allowed.has(e.target)),
    };
  }, [graph, activeSubgraph]);

  const visibleEdgesFiltered = useMemo(() => {
    if (!visibleGraph) return [];
    return visibleGraph.edges.filter((e) => {
      if (minConfidence > 0 && e.confidence < minConfidence) return false;
      if (categoryFilter && e.category !== categoryFilter) return false;
      return true;
    });
  }, [visibleGraph, minConfidence, categoryFilter]);

  const matchedNodeIds = useMemo(() => {
    const q = debouncedSearch.toLowerCase();
    const out = new Set<string>();
    if (!q || !visibleGraph) return out;
    for (const n of visibleGraph.nodes) {
      if (
        n.label.toLowerCase().includes(q) ||
        n.filename.toLowerCase().includes(q) ||
        (n.original_filename || '').toLowerCase().includes(q) ||
        (n.summary || '').toLowerCase().includes(q) ||
        (n.topic || '').toLowerCase().includes(q) ||
        topicLabel(n.topic || '').toLowerCase().includes(q)
      ) {
        out.add(n.id);
      }
    }
    return out;
  }, [debouncedSearch, visibleGraph, topicLabel]);

  const filteredSubgraphs = useMemo(() => {
    const q = debouncedSearch.toLowerCase();
    if (!q) return subgraphs;
    return subgraphs.filter(
      (sg) =>
        sg.title.toLowerCase().includes(q) ||
        sg.topics.some((tp) => tp.toLowerCase().includes(q) || topicLabel(tp).toLowerCase().includes(q)) ||
        sg.docNodes.some((dn) => dn.filename.toLowerCase().includes(q)),
    );
  }, [subgraphs, debouncedSearch, topicLabel]);

  const focusNeighborhood = useMemo(() => {
    if (!egoFocus || !selectedNode || !visibleGraph) return null;
    return computeFocusNeighborhood(visibleGraph.nodes, visibleEdgesFiltered, selectedNode.id, focusDepth);
  }, [egoFocus, selectedNode, visibleGraph, visibleEdgesFiltered, focusDepth]);

  const connectedEdgesForSelected = useMemo(() => {
    if (!selectedNode) return [];
    return visibleEdgesFiltered.filter((e) => e.source === selectedNode.id || e.target === selectedNode.id);
  }, [visibleEdgesFiltered, selectedNode]);

  const categoryBreakdown = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const e of visibleGraph?.edges || []) {
      counts[e.category] = (counts[e.category] || 0) + 1;
    }
    return counts;
  }, [visibleGraph]);

  const activeFilterCount = useMemo(() => {
    let n = 0;
    if (topicFilter) n += 1;
    if (relationFilter) n += 1;
    if (statusFilter) n += 1;
    if (minConfidence > 0) n += 1;
    if (includeProposed) n += 1;
    if (includeEntities) n += 1;
    if (includeTopics) n += 1;
    if (hideSemantic) n += 1;
    if (egoFocus) n += 1;
    if (categoryFilter) n += 1;
    return n;
  }, [
    topicFilter,
    relationFilter,
    statusFilter,
    minConfidence,
    includeProposed,
    includeEntities,
    includeTopics,
    hideSemantic,
    egoFocus,
    categoryFilter,
  ]);

  const relationTypeOptions = useMemo(() => {
    const set = new Set<string>(CANONICAL_RELATION_TYPES);
    for (const rt of graph?.relation_types || []) {
      if (rt) set.add(rt);
    }
    return Array.from(set);
  }, [graph?.relation_types]);

  const formatRelationTypeOption = useCallback(
    (rt: string) => {
      if (rt.startsWith('shared_')) {
        const sub = rt.slice(7);
        const localized = entityLabel(sub);
        if (localized !== sub) return `${localized} (${rt})`;
      }
      return rt;
    },
    [entityLabel],
  );

  const formatCategoryLabel = useCallback(
    (cat: EdgeCategory): string => {
      if (cat === 'entity_hub') return t('graphEntitiesToggle');
      if (cat === 'topic_hub') return t('graphTopicsToggle');
      if (cat === 'version') return 'supersedes';
      if (cat === 'attachment') return 'has_attachment';
      if (cat === 'semantic') return 'semantic_similar';
      if (cat === 'wikilink') return 'wikilink / agent_related';
      return 'shared_*';
    },
    [t],
  );

  const labelModeRef = useRef(labelMode);
  labelModeRef.current = labelMode;

  const applySmartLabels = useCallback(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;

    const z = cy.zoom();
    setZoomPct(Math.round(z * 100));

    const worldFontPx = Math.max(8, Math.min(18, 11.5 / Math.pow(Math.max(0.25, z), 0.7)));
    if (Math.abs(worldFontPx - lastFontPxRef.current) >= 0.4) {
      lastFontPxRef.current = worldFontPx;
      cy.style()
        .selector('node')
        .style('font-size', `${worldFontPx.toFixed(1)}px`)
        .selector('node[node_type = "entity"]')
        .style('font-size', `${Math.max(8, worldFontPx - 1).toFixed(1)}px`)
        .selector('node.hovered')
        .style('font-size', `${Math.max(11, Math.min(18, worldFontPx + 1.2)).toFixed(1)}px`)
        .selector('node:selected')
        .style('font-size', `${Math.max(11, Math.min(18, worldFontPx + 1.2)).toFixed(1)}px`)
        .update();
    }

    const mode = labelModeRef.current;
    const hoveredId = hoverNodeIdRef.current;
    const hoveredEle = hoveredId ? cy.getElementById(hoveredId) : null;
    const hoveredNeighborIds = new Set<string>();
    if (hoveredEle && hoveredEle.nonempty()) {
      hoveredEle.neighborhood('node').forEach((nb) => {
        hoveredNeighborIds.add(nb.id());
      });
    }
    const selectedNeighborIds = new Set<string>();
    cy.nodes(':selected').forEach((sel) => {
      sel.neighborhood('node').forEach((nb) => {
        selectedNeighborIds.add(nb.id());
      });
    });

    if (mode === 'all') {
      cy.batch(() => {
        cy.nodes().removeClass('lod-hidden-label');
      });
      return;
    }

    if (mode === 'focus') {
      cy.batch(() => {
        cy.nodes().forEach((n) => {
          const id = n.id();
          const show =
            id === hoveredId ||
            n.selected() ||
            hoveredNeighborIds.has(id) ||
            selectedNeighborIds.has(id) ||
            n.hasClass('search-match');
          if (show) n.removeClass('lod-hidden-label');
          else n.addClass('lod-hidden-label');
        });
      });
      return;
    }

    const candidates: LabelCandidate[] = [];
    const screenFont = worldFontPx * z;
    const approxCharW = Math.max(4.5, screenFont * 0.56);
    const maxScreenW = Math.max(76, 124 * z);

    cy.nodes().forEach((n) => {
      if (n.hasClass('filtered-hidden') || n.hasClass('dimmed')) return;
      const id = n.id();
      const rp = n.renderedPosition();
      const rh = n.renderedOuterHeight();
      const labelText = String(n.data('shortLabel') || '');
      const isHovered = id === hoveredId;
      const isSelected = n.selected();
      const isNb = hoveredNeighborIds.has(id) || selectedNeighborIds.has(id);
      const isSearch = n.hasClass('search-match');
      const deg = Number(n.data('degree') || 0);

      const estWidth = Math.min(isHovered || isSelected ? Math.max(110, 210 * z) : maxScreenW, Math.max(42, labelText.length * approxCharW));
      const lines = labelText.length > 18 ? 2 : 1;
      const estHeight = Math.max(14, lines * Math.max(11, screenFont * 1.25) + 4);

      let priority = deg * 10;
      if (isSearch) priority = 700 + deg;
      if (isNb) priority = 800 + deg;
      if (isSelected) priority = 950;
      if (isHovered) priority = 1000;

      candidates.push({
        id,
        x: rp.x,
        y: rp.y + rh / 2 + 6,
        width: estWidth,
        height: estHeight,
        priority,
        alwaysShow: isHovered || isSelected,
      });
    });

    const visibleIds = computeVisibleLabelIds(candidates, 6);
    cy.batch(() => {
      cy.nodes().forEach((n) => {
        if (visibleIds.has(n.id())) n.removeClass('lod-hidden-label');
        else n.addClass('lod-hidden-label');
      });
    });
  }, []);

  const scheduleSmartLabels = useCallback(() => {
    if (labelRafRef.current !== null) return;
    labelRafRef.current = window.requestAnimationFrame(() => {
      labelRafRef.current = null;
      applySmartLabels();
    });
  }, [applySmartLabels]);

  const applyHoverHighlight = useCallback((nodeId: string | null, edgeId: string | null) => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;

    cy.batch(() => {
      cy.elements().removeClass('hovered hovered-edge neighbor-highlight edge-highlight hover-dimmed');

      if (nodeId) {
        const node = cy.getElementById(nodeId);
        if (node && node.nonempty()) {
          node.addClass('hovered');
          const nbs = node.neighborhood();
          nbs.nodes().addClass('neighbor-highlight');
          nbs.edges().addClass('edge-highlight');
          const keep = nbs.union(node);
          cy.elements().difference(keep).addClass('hover-dimmed');
          return;
        }
      }

      if (edgeId) {
        const edge = cy.getElementById(edgeId);
        if (edge && edge.nonempty()) {
          edge.addClass('edge-highlight hovered-edge');
          const endpoints = edge.connectedNodes();
          endpoints.addClass('neighbor-highlight');
          const keep = endpoints.union(edge);
          cy.elements().difference(keep).addClass('hover-dimmed');
          return;
        }
      }

      const selNodes = cy.nodes(':selected');
      if (selNodes.nonempty()) {
        const nbs = selNodes.neighborhood();
        nbs.nodes().addClass('neighbor-highlight');
        nbs.edges().addClass('edge-highlight');
        const keep = nbs.union(selNodes);
        cy.elements().difference(keep).addClass('hover-dimmed');
      }
    });
  }, []);

  const clearSelection = useCallback(() => {
    setSelectedNode(null);
    setSelectedEdge(null);
    const cy = cyRef.current;
    if (cy && !cy.destroyed()) {
      cy.elements().unselect();
      applyHoverHighlight(hoverNodeIdRef.current, hoverEdgeIdRef.current);
      scheduleSmartLabels();
    }
  }, [applyHoverHighlight, scheduleSmartLabels]);

  const zoomToNode = useCallback((nodeId: string) => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    const target = cy.getElementById(nodeId);
    if (!target || target.empty()) return;
    cy.stop(true, false);
    cy.animate(
      { center: { eles: target }, zoom: Math.max(cy.zoom(), 1.18) },
      { duration: 260, easing: 'ease-out' },
    );
  }, []);

  const zoomByFactor = useCallback((factor: number) => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    const nextZoom = Math.max(cy.minZoom(), Math.min(cy.maxZoom(), cy.zoom() * factor));
    const w = cy.width();
    const h = cy.height();
    cy.stop(true, false);
    cy.animate({ zoom: { level: nextZoom, renderedPosition: { x: w / 2, y: h / 2 } } }, { duration: 180, easing: 'ease-out' });
  }, []);

  const resetZoom100 = useCallback(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    const w = cy.width();
    const h = cy.height();
    cy.stop(true, false);
    cy.animate({ zoom: { level: 1, renderedPosition: { x: w / 2, y: h / 2 } } }, { duration: 200, easing: 'ease-out' });
  }, []);

  const fitAllVisible = useCallback(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    const visibleEles = cy.elements().filter((el) => !el.hasClass('filtered-hidden'));
    if (visibleEles.nonempty()) {
      cy.stop(true, false);
      cy.animate({ fit: { eles: visibleEles, padding: 36 } }, { duration: 240, easing: 'ease-out' });
    }
  }, []);

  const runLayoutNow = useCallback(
    (mode: LayoutMode, clearPositions = false) => {
      const cy = cyRef.current;
      if (!cy || cy.destroyed() || cy.nodes().length === 0) return;
      if (clearPositions) positionsRef.current.clear();
      if (layoutRef.current) {
        layoutRef.current.stop();
        layoutRef.current = null;
      }
      const layout = cy.layout(buildLayoutOptions(mode, cy.nodes().length));
      layoutRef.current = layout;
      layout.one('layoutstop', () => {
        if (layoutRef.current === layout) layoutRef.current = null;
        if (!cy.destroyed()) {
          cy.nodes().forEach((ele) => {
            positionsRef.current.set(ele.id(), { ...ele.position() });
          });
          if (pinnedLayoutRef.current) {
            savePinnedPositions(positionsRef.current);
          }
          applyHoverHighlight(hoverNodeIdRef.current, hoverEdgeIdRef.current);
          scheduleSmartLabels();
        }
      });
      layout.run();
    },
    [applyHoverHighlight, scheduleSmartLabels],
  );

  const fitSelection = useCallback(
    (targetIds?: Set<string>) => {
      const cy = cyRef.current;
      if (!cy || cy.destroyed()) return;
      cy.stop(true, false);
      if (targetIds && targetIds.size > 0) {
        const col = cy.nodes().filter((n) => targetIds.has(n.id()));
        if (col.nonempty()) {
          cy.animate({ fit: { eles: col.closedNeighborhood().union(col), padding: 48 } }, { duration: 260, easing: 'ease-out' });
          return;
        }
      }
      if (selectedNode) {
        const center = cy.getElementById(selectedNode.id);
        if (center && center.nonempty()) {
          if (focusNeighborhood && focusNeighborhood.nodeIds.size > 0) {
            const col = cy.nodes().filter((n) => focusNeighborhood.nodeIds.has(n.id()));
            cy.animate({ fit: { eles: col, padding: 52 } }, { duration: 260, easing: 'ease-out' });
          } else {
            cy.animate({ fit: { eles: center.closedNeighborhood(), padding: 54 } }, { duration: 260, easing: 'ease-out' });
          }
          return;
        }
      }
      fitAllVisible();
    },
    [selectedNode, focusNeighborhood, fitAllVisible],
  );

  useEffect(() => {
    if (!egoFitPendingRef.current) return;
    egoFitPendingRef.current = false;
    fitSelection();
  }, [egoFocus, focusNeighborhood, fitSelection]);

  function openSubgraph(subgraphId: string | null) {
    setActiveSubgraphId(subgraphId);
    clearSelection();
  }

  function selectGraphNodeById(nodeId: string, zoom = true) {
    const found = (visibleGraph?.nodes || graph?.nodes || []).find((n) => n.id === nodeId) || null;
    setSelectedNode(found);
    setSelectedEdge(null);
    const cy = cyRef.current;
    if (cy && !cy.destroyed()) {
      cy.elements().unselect();
      const target = cy.getElementById(nodeId);
      if (target && target.nonempty()) {
        target.select();
        applyHoverHighlight(hoverNodeIdRef.current, hoverEdgeIdRef.current);
        scheduleSmartLabels();
        if (zoom) zoomToNode(nodeId);
      }
    }
  }

  function selectGraphEdge(edge: GraphEdge) {
    setSelectedEdge(edge);
    setSelectedNode(null);
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    cy.elements().unselect();
    const matched = cy.edges().filter((ele) => {
      const d = ele.data() as GraphEdge;
      if (edge.relation_id > 0 && d.relation_id === edge.relation_id) return true;
      return (
        d.source === edge.source &&
        d.target === edge.target &&
        d.relation_type === edge.relation_type &&
        d.shared_value === edge.shared_value
      );
    });
    if (matched.nonempty()) {
      matched.first().select();
      applyHoverHighlight(null, matched.first().id());
    }
  }

  // Latest-callback refs so Cytoscape listeners never hold stale closures
  const scheduleSmartLabelsRef = useRef(scheduleSmartLabels);
  scheduleSmartLabelsRef.current = scheduleSmartLabels;

  const applyHoverHighlightRef = useRef(applyHoverHighlight);
  applyHoverHighlightRef.current = applyHoverHighlight;

  const fitAllVisibleRef = useRef(fitAllVisible);
  fitAllVisibleRef.current = fitAllVisible;

  const onTapNodeRef = useRef<(data: GraphNode) => void>(() => undefined);
  onTapNodeRef.current = (data: GraphNode) => {
    setSelectedNode(data);
    setSelectedEdge(null);
    setTooltip(null);
  };

  const onTapEdgeRef = useRef<(data: GraphEdge) => void>(() => undefined);
  onTapEdgeRef.current = (data: GraphEdge) => {
    setSelectedEdge(data);
    setSelectedNode(null);
    setTooltip(null);
  };

  const onTapCanvasRef = useRef<() => void>(() => undefined);
  onTapCanvasRef.current = () => {
    setSelectedNode(null);
    setSelectedEdge(null);
    setTooltip(null);
  };

  const onDblTapNodeRef = useRef<(data: GraphNode) => void>(() => undefined);
  onDblTapNodeRef.current = (data: GraphNode) => {
    if ((data.node_type || 'document') === 'document') {
      void apiOpenNative(data.id, 'archive')
        .then((res) => notify(t('openFileOk', { name: res.filename }), 'ok'))
        .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
    }
  };

  const onContextMenuNodeRef = useRef<(data: GraphNode, x: number, y: number) => void>(() => undefined);
  onContextMenuNodeRef.current = (data: GraphNode, x: number, y: number) => {
    setSelectedNode(data);
    setSelectedEdge(null);
    setTooltip(null);
    setContextMenu({ x, y, node: data });
  };

  // Mount single Cytoscape instance + ResizeObserver + smooth pointer/touch handlers
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    container.style.cursor = 'grab';

    const cy = cytoscape({
      container,
      elements: [],
      style: buildCyStylesheet(theme, 0, colorBySubgraph, lastFontPxRef.current),
      minZoom: 0.12,
      maxZoom: 4.5,
      selectionType: 'single',
      boxSelectionEnabled: false,
    });
    cyRef.current = cy;

    // Smooth capture-phase wheel/trackpad pinch zoom without Cytoscape wheelSensitivity warning
    const handleWheelZoom = (e: WheelEvent) => {
      if (cy.destroyed()) return;
      e.preventDefault();
      e.stopPropagation();
      let dy = e.deltaY;
      if (e.deltaMode === 1) dy *= 16;
      else if (e.deltaMode === 2) dy *= container.clientHeight || 600;
      const clamped = Math.max(-120, Math.min(120, dy));
      const sens = e.ctrlKey ? 0.008 : 0.0024;
      const factor = Math.exp(-clamped * sens);
      const rect = container.getBoundingClientRect();
      const nextZoom = Math.max(cy.minZoom(), Math.min(cy.maxZoom(), cy.zoom() * factor));
      cy.stop(true, false);
      cy.zoom({
        level: nextZoom,
        renderedPosition: { x: e.clientX - rect.left, y: e.clientY - rect.top },
      });
    };
    container.addEventListener('wheel', handleWheelZoom, { passive: false, capture: true });

    const isCoarsePointer = () =>
      typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(pointer: coarse)').matches;

    cy.on('zoom pan', () => {
      setTooltip(null);
      setContextMenu(null);
      scheduleSmartLabelsRef.current();
    });
    cy.on('select unselect', () => {
      applyHoverHighlightRef.current(hoverNodeIdRef.current, hoverEdgeIdRef.current);
      scheduleSmartLabelsRef.current();
    });
    cy.on('tap', 'node', (evt) => {
      setContextMenu(null);
      onTapNodeRef.current(evt.target.data() as GraphNode);
    });
    cy.on('tap', 'edge', (evt) => {
      setContextMenu(null);
      onTapEdgeRef.current(evt.target.data() as GraphEdge);
    });
    cy.on('tap', (evt) => {
      if (evt.target === cy) {
        setContextMenu(null);
        onTapCanvasRef.current();
      }
    });
    cy.on('cxttap taphold', 'node', (evt) => {
      const targetNode = evt.target;
      cy.elements().unselect();
      targetNode.select();
      const rp = evt.renderedPosition || targetNode.renderedPosition();
      onContextMenuNodeRef.current(targetNode.data() as GraphNode, rp.x, rp.y);
    });
    cy.on('dbltap', 'node', (evt) => {
      onDblTapNodeRef.current(evt.target.data() as GraphNode);
    });
    cy.on('dbltap', (evt) => {
      if (evt.target === cy) {
        fitAllVisibleRef.current();
      }
    });
    cy.on('grab', 'node', () => {
      draggingNodeRef.current = true;
      setTooltip(null);
      setContextMenu(null);
      if (containerRef.current) containerRef.current.style.cursor = 'grabbing';
    });
    cy.on('dragfree', 'node', (evt) => {
      draggingNodeRef.current = false;
      positionsRef.current.set(evt.target.id(), { ...evt.target.position() });
      if (pinnedLayoutRef.current) {
        savePinnedPositions(positionsRef.current);
      }
      if (containerRef.current) containerRef.current.style.cursor = 'pointer';
      scheduleSmartLabelsRef.current();
    });
    cy.on('mouseover', 'node', (evt) => {
      if (draggingNodeRef.current) return;
      if (containerRef.current) containerRef.current.style.cursor = 'pointer';
      const id = evt.target.id();
      hoverNodeIdRef.current = id;
      hoverEdgeIdRef.current = null;
      applyHoverHighlightRef.current(id, null);
      scheduleSmartLabelsRef.current();
      if (!isCoarsePointer()) {
        const rp = evt.renderedPosition || evt.target.renderedPosition();
        setTooltip({
          kind: 'node',
          x: rp.x,
          y: rp.y,
          node: evt.target.data() as GraphNode,
        });
      }
    });
    cy.on('mouseout', 'node', () => {
      if (containerRef.current) containerRef.current.style.cursor = 'grab';
      hoverNodeIdRef.current = null;
      applyHoverHighlightRef.current(null, hoverEdgeIdRef.current);
      scheduleSmartLabelsRef.current();
      setTooltip(null);
    });
    cy.on('mouseover', 'edge', (evt) => {
      if (draggingNodeRef.current) return;
      if (containerRef.current) containerRef.current.style.cursor = 'pointer';
      const id = evt.target.id();
      hoverEdgeIdRef.current = id;
      hoverNodeIdRef.current = null;
      applyHoverHighlightRef.current(null, id);
      if (!isCoarsePointer()) {
        const rp = evt.renderedPosition || { x: cy.width() / 2, y: cy.height() / 2 };
        setTooltip({
          kind: 'edge',
          x: rp.x,
          y: rp.y,
          edge: evt.target.data() as GraphEdge,
        });
      }
    });
    cy.on('mouseout', 'edge', () => {
      if (containerRef.current) containerRef.current.style.cursor = 'grab';
      hoverEdgeIdRef.current = null;
      applyHoverHighlightRef.current(hoverNodeIdRef.current, null);
      setTooltip(null);
    });

    const ro =
      typeof ResizeObserver !== 'undefined'
        ? new ResizeObserver(() => {
            if (!cyRef.current || cyRef.current.destroyed()) return;
            cyRef.current.resize();
            scheduleSmartLabelsRef.current();
          })
        : null;
    ro?.observe(container);

    return () => {
      container.removeEventListener('wheel', handleWheelZoom, { capture: true });
      ro?.disconnect();
      if (labelRafRef.current !== null) {
        window.cancelAnimationFrame(labelRafRef.current);
        labelRafRef.current = null;
      }
      fetchAbortRef.current?.abort();
      if (layoutRef.current) {
        layoutRef.current.stop();
        layoutRef.current = null;
      }
      cy.stop(true, false);
      cy.removeAllListeners();
      cy.destroy();
      cyRef.current = null;
      prevNodeSetKeyRef.current = '';
    };
  }, []);

  // Trigger smart labels whenever labelMode changes
  useEffect(() => {
    scheduleSmartLabels();
  }, [labelMode, scheduleSmartLabels]);

  // Resize Cytoscape cleanly on fullscreen/inspector collapse toggles
  useEffect(() => {
    const prevOverflow = document.body.style.overflow;
    if (isFullscreen) {
      document.body.style.overflow = 'hidden';
    }
    const id = window.requestAnimationFrame(() => {
      const cy = cyRef.current;
      if (!cy || cy.destroyed()) return;
      cy.resize();
      scheduleSmartLabels();
    });
    return () => {
      window.cancelAnimationFrame(id);
      if (isFullscreen) {
        document.body.style.overflow = prevOverflow;
      }
    };
  }, [isFullscreen, inspectorCollapsed, inspectorSize.size, canvasHeightSize.size, scheduleSmartLabels]);

  // Close context menu on outside pointerdown
  useEffect(() => {
    if (!contextMenu) return;
    const onPointerDown = (e: PointerEvent) => {
      if (!contextMenuRef.current?.contains(e.target as Node | null)) {
        setContextMenu(null);
      }
    };
    window.addEventListener('pointerdown', onPointerDown);
    return () => window.removeEventListener('pointerdown', onPointerDown);
  }, [contextMenu]);

  // Graph keyboard shortcuts (+, -, 0, Escape)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (addModalOpen || isEditableFocused()) return;
      if (e.key === 'Escape') {
        if (contextMenu) {
          e.preventDefault();
          setContextMenu(null);
        } else if (isFullscreen) {
          e.preventDefault();
          setIsFullscreen(false);
        } else if (selectedNode || selectedEdge) {
          e.preventDefault();
          clearSelection();
        }
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        zoomByFactor(1.22);
      } else if (e.key === '-') {
        e.preventDefault();
        zoomByFactor(1 / 1.22);
      } else if (e.key === '0') {
        e.preventDefault();
        fitAllVisible();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [addModalOpen, contextMenu, isFullscreen, selectedNode, selectedEdge, clearSelection, zoomByFactor, fitAllVisible]);

  // Theme / border coloring / node label type updates without re-running layout
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed()) return;
    const defaultBorder = palette.nodeBorder;
    const effLabelType: NodeLabelType = status?.modules?.smart_titles === false ? 'filename' : nodeLabelType;
    cy.style(buildCyStylesheet(theme, visibleGraph?.edges.length ?? 0, colorBySubgraph, lastFontPxRef.current));
    cy.batch(() => {
      cy.nodes().forEach((n) => {
        const isDoc = (n.data('node_type') || 'document') === 'document';
        const rawLabel =
          effLabelType === 'meaning' && isDoc
            ? String(n.data('display_title') || '').trim() || String(n.data('label') || '')
            : String(n.data('label') || '');
        n.data('subgraphColor', nodeSubgraphMap.get(n.id())?.color || defaultBorder);
        n.data('shortLabel', formatGraphNodeLabel(rawLabel, String(n.data('node_type') || 'document'), 36));
        n.data('fullLabel', formatGraphNodeLabel(rawLabel, String(n.data('node_type') || 'document'), 72));
      });
    });
    scheduleSmartLabels();
  }, [
    theme,
    colorBySubgraph,
    nodeSubgraphMap,
    palette.nodeBorder,
    visibleGraph?.edges.length,
    nodeLabelType,
    status?.modules?.smart_titles,
    scheduleSmartLabels,
  ]);

  // Elements diff & layout
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed() || !visibleGraph) return;

    setSelectedNode((cur) => {
      if (!cur) return null;
      return visibleGraph.nodes.find((n) => n.id === cur.id) || null;
    });
    setSelectedEdge((cur) => {
      if (!cur || cur.relation_id <= 0) return cur;
      return visibleGraph.edges.find((e) => e.relation_id === cur.relation_id) || null;
    });

    const defaultBorder = palette.nodeBorder;
    const seenEdgeIds = new Set<string>();
    const nextNodeIdsKey = visibleGraph.nodes
      .map((n) => n.id)
      .sort()
      .join('\0');
    const sameNodeSet =
      nextNodeIdsKey !== '' &&
      nextNodeIdsKey === prevNodeSetKeyRef.current &&
      cy.nodes().length === visibleGraph.nodes.length;

    const edgeElements = visibleGraph.edges.map((e) => {
      const id = getGraphEdgeElementId(e, seenEdgeIds);
      return {
        group: 'edges' as const,
        data: { ...e, id },
      };
    });

    if (sameNodeSet) {
      const nextEdgeMap = new Map(edgeElements.map((el) => [el.data.id, el]));
      cy.batch(() => {
        for (const n of visibleGraph.nodes) {
          const ele = cy.getElementById(n.id);
          if (ele && ele.nonempty()) {
            const effLabelType: NodeLabelType = status?.modules?.smart_titles === false ? 'filename' : nodeLabelType;
            ele.data(toNodeElementData(n, nodeSubgraphMap.get(n.id)?.color || defaultBorder, effLabelType));
          }
        }
        cy.edges().forEach((existingEdge) => {
          const next = nextEdgeMap.get(existingEdge.id());
          if (!next) {
            existingEdge.remove();
          } else {
            existingEdge.data(next.data);
            nextEdgeMap.delete(existingEdge.id());
          }
        });
        if (nextEdgeMap.size > 0) {
          cy.add(Array.from(nextEdgeMap.values()));
        }
      });
      cy.style(buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph, lastFontPxRef.current));
      applyHoverHighlight(hoverNodeIdRef.current, hoverEdgeIdRef.current);
      scheduleSmartLabels();
      return;
    }

    if (layoutRef.current) {
      layoutRef.current.stop();
      layoutRef.current = null;
    }

    cy.nodes().forEach((ele) => {
      positionsRef.current.set(ele.id(), { ...ele.position() });
    });

    const effLabelType: NodeLabelType = status?.modules?.smart_titles === false ? 'filename' : nodeLabelType;
    const nodeElements = visibleGraph.nodes.map((n) => ({
      group: 'nodes' as const,
      data: toNodeElementData(n, nodeSubgraphMap.get(n.id)?.color || defaultBorder, effLabelType),
    }));

    cy.batch(() => {
      cy.elements().remove();
      cy.add([...nodeElements, ...edgeElements]);
    });
    prevNodeSetKeyRef.current = nextNodeIdsKey;
    prevLayoutModeRef.current = layoutMode;
    cy.style(buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph, lastFontPxRef.current));

    if (visibleGraph.nodes.length === 0) return;

    let layoutOptions: cytoscape.LayoutOptions = buildLayoutOptions(layoutMode, visibleGraph.nodes.length);
    if (pinnedLayoutRef.current) {
      const saved = loadPinnedPositions();
      let matchedCount = 0;
      let sumX = 0;
      let sumY = 0;
      for (const n of visibleGraph.nodes) {
        const pt = saved[n.id];
        if (pt) {
          matchedCount += 1;
          sumX += pt.x;
          sumY += pt.y;
          positionsRef.current.set(n.id, { x: pt.x, y: pt.y });
        }
      }
      if (matchedCount >= Math.max(1, Math.ceil(visibleGraph.nodes.length * 0.5))) {
        const cx = sumX / matchedCount;
        const cyPos = sumY / matchedCount;
        let freshIdx = 0;
        const presetPositions: Record<string, cytoscape.Position> = {};
        for (const n of visibleGraph.nodes) {
          if (saved[n.id]) {
            presetPositions[n.id] = saved[n.id];
          } else {
            const angle = (freshIdx * 2.39996) % (Math.PI * 2);
            const r = 120 + freshIdx * 28;
            presetPositions[n.id] = { x: cx + Math.cos(angle) * r, y: cyPos + Math.sin(angle) * r };
            freshIdx += 1;
          }
        }
        layoutOptions = {
          name: 'preset',
          positions: presetPositions,
          fit: true,
          padding: 40,
          animate: false,
        } as cytoscape.LayoutOptions;
      }
    }

    const layout = cy.layout(layoutOptions);
    layoutRef.current = layout;

    layout.one('layoutstop', () => {
      if (layoutRef.current === layout) layoutRef.current = null;
      if (cy.destroyed()) return;
      cy.nodes().forEach((ele) => {
        positionsRef.current.set(ele.id(), { ...ele.position() });
      });
      if (pinnedLayoutRef.current) {
        savePinnedPositions(positionsRef.current);
      }
      applyHoverHighlight(hoverNodeIdRef.current, hoverEdgeIdRef.current);
      scheduleSmartLabels();

      if (focusDocId && appliedFocusDocRef.current !== focusDocId) {
        const target = cy.getElementById(focusDocId);
        if (target && target.nonempty()) {
          appliedFocusDocRef.current = focusDocId;
          cy.elements().unselect();
          target.select();
          const found = visibleGraph.nodes.find((x) => x.id === focusDocId) || null;
          setSelectedNode(found);
          setSelectedEdge(null);
          cy.animate(
            { center: { eles: target }, zoom: Math.max(cy.zoom(), 1.18) },
            { duration: 260, easing: 'ease-out' },
          );
        }
      }
    });
    layout.run();
  }, [visibleGraph]);

  // Re-run layout when user switches layout mode
  useEffect(() => {
    if (layoutMode === prevLayoutModeRef.current) return;
    prevLayoutModeRef.current = layoutMode;
    runLayoutNow(layoutMode, true);
  }, [layoutMode, runLayoutNow]);

  // Apply focusDocId when switching back to GraphView or changing focusDocId
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed() || !visibleGraph || !focusDocId || appliedFocusDocRef.current === focusDocId) return;
    const target = cy.getElementById(focusDocId);
    if (target && target.nonempty()) {
      appliedFocusDocRef.current = focusDocId;
      cy.elements().unselect();
      target.select();
      const found = visibleGraph.nodes.find((x) => x.id === focusDocId) || null;
      setSelectedNode(found);
      setSelectedEdge(null);
      zoomToNode(focusDocId);
    }
  }, [focusDocId, visibleGraph, zoomToNode]);

  // Apply search highlights, confidence/category filtering, and k-hop focus neighborhood
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || cy.destroyed() || !visibleGraph) return;

    cy.batch(() => {
      cy.elements().removeClass('dimmed search-match filtered-hidden');

      cy.edges().forEach((edge) => {
        const conf = Number(edge.data('confidence') ?? 1);
        const cat = String(edge.data('category') || '');
        if ((minConfidence > 0 && conf < minConfidence) || (categoryFilter && cat !== categoryFilter)) {
          edge.addClass('filtered-hidden');
        }
      });

      const hasSearch = debouncedSearch.length > 0;
      if (hasSearch) {
        cy.nodes().forEach((n) => {
          if (matchedNodeIds.has(n.id())) {
            n.addClass('search-match');
          }
        });
      }

      if (focusNeighborhood && focusNeighborhood.nodeIds.size > 0) {
        const keepIds = focusNeighborhood.nodeIds;
        cy.nodes().forEach((n) => {
          if (!keepIds.has(n.id())) n.addClass('dimmed');
        });
        cy.edges().forEach((e) => {
          if (!keepIds.has(e.source().id()) || !keepIds.has(e.target().id())) {
            e.addClass('dimmed');
          }
        });
      } else if (hasSearch) {
        cy.nodes().forEach((n) => {
          if (!matchedNodeIds.has(n.id())) n.addClass('dimmed');
        });
        cy.edges().forEach((e) => {
          if (!matchedNodeIds.has(e.source().id()) && !matchedNodeIds.has(e.target().id())) {
            e.addClass('dimmed');
          }
        });
      }
    });

    scheduleSmartLabels();
  }, [
    visibleGraph,
    minConfidence,
    categoryFilter,
    debouncedSearch,
    matchedNodeIds,
    focusNeighborhood,
    scheduleSmartLabels,
  ]);

  async function handleReviewEdge(edge: GraphEdge, action: ReviewAction, customNote?: string) {
    if (!edge.relation_id || auditingEdge) return;
    setAuditingEdge(true);
    try {
      const note = (customNote ?? edgeNoteDraft).trim();
      const res = await apiPost<{ ok: boolean; relation_id: number; status: GraphEdge['status']; verified_by?: string }>(
        `/api/relations/${edge.relation_id}/review`,
        { action, evidence_note: note },
      );

      if (action === 'verify') notify(t('graphEdgeVerifiedOk'), 'ok');
      else if (action === 'reject') notify(t('graphEdgeRejectedOk'), 'ok');
      else notify(t('resetEdge'), 'ok');

      const refreshed = await loadGraph();
      if (action === 'reject') {
        if (selectedEdge?.relation_id === edge.relation_id) {
          clearSelection();
        }
      } else if (selectedEdge?.relation_id === edge.relation_id) {
        const nextEdge = refreshed?.edges.find((item) => item.relation_id === edge.relation_id) || null;
        setSelectedEdge(
          nextEdge || {
            ...edge,
            status: res.status,
            verified_by: res.verified_by ?? '',
            evidence_note: note || edge.evidence_note,
          },
        );
      }
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setAuditingEdge(false);
    }
  }

  async function openAddRelationModal(preselectedSourceId?: string) {
    const defaultSource =
      preselectedSourceId ||
      (selectedNode && (selectedNode.node_type || 'document') === 'document' ? selectedNode.id : '');
    setRelSourceId(defaultSource);
    setRelTargetId('');
    setRelType('agent_related');
    setRelSharedValue('');
    setRelEvidenceNote('');
    setAddModalOpen(true);

    setPickerLoading(pickerDocs.length === 0);
    try {
      const docs = await apiGet<DocItem[]>('/api/documents?limit=1000');
      setPickerDocs(docs);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setPickerLoading(false);
    }
  }

  async function handleCreateRelation(e: React.FormEvent) {
    e.preventDefault();
    if (!relSourceId || !relTargetId || relSourceId === relTargetId || creatingRel) return;
    setCreatingRel(true);
    try {
      await apiPost<{ ok: boolean; added: number }>('/api/relations', {
        source_doc_id: relSourceId,
        target_doc_id: relTargetId,
        relation_type: relType || 'agent_related',
        shared_value: relSharedValue.trim() || 'manual',
        evidence_note: relEvidenceNote.trim(),
      });
      notify(t('graphEdgeVerifiedOk'), 'ok');
      setAddModalOpen(false);
      await loadGraph();
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    } finally {
      setCreatingRel(false);
    }
  }

  const selectedNodeSubgraph = selectedNode ? nodeSubgraphMap.get(selectedNode.id) || null : null;
  const selectedNodeIsDoc = Boolean(selectedNode && (selectedNode.node_type || 'document') === 'document');
  const selectedNodeExt = selectedNode ? extractFileExtBadge(selectedNode.filename) : '';
  const selectedNodeCanThumb = Boolean(
    selectedNodeIsDoc && selectedNode && RENDERABLE_THUMB_EXTS.has(getFileExtLower(selectedNode.filename)),
  );
  const selectedNodeThumbUrl = selectedNodeCanThumb && selectedNode
    ? `/api/documents/${encodeURIComponent(selectedNode.id)}/pages/1/render`
    : '';
  const showFloatingNodeCard = Boolean(selectedNode && (inspectorCollapsed || isFullscreen || !isDesktopLg));

  const matchedNodeList = useMemo(() => Array.from(matchedNodeIds), [matchedNodeIds]);

  useEffect(() => {
    setSearchMatchIdx(0);
  }, [debouncedSearch, matchedNodeList.length]);

  const stepSearchMatch = useCallback(
    (delta: 1 | -1) => {
      if (matchedNodeList.length === 0) return;
      const nextIdx = (searchMatchIdx + delta + matchedNodeList.length) % matchedNodeList.length;
      setSearchMatchIdx(nextIdx);
      const nextId = matchedNodeList[nextIdx];
      if (nextId) {
        selectGraphNodeById(nextId, true);
      }
    },
    [matchedNodeList, searchMatchIdx],
  );

  const togglePinLayout = useCallback(() => {
    setPinnedLayout((prev) => {
      const next = !prev;
      if (next) {
        const cy = cyRef.current;
        if (cy && !cy.destroyed()) {
          cy.nodes().forEach((ele) => {
            positionsRef.current.set(ele.id(), { ...ele.position() });
          });
        }
        savePinnedPositions(positionsRef.current);
      }
      return next;
    });
  }, [setPinnedLayout]);

  const handleRecheckNode = useCallback(
    async (docId: string) => {
      try {
        await apiPost(`/api/documents/${encodeURIComponent(docId)}/recheck`, {
          reason: 'Requested from Graph UI',
        });
        notify(t('recheckQueuedOk'), 'ok');
        await loadGraph();
      } catch (err) {
        notify(err instanceof Error ? err.message : String(err), 'err');
      }
    },
    [loadGraph, notify, t],
  );

  const tooltipStyle = useMemo(() => {
    if (!tooltip) return undefined;
    const cw = canvasCardRef.current?.clientWidth ?? 720;
    const ch = canvasCardRef.current?.clientHeight ?? 560;
    const cardW = 264;
    const left = Math.max(10, Math.min(cw - cardW - 10, tooltip.x + 14));
    const top = Math.max(40, Math.min(ch - 150, tooltip.y + 14));
    return { left, top, width: cardW };
  }, [tooltip]);

  const contextMenuStyle = useMemo(() => {
    if (!contextMenu) return undefined;
    const cw = canvasCardRef.current?.clientWidth ?? 720;
    const ch = canvasCardRef.current?.clientHeight ?? 560;
    const menuW = 224;
    const estH = 260;
    const left = Math.max(8, Math.min(cw - menuW - 8, contextMenu.x + 6));
    const top = Math.max(8, Math.min(ch - estH - 8, contextMenu.y + 6));
    return { left, top, width: menuW };
  }, [contextMenu]);

  return (
    <div className="space-y-3">
      {/* Primary Toolbar: Search, Layout, Label Mode, Filters Toggle, Actions */}
      <div
        className="space-y-2 rounded-xl border px-3 py-2.5 text-xs"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <div
              className="flex items-center gap-1.5 rounded-lg border px-2 py-1"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              <Search className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />
              <input
                type="text"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && matchedNodeList.length > 0) {
                    e.preventDefault();
                    stepSearchMatch(e.shiftKey ? -1 : 1);
                  }
                }}
                placeholder={t('filterDocsPlaceholder')}
                aria-label={t('filterDocsPlaceholder')}
                className="w-36 bg-transparent text-xs outline-none sm:w-48"
                style={{ color: 'var(--text)' }}
              />
              {debouncedSearch && (
                <div className="flex items-center gap-0.5">
                  <span
                    className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                  >
                    {matchedNodeList.length > 0
                      ? `${Math.min(searchMatchIdx + 1, matchedNodeList.length)}/${matchedNodeList.length}`
                      : `0/${visibleGraph?.nodes.length ?? 0}`}
                  </span>
                  {matchedNodeList.length > 1 && (
                    <>
                      <button
                        type="button"
                        aria-label={t('graphPrevMatchAria')}
                        title={t('graphPrevMatchAria')}
                        onClick={() => stepSearchMatch(-1)}
                        className="dv-hover rounded p-0.5"
                        style={{ color: 'var(--text-muted)' }}
                      >
                        <ChevronUp className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        aria-label={t('graphNextMatchAria')}
                        title={t('graphNextMatchAria')}
                        onClick={() => stepSearchMatch(1)}
                        className="dv-hover rounded p-0.5"
                        style={{ color: 'var(--text-muted)' }}
                      >
                        <ChevronDown className="h-3 w-3" />
                      </button>
                    </>
                  )}
                </div>
              )}
              {searchQuery && (
                <button
                  type="button"
                  aria-label={t('docPickerClearAria')}
                  onClick={() => setSearchQuery('')}
                  className="rounded p-0.5 transition-opacity hover:opacity-75"
                  style={{ color: 'var(--text-muted)' }}
                >
                  <X className="h-3 w-3" />
                </button>
              )}
            </div>

            {/* Layout Selector */}
            <label className="inline-flex items-center gap-1.5">
              <span className="hidden text-[11px] sm:inline" style={{ color: 'var(--text-muted)' }}>
                {t('graphLayoutLabel')}
              </span>
              <select
                value={layoutMode}
                onChange={(e) => setLayoutMode(e.target.value as LayoutMode)}
                aria-label={t('graphLayoutLabel')}
                className="rounded-lg border px-2 py-1.5"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              >
                <option value="cose">{t('graphLayoutForce')}</option>
                <option value="concentric">{t('graphLayoutConcentric')}</option>
                <option value="grid">{t('graphLayoutGrid')}</option>
                <option value="breadthfirst">{t('graphLayoutTree')}</option>
                <option value="circle">{t('graphLayoutCircle')}</option>
              </select>
            </label>

            {/* Preset Switcher (Documents / Orgs & Details / Meanings) */}
            {status?.modules?.semantic_graph !== false && (
              <div
                className="inline-flex items-center rounded-lg border p-0.5"
                role="group"
                aria-label={t('graphPresetDocuments')}
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                {([
                  ['documents', t('graphPresetDocuments')],
                  ['entities', t('graphPresetEntities')],
                  ['meanings', t('graphPresetMeanings')],
                ] as const).map(([pKey, lbl]) => {
                  const active = graphPreset === pKey;
                  return (
                    <button
                      key={pKey}
                      type="button"
                      aria-pressed={active}
                      onClick={() => {
                        setGraphPreset(pKey);
                        setActiveSubgraphId(null);
                      }}
                      className="rounded-md px-2 py-1 text-[11px] font-medium transition-colors"
                      style={{
                        background: active ? 'var(--accent-soft)' : 'transparent',
                        color: active ? 'var(--accent)' : 'var(--text-muted)',
                      }}
                    >
                      {lbl}
                    </button>
                  );
                })}
              </div>
            )}

            {/* Node Label Content Toggle (Meaning vs Filename) */}
            {status?.modules?.smart_titles !== false && (
              <div
                className="inline-flex items-center rounded-lg border p-0.5"
                role="group"
                aria-label={t('graphNodeLabelMeaning')}
                style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
              >
                {([
                  ['meaning', t('graphNodeLabelMeaning')],
                  ['filename', t('graphNodeLabelFilename')],
                ] as const).map(([lt, lbl]) => {
                  const active = nodeLabelType === lt;
                  return (
                    <button
                      key={lt}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setNodeLabelType(lt)}
                      className="rounded-md px-2 py-1 text-[11px] font-medium transition-colors"
                      style={{
                        background: active ? 'var(--accent-soft)' : 'transparent',
                        color: active ? 'var(--accent)' : 'var(--text-muted)',
                      }}
                    >
                      {lbl}
                    </button>
                  );
                })}
              </div>
            )}

            {/* Label Mode Segmented Control */}
            <div
              className="inline-flex items-center rounded-lg border p-0.5"
              role="group"
              aria-label={t('graphLabelsModeLabel')}
              style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
            >
              {([
                ['smart', t('graphLabelsSmart')],
                ['all', t('graphLabelsAll')],
                ['focus', t('graphLabelsFocus')],
              ] as const).map(([mode, lbl]) => {
                const active = labelMode === mode;
                return (
                  <button
                    key={mode}
                    type="button"
                    aria-pressed={active}
                    onClick={() => setLabelMode(mode)}
                    className="rounded-md px-2 py-1 text-[11px] font-medium transition-colors"
                    style={{
                      background: active ? 'var(--accent-soft)' : 'transparent',
                      color: active ? 'var(--accent)' : 'var(--text-muted)',
                    }}
                  >
                    {lbl}
                  </button>
                );
              })}
            </div>

            {/* Filters Toggle Button on smaller viewports */}
            <button
              type="button"
              aria-expanded={filtersExpanded}
              onClick={() => setFiltersExpanded((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium lg:hidden"
              style={{
                borderColor: activeFilterCount > 0 || filtersExpanded ? 'var(--accent)' : 'var(--border)',
                background: activeFilterCount > 0 || filtersExpanded ? 'var(--accent-soft)' : 'var(--bg)',
                color: activeFilterCount > 0 || filtersExpanded ? 'var(--accent)' : 'var(--text)',
              }}
            >
              <SlidersHorizontal className="h-3.5 w-3.5" />
              <span>{t('graphFiltersBtn')}</span>
              {activeFilterCount > 0 && (
                <span className="rounded-full px-1.5 text-[10px] font-bold text-white" style={{ background: 'var(--accent-solid)' }}>
                  {activeFilterCount}
                </span>
              )}
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {status?.modules?.orphan_triage !== false && (
              <button
                type="button"
                onClick={() => setOrphanModalOpen(true)}
                className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-opacity hover:opacity-85"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                title={t('orphanModalTitle')}
              >
                <Unlink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                {t('orphanToolbarBtn')}
              </button>
            )}

            <button
              type="button"
              onClick={() => void openAddRelationModal()}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-opacity hover:opacity-85"
              style={{ borderColor: 'var(--accent)', background: 'var(--accent-soft)', color: 'var(--accent)' }}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('addRelation')}
            </button>

            {(selectedNode || matchedNodeIds.size > 0) && (
              <button
                type="button"
                onClick={() => fitSelection(matchedNodeIds.size > 0 && !selectedNode ? matchedNodeIds : undefined)}
                className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-opacity hover:opacity-85"
                style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                title={selectedNode ? selectedNode.filename : t('graphFitBtn')}
                aria-label={t('graphFitBtn')}
              >
                <Crosshair className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                <span className="max-w-28 truncate">
                  {selectedNode ? selectedNode.filename : `${matchedNodeIds.size}/${visibleGraph?.nodes.length ?? 0}`}
                </span>
              </button>
            )}

            <button
              type="button"
              onClick={fitAllVisible}
              className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-opacity hover:opacity-85"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
            >
              <Scan className="h-3.5 w-3.5" />
              {t('graphFitBtn')}
            </button>

            <button
              type="button"
              disabled={rebuilding}
              onClick={async () => {
                setRebuilding(true);
                try {
                  await apiPost('/api/relations/rebuild');
                  notify(t('graphRebuiltOk'), 'ok');
                  await loadGraph();
                } catch (err) {
                  notify(err instanceof Error ? err.message : String(err), 'err');
                } finally {
                  setRebuilding(false);
                }
              }}
              className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-50"
              style={{ background: 'var(--accent-solid)' }}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${rebuilding ? 'animate-spin' : ''}`} />
              {t('graphRebuildBtn')}
            </button>
          </div>
        </div>

        {/* Filter Controls Row (always visible on lg+, collapsible on mobile/tablet) */}
        <div className={`${filtersExpanded ? 'flex' : 'hidden lg:flex'} flex-wrap items-center gap-2 border-t pt-2`} style={{ borderColor: 'var(--border)' }}>
          <select
            value={topicFilter}
            onChange={(e) => {
              setTopicFilter(e.target.value);
              setActiveSubgraphId(null);
            }}
            aria-label={t('graphAllFolders', { count: graph?.doc_node_count ?? 0 })}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">{t('graphAllFolders', { count: graph?.doc_node_count ?? 0 })}</option>
            {folders.map((f) => (
              <option key={f.path} value={f.path}>
                {'— '.repeat(Math.max(0, f.depth - 1)) + (f.depth === 1 ? topicLabel(f.path) : f.name)} ({f.total_doc_count})
              </option>
            ))}
          </select>

          <select
            value={relationFilter}
            onChange={(e) => {
              setRelationFilter(e.target.value);
              setActiveSubgraphId(null);
            }}
            aria-label={t('graphAllRelations', { count: graph?.edge_count ?? 0 })}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">{t('graphAllRelations', { count: graph?.edge_count ?? 0 })}</option>
            {(graph?.relation_types || []).map((rt) => (
              <option key={rt} value={rt}>
                {formatRelationTypeOption(rt)}
              </option>
            ))}
          </select>

          <select
            value={statusFilter}
            onChange={(e) => {
              const next = e.target.value as EdgeStatusFilter;
              setStatusFilter(next);
              if (next === 'proposed' && !includeProposed) {
                setIncludeProposed(true);
              }
            }}
            aria-label={t('relationStatusPrefix')}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">{t('filterAll')}</option>
            <option value="verified">{t('filterVerified')}</option>
            <option value="auto">auto</option>
            <option value="proposed">{t('graphProposedToggle', { count: graph?.proposed_edge_count ?? 0 })}</option>
          </select>

          <select
            value={String(minConfidence)}
            onChange={(e) => setMinConfidence(Number(e.target.value))}
            aria-label={t('graphConfidenceLabel')}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            {CONFIDENCE_PRESETS.map((c) => (
              <option key={c} value={String(c)}>
                {c === 0 ? `${t('graphConfidenceLabel')}: ${t('filterAll')}` : `${t('graphConfidenceLabel')} ≥ ${c.toFixed(2)}`}
              </option>
            ))}
          </select>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeProposed} onChange={(e) => setIncludeProposed(e.target.checked)} />
            {t('graphProposedToggle', { count: graph?.proposed_edge_count ?? 0 })}
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeEntities} onChange={(e) => setIncludeEntities(e.target.checked)} />
            <Layers className="h-3.5 w-3.5" />
            {t('graphEntitiesToggle')}
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeTopics} onChange={(e) => setIncludeTopics(e.target.checked)} />
            {t('graphTopicsToggle')}
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={hideSemantic} onChange={(e) => setHideSemantic(e.target.checked)} />
            {t('graphHideSemantic')}
          </label>

          <div
            className="inline-flex items-center gap-1 rounded-lg border px-2 py-1"
            style={{ borderColor: egoFocus ? 'var(--accent)' : 'var(--border)', background: egoFocus ? 'var(--accent-soft)' : 'transparent' }}
          >
            <label className="inline-flex cursor-pointer items-center gap-1.5">
              <input type="checkbox" checked={egoFocus} onChange={(e) => setEgoFocus(e.target.checked)} />
              <Focus className="h-3.5 w-3.5" />
              <span>{t('graphEgoFocus')}</span>
            </label>
            <div className="ml-1 inline-flex items-center gap-0.5 rounded border p-0.5" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
              {([1, 2, 3] as const).map((d) => (
                <button
                  key={d}
                  type="button"
                  onClick={() => {
                    setFocusDepth(d);
                    if (selectedNode) {
                      egoFitPendingRef.current = true;
                      setEgoFocus(true);
                    }
                  }}
                  className="rounded px-1.5 py-0.5 text-[10px] font-semibold transition-colors"
                  style={{
                    background: focusDepth === d && egoFocus ? 'var(--accent-solid)' : 'transparent',
                    color: focusDepth === d && egoFocus ? '#ffffff' : 'var(--text-muted)',
                  }}
                >
                  {d}-hop
                </button>
              ))}
            </div>
          </div>
        </div>
      </div>

      {/* Subgraph Cluster Chips Bar */}
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-xs"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="inline-flex items-center gap-1 font-semibold">
            <GitBranch className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
            {t('graphSubgraphsLabel', { count: subgraphs.length })}
          </span>

          <button
            type="button"
            onClick={() => {
              setSubgraphMode('component');
              setActiveSubgraphId(null);
            }}
            className="rounded-md px-2 py-1 text-[11px] font-medium"
            style={{
              background: subgraphMode === 'component' ? 'var(--accent-soft)' : 'var(--surface-alt)',
              color: subgraphMode === 'component' ? 'var(--accent)' : 'var(--text-muted)',
            }}
          >
            {t('graphModeConnected')}
          </button>
          <button
            type="button"
            onClick={() => {
              setSubgraphMode('folder');
              setActiveSubgraphId(null);
            }}
            className="rounded-md px-2 py-1 text-[11px] font-medium"
            style={{
              background: subgraphMode === 'folder' ? 'var(--accent-soft)' : 'var(--surface-alt)',
              color: subgraphMode === 'folder' ? 'var(--accent)' : 'var(--text-muted)',
            }}
          >
            {t('graphModeFolders')}
          </button>

          <button
            type="button"
            onClick={() => openSubgraph(null)}
            className="ml-1 rounded-md border px-2 py-1 text-[11px] font-medium"
            style={{
              borderColor: activeSubgraphId === null ? 'var(--accent)' : 'var(--border)',
              background: activeSubgraphId === null ? 'var(--accent-soft)' : 'var(--bg)',
              color: activeSubgraphId === null ? 'var(--accent)' : 'var(--text)',
            }}
          >
            {t('graphWholeGraphBtn', { nodes: graph?.nodes.length ?? 0, edges: graph?.edges.length ?? 0 })}
          </button>

          {(showAllSubgraphs
            ? subgraphs
            : (() => {
                const top = subgraphs.slice(0, 8);
                if (activeSubgraphId && !top.some((s) => s.id === activeSubgraphId)) {
                  const activeObj = subgraphs.find((s) => s.id === activeSubgraphId);
                  if (activeObj) return [...top, activeObj];
                }
                return top;
              })()
          ).map((sg) => {
            const active = activeSubgraphId === sg.id;
            return (
              <button
                key={sg.id}
                type="button"
                onClick={() => openSubgraph(active ? null : sg.id)}
                className="inline-flex max-w-64 items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] font-medium"
                style={{
                  borderColor: active ? sg.color : 'var(--border)',
                  background: active ? 'var(--accent-soft)' : 'var(--bg)',
                  color: active ? 'var(--text)' : 'var(--text-muted)',
                }}
                title={`${sg.title}: ${t('graphExplorerItemCounts', { docs: sg.docNodes.length, edges: sg.edges.length })}`}
              >
                <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: sg.color }} />
                <span className="truncate">{sg.title}</span>
                <span className="shrink-0 opacity-75">
                  ({sg.docNodes.length}/{sg.edges.length})
                </span>
              </button>
            );
          })}
          {subgraphs.length > 8 && (
            <button
              type="button"
              onClick={() => setShowAllSubgraphs((prev) => !prev)}
              className="rounded-md border px-2 py-1 text-[11px] font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--accent)' }}
            >
              {showAllSubgraphs
                ? t('graphShowLessSubgraphs')
                : t('graphShowAllSubgraphs', { count: subgraphs.length - 8 })}
            </button>
          )}
        </div>

        <div className="flex items-center gap-3">
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
            <input type="checkbox" checked={colorBySubgraph} onChange={(e) => setColorBySubgraph(e.target.checked)} />
            {t('graphColorBySubgraph')}
          </label>
          <button
            type="button"
            aria-pressed={showLegend}
            onClick={() => setShowLegend((prev) => !prev)}
            className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px]"
            style={{
              borderColor: showLegend ? 'var(--accent)' : 'var(--border)',
              background: showLegend ? 'var(--accent-soft)' : 'var(--bg)',
              color: showLegend ? 'var(--accent)' : 'var(--text-muted)',
            }}
          >
            <Info className="h-3 w-3" />
            {t('graphLegendBtn')}
          </button>
        </div>
      </div>

      {/* Fullscreen Backdrop */}
      {isFullscreen && (
        <div
          className="fixed inset-0 z-30 bg-slate-950/60 backdrop-blur-xs"
          onClick={() => setIsFullscreen(false)}
          aria-hidden="true"
        />
      )}

      {/* Main Resizable Canvas + Inspector Layout */}
      <div className="flex flex-col gap-3 lg:flex-row lg:items-stretch lg:gap-0">
        <div className="flex min-w-0 flex-1 flex-col">
          <div
            ref={canvasCardRef}
            onContextMenu={(e) => e.preventDefault()}
            className={
              isFullscreen
                ? 'fixed inset-3 z-40 flex flex-col overflow-hidden rounded-xl border shadow-2xl'
                : 'relative overflow-hidden rounded-xl border'
            }
            style={{
              background: 'var(--surface)',
              borderColor: 'var(--border)',
              height: isFullscreen ? undefined : `${canvasHeightSize.size}px`,
            }}
          >
            <div ref={containerRef} className="dv-graph-canvas h-full w-full flex-1" />

            {/* Top-left Status Overlay */}
            <div
              className="pointer-events-none absolute top-2.5 left-3 hidden max-w-[55%] flex-wrap items-center gap-2 rounded-md border px-2 py-1 text-[11px] sm:flex"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text-muted)', opacity: 0.92 }}
            >
              {activeSubgraph ? (
                <>
                  <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: activeSubgraph.color }} />
                  <strong className="truncate" style={{ color: 'var(--text)' }}>{activeSubgraph.title}</strong>
                  <span>
                    {t('graphActiveSubgraphOverlay', {
                      nodes: visibleGraph?.nodes.length ?? 0,
                      edges: visibleEdgesFiltered.length,
                    })}
                  </span>
                </>
              ) : (
                <span>
                  {t('graphAllSubgraphsOverlay', {
                    subgraphs: subgraphs.length,
                    nodes: visibleGraph?.nodes.length ?? 0,
                    edges: visibleEdgesFiltered.length,
                  })}
                </span>
              )}
              {loading && (
                <span className="inline-flex items-center gap-1" style={{ color: 'var(--accent)' }}>
                  <RefreshCw className="h-3 w-3 animate-spin" />
                </span>
              )}
            </div>

            {/* Top-right Floating Canvas Controls */}
            <div
              className="absolute top-2.5 right-2.5 flex items-center gap-0.5 rounded-lg border p-1 shadow-sm"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
            >
              <button
                type="button"
                onClick={() => zoomByFactor(1 / 1.25)}
                title={t('zoomOutAria')}
                aria-label={t('zoomOutAria')}
                className="dv-hover rounded p-1.5"
              >
                <Minus className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={resetZoom100}
                title={t('zoomResetAria')}
                aria-label={t('zoomResetAria')}
                className="dv-hover min-w-11 rounded px-1.5 py-1 text-[11px] font-medium"
                style={{ color: 'var(--text)' }}
              >
                {zoomPct}%
              </button>
              <button
                type="button"
                onClick={() => zoomByFactor(1.25)}
                title={t('zoomInAria')}
                aria-label={t('zoomInAria')}
                className="dv-hover rounded p-1.5"
              >
                <Plus className="h-3.5 w-3.5" />
              </button>
              <span className="mx-0.5 h-4 w-px" style={{ background: 'var(--border)' }} aria-hidden="true" />
              <button
                type="button"
                onClick={fitAllVisible}
                title={t('graphFitBtn')}
                aria-label={t('graphFitBtn')}
                className="dv-hover rounded p-1.5"
              >
                <Scan className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={() => runLayoutNow(layoutMode, true)}
                title={t('graphRelayoutBtn')}
                aria-label={t('graphRelayoutBtn')}
                className="dv-hover rounded p-1.5"
              >
                <RotateCcw className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                aria-pressed={pinnedLayout}
                onClick={togglePinLayout}
                title={pinnedLayout ? t('graphUnpinLayoutBtn') : t('graphPinLayoutBtn')}
                aria-label={pinnedLayout ? t('graphUnpinLayoutBtn') : t('graphPinLayoutBtn')}
                className="dv-hover rounded p-1.5"
                style={{
                  background: pinnedLayout ? 'var(--accent-soft)' : 'transparent',
                  color: pinnedLayout ? 'var(--accent)' : 'var(--text)',
                }}
              >
                {pinnedLayout ? <Pin className="h-3.5 w-3.5" /> : <PinOff className="h-3.5 w-3.5" />}
              </button>
              {isDesktopLg && !isFullscreen && (
                <button
                  type="button"
                  onClick={() => setInspectorCollapsed((v) => !v)}
                  title={inspectorCollapsed ? t('showInspectorBtn') : t('hideInspectorBtn')}
                  aria-label={inspectorCollapsed ? t('showInspectorBtn') : t('hideInspectorBtn')}
                  className="dv-hover rounded p-1.5"
                  style={{ color: inspectorCollapsed ? 'var(--accent)' : 'var(--text)' }}
                >
                  {inspectorCollapsed ? <PanelRightOpen className="h-3.5 w-3.5" /> : <PanelRightClose className="h-3.5 w-3.5" />}
                </button>
              )}
              <button
                type="button"
                onClick={() => setIsFullscreen((v) => !v)}
                title={isFullscreen ? t('exitFullscreenBtn') : t('fullscreenBtn')}
                aria-label={isFullscreen ? t('exitFullscreenBtn') : t('fullscreenBtn')}
                className="dv-hover rounded p-1.5"
                style={{ color: isFullscreen ? 'var(--accent)' : 'var(--text)' }}
              >
                {isFullscreen ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
              </button>
            </div>

            {/* Hover Tooltip (desktop pointer only) */}
            {tooltip && tooltipStyle && (
              <div
                className="pointer-events-none absolute z-20 rounded-lg border p-2.5 text-[11px] shadow-lg"
                style={{
                  ...tooltipStyle,
                  background: 'var(--surface)',
                  borderColor: 'var(--border)',
                  color: 'var(--text)',
                }}
              >
                {tooltip.kind === 'node' && tooltip.node && (
                  <div className="space-y-1">
                    <div className="flex items-start justify-between gap-1.5">
                      <div className="min-w-0 flex-1 break-words font-semibold [overflow-wrap:anywhere]">
                        {tooltip.node.filename}
                      </div>
                      {extractFileExtBadge(tooltip.node.filename) && (
                        <span
                          className="shrink-0 rounded px-1 py-0.5 text-[9px] font-bold"
                          style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
                          {extractFileExtBadge(tooltip.node.filename)}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                      <span>{topicLabel(tooltip.node.topic)}</span>
                      {tooltip.node.doc_date && <span>· {tooltip.node.doc_date}</span>}
                    </div>
                    {(tooltip.node.node_type || 'document') === 'document' && (
                      <div className="flex flex-wrap items-center gap-2 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                        <ReviewStatusBadge
                          analysisStatus={tooltip.node.analysis_status}
                          qualityTier={tooltip.node.quality_tier}
                          compact
                        />
                        <span>{t('pagesShort', { count: tooltip.node.page_count })}</span>
                        <span>{t('graphDegreeCount', { count: tooltip.node.degree })}</span>
                      </div>
                    )}
                    {tooltip.node.summary && (
                      <p className="line-clamp-2 text-[10px] leading-snug" style={{ color: 'var(--text-muted)' }}>
                        {tooltip.node.summary}
                      </p>
                    )}
                    <div className="pt-0.5 text-[9px]" style={{ color: 'var(--accent)' }}>
                      {t('graphTooltipHint')}
                    </div>
                  </div>
                )}
                {tooltip.kind === 'edge' && tooltip.edge && (
                  <div className="space-y-1">
                    <div className="font-semibold">
                      {tooltip.edge.relation_label || tooltip.edge.relation_type}
                    </div>
                    <div className="break-words text-[10px] [overflow-wrap:anywhere]" style={{ color: 'var(--text-muted)' }}>
                      {tooltip.edge.source_filename} ↔ {tooltip.edge.target_filename}
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                      <code>{tooltip.edge.shared_value}</code>
                      <span>· {tooltip.edge.status}</span>
                      <span>· {Number(tooltip.edge.confidence).toFixed(2)}</span>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Node Context Menu (right-click / touch long-press) */}
            {contextMenu && contextMenuStyle && (
              <div
                ref={contextMenuRef}
                role="menu"
                className="absolute z-30 max-w-56 overflow-hidden rounded-xl border p-1 text-xs shadow-xl"
                style={{
                  ...contextMenuStyle,
                  background: 'var(--surface)',
                  borderColor: 'var(--border)',
                  color: 'var(--text)',
                }}
              >
                <div
                  className="flex items-center justify-between gap-1.5 border-b px-2.5 py-1.5"
                  style={{ borderColor: 'var(--border)' }}
                >
                  <span className="min-w-0 flex-1 truncate text-[11px] font-semibold">
                    {contextMenu.node.filename}
                  </span>
                  {extractFileExtBadge(contextMenu.node.filename) && (
                    <span
                      className="shrink-0 rounded px-1 py-0.5 text-[9px] font-bold"
                      style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                    >
                      {extractFileExtBadge(contextMenu.node.filename)}
                    </span>
                  )}
                </div>

                {(contextMenu.node.node_type || 'document') === 'document' ? (
                  <>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        onOpenDoc(nid, 1, 'preview');
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <Eye className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('previewTab')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        onOpenDoc(nid, 1, 'overview');
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <FileSearch className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      {t('graphExtractedBtn')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        void apiOpenNative(nid, 'archive')
                          .then((r) => notify(t('openFileOk', { name: r.filename }), 'ok'))
                          .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      {t('openOnPcBtn')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        void apiRevealInOs(nid, 'archive')
                          .then((r) => notify(t('showInFolderOk', { name: r.filename }), 'ok'))
                          .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <FolderOpen className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                      {t('showInFolderTitle')}
                    </button>
                    <div className="my-1 border-t" style={{ borderColor: 'var(--border)' }} />
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setContextMenu(null);
                        egoFitPendingRef.current = true;
                        setEgoFocus((prev) => !prev);
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <Focus className="h-3.5 w-3.5" style={{ color: egoFocus ? 'var(--accent)' : 'var(--text-muted)' }} />
                      {t('graphEgoFocus')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        void openAddRelationModal(nid);
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <Plus className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('addRelation')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        void handleRecheckNode(nid);
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <RefreshCw className="h-3.5 w-3.5" style={{ color: 'var(--warn)' }} />
                      {t('recheckAiBtn')}
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        const nid = contextMenu.node.id;
                        setContextMenu(null);
                        zoomToNode(nid);
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <ZoomIn className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                      {t('graphFitBtn')}
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      onClick={() => {
                        setContextMenu(null);
                        egoFitPendingRef.current = true;
                        setEgoFocus((prev) => !prev);
                      }}
                      className="dv-hover flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left"
                    >
                      <Focus className="h-3.5 w-3.5" style={{ color: egoFocus ? 'var(--accent)' : 'var(--text-muted)' }} />
                      {t('graphEgoFocus')}
                    </button>
                  </>
                )}
              </div>
            )}

            {/* Floating On-Canvas Selected Node Quick-Card (when inspector collapsed, fullscreen, or mobile/tablet) */}
            {showFloatingNodeCard && selectedNode && (
              <div
                className="absolute right-3 bottom-9 left-3 z-20 mx-auto max-w-md rounded-xl border p-3 text-xs shadow-xl sm:right-auto sm:left-3"
                style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text)' }}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate font-semibold">{selectedNode.filename}</span>
                      {selectedNodeExt && (
                        <span
                          className="shrink-0 rounded px-1 py-0.5 text-[9px] font-bold"
                          style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
                          {selectedNodeExt}
                        </span>
                      )}
                    </div>
                    <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                      <span>{topicLabel(selectedNode.topic)}</span>
                      {selectedNode.doc_date && <span>· {selectedNode.doc_date}</span>}
                      <span>· {t('graphDegreeCount', { count: selectedNode.degree })}</span>
                    </div>
                  </div>
                  <button
                    type="button"
                    aria-label={t('closeBtnAria')}
                    onClick={clearSelection}
                    className="shrink-0 rounded p-0.5 hover:bg-black/10"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
                {selectedNode.summary && (
                  <p className="mt-1.5 line-clamp-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {selectedNode.summary}
                  </p>
                )}
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {selectedNodeIsDoc && (
                    <>
                      <button
                        type="button"
                        onClick={() => onOpenDoc(selectedNode.id, 1, 'preview')}
                        className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-white"
                        style={{ background: 'var(--accent-solid)' }}
                      >
                        <Eye className="h-3 w-3" />
                        {t('previewTab')}
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          void apiOpenNative(selectedNode.id, 'archive')
                            .then((r) => notify(t('openFileOk', { name: r.filename }), 'ok'))
                            .catch((e) => notify(e instanceof Error ? e.message : String(e), 'err'))
                        }
                        className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium"
                        style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                      >
                        <ExternalLink className="h-3 w-3" />
                        {t('openOnPcBtn')}
                      </button>
                    </>
                  )}
                  <button
                    type="button"
                    onClick={() => {
                      if (isFullscreen) setIsFullscreen(false);
                      if (isDesktopLg && inspectorCollapsed) setInspectorCollapsed(false);
                      if (!isDesktopLg) {
                        window.setTimeout(() => {
                          inspectorAsideRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' });
                        }, 60);
                      }
                    }}
                    className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px] font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--accent)' }}
                  >
                    <PanelRightOpen className="h-3 w-3" />
                    {t('detailsBtn')}
                  </button>
                </div>
              </div>
            )}

            {/* Bottom Hint Overlay */}
            <div
              className="pointer-events-none absolute bottom-2 left-3 rounded border px-2 py-0.5 text-[10px]"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text-muted)', opacity: 0.9 }}
            >
              {t('graphCanvasHint')}
            </div>
          </div>

          {/* Horizontal Canvas Height Resize Handle */}
          {!isFullscreen && (
            <ResizableHandle
              orientation="horizontal"
              value={canvasHeightSize.size}
              min={360}
              max={1100}
              onChange={canvasHeightSize.setSize}
              onReset={canvasHeightSize.reset}
              ariaLabel={t('resizeCanvasHeightAria')}
            />
          )}

          {/* Edge Confidence & Relation-Type Legend */}
          {showLegend && (
            <div
              className="mt-1 flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-[11px]"
              style={{ background: 'var(--surface)', borderColor: 'var(--border)', color: 'var(--text-muted)' }}
            >
              <div className="flex flex-wrap items-center gap-1.5">
                {CATEGORY_ORDER.map((cat) => {
                  const count = categoryBreakdown[cat] ?? 0;
                  if (count === 0 && (cat === 'entity_hub' || cat === 'topic_hub')) return null;
                  const active = categoryFilter === cat;
                  return (
                    <button
                      key={cat}
                      type="button"
                      onClick={() => setCategoryFilter(active ? '' : cat)}
                      className="inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 transition-colors"
                      style={{
                        borderColor: active ? palette.categoryColors[cat] : 'var(--border)',
                        background: active ? 'var(--accent-soft)' : 'var(--bg)',
                        color: active ? 'var(--text)' : 'var(--text-muted)',
                      }}
                    >
                      <span
                        className="inline-block h-0.5 w-3.5 rounded-full"
                        style={
                          cat === 'semantic'
                            ? { background: 'transparent', borderTop: `2px dashed ${palette.categoryColors[cat]}` }
                            : { background: palette.categoryColors[cat] }
                        }
                      />
                      <span>{formatCategoryLabel(cat)}</span>
                      <span className="opacity-70">({count})</span>
                    </button>
                  );
                })}
              </div>

              <div className="flex flex-wrap items-center gap-3">
                <span className="inline-flex items-center gap-1.5">
                  <span className="inline-block h-0.5 w-4 rounded" style={{ background: 'var(--text)' }} />
                  <span>{t('filterVerified')} / auto</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="inline-block w-4 border-t-2 border-dashed" style={{ borderColor: 'var(--text-muted)' }} />
                  <span>{t('graphProposedToggle', { count: graph?.proposed_edge_count ?? 0 })}</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="inline-block h-[1.5px] w-2.5 rounded" style={{ background: 'var(--text-muted)' }} />
                  <span className="inline-block h-[3.5px] w-2.5 rounded" style={{ background: 'var(--text)' }} />
                  <span>{t('graphConfidenceLabel')} 0.5–1.0</span>
                </span>
                <span className="inline-flex items-center gap-1.5">
                  <span className="h-2.5 w-2.5 rounded-full" style={{ background: palette.docFill }} />
                  <span>{t('filterPending')}</span>
                  <span className="h-2.5 w-2.5 rounded-full" style={{ background: palette.verifiedFill }} />
                  <span>{t('filterVerified')}</span>
                  <span className="h-2.5 w-2.5 rounded-full" style={{ background: palette.recheckFill }} />
                  <span>{t('filterRecheck')}</span>
                </span>
              </div>
            </div>
          )}
        </div>

        {/* Vertical Resize Handle between Canvas & Inspector */}
        {isDesktopLg && !inspectorCollapsed && (
          <ResizableHandle
            orientation="vertical"
            invert
            value={inspectorSize.size}
            min={280}
            max={580}
            onChange={inspectorSize.setSize}
            onReset={inspectorSize.reset}
            ariaLabel={t('resizeInspectorAria')}
          />
        )}

        {/* Right Inspector Sidebar */}
        {(!isDesktopLg || !inspectorCollapsed) && (
          <aside
            ref={inspectorAsideRef}
            className="min-w-0 shrink-0 overflow-hidden rounded-xl border p-4 text-xs"
            style={{
              background: 'var(--surface)',
              borderColor: 'var(--border)',
              width: isDesktopLg ? `${inspectorSize.size}px` : '100%',
            }}
          >
            {selectedEdge ? (
              <div className="space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <div className="min-w-0 flex-1 break-words font-semibold [overflow-wrap:anywhere]">
                    {t('graphEdgeHeader', { label: selectedEdge.relation_label || selectedEdge.relation_type })}
                  </div>
                  <button
                    type="button"
                    onClick={clearSelection}
                    className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-0.5 text-[11px] transition-opacity hover:opacity-80"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text-muted)' }}
                  >
                    <ArrowLeft className="h-3 w-3" />
                    {t('backToList')}
                  </button>
                </div>

                <div className="space-y-1.5" style={{ color: 'var(--text-muted)' }}>
                  <div>
                    {t('graphFromLabel')}{' '}
                    <button
                      type="button"
                      onClick={() => selectGraphNodeById(selectedEdge.source)}
                      className="block w-full max-w-full break-words text-left font-semibold underline [overflow-wrap:anywhere]"
                      style={{ color: 'var(--text)' }}
                    >
                      {selectedEdge.source_filename}
                    </button>
                  </div>
                  <div>
                    {t('graphToLabel')}{' '}
                    <button
                      type="button"
                      onClick={() => selectGraphNodeById(selectedEdge.target)}
                      className="block w-full max-w-full break-words text-left font-semibold underline [overflow-wrap:anywhere]"
                      style={{ color: 'var(--text)' }}
                    >
                      {selectedEdge.target_filename}
                    </button>
                  </div>
                  <div>
                    {t('graphValueLabel')} <code>{selectedEdge.shared_value}</code>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span>{t('relationStatusPrefix')}</span>
                    <span
                      className="rounded px-1.5 py-0.5 text-[11px] font-semibold"
                      style={{
                        background:
                          selectedEdge.status === 'verified'
                            ? 'var(--ok-bg)'
                            : selectedEdge.status === 'proposed'
                              ? 'var(--warn-bg)'
                              : selectedEdge.status === 'rejected'
                                ? 'var(--danger-bg)'
                                : 'var(--surface-alt)',
                        color:
                          selectedEdge.status === 'verified'
                            ? 'var(--ok)'
                            : selectedEdge.status === 'proposed'
                              ? 'var(--warn)'
                              : selectedEdge.status === 'rejected'
                                ? 'var(--danger)'
                                : 'var(--text)',
                      }}
                    >
                      {selectedEdge.status}
                    </span>
                    <span>
                      ({t('graphConfidenceLabel')} {Number(selectedEdge.confidence).toFixed(2)})
                    </span>
                  </div>
                  {selectedEdge.relation_id > 0 && (
                    <div className="pt-1">
                      <textarea
                        rows={2}
                        value={edgeNoteDraft}
                        onChange={(e) => setEdgeNoteDraft(e.target.value)}
                        placeholder={t('notesDefaultTopic')}
                        className="w-full rounded-lg border p-2 text-[11px] outline-none"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                      />
                    </div>
                  )}
                  {selectedEdge.relation_id <= 0 && selectedEdge.evidence_note && (
                    <div className="rounded border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                      {selectedEdge.evidence_note}
                    </div>
                  )}
                </div>

                {selectedEdge.relation_id > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      disabled={auditingEdge || selectedEdge.status === 'verified'}
                      onClick={() => void handleReviewEdge(selectedEdge, 'verify')}
                      className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-45"
                      style={{ background: 'var(--ok-solid)' }}
                    >
                      <Check className="h-3.5 w-3.5" />
                      {t('verifyBtn')}
                    </button>
                    <button
                      type="button"
                      disabled={auditingEdge || selectedEdge.status === 'rejected'}
                      onClick={() => void handleReviewEdge(selectedEdge, 'reject')}
                      className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-45"
                      style={{ background: 'var(--danger-solid)' }}
                    >
                      <X className="h-3.5 w-3.5" />
                      {t('rejectBtn')}
                    </button>
                    <button
                      type="button"
                      disabled={auditingEdge || selectedEdge.status === 'auto'}
                      onClick={() => void handleReviewEdge(selectedEdge, 'reset')}
                      className="inline-flex items-center justify-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-45"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      {t('resetEdge')}
                    </button>
                  </div>
                )}
              </div>
            ) : selectedNode ? (
              <div className="space-y-3">
                <div className="space-y-1">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      {selectedNodeIsDoc && (
                        <ReviewStatusBadge
                          analysisStatus={selectedNode.analysis_status}
                          qualityTier={selectedNode.quality_tier}
                          compact
                        />
                      )}
                      {selectedNodeExt && (
                        <span
                          className="shrink-0 rounded px-1 py-0.5 text-[9px] font-bold"
                          style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                        >
                          {selectedNodeExt}
                        </span>
                      )}
                    </div>
                    <button
                      type="button"
                      onClick={clearSelection}
                      className="shrink-0 text-[11px] underline"
                      style={{ color: 'var(--text-muted)' }}
                    >
                      {t('backToList')}
                    </button>
                  </div>
                  <div className="break-words text-[13px] font-semibold leading-snug [overflow-wrap:anywhere]">
                    {selectedNode.display_title?.trim() || selectedNode.filename}
                  </div>
                  {selectedNode.display_title?.trim() && selectedNode.display_title.trim() !== selectedNode.filename && (
                    <div className="break-all font-mono text-[10px] [overflow-wrap:anywhere]" style={{ color: 'var(--text-muted)' }}>
                      {selectedNode.filename}
                    </div>
                  )}
                  {selectedNode.original_filename && selectedNode.original_filename !== selectedNode.filename && (
                    <div className="break-words text-[10px] [overflow-wrap:anywhere]" style={{ color: 'var(--text-muted)' }}>
                      {t('origFileLine')} {selectedNode.original_filename}
                    </div>
                  )}
                  <div className="flex flex-wrap items-center gap-1.5 break-words text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    <span>{topicLabel(selectedNode.topic)}</span>
                    {selectedNode.doc_date && <span>· {selectedNode.doc_date}</span>}
                    {selectedNode.doc_type && selectedNode.doc_type !== 'document' && <span>· {selectedNode.doc_type}</span>}
                    <span>· {t('graphDegreeCount', { count: selectedNode.degree })}</span>
                  </div>
                </div>

                {/* Page 1 Preview Thumbnail */}
                {selectedNodeThumbUrl && (
                  <GraphNodeThumbnail
                    src={selectedNodeThumbUrl}
                    alt={selectedNode.filename}
                    title={t('previewTab')}
                    onClick={() => onOpenDoc(selectedNode.id, 1, 'preview')}
                  />
                )}

                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => zoomToNode(selectedNode.id)}
                    className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px]"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
                  >
                    <ZoomIn className="h-3 w-3" style={{ color: 'var(--accent)' }} />
                    {t('graphFitBtn')}
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      egoFitPendingRef.current = true;
                      setEgoFocus((prev) => !prev);
                    }}
                    className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px]"
                    style={{
                      borderColor: egoFocus ? 'var(--accent)' : 'var(--border)',
                      background: egoFocus ? 'var(--accent-soft)' : 'var(--bg)',
                      color: egoFocus ? 'var(--accent)' : 'var(--text)',
                    }}
                  >
                    <Focus className="h-3 w-3" />
                    {focusDepth}-hop
                  </button>
                  {selectedNodeIsDoc && (
                    <button
                      type="button"
                      onClick={() => void openAddRelationModal(selectedNode.id)}
                      className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px]"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--accent)' }}
                    >
                      <Plus className="h-3 w-3" />
                      {t('addRelation')}
                    </button>
                  )}
                  {selectedNode.node_type === 'entity' && (
                    <button
                      type="button"
                      disabled={compilingDossier}
                      onClick={async () => {
                        setCompilingDossier(true);
                        try {
                          await apiPost('/api/dossiers/compile', {
                            entity_key: selectedNode.entity_key || selectedNode.filename,
                            title: selectedNode.display_title || selectedNode.label,
                            save: true,
                          });
                          notify(t('graphDossierCompiledOk'), 'ok');
                          await loadGraph();
                        } catch (err) {
                          notify(err instanceof Error ? err.message : String(err), 'err');
                        } finally {
                          setCompilingDossier(false);
                        }
                      }}
                      className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-[11px] font-medium text-white disabled:opacity-50"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      <BookOpen className="h-3 w-3" />
                      {t('graphCompileDossierBtn')}
                    </button>
                  )}
                </div>

                {selectedNodeSubgraph && (
                  <button
                    type="button"
                    onClick={() => openSubgraph(selectedNodeSubgraph.id)}
                    className="inline-flex max-w-full items-center gap-1.5 rounded-md border px-2 py-1 text-[11px]"
                    style={{ borderColor: selectedNodeSubgraph.color, background: 'var(--bg)' }}
                    title={t('graphIsolateTitle')}
                  >
                    <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: selectedNodeSubgraph.color }} />
                    <span className="truncate font-medium">{selectedNodeSubgraph.title}</span>
                    <span className="shrink-0 underline" style={{ color: 'var(--accent)' }}>
                      {t('graphOpenSubgraphBtn')}
                    </span>
                  </button>
                )}

                {selectedNodeIsDoc && (
                  <div className="space-y-1.5">
                    <div className="grid grid-cols-3 gap-1.5 text-center text-[11px]">
                      <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <div className="font-semibold">{selectedNode.page_count}</div>
                        <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          {t('graphPagesMini')}
                        </div>
                      </div>
                      <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <div className="font-semibold">{selectedNode.table_count}</div>
                        <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          {t('graphTablesMini')}
                        </div>
                      </div>
                      <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <div className="font-semibold">{selectedNode.tag_count + selectedNode.entity_count}</div>
                        <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                          {t('graphTagsEntMini')}
                        </div>
                      </div>
                    </div>
                    {(selectedNode.memory_count > 0 || selectedNode.event_count > 0 || (selectedNode.todo_count ?? 0) > 0) && (
                      <div className="flex flex-wrap gap-1 text-[10px]">
                        {selectedNode.memory_count > 0 && (
                          <span className="rounded px-1.5 py-0.5" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                            {t('memoriesHeader', { count: selectedNode.memory_count })}
                          </span>
                        )}
                        {selectedNode.event_count > 0 && (
                          <span className="rounded px-1.5 py-0.5" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                            {t('eventsHeader', { count: selectedNode.event_count })}
                          </span>
                        )}
                        {(selectedNode.todo_count ?? 0) > 0 && (
                          <span className="rounded px-1.5 py-0.5" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                            {t('linkedTodosHeader', { count: selectedNode.todo_count ?? 0 })}
                          </span>
                        )}
                      </div>
                    )}
                  </div>
                )}

                {selectedNode.summary && (
                  <p className="rounded-lg border p-2.5 text-[11px] leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    {selectedNode.summary}
                  </p>
                )}

                {/* Lazy Tags & Entities Preview */}
                {selectedNodeIsDoc && loadingNodeDetail && (
                  <div className="flex items-center gap-1.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                    <Loader2 className="h-3 w-3 animate-spin" />
                    <span>{t('loadingDocDetail')}</span>
                  </div>
                )}
                {selectedNodeIsDoc && selectedNodeDetail && (selectedNodeDetail.tags.length > 0 || selectedNodeDetail.entities.length > 0) && (
                  <div className="flex flex-wrap gap-1">
                    {selectedNodeDetail.tags
                      .filter((tg) => tg.status !== 'rejected')
                      .slice(0, 6)
                      .map((tg) => (
                        <span
                          key={`tg-${tg.id}`}
                          className="max-w-full truncate rounded px-1.5 py-0.5 text-[10px]"
                          style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
                          title={`${tg.label || tg.tag_type}: ${tg.value}`}
                        >
                          {tg.value}
                        </span>
                      ))}
                    {selectedNodeDetail.entities.slice(0, Math.max(0, 8 - Math.min(6, selectedNodeDetail.tags.filter((tg) => tg.status !== 'rejected').length))).map((ent, idx) => (
                      <span
                        key={`ent-${idx}`}
                        className="max-w-full truncate rounded px-1.5 py-0.5 text-[10px]"
                        style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}
                        title={`${entityLabel(ent.entity_type)}: ${ent.value}`}
                      >
                        {ent.value}
                      </span>
                    ))}
                  </div>
                )}

                {selectedNodeIsDoc && (
                  <div className="flex flex-wrap gap-1.5">
                    <button
                      type="button"
                      onClick={() => onOpenDoc(selectedNode.id, 1, 'preview')}
                      className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white"
                      style={{ background: 'var(--accent-solid)' }}
                    >
                      <Eye className="h-3.5 w-3.5" />
                      {t('previewTab')}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        void apiOpenNative(selectedNode.id, 'archive')
                          .then((r) => notify(t('openFileOk', { name: r.filename }), 'ok'))
                          .catch((e) => notify(e instanceof Error ? e.message : String(e), 'err'))
                      }
                      className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                    >
                      <ExternalLink className="h-3.5 w-3.5" />
                      {t('openOnPcBtn')}
                    </button>
                    <button
                      type="button"
                      onClick={() =>
                        void apiRevealInOs(selectedNode.id, 'archive')
                          .then((r) => notify(t('showInFolderOk', { name: r.filename }), 'ok'))
                          .catch((e) => notify(e instanceof Error ? e.message : String(e), 'err'))
                      }
                      className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                    >
                      <FolderOpen className="h-3.5 w-3.5" />
                      {t('graphInFolderBtn')}
                    </button>
                    <button
                      type="button"
                      onClick={() => onOpenDoc(selectedNode.id, 1, 'overview')}
                      className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                      style={{ borderColor: 'var(--border)' }}
                    >
                      <FileSearch className="h-3.5 w-3.5" />
                      {t('graphExtractedBtn')}
                    </button>
                  </div>
                )}

                <div className="border-t pt-3" style={{ borderColor: 'var(--border)' }}>
                  <div className="mb-2 font-semibold">{t('graphConnectedEdgesHeader', { count: connectedEdgesForSelected.length })}</div>
                  <div className="max-h-64 space-y-1.5 overflow-y-auto overflow-x-hidden">
                    {connectedEdgesForSelected.map((e, i) => {
                      const otherId = e.source === selectedNode.id ? e.target : e.source;
                      const otherName = e.source === selectedNode.id ? e.target_filename : e.source_filename;
                      return (
                        <div
                          key={e.relation_id > 0 ? `edge-${e.relation_id}` : `hub-${i}-${otherId}`}
                          className="min-w-0 rounded-lg border p-2 text-[11px]"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <button
                            type="button"
                            onClick={() => selectGraphNodeById(otherId)}
                            className="block w-full max-w-full break-words text-left font-medium underline [overflow-wrap:anywhere]"
                            style={{ color: 'var(--accent)' }}
                          >
                            {otherName}
                          </button>
                          <button
                            type="button"
                            onClick={() => selectGraphEdge(e)}
                            className="mt-0.5 block w-full break-words text-left transition-opacity hover:opacity-80"
                            style={{ color: 'var(--text-muted)' }}
                          >
                            {e.relation_label || e.relation_type} · <code>{e.shared_value}</code> · {e.status} ({Number(e.confidence).toFixed(2)})
                          </button>
                          {e.evidence_note && (
                            <div className="mt-0.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                              {e.evidence_note}
                            </div>
                          )}
                          {e.relation_id > 0 && (
                            <div className="mt-1 flex flex-wrap gap-2">
                              {e.status !== 'verified' && (
                                <button
                                  type="button"
                                  disabled={auditingEdge}
                                  onClick={() => void handleReviewEdge(e, 'verify', e.evidence_note)}
                                  className="underline disabled:opacity-50"
                                  style={{ color: 'var(--ok)' }}
                                >
                                  {t('verifyBtn')}
                                </button>
                              )}
                              <button
                                type="button"
                                disabled={auditingEdge}
                                onClick={() => void handleReviewEdge(e, 'reject', e.evidence_note)}
                                className="underline disabled:opacity-50"
                                style={{ color: 'var(--danger)' }}
                              >
                                {t('rejectBtn')}
                              </button>
                              {e.status !== 'auto' && (
                                <button
                                  type="button"
                                  disabled={auditingEdge}
                                  onClick={() => void handleReviewEdge(e, 'reset', e.evidence_note)}
                                  className="underline disabled:opacity-50"
                                  style={{ color: 'var(--text-muted)' }}
                                >
                                  {t('resetEdge')}
                                </button>
                              )}
                            </div>
                          )}
                        </div>
                      );
                    })}
                    {connectedEdgesForSelected.length === 0 && (
                      <div className="py-2 text-center text-[11px]" style={{ color: 'var(--text-muted)' }}>
                        {t('noRelationsYet')}
                      </div>
                    )}
                  </div>
                </div>
              </div>
            ) : activeSubgraph ? (
              <div className="space-y-3">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5 font-semibold">
                      <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: activeSubgraph.color }} />
                      <span className="break-words [overflow-wrap:anywhere]">{activeSubgraph.title}</span>
                    </div>
                    <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                      {t('graphSubgraphDocsCount', { docs: activeSubgraph.docNodes.length, edges: activeSubgraph.edges.length })}
                      {activeSubgraph.crossEdgeCount > 0 && t('graphCrossEdgesSuffix', { count: activeSubgraph.crossEdgeCount })}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => openSubgraph(null)}
                    className="inline-flex shrink-0 items-center gap-1 rounded border px-2 py-1 text-[11px]"
                    style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                  >
                    <ArrowLeft className="h-3 w-3" />
                    {t('backToList')}
                  </button>
                </div>

                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  <span className="rounded px-2 py-0.5" style={{ background: 'var(--ok-bg)', color: 'var(--ok)' }}>
                    {t('graphVerifiedBadge', { count: activeSubgraph.verifiedCount })}
                  </span>
                  <span className="rounded px-2 py-0.5" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                    {t('graphAutoBadge', { count: activeSubgraph.autoCount })}
                  </span>
                  {activeSubgraph.proposedCount > 0 && (
                    <span className="rounded px-2 py-0.5" style={{ background: 'var(--warn-bg)', color: 'var(--warn)' }}>
                      {t('graphProposedBadge', { count: activeSubgraph.proposedCount })}
                    </span>
                  )}
                </div>

                {activeSubgraph.topics.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {activeSubgraph.topics.map((tp) => (
                      <span key={tp} className="rounded px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--bg)', color: 'var(--text-muted)' }}>
                        {topicLabel(tp)}
                      </span>
                    ))}
                  </div>
                )}

                <div className="border-t pt-2.5" style={{ borderColor: 'var(--border)' }}>
                  <div className="mb-1.5 font-semibold">{t('graphSubgraphDocsListHeader', { count: activeSubgraph.docNodes.length })}</div>
                  <div className="max-h-56 space-y-1.5 overflow-auto">
                    {activeSubgraph.docNodes.map((dn) => (
                      <div
                        key={dn.id}
                        className="flex items-start justify-between gap-2 rounded-lg border p-2"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                      >
                        <button
                          type="button"
                          onClick={() => selectGraphNodeById(dn.id)}
                          className="min-w-0 flex-1 text-left"
                        >
                          <div className="break-words text-[11px] font-medium [overflow-wrap:anywhere]">{dn.filename}</div>
                          <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>
                            {topicLabel(dn.topic)} · {t('graphDegreeCount', { count: dn.degree })}
                          </div>
                        </button>
                        <div className="flex shrink-0 gap-1">
                          <button
                            type="button"
                            onClick={() =>
                              void apiOpenNative(dn.id, 'archive')
                                .then((r) => notify(t('openFileOk', { name: r.filename }), 'ok'))
                                .catch((e) => notify(e instanceof Error ? e.message : String(e), 'err'))
                            }
                            className="rounded p-1 transition-opacity hover:opacity-75"
                            title={t('openOnPcTitle')}
                          >
                            <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                          </button>
                          <button
                            type="button"
                            onClick={() => onOpenDoc(dn.id, 1, 'overview')}
                            className="rounded p-1 transition-opacity hover:opacity-75"
                            title={t('graphExtractedBtn')}
                          >
                            <FileSearch className="h-3.5 w-3.5" style={{ color: 'var(--text-muted)' }} />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                {activeSubgraph.edges.length > 0 && (
                  <div className="border-t pt-2.5" style={{ borderColor: 'var(--border)' }}>
                    <div className="mb-1.5 font-semibold">{t('graphSubgraphEdgesHeader', { count: activeSubgraph.edges.length })}</div>
                    <div className="max-h-40 space-y-1 overflow-auto text-[11px]">
                      {activeSubgraph.edges.map((ed, i) => (
                        <button
                          key={ed.relation_id > 0 ? `sg-edge-${ed.relation_id}` : `sg-hub-${i}`}
                          type="button"
                          onClick={() => selectGraphEdge(ed)}
                          className="block w-full rounded border px-2 py-1.5 text-left transition-opacity hover:opacity-85"
                          style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                        >
                          <div className="truncate font-medium">
                            {ed.relation_label || ed.relation_type}: {ed.shared_value}
                          </div>
                          <div className="truncate text-[10px]" style={{ color: 'var(--text-muted)' }}>
                            {ed.source_filename} ↔ {ed.target_filename}
                          </div>
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="space-y-3">
                <div>
                  <div className="font-semibold">{t('graphExplorerTitle', { count: filteredSubgraphs.length })}</div>
                  <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {t('graphExplorerHint')}
                  </p>
                </div>
                <div className="max-h-[460px] space-y-2 overflow-auto">
                  {filteredSubgraphs.map((sg) => (
                    <div
                      key={sg.id}
                      className="rounded-lg border p-2.5"
                      style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5 font-semibold">
                            <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: sg.color }} />
                            <span className="break-words [overflow-wrap:anywhere]">{sg.title}</span>
                          </div>
                          <div className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                            {t('graphExplorerItemCounts', { docs: sg.docNodes.length, edges: sg.edges.length })}
                            {sg.verifiedCount > 0 && t('graphExplorerVerifiedCount', { count: sg.verifiedCount })}
                          </div>
                        </div>
                        <button
                          type="button"
                          onClick={() => openSubgraph(sg.id)}
                          className="shrink-0 rounded-md px-2.5 py-1 text-[11px] font-medium text-white"
                          style={{ background: 'var(--accent-solid)' }}
                        >
                          {t('graphOpenSubgraphBtn')}
                        </button>
                      </div>
                      {sg.topics.length > 0 && (
                        <div className="mt-1.5 flex flex-wrap gap-1">
                          {sg.topics.slice(0, 4).map((tp) => (
                            <span
                              key={tp}
                              className="rounded px-1.5 py-0.5 text-[10px]"
                              style={{ background: 'var(--surface)', color: 'var(--text-muted)' }}
                            >
                              {topicLabel(tp)}
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                  {filteredSubgraphs.length === 0 && (
                    <div className="py-8 text-center" style={{ color: 'var(--text-muted)' }}>
                      {debouncedSearch ? t('noDocsFilterMatch') : t('graphEmpty')}
                    </div>
                  )}
                </div>
              </div>
            )}
          </aside>
        )}
      </div>

      {/* Add Manual Relation Modal */}
      <Modal open={addModalOpen} onClose={() => setAddModalOpen(false)} title={t('addRelation')}>
        <form onSubmit={handleCreateRelation} className="space-y-3 p-4 text-xs">
          <div>
            <label className="mb-1 block font-medium" style={{ color: 'var(--text-muted)' }}>
              {t('graphFromLabel')}
            </label>
            <DocumentPicker
              documents={pickerDocs}
              value={relSourceId}
              onChange={(id) => {
                setRelSourceId(id);
                if (id && id === relTargetId) setRelTargetId('');
              }}
              placeholder={pickerLoading ? t('loadingDocDetail') : t('docPickerPlaceholder')}
            />
          </div>

          <div>
            <label className="mb-1 block font-medium" style={{ color: 'var(--text-muted)' }}>
              {t('graphToLabel')}
            </label>
            <DocumentPicker
              documents={pickerDocs.filter((d) => d.doc_id !== relSourceId)}
              value={relTargetId}
              onChange={setRelTargetId}
              placeholder={pickerLoading ? t('loadingDocDetail') : t('docPickerPlaceholder')}
            />
          </div>

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div>
              <label className="mb-1 block font-medium" style={{ color: 'var(--text-muted)' }}>
                {t('graphAllRelations', { count: relationTypeOptions.length })}
              </label>
              <select
                value={relType}
                onChange={(e) => setRelType(e.target.value)}
                className="w-full rounded-lg border px-2.5 py-1.5"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              >
                {relationTypeOptions.map((rt) => (
                  <option key={rt} value={rt}>
                    {formatRelationTypeOption(rt)}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="mb-1 block font-medium" style={{ color: 'var(--text-muted)' }}>
                {t('graphValueLabel')}
              </label>
              <input
                type="text"
                value={relSharedValue}
                onChange={(e) => setRelSharedValue(e.target.value)}
                placeholder="manual"
                className="w-full rounded-lg border px-2.5 py-1.5 outline-none"
                style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block font-medium" style={{ color: 'var(--text-muted)' }}>
              {t('notesDefaultTopic')}
            </label>
            <textarea
              rows={2}
              value={relEvidenceNote}
              onChange={(e) => setRelEvidenceNote(e.target.value)}
              placeholder={t('notesDefaultTopic')}
              className="w-full rounded-lg border p-2 outline-none"
              style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
            />
          </div>

          <div className="flex justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={() => setAddModalOpen(false)}
              className="rounded-lg border px-3 py-1.5 font-medium"
              style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
            >
              {t('cancelBtn')}
            </button>
            <button
              type="submit"
              disabled={!relSourceId || !relTargetId || relSourceId === relTargetId || creatingRel}
              className="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white disabled:opacity-45"
              style={{ background: 'var(--accent-solid)' }}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('addRelation')}
            </button>
          </div>
        </form>
      </Modal>

      <OrphanTriageModal
        open={orphanModalOpen}
        onClose={() => setOrphanModalOpen(false)}
        onOpenDoc={(docId) => onOpenDoc(docId, 1, 'overview')}
        onRefreshArchive={async () => {
          await loadGraph();
        }}
        notify={notify}
      />
    </div>
  );
}
