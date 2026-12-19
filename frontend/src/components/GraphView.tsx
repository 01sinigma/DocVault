import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import cytoscape from 'cytoscape';
import {
  ArrowLeft,
  Check,
  Crosshair,
  ExternalLink,
  FileSearch,
  Focus,
  FolderOpen,
  GitBranch,
  Info,
  Layers,
  Maximize2,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  X,
  ZoomIn,
} from 'lucide-react';
import { apiGet, apiOpenNative, apiPost, apiRevealInOs } from '../api';
import { useI18n } from '../i18n';
import type { DocInnerTab, DocItem, FolderNode, GraphData, GraphEdge, GraphNode, StatusInfo } from '../types';
import {
  buildNodeSubgraphLookup,
  computeConnectedSubgraphs,
  computeFocusNeighborhood,
  computeFolderSubgraphs,
  getGraphEdgeElementId,
} from '../utils/graphSubgraphs';
import { DocumentPicker } from './DocumentPicker';
import { Modal } from './Modal';
import { ReviewStatusBadge } from './ReviewStatusBadge';

interface Props {
  status: StatusInfo | null;
  folders: FolderNode[];
  focusDocId: string;
  theme: 'light' | 'dark';
  onOpenDoc: (docId: string, page?: number, tab?: DocInnerTab) => void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

type EdgeCategory = 'exact' | 'wikilink' | 'version' | 'attachment' | 'semantic' | 'entity_hub' | 'topic_hub';
type EdgeStatusFilter = '' | 'verified' | 'auto' | 'proposed';
type ReviewAction = 'verify' | 'reject' | 'reset';

interface CyThemePalette {
  textFg: string;
  labelBg: string;
  labelBorder: string;
  nodeBorder: string;
  docFill: string;
  verifiedFill: string;
  recheckFill: string;
  entityFill: string;
  topicFill: string;
  selectedBorder: string;
  searchMatchBorder: string;
  categoryColors: Record<EdgeCategory, string>;
}

const LIGHT_CY_PALETTE: CyThemePalette = {
  textFg: '#0f172a',
  labelBg: '#ffffff',
  labelBorder: '#cbd5e1',
  nodeBorder: '#94a3b8',
  docFill: '#2563eb',
  verifiedFill: '#059669',
  recheckFill: '#d97706',
  entityFill: '#be185d',
  topicFill: '#0f766e',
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
  textFg: '#f8fafc',
  labelBg: '#0f172a',
  labelBorder: '#334155',
  nodeBorder: '#475569',
  docFill: '#3b82f6',
  verifiedFill: '#10b981',
  recheckFill: '#f59e0b',
  entityFill: '#ec4899',
  topicFill: '#14b8a6',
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
): cytoscape.StylesheetStyle[] {
  const isDark = theme === 'dark';
  const p = getCyPalette(theme);
  const edgeOpacity = edgeCount > 300 ? 0.58 : 0.84;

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
        'font-size': '11px',
        'font-weight': 600,
        'text-valign': 'bottom',
        'text-halign': 'center',
        'text-margin-y': 6,
        'text-wrap': 'ellipsis',
        'text-max-width': '135px',
        'text-background-color': p.labelBg,
        'text-background-opacity': 0.94,
        'text-background-padding': '3px',
        'text-background-shape': 'roundrectangle',
        'text-border-width': 1,
        'text-border-color': p.labelBorder,
        'text-border-opacity': 0.85,
        'background-color': p.docFill,
        width: 'mapData(degree, 0, 12, 26, 48)',
        height: 'mapData(degree, 0, 12, 26, 48)',
        'border-width': colorBySubgraph ? 3 : 2,
        'border-color': colorBySubgraph ? 'data(subgraphColor)' : p.nodeBorder,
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
        'font-size': '10px',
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
      selector: 'node.search-match',
      style: {
        'border-width': 4,
        'border-color': p.searchMatchBorder,
        'underlay-color': p.searchMatchBorder,
        'underlay-opacity': isDark ? 0.28 : 0.18,
        'underlay-padding': 6,
      },
    },
    {
      selector: 'node:selected',
      style: {
        'border-width': 4,
        'border-color': p.selectedBorder,
        'underlay-color': p.selectedBorder,
        'underlay-opacity': isDark ? 0.3 : 0.2,
        'underlay-padding': 7,
        'font-size': '12px',
      },
    },
    {
      selector: 'edge',
      style: {
        'curve-style': edgeCount > 400 ? 'haystack' : 'bezier',
        width: 'mapData(confidence, 0.5, 1.0, 1.5, 3.8)',
        'line-color': p.categoryColors.semantic,
        'target-arrow-color': p.categoryColors.semantic,
        'target-arrow-shape': 'none',
        opacity: edgeOpacity,
        label: '',
        color: p.textFg,
        'font-size': '9px',
        'text-background-color': p.labelBg,
        'text-background-opacity': 0.92,
        'text-background-padding': '2px',
      },
    },
    ...categoryRules,
    {
      selector: 'edge[?directed]',
      style: { 'target-arrow-shape': 'triangle', 'arrow-scale': 0.85 },
    },
    {
      selector: 'edge[status = "verified"]',
      style: { opacity: 0.96 },
    },
    {
      selector: 'edge[status = "proposed"]',
      style: { 'line-style': 'dashed', opacity: isDark ? 0.72 : 0.65 },
    },
    {
      selector: 'edge:selected',
      style: {
        label: 'data(relation_label)',
        width: 4,
        opacity: 1,
        'line-color': p.selectedBorder,
        'target-arrow-color': p.selectedBorder,
        'text-border-width': 1,
        'text-border-color': p.labelBorder,
      },
    },
    {
      selector: '.lod-hidden-label',
      style: {
        label: '',
        'text-background-opacity': 0,
        'text-border-opacity': 0,
      },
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
): GraphNode & { shortLabel: string; isSuperseded: boolean; subgraphColor: string } {
  return {
    ...n,
    shortLabel: n.label.length > 26 ? `${n.label.slice(0, 24)}…` : n.label,
    isSuperseded: !n.is_active,
    subgraphColor,
  };
}

export function GraphView({ folders, focusDocId, theme, onOpenDoc, notify }: Props) {
  const { t, topicLabel, entityLabel } = useI18n();
  const containerRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const layoutRef = useRef<cytoscape.Layouts | null>(null);
  const positionsRef = useRef<Map<string, cytoscape.Position>>(new Map());
  const prevNodeSetKeyRef = useRef<string>('');
  const appliedFocusDocRef = useRef<string>('');
  const fetchSeqRef = useRef(0);
  const fetchAbortRef = useRef<AbortController | null>(null);
  const initialFetchDoneRef = useRef(false);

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

  const [egoFocus, setEgoFocus] = useState(false);
  const [focusDepth, setFocusDepth] = useState<1 | 2 | 3>(1);

  const [subgraphMode, setSubgraphMode] = useState<'component' | 'folder'>('component');
  const [activeSubgraphId, setActiveSubgraphId] = useState<string | null>(null);
  const [colorBySubgraph, setColorBySubgraph] = useState(true);
  const [showLegend, setShowLegend] = useState(true);

  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<GraphEdge | null>(null);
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
    const timer = window.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim());
    }, 220);
    return () => window.clearTimeout(timer);
  }, [searchQuery]);

  useEffect(() => {
    setEdgeNoteDraft(selectedEdge?.evidence_note || '');
  }, [selectedEdge?.relation_id, selectedEdge?.evidence_note]);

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
      const data = await apiGet<GraphData>(`/api/graph?${qs.toString()}`, { signal: ctrl.signal });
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

  const applyZoomLod = useCallback(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const z = cy.zoom();
    const nodeCount = cy.nodes().length;
    cy.batch(() => {
      cy.nodes().forEach((n) => {
        const important =
          n.selected() ||
          n.hasClass('search-match') ||
          nodeCount <= 24 ||
          Number(n.data('degree') || 0) >= 3 ||
          z >= 0.6;
        if (important) {
          n.removeClass('lod-hidden-label');
        } else {
          n.addClass('lod-hidden-label');
        }
      });
    });
  }, []);

  const zoomToNode = useCallback((nodeId: string) => {
    const cy = cyRef.current;
    if (!cy) return;
    const target = cy.getElementById(nodeId);
    if (!target || target.empty()) return;
    cy.stop(true, false);
    cy.animate(
      { center: { eles: target }, zoom: Math.max(cy.zoom(), 1.18) },
      { duration: 260, easing: 'ease-out' },
    );
  }, []);

  const fitSelection = useCallback(
    (targetIds?: Set<string>) => {
      const cy = cyRef.current;
      if (!cy) return;
      cy.stop(true, false);
      if (targetIds && targetIds.size > 0) {
        const col = cy.nodes().filter((n) => targetIds.has(n.id()));
        if (col.nonempty()) {
          cy.animate({ fit: { eles: col.closedNeighborhood().union(col), padding: 44 } }, { duration: 260, easing: 'ease-out' });
          return;
        }
      }
      if (selectedNode) {
        const center = cy.getElementById(selectedNode.id);
        if (center && center.nonempty()) {
          if (focusNeighborhood && focusNeighborhood.nodeIds.size > 0) {
            const col = cy.nodes().filter((n) => focusNeighborhood.nodeIds.has(n.id()));
            cy.animate({ fit: { eles: col, padding: 48 } }, { duration: 260, easing: 'ease-out' });
          } else {
            cy.animate({ fit: { eles: center.closedNeighborhood(), padding: 52 } }, { duration: 260, easing: 'ease-out' });
          }
          return;
        }
      }
      const visibleEles = cy.elements().filter((e) => !e.hasClass('filtered-hidden'));
      if (visibleEles.nonempty()) {
        cy.animate({ fit: { eles: visibleEles, padding: 34 } }, { duration: 240, easing: 'ease-out' });
      }
    },
    [selectedNode, focusNeighborhood],
  );

  function openSubgraph(subgraphId: string | null) {
    setActiveSubgraphId(subgraphId);
    setSelectedNode(null);
    setSelectedEdge(null);
  }

  function selectGraphNodeById(nodeId: string, zoom = true) {
    const found = (visibleGraph?.nodes || graph?.nodes || []).find((n) => n.id === nodeId) || null;
    setSelectedNode(found);
    setSelectedEdge(null);
    const cy = cyRef.current;
    if (cy) {
      cy.elements().unselect();
      const target = cy.getElementById(nodeId);
      if (target && target.nonempty()) {
        target.select();
        if (zoom) {
          zoomToNode(nodeId);
        }
      }
    }
  }

  function selectGraphEdge(edge: GraphEdge) {
    setSelectedEdge(edge);
    setSelectedNode(null);
    const cy = cyRef.current;
    if (!cy) return;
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
    }
  }

  // Latest-callback refs so Cytoscape event listeners never hold stale closures or force re-init
  const applyZoomLodRef = useRef(applyZoomLod);
  applyZoomLodRef.current = applyZoomLod;

  const onTapNodeRef = useRef<(data: GraphNode) => void>(() => undefined);
  onTapNodeRef.current = (data: GraphNode) => {
    setSelectedNode(data);
    setSelectedEdge(null);
  };

  const onTapEdgeRef = useRef<(data: GraphEdge) => void>(() => undefined);
  onTapEdgeRef.current = (data: GraphEdge) => {
    setSelectedEdge(data);
    setSelectedNode(null);
  };

  const onTapCanvasRef = useRef<() => void>(() => undefined);
  onTapCanvasRef.current = () => {
    setSelectedNode(null);
    setSelectedEdge(null);
  };

  const onDblTapNodeRef = useRef<(data: GraphNode) => void>(() => undefined);
  onDblTapNodeRef.current = (data: GraphNode) => {
    if ((data.node_type || 'document') === 'document') {
      void apiOpenNative(data.id, 'archive')
        .then((res) => notify(t('openFileOk', { name: res.filename }), 'ok'))
        .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
    }
  };

  // Mount & unmount single Cytoscape instance cleanly with full listener/handle disposal
  useEffect(() => {
    if (!containerRef.current) return;
    const cy = cytoscape({
      container: containerRef.current,
      elements: [],
      style: buildCyStylesheet(theme, 0, colorBySubgraph),
      minZoom: 0.15,
      maxZoom: 3.5,
    });
    cyRef.current = cy;

    cy.on('zoom', () => {
      applyZoomLodRef.current();
    });
    cy.on('tap', 'node', (evt) => {
      onTapNodeRef.current(evt.target.data() as GraphNode);
    });
    cy.on('tap', 'edge', (evt) => {
      onTapEdgeRef.current(evt.target.data() as GraphEdge);
    });
    cy.on('tap', (evt) => {
      if (evt.target === cy) {
        onTapCanvasRef.current();
      }
    });
    cy.on('dbltap', 'node', (evt) => {
      onDblTapNodeRef.current(evt.target.data() as GraphNode);
    });
    cy.on('dragfree', 'node', (evt) => {
      positionsRef.current.set(evt.target.id(), { ...evt.target.position() });
    });

    return () => {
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

  // Theme / border coloring updates without re-running layout
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    const defaultBorder = palette.nodeBorder;
    cy.style(buildCyStylesheet(theme, visibleGraph?.edges.length ?? 0, colorBySubgraph));
    cy.batch(() => {
      cy.nodes().forEach((n) => {
        n.data('subgraphColor', nodeSubgraphMap.get(n.id())?.color || defaultBorder);
      });
    });
  }, [theme, colorBySubgraph, nodeSubgraphMap, palette.nodeBorder, visibleGraph?.edges.length]);

  // Elements diff & layout (skips full COSE layout if the node set did not change)
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !visibleGraph) return;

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
            ele.data(toNodeElementData(n, nodeSubgraphMap.get(n.id)?.color || defaultBorder));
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
      cy.style(buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph));
      applyZoomLodRef.current();
      return;
    }

    if (layoutRef.current) {
      layoutRef.current.stop();
      layoutRef.current = null;
    }

    cy.nodes().forEach((ele) => {
      positionsRef.current.set(ele.id(), { ...ele.position() });
    });

    const nodeElements = visibleGraph.nodes.map((n) => ({
      group: 'nodes' as const,
      data: toNodeElementData(n, nodeSubgraphMap.get(n.id)?.color || defaultBorder),
    }));

    cy.batch(() => {
      cy.elements().remove();
      cy.add([...nodeElements, ...edgeElements]);
    });
    prevNodeSetKeyRef.current = nextNodeIdsKey;
    cy.style(buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph));

    if (visibleGraph.nodes.length === 0) return;

    const layout = cy.layout({
      name: visibleGraph.nodes.length > 180 ? 'circle' : 'cose',
      animate: false,
      nodeDimensionsIncludeLabels: true,
      padding: 34,
      idealEdgeLength: 110,
      nodeRepulsion: 9500,
      nodeOverlap: 24,
    } as cytoscape.LayoutOptions);
    layoutRef.current = layout;

    layout.one('layoutstop', () => {
      if (layoutRef.current === layout) layoutRef.current = null;
      cy.nodes().forEach((ele) => {
        positionsRef.current.set(ele.id(), { ...ele.position() });
      });
      applyZoomLodRef.current();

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

  // Apply focusDocId when switching back to GraphView or when focusDocId changes on an already-rendered graph
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !visibleGraph || !focusDocId || appliedFocusDocRef.current === focusDocId) return;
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

  // Apply search highlights, confidence/category filtering, and k-hop focus neighborhood without layout re-run
  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !visibleGraph) return;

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

    applyZoomLodRef.current();
  }, [
    visibleGraph,
    minConfidence,
    categoryFilter,
    debouncedSearch,
    matchedNodeIds,
    focusNeighborhood,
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
          setSelectedEdge(null);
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

  return (
    <div className="space-y-3">
      {/* Primary Toolbar: Filters, Search, Layers, Focus Depth, Actions */}
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-xs"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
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
                if (e.key === 'Enter' && matchedNodeIds.size > 0) {
                  const firstId = Array.from(matchedNodeIds)[0];
                  selectGraphNodeById(firstId, true);
                }
              }}
              placeholder={t('filterDocsPlaceholder')}
              aria-label={t('filterDocsPlaceholder')}
              className="w-40 bg-transparent text-xs outline-none sm:w-48"
              style={{ color: 'var(--text)' }}
            />
            {debouncedSearch && (
              <span
                className="rounded px-1.5 py-0.5 text-[10px] font-medium"
                style={{ background: 'var(--accent-soft)', color: 'var(--accent)' }}
              >
                {matchedNodeIds.size}/{visibleGraph?.nodes.length ?? 0}
              </span>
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
                    if (selectedNode) setEgoFocus(true);
                  }}
                  className="rounded px-1.5 py-0.5 text-[10px] font-semibold transition-colors"
                  style={{
                    background: focusDepth === d && egoFocus ? 'var(--accent)' : 'transparent',
                    color: focusDepth === d && egoFocus ? (theme === 'dark' ? '#0f172a' : '#ffffff') : 'var(--text-muted)',
                  }}
                >
                  {d}-hop
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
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
            onClick={() => {
              const cy = cyRef.current;
              if (!cy) return;
              const visibleEles = cy.elements().filter((el) => !el.hasClass('filtered-hidden'));
              if (visibleEles.nonempty()) {
                cy.stop(true, false);
                cy.animate({ fit: { eles: visibleEles, padding: 30 } }, { duration: 240, easing: 'ease-out' });
              }
            }}
            className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium transition-opacity hover:opacity-85"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)', color: 'var(--text)' }}
          >
            <Maximize2 className="h-3.5 w-3.5" />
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
            style={{ background: 'var(--accent)' }}
          >
            <RefreshCw className={`h-3.5 w-3.5 ${rebuilding ? 'animate-spin' : ''}`} />
            {t('graphRebuildBtn')}
          </button>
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

          {subgraphs.map((sg) => {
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
        </div>

        <div className="flex items-center gap-3">
          <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
            <input type="checkbox" checked={colorBySubgraph} onChange={(e) => setColorBySubgraph(e.target.checked)} />
            {t('graphColorBySubgraph')}
          </label>
          <button
            type="button"
            onClick={() => setShowLegend((prev) => !prev)}
            className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-[11px]"
            style={{
              borderColor: showLegend ? 'var(--accent)' : 'var(--border)',
              background: showLegend ? 'var(--accent-soft)' : 'var(--bg)',
              color: showLegend ? 'var(--accent)' : 'var(--text-muted)',
            }}
          >
            <Info className="h-3 w-3" />
            {t('graphConfidenceLabel')}
          </button>
        </div>
      </div>

      {/* Main Canvas + Inspector Grid */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_360px]">
        <div className="space-y-2">
          <div
            className="relative overflow-hidden rounded-xl border"
            style={{ background: 'var(--surface)', borderColor: 'var(--border)', minHeight: '560px' }}
          >
            <div ref={containerRef} className="h-[560px] w-full" />
            <div
              className="pointer-events-none absolute top-2.5 left-3 flex flex-wrap items-center gap-2 rounded px-2 py-1 text-[11px]"
              style={{ background: 'var(--surface)', color: 'var(--text-muted)', opacity: 0.94 }}
            >
              {activeSubgraph ? (
                <>
                  <span className="h-2.5 w-2.5 rounded-full" style={{ background: activeSubgraph.color }} />
                  <strong style={{ color: 'var(--text)' }}>{activeSubgraph.title}</strong>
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
            <div
              className="pointer-events-none absolute bottom-2 left-3 rounded px-2 py-1 text-[11px]"
              style={{ background: 'var(--surface)', color: 'var(--text-muted)', opacity: 0.9 }}
            >
              {t('graphCanvasHint')}
            </div>
          </div>

          {/* Edge Confidence & Relation-Type Legend */}
          {showLegend && (
            <div
              className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2 text-[11px]"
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

        {/* Right Inspector Sidebar */}
        <aside
          className="min-w-0 overflow-hidden rounded-xl border p-4 text-xs"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {selectedEdge ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="min-w-0 flex-1 break-words font-semibold [overflow-wrap:anywhere]">
                  {t('graphEdgeHeader', { label: selectedEdge.relation_label || selectedEdge.relation_type })}
                </div>
                <button
                  type="button"
                  onClick={() => setSelectedEdge(null)}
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
                    style={{ background: 'var(--ok)' }}
                  >
                    <Check className="h-3.5 w-3.5" />
                    {t('verifyBtn')}
                  </button>
                  <button
                    type="button"
                    disabled={auditingEdge || selectedEdge.status === 'rejected'}
                    onClick={() => void handleReviewEdge(selectedEdge, 'reject')}
                    className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-45"
                    style={{ background: 'var(--danger)' }}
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
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0 flex-1">
                  <div className="break-words font-semibold [overflow-wrap:anywhere]">{selectedNode.filename}</div>
                  <div className="mt-0.5 break-words text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {topicLabel(selectedNode.topic)} · {t('graphDegreeCount', { count: selectedNode.degree })}
                  </div>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  {(selectedNode.node_type || 'document') === 'document' && (
                    <ReviewStatusBadge
                      analysisStatus={selectedNode.analysis_status}
                      qualityTier={selectedNode.quality_tier}
                      compact
                    />
                  )}
                  <button
                    type="button"
                    onClick={() => setSelectedNode(null)}
                    className="text-[11px] underline"
                    style={{ color: 'var(--text-muted)' }}
                  >
                    {t('backToList')}
                  </button>
                </div>
              </div>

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
                    setEgoFocus((prev) => !prev);
                    fitSelection();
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
                {(selectedNode.node_type || 'document') === 'document' && (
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

              {(selectedNode.node_type || 'document') === 'document' && (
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
              )}

              {selectedNode.summary && (
                <p className="rounded-lg border p-2.5 text-[11px] leading-relaxed" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                  {selectedNode.summary}
                </p>
              )}

              {(selectedNode.node_type || 'document') === 'document' && (
                <div className="flex flex-wrap gap-1.5">
                  <button
                    type="button"
                    onClick={() =>
                      void apiOpenNative(selectedNode.id, 'archive')
                        .then((r) => notify(t('openFileOk', { name: r.filename }), 'ok'))
                        .catch((e) => notify(e instanceof Error ? e.message : String(e), 'err'))
                    }
                    className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent)' }}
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
                        style={{ background: 'var(--accent)' }}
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
              style={{ background: 'var(--accent)' }}
            >
              <Plus className="h-3.5 w-3.5" />
              {t('addRelation')}
            </button>
          </div>
        </form>
      </Modal>
    </div>
  );
}
