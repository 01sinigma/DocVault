import { useEffect, useMemo, useRef, useState } from 'react';
import cytoscape from 'cytoscape';
import {
  Check,
  ExternalLink,
  Focus,
  FolderOpen,
  Layers,
  Maximize2,
  RefreshCw,
  X,
} from 'lucide-react';
import { apiGet, apiOpenNative, apiPost, apiRevealInOs } from '../api';
import type { FolderNode, GraphData, GraphEdge, GraphNode, StatusInfo } from '../types';
import { ReviewStatusBadge } from './ReviewStatusBadge';

interface Props {
  status: StatusInfo | null;
  folders: FolderNode[];
  focusDocId: string;
  theme: 'light' | 'dark';
  onOpenDoc: (docId: string, page?: number) => void;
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

function buildCyStylesheet(theme: 'light' | 'dark', edgeCount: number): cytoscape.StylesheetStyle[] {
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
        'border-width': 2,
        'border-color': labelBg,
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
  const containerRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);

  const [graph, setGraph] = useState<GraphData | null>(null);
  const [topicFilter, setTopicFilter] = useState('');
  const [relationFilter, setRelationFilter] = useState('');
  const [includeEntities, setIncludeEntities] = useState(false);
  const [includeTopics, setIncludeTopics] = useState(false);
  const [hideSemantic, setHideSemantic] = useState(false);
  const [includeProposed, setIncludeProposed] = useState(false);
  const [egoOneHop, setEgoOneHop] = useState(false);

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

  const connectedEdgesForSelected = useMemo(() => {
    if (!graph || !selectedNode) return [];
    return graph.edges.filter((e) => e.source === selectedNode.id || e.target === selectedNode.id);
  }, [graph, selectedNode]);

  // Build / rebuild graph layout ONLY when graph data changes
  useEffect(() => {
    if (!containerRef.current || !graph) return;
    const cy = cytoscape({
      container: containerRef.current,
      elements: [
        ...graph.nodes.map((n) => ({
          data: {
            ...n,
            shortLabel: n.label.length > 26 ? `${n.label.slice(0, 24)}…` : n.label,
          },
        })),
        ...graph.edges.map((e, i) => ({
          data: {
            ...e,
            id: `e_${e.relation_id || i}_${e.source}_${e.target}_${e.relation_type}`,
            edgeColor: RELATION_COLORS[e.category] || '#64748b',
          },
        })),
      ],
      style: buildCyStylesheet(theme, graph.edges.length),
      layout: {
        name: graph.nodes.length > 180 ? 'circle' : 'cose',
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
        const important = n.selected() || Number(n.data('degree') || 0) >= 3 || z >= 0.6;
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
          .then((res) => notify(`Открыт файл: ${res.filename}`, 'ok'))
          .catch((err) => notify(err instanceof Error ? err.message : String(err), 'err'));
      }
    });

    if (focusDocId) {
      const target = cy.getElementById(focusDocId);
      if (target && target.nonempty()) {
        target.select();
        const found = graph.nodes.find((x) => x.id === focusDocId) || null;
        setSelectedNode(found);
      }
    }

    return () => {
      cy.destroy();
      cyRef.current = null;
    };
  }, [graph]);

  // Update styles on theme change WITHOUT re-running force layout!
  useEffect(() => {
    if (!cyRef.current || !graph) return;
    cyRef.current.style(buildCyStylesheet(theme, graph.edges.length));
  }, [theme]);

  // 1-hop ego neighborhood highlighting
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

