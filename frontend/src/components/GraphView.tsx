import { useEffect, useMemo, useRef, useState } from 'react';
import cytoscape from 'cytoscape';
import {
  ArrowLeft,
  Check,
  ExternalLink,
  FileSearch,
  Focus,
  FolderOpen,
  GitBranch,
  Layers,
  Maximize2,
  RefreshCw,
  X,
} from 'lucide-react';
import { apiGet, apiOpenNative, apiPost, apiRevealInOs } from '../api';
import { useI18n } from '../i18n';
import type { DocInnerTab, FolderNode, GraphData, GraphEdge, GraphNode, StatusInfo } from '../types';
import {
  buildNodeSubgraphLookup,
  computeConnectedSubgraphs,
  computeFolderSubgraphs,
} from '../utils/graphSubgraphs';
import { ReviewStatusBadge } from './ReviewStatusBadge';

interface Props {
  status: StatusInfo | null;
  folders: FolderNode[];
  focusDocId: string;
  theme: 'light' | 'dark';
  onOpenDoc: (docId: string, page?: number, tab?: DocInnerTab) => void;
  notify: (msg: string, kind?: 'info' | 'ok' | 'err') => void;
}

const RELATION_COLORS: Record<string, string> = {
  exact: '#2563eb',
  wikilink: '#7c3aed',
  semantic: '#64748b',
  version: '#d97706',
  attachment: '#059669',
  entity_hub: '#db2777',
  topic_hub: '#0d9488',
};