  return (
    <div className="space-y-3">
      {/* Graph Controls */}
      <div
        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2.5 text-xs"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={topicFilter}
            onChange={(e) => setTopicFilter(e.target.value)}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">Все папки ({graph?.doc_node_count ?? 0})</option>
            {folders.map((f) => (
              <option key={f.path} value={f.path}>
                {'— '.repeat(Math.max(0, f.depth - 1)) + f.name} ({f.total_doc_count})
              </option>
            ))}
          </select>

          <select
            value={relationFilter}
            onChange={(e) => setRelationFilter(e.target.value)}
            className="rounded-lg border px-2 py-1.5"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          >
            <option value="">Все связи ({graph?.edge_count ?? 0})</option>
            {(graph?.relation_types || []).map((rt) => (
              <option key={rt} value={rt}>{rt}</option>
            ))}
          </select>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeProposed} onChange={(e) => setIncludeProposed(e.target.checked)} />
            Предложенные ({graph?.proposed_edge_count ?? 0})
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeEntities} onChange={(e) => setIncludeEntities(e.target.checked)} />
            <Layers className="h-3.5 w-3.5" />
            Сущности
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={includeTopics} onChange={(e) => setIncludeTopics(e.target.checked)} />
            Разделы
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={hideSemantic} onChange={(e) => setHideSemantic(e.target.checked)} />
            Без semantic
          </label>

          <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-lg border px-2.5 py-1.5" style={{ borderColor: 'var(--border)' }}>
            <input type="checkbox" checked={egoOneHop} onChange={(e) => setEgoOneHop(e.target.checked)} />
            <Focus className="h-3.5 w-3.5" />
            1-hop фокус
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
            Fit
          </button>

          <button
            type="button"
            disabled={rebuilding}
            onClick={async () => {
              setRebuilding(true);
              try {
                await apiPost('/api/relations/rebuild');
                notify('Кандидатные связи пересчитаны', 'ok');
                await loadGraph();
              } finally {
                setRebuilding(false);
              }
            }}
            className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white disabled:opacity-50"
            style={{ background: 'var(--accent)' }}
          >
            <RefreshCw className="h-3.5 w-3.5" />
            Пересчитать
          </button>
        </div>
      </div>

      {/* Canvas + Inspector */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_340px]">
        <div
          className="relative overflow-hidden rounded-xl border"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)', minHeight: '560px' }}
        >
          <div ref={containerRef} className="h-[560px] w-full" />
          <div
            className="pointer-events-none absolute bottom-2 left-3 rounded px-2 py-1 text-[11px]"
            style={{ background: 'var(--surface)', color: 'var(--text-muted)', opacity: 0.9 }}
          >
            Клик — свойства · Двойной клик по узлу документа — открыть файл на ПК
          </div>
        </div>

        <aside
          className="rounded-xl border p-4 text-xs"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {selectedEdge ? (
            <div className="space-y-3">
              <div className="font-semibold">Связь: {selectedEdge.relation_label}</div>
              <div className="space-y-1" style={{ color: 'var(--text-muted)' }}>
                <div>От: <strong style={{ color: 'var(--text)' }}>{selectedEdge.source_filename}</strong></div>
                <div>К: <strong style={{ color: 'var(--text)' }}>{selectedEdge.target_filename}</strong></div>
                <div>Значение: <code>{selectedEdge.shared_value}</code></div>
                <div>Статус: <strong>{selectedEdge.status}</strong> (уверенность {selectedEdge.confidence})</div>
              </div>
              {selectedEdge.relation_id > 0 && (
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/relations/${selectedEdge.relation_id}/review`, { action: 'verify' });
                      notify('Связь подтверждена', 'ok');
                      setSelectedEdge(null);
                      await loadGraph();
                    }}
                    className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--ok)' }}
                  >
                    <Check className="h-3.5 w-3.5" />
                    Подтвердить
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      await apiPost(`/api/relations/${selectedEdge.relation_id}/review`, { action: 'reject' });
                      notify('Связь отклонена', 'ok');
                      setSelectedEdge(null);
                      await loadGraph();
                    }}
                    className="inline-flex flex-1 items-center justify-center gap-1 rounded-lg px-3 py-1.5 font-medium text-white"
                    style={{ background: 'var(--danger)' }}
                  >
                    <X className="h-3.5 w-3.5" />
                    Отклонить
                  </button>
                </div>
              )}
            </div>
          ) : selectedNode ? (
            <div className="space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="font-semibold">{selectedNode.filename}</div>
                  <div className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
                    {selectedNode.topic} · связей: {selectedNode.degree}
                  </div>
                </div>
                {(selectedNode.node_type || 'document') === 'document' && (
                  <ReviewStatusBadge
                    analysisStatus={selectedNode.analysis_status}
                    qualityTier={selectedNode.quality_tier}
                    compact
                  />
                )}
              </div>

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
                        .then((r) => notify(`Открыт: ${r.filename}`, 'ok'))
                        .catch((e) => notify(String(e), 'err'))
                    }
                    className="inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-medium text-white"
                    style={{ background: 'var(--accent)' }}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                    Открыть на ПК
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      void apiRevealInOs(selectedNode.id, 'archive')
                        .then((r) => notify(`В папке: ${r.filename}`, 'ok'))
                        .catch((e) => notify(String(e), 'err'))
                    }
                    className="inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)', background: 'var(--surface-alt)' }}
                  >
                    <FolderOpen className="h-3.5 w-3.5" />
                    В папке
                  </button>
                  <button
                    type="button"
                    onClick={() => onOpenDoc(selectedNode.id, 1)}
                    className="rounded-lg border px-2.5 py-1.5 font-medium"
                    style={{ borderColor: 'var(--border)' }}
                  >
                    Карточка
                  </button>
                </div>
              )}

              <div className="border-t pt-3" style={{ borderColor: 'var(--border)' }}>
                <div className="mb-2 font-semibold">Связанные рёбра ({connectedEdgesForSelected.length})</div>
                <div className="max-h-72 space-y-1.5 overflow-auto">
                  {connectedEdgesForSelected.map((e, i) => {
                    const otherName = e.source === selectedNode.id ? e.target_filename : e.source_filename;
                    return (
                      <div key={i} className="rounded-lg border p-2 text-[11px]" style={{ borderColor: 'var(--border)', background: 'var(--bg)' }}>
                        <div className="font-medium">{otherName}</div>
                        <div style={{ color: 'var(--text-muted)' }}>
                          {e.relation_label} · <code>{e.shared_value}</code> · {e.status}
                        </div>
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
                                Подтвердить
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
                              Отклонить
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            </div>
          ) : (
            <div className="py-8 text-center" style={{ color: 'var(--text-muted)' }}>
              Выберите узел или ребро графа для просмотра связей и проверки AI.
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}