function buildCyStylesheet(theme: 'light' | 'dark', edgeCount: number, colorBySubgraph: boolean): cytoscape.StylesheetStyle[] {
  const isDark = theme === 'dark';
  const textFg = isDark ? '#f8fafc' : '#0f172a';
  const labelBg = isDark ? '#0f172a' : '#ffffff';
  const labelBorder = isDark ? '#334155' : '#cbd5e1';
  const docFill = isDark ? '#1d4ed8' : '#2563eb';
  const verifiedFill = isDark ? '#047857' : '#059669';
  const recheckFill = isDark ? '#b45309' : '#d97706';
  const edgeOpacity = edgeCount > 300 ? 0.55 : 0.8;

  return [
    {
      selector: 'node',
      style: {
        label: 'data(shortLabel)',
        color: textFg,
        'font-size': '11px',
        'font-weight': 600,
        'text-valign': 'bottom',
        'text-halign': 'center',
        'text-margin-y': 6,
        'text-wrap': 'ellipsis',
        'text-max-width': '135px',
        'text-background-color': labelBg,
        'text-background-opacity': 0.92,
        'text-background-padding': '3px',
        'text-background-shape': 'roundrectangle',
        'text-border-width': 1,
        'text-border-color': labelBorder,
        'text-border-opacity': 0.8,
        'background-color': docFill,
        width: 'mapData(degree, 0, 12, 26, 48)',
        height: 'mapData(degree, 0, 12, 26, 48)',
        'border-width': colorBySubgraph ? 3 : 2,
        'border-color': colorBySubgraph ? 'data(subgraphColor)' : labelBg,
      },
    },
    {
      selector: 'node[analysis_status = "verified_agent"]',
      style: { 'background-color': verifiedFill },
    },
    {
      selector: 'node[analysis_status = "needs_recheck"]',
      style: { 'background-color': recheckFill },
    },
    {
      selector: 'node[node_type = "entity"]',
      style: {
        shape: 'diamond',
        'background-color': '#db2777',
        width: 28,
        height: 28,
        'font-size': '10px',
      },
    },
    {
      selector: 'node[node_type = "topic"]',
      style: {
        shape: 'round-hexagon',
        'background-color': '#0d9488',
        width: 34,
        height: 34,
      },
    },
    {
      selector: 'node:selected',
      style: {
        'border-width': 4,
        'border-color': '#f59e0b',
        'font-size': '12px',
      },
    },
    {
      selector: 'edge',
      style: {
        'curve-style': edgeCount > 400 ? 'haystack' : 'bezier',
        width: 'mapData(confidence, 0.5, 1.0, 1.5, 3)',
        'line-color': 'data(edgeColor)',
        'target-arrow-color': 'data(edgeColor)',
        'target-arrow-shape': 'none',
        opacity: edgeOpacity,
        label: '',
        color: textFg,
        'font-size': '9px',
        'text-background-color': labelBg,
        'text-background-opacity': 0.9,
        'text-background-padding': '2px',
      },
    },
    {
      selector: 'edge[?directed]',
      style: { 'target-arrow-shape': 'triangle', 'arrow-scale': 0.8 },
    },
    {
      selector: 'edge[status = "proposed"]',
      style: { 'line-style': 'dashed', opacity: 0.65 },
    },
    {
      selector: 'edge:selected',
      style: {
        label: 'data(relation_label)',
        width: 3.5,
        opacity: 1,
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
      style: { opacity: 0.16 },
    },
  ];
}

export function GraphView({ folders, focusDocId, theme, onOpenDoc, notify }: Props) {
  const { t, topicLabel } = useI18n();
  const containerRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const appliedFocusDocRef = useRef<string>('');

  const [graph, setGraph] = useState<GraphData | null>(null);
  const [topicFilter, setTopicFilter] = useState('');
  const [relationFilter, setRelationFilter] = useState('');
  const [includeEntities, setIncludeEntities] = useState(false);
  const [includeTopics, setIncludeTopics] = useState(false);
  const [hideSemantic, setHideSemantic] = useState(false);
  const [includeProposed, setIncludeProposed] = useState(false);
  const [egoOneHop, setEgoOneHop] = useState(false);

  const [subgraphMode, setSubgraphMode] = useState<'component' | 'folder'>('component');
  const [activeSubgraphId, setActiveSubgraphId] = useState<string | null>(null);
  const [colorBySubgraph, setColorBySubgraph] = useState(true);

  const [selectedNode, setSelectedNode] = useState<GraphNode | null>(null);
  const [selectedEdge, setSelectedEdge] = useState<GraphEdge | null>(null);
  const [rebuilding, setRebuilding] = useState(false);

  async function loadGraph() {
    try {
      const qs = new URLSearchParams();
      if (topicFilter) qs.set('topic', topicFilter);
      if (relationFilter) qs.set('relation_type', relationFilter);
      if (includeEntities) qs.set('include_entities', 'true');
      if (includeTopics) qs.set('include_topics', 'true');
      if (hideSemantic) qs.set('hide_semantic', 'true');
      if (includeProposed) qs.set('include_proposed', 'true');
      const data = await apiGet<GraphData>(`/api/graph?${qs.toString()}`);
      setGraph(data);
    } catch (err) {
      notify(err instanceof Error ? err.message : String(err), 'err');
    }
  }

  useEffect(() => {
    void loadGraph();
  }, [topicFilter, relationFilter, includeEntities, includeTopics, hideSemantic, includeProposed]);

  const subgraphs = useMemo(() => {
    if (!graph) return [];
    return subgraphMode === 'component'
      ? computeConnectedSubgraphs(graph.nodes, graph.edges, {
          subgraphTitle: (idx) => t('subgraphIndexedTitle', { idx }),
          isolatedTitle: t('subgraphIsolatedTitle'),
          topicLabel,
        })
      : computeFolderSubgraphs(graph.nodes, graph.edges, topicLabel);
  }, [graph, subgraphMode, t, topicLabel]);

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

  const connectedEdgesForSelected = useMemo(() => {
    if (!visibleGraph || !selectedNode) return [];
    return visibleGraph.edges.filter((e) => e.source === selectedNode.id || e.target === selectedNode.id);
  }, [visibleGraph, selectedNode]);

  function openSubgraph(subgraphId: string | null) {
    setActiveSubgraphId(subgraphId);
    setSelectedNode(null);
    setSelectedEdge(null);
  }

  function selectGraphNodeById(nodeId: string) {
    const found = (visibleGraph?.nodes || graph?.nodes || []).find((n) => n.id === nodeId) || null;
    setSelectedNode(found);
    setSelectedEdge(null);
    const cy = cyRef.current;
    if (cy) {
      cy.nodes().unselect();
      const target = cy.getElementById(nodeId);
      if (target && target.nonempty()) {
        target.select();
        cy.animate({ center: { eles: target }, duration: 220 });
      }
    }
  }

  useEffect(() => {
    if (!containerRef.current || !visibleGraph) return;
    const defaultBorder = theme === 'dark' ? '#334155' : '#cbd5e1';
    const cy = cytoscape({
      container: containerRef.current,
      elements: [
        ...visibleGraph.nodes.map((n) => ({
          data: {
            ...n,
            shortLabel: n.label.length > 26 ? `${n.label.slice(0, 24)}…` : n.label,
            subgraphColor: nodeSubgraphMap.get(n.id)?.color || defaultBorder,
          },
        })),
        ...visibleGraph.edges.map((e, i) => ({
          data: {
            ...e,
            id: `e_${e.relation_id || i}_${e.source}_${e.target}_${e.relation_type}`,
            edgeColor: RELATION_COLORS[e.category] || '#64748b',
          },
        })),
      ],
      style: buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph),
      layout: {
        name: visibleGraph.nodes.length > 180 ? 'circle' : 'cose',
        animate: false,
        nodeDimensionsIncludeLabels: true,
        padding: 34,
        idealEdgeLength: 110,
        nodeRepulsion: 9500,
        nodeOverlap: 24,
      } as cytoscape.LayoutOptions,
    });
    cyRef.current = cy;

    const applyZoomLod = () => {
      const z = cy.zoom();
      cy.nodes().forEach((n) => {
        const important =
          n.selected() ||
          visibleGraph.nodes.length <= 24 ||
          Number(n.data('degree') || 0) >= 3 ||
          z >= 0.6;
        if (important) {
          n.removeClass('lod-hidden-label');
        } else {
          n.addClass('lod-hidden-label');
        }
      });
    };
    cy.on('zoom', applyZoomLod);
    applyZoomLod();

    cy.on('tap', 'node', (evt) => {
      const data = evt.target.data() as GraphNode;
      setSelectedNode(data);
      setSelectedEdge(null);
    });

    cy.on('tap', 'edge', (evt) => {
      const data = evt.target.data() as GraphEdge;
      setSelectedEdge(data);
      setSelectedNode(null);
    });

    cy.on('dbltap', 'node', (evt) => {
      const data = evt.target.data() as GraphNode;
      if ((data.node_type || 'document') === 'document') {
        void apiOpenNative(data.id, 'archive')
          .then((res) => notify(t('openFileOk', { name: res.filename }), 'ok'))
          .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
      }
    });

    if (focusDocId && appliedFocusDocRef.current !== focusDocId) {
      const target = cy.getElementById(focusDocId);
      if (target && target.nonempty()) {
        appliedFocusDocRef.current = focusDocId;
        target.select();
        const found = visibleGraph.nodes.find((x) => x.id === focusDocId) || null;
        setSelectedNode(found);
      }
    }

    return () => {
      cy.destroy();
      cyRef.current = null;
    };
  }, [visibleGraph]);

  useEffect(() => {
    if (!cyRef.current || !visibleGraph) return;
    cyRef.current.style(buildCyStylesheet(theme, visibleGraph.edges.length, colorBySubgraph));
  }, [theme, colorBySubgraph]);

  useEffect(() => {
    const cy = cyRef.current;
    if (!cy) return;
    cy.elements().removeClass('dimmed');
    if (egoOneHop && selectedNode) {
      const center = cy.getElementById(selectedNode.id);
      if (center && center.nonempty()) {
        const keep = center.closedNeighborhood();
        cy.elements().difference(keep).addClass('dimmed');
      }
    }
  }, [egoOneHop, selectedNode]);

  const selectedNodeSubgraph = selectedNode ? nodeSubgraphMap.get(selectedNode.id) || null : null;

  return (
    <div className="space-y-3">
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-xs"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={topicFilter}
            onChange={(e) => {
              setTopicFilter(e.target.value);
              setActiveSubgraphId(null);
            }}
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
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">{t('graphAllRelations', { count: graph?.edge_count ?? 0 })}</option>
            {(graph?.relation_types || []).map((rt) => (
              <option key={rt} value={rt}>{rt}</option>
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

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={egoOneHop} onChange={(e) => setEgoOneHop(e.target.checked)} />
            <Focus className="h-3.5 w-3.5" />
            {t('graphEgoFocus')}
          </label>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => cyRef.current?.fit(undefined, 30)}
            className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
            style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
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
              } finally {
                setRebuilding(false);
              }
            }}
            className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-50"
            style={{ background: 'var(--accent)' }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            {t('graphRebuildBtn')}
          </button>
        </div>
      </div>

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

        <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
          <input type="checkbox" checked={colorBySubgraph} onChange={(e) => setColorBySubgraph(e.target.checked)} />
          {t('graphColorBySubgraph')}
        </label>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_360px]">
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
                <span>{t('graphActiveSubgraphOverlay', { nodes: visibleGraph?.nodes.length ?? 0, edges: visibleGraph?.edges.length ?? 0 })}</span>
              </>
            ) : (
              <span>
                {t('graphAllSubgraphsOverlay', {
                  subgraphs: subgraphs.length,
                  nodes: visibleGraph?.nodes.length ?? 0,
                  edges: visibleGraph?.edges.length ?? 0,
                })}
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

        <aside
          className="min-w-0 overflow-hidden rounded-xl border p-4 text-xs"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {selectedEdge ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="font-semibold">{t('graphEdgeHeader', { label: selectedEdge.relation_label })}</div>
                <button
                  type="button"
                  onClick={() => setSelectedEdge(null)}
                  className="rounded px-1.5 py-0.5 text-[11px] hover:bg-black/5"
                  style={{ color: 'var(--text-muted)' }}
                >
                  {t('graphBackBtn')}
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
                <div>{t('graphValueLabel')} <code>{selectedEdge.shared_value}</code></div>
                <div>
                  {t('relationStatusPrefix')} <strong>{selectedEdge.status}</strong> ({t('graphConfidenceLabel')} {selectedEdge.confidence})
                </div>
                {selectedEdge.evidence_note && (
                  <div className="rounded border p-2" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    {selectedEdge.evidence_note}
                  </div>
                )}
              </div>
              {selectedEdge.relation_id > 0 && (
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/relations/${selectedEdge.relation_id}/review`, { action: 'verify' });
                      notify(t('graphEdgeVerifiedOk'), 'ok');
                      setSelectedEdge(null);
                      await loadGraph();
                    }}
                    className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--ok)' }}
                  >
                    <Check className="h-3.5 w-3.5" />
                    {t('verifyBtn')}
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/relations/${selectedEdge.relation_id}/review`, { action: 'reject' });
                      notify(t('graphEdgeRejectedOk'), 'ok');
                      setSelectedEdge(null);
                      await loadGraph();
                    }}
                    className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--danger)' }}
                  >
                    <X className="h-3.5 w-3.5" />
                    {t('rejectBtn')}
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
                    {t('graphToSubgraphsBtn')}
                  </button>
                </div>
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
                  <span className="shrink-0 underline" style={{ color: 'var(--accent)' }}>{t('graphOpenSubgraphBtn')}</span>
                </button>
              )}

              {(selectedNode.node_type || 'document') === 'document' && (
                <div className="grid grid-cols-3 gap-1.5 text-center text-[11px]">
                  <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <div className="font-semibold">{selectedNode.page_count}</div>
                    <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('graphPagesMini')}</div>
                  </div>
                  <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <div className="font-semibold">{selectedNode.table_count}</div>
                    <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('graphTablesMini')}</div>
                  </div>
                  <div className="rounded border px-2 py-1" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                    <div className="font-semibold">{selectedNode.tag_count + selectedNode.entity_count}</div>
                    <div className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{t('graphTagsEntMini')}</div>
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
                        .catch((e) => notify(String(e), 'err'))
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
                        .catch((e) => notify(String(e), 'err'))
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
                      <div key={i} className="min-w-0 rounded-lg border p-2 text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <button
                          type="button"
                          onClick={() => selectGraphNodeById(otherId)}
                          className="block w-full max-w-full break-words text-left font-medium underline [overflow-wrap:anywhere]"
                          style={{ color: 'var(--accent)' }}
                        >
                          {otherName}
                        </button>
                        <div className="mt-0.5 break-words" style={{ color: 'var(--text-muted)' }}>
                          {e.relation_label} · <code>{e.shared_value}</code> · {e.status}
                        </div>
                        {e.evidence_note && (
                          <div className="mt-0.5 text-[10px]" style={{ color: 'var(--text-muted)' }}>
                            {e.evidence_note}
                          </div>
                        )}
                        {e.relation_id > 0 && (
                          <div className="mt-1 flex gap-1.5">
                            {e.status !== 'verified' && (
                              <button
                                type="button"
                                onClick={async () => {
                                  await apiPost(`/api/relations/${e.relation_id}/review`, { action: 'verify' });
                                  await loadGraph();
                                }}
                                className="underline"
                                style={{ color: 'var(--ok)' }}
                              >
                                {t('verifyBtn')}
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={async () => {
                                await apiPost(`/api/relations/${e.relation_id}/review`, { action: 'reject' });
                                await loadGraph();
                              }}
                              className="underline"
                              style={{ color: 'var(--danger)' }}
                            >
                              {t('rejectBtn')}
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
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
                  {t('graphBackBtn')}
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
                              .catch((e) => notify(String(e), 'err'))
                          }
                          className="rounded p-1 hover:bg-black/10"
                          title={t('openOnPcTitle')}
                        >
                          <ExternalLink className="h-3.5 w-3.5" style={{ color: 'var(--accent)' }} />
                        </button>
                        <button
                          type="button"
                          onClick={() => onOpenDoc(dn.id, 1, 'overview')}
                          className="rounded p-1 hover:bg-black/10"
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
                        key={i}
                        type="button"
                        onClick={() => {
                          setSelectedEdge(ed);
                          setSelectedNode(null);
                        }}
                        className="block w-full rounded border px-2 py-1.5 text-left hover:bg-black/5"
                        style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}
                      >
                        <div className="truncate font-medium">
                          {ed.relation_label}: {ed.shared_value}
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
                <div className="font-semibold">{t('graphExplorerTitle', { count: subgraphs.length })}</div>
                <p className="mt-0.5 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                  {t('graphExplorerHint')}
                </p>
              </div>
              <div className="max-h-[460px] space-y-2 overflow-auto">
                {subgraphs.map((sg) => (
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
                {subgraphs.length === 0 && (
                  <div className="py-8 text-center" style={{ color: 'var(--text-muted)' }}>
                    {t('graphEmpty')}
                  </div>
                )}
              </div>
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}
