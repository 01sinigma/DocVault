import { useCallback, useEffect, useRef, useState } from 'react';
import cytoscape from 'cytoscape';
import { ExternalLink, Lock, Maximize2, RefreshCw } from 'lucide-react';
import { apiGet, apiPost } from '../api';
import type { GraphData, StatusResponse } from '../types';

interface Props {
  status: StatusResponse | null;
  focusDocId: string | null;
  theme: 'light' | 'dark';
  onOpenDoc: (docId: string) => void;
  notify: (msg: string, isErr?: boolean) => void;
}

type SelectedEdgeInfo = GraphData['edges'][number];

export function GraphView({ status, focusDocId, theme, onOpenDoc, notify }: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const [graph, setGraph] = useState<GraphData>({ nodes: [], edges: [] });
  const [topicFilter, setTopicFilter] = useState('');
  const [layoutName, setLayoutName] = useState<'cose' | 'circle'>('cose');
  const [includeEntities, setIncludeEntities] = useState(true);
  const [includeTopics, setIncludeTopics] = useState(false);
  const [hideSemantic, setHideSemantic] = useState(false);
  const [limitNodes, setLimitNodes] = useState(120);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(focusDocId);
  const [selectedEdge, setSelectedEdge] = useState<SelectedEdgeInfo | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadGraph = useCallback(async () => {
    try {
      setLoadError(null);
      const params = new URLSearchParams();
      if (topicFilter) params.set('topic', topicFilter);
      params.set('include_entities', String(includeEntities));
      params.set('include_topics', String(includeTopics));
      params.set('hide_semantic', String(hideSemantic));
      params.set('limit_nodes', String(limitNodes));
      const data = await apiGet<GraphData>(`/api/graph?${params.toString()}`);
      setGraph(data);
    } catch (e) {
      setLoadError(String(e));
      notify(String(e), true);
    }
  }, [topicFilter, includeEntities, includeTopics, hideSemantic, limitNodes, notify]);

  useEffect(() => {
    loadGraph();
  }, [loadGraph]);

  useEffect(() => {
    const onSync = () => loadGraph();
    window.addEventListener('docvault:sync', onSync);
    return () => window.removeEventListener('docvault:sync', onSync);
  }, [loadGraph]);

  useEffect(() => {
    if (focusDocId) setSelectedNodeId(focusDocId);
  }, [focusDocId]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const textColor = theme === 'dark' ? '#e2e8f0' : '#0f172a';
    const semanticColor = theme === 'dark' ? '#475569' : '#94a3b8';
    const exactColor = theme === 'dark' ? '#38bdf8' : '#0284c7';
    const entityHubColor = theme === 'dark' ? '#34d399' : '#059669';
    const attachColor = theme === 'dark' ? '#fbbf24' : '#d97706';
    const topicHubColor = theme === 'dark' ? '#64748b' : '#cbd5e1';
    const accent = theme === 'dark' ? '#3b82f6' : '#2563eb';
    const privColor = theme === 'dark' ? '#f87171' : '#dc2626';

    const elements: cytoscape.ElementDefinition[] = [
      ...graph.nodes.map((n) => {
        const nodeLabel = n.label || n.filename || n.id || 'document';
        return {
          data: {
            id: n.id,
            label: nodeLabel.length > 26 ? `${nodeLabel.slice(0, 24)}…` : nodeLabel,
            privacy: n.privacy_level,
            nodeType: n.node_type || 'document',
            topic: n.topic,
          },
        };
      }),
      ...graph.edges.map((e, i) => ({
        data: {
          id: `e_${i}_${e.source}_${e.target}`,
          source: e.source,
          target: e.target,
          label: e.relation_label || e.relation_type,
          category: e.category || 'exact',
          directed: e.directed ? 'yes' : 'no',
          rawEdge: e,
        },
      })),
    ];

    const cy = cytoscape({
      container: el,
      elements,
      style: [
        {
          selector: 'node',
          style: {
            label: 'data(label)',
            'font-size': '11px',
            color: textColor,
            'text-valign': 'bottom',
            'text-margin-y': 6,
            'background-color': accent,
            width: 28,
            height: 28,
            'border-width': 2,
            'border-color': theme === 'dark' ? '#0f172a' : '#ffffff',
          },
        },
        {
          selector: 'node[nodeType = "entity"]',
          style: {
            shape: 'diamond',
            'background-color': entityHubColor,
            width: 22,
            height: 22,
            'font-size': '10px',
          },
        },
        {
          selector: 'node[nodeType = "topic"]',
          style: {
            shape: 'hexagon',
            'background-color': theme === 'dark' ? '#818cf8' : '#4f46e5',
            width: 32,
            height: 32,
          },
        },
        {
          selector: 'node[privacy = "local_only"]',
          style: {
            'background-color': privColor,
          },
        },
        {
          selector: 'node:selected',
          style: {
            'border-color': '#f59e0b',
            'border-width': 4,
            width: 36,
            height: 36,
          },
        },
        {
          selector: 'edge',
          style: {
            width: 1.6,
            'line-color': exactColor,
            'target-arrow-color': exactColor,
            'curve-style': 'bezier',
            opacity: 0.85,
          },
        },
        {
          selector: 'edge[category = "semantic"]',
          style: {
            width: 1.2,
            'line-style': 'dashed',
            'line-color': semanticColor,
            opacity: 0.55,
          },
        },
        {
          selector: 'edge[category = "entity_hub"]',
          style: {
            width: 1.5,
            'line-style': 'dotted',
            'line-color': entityHubColor,
            opacity: 0.8,
          },
        },
        {
          selector: 'edge[category = "topic_hub"]',
          style: {
            width: 1.1,
            'line-color': topicHubColor,
            opacity: 0.5,
          },
        },
        {
          selector: 'edge[directed = "yes"]',
          style: {
            width: 2,
            'line-color': attachColor,
            'target-arrow-color': attachColor,
            'target-arrow-shape': 'triangle',
          },
        },
        {
          selector: 'edge:selected',
          style: {
            width: 3,
            'line-color': '#f59e0b',
            opacity: 1,
          },
        },
      ],
      layout: (
        layoutName === 'cose'
          ? {
              name: 'cose',
              animate: false,
              idealEdgeLength: 120,
              nodeRepulsion: 7500,
              padding: 36,
            }
          : {
              name: 'circle',
              animate: false,
              padding: 36,
            }
      ) as cytoscape.LayoutOptions,
    });

    cy.on('tap', 'node', (evt) => {
      setSelectedEdge(null);
      setSelectedNodeId(evt.target.id());
    });
    cy.on('tap', 'edge', (evt) => {
      const raw = evt.target.data('rawEdge') as SelectedEdgeInfo | undefined;
      if (raw) setSelectedEdge(raw);
    });

    if (selectedNodeId) {
      const target = cy.getElementById(selectedNodeId);
      if (target && target.nonempty()) {
        target.select();
        cy.center(target);
      }
    }

    cyRef.current = cy;
    return () => {
      cy.destroy();
      cyRef.current = null;
    };
  }, [graph, layoutName, theme]);

  useEffect(() => {
    const cy = cyRef.current;
    if (!cy || !selectedNodeId) return;
    cy.nodes().unselect();
    const target = cy.getElementById(selectedNodeId);
    if (target && target.nonempty()) {
      target.select();
      cy.animate({ center: { eles: target }, duration: 250 });
    }
  }, [selectedNodeId]);

  const selectedNode = graph.nodes.find((n) => n.id === selectedNodeId) || null;
  const breakdown = graph.edge_breakdown || {};

  async function handleRebuildRelations() {
    try {
      await apiPost('/api/relations/rebuild');
      notify('Семантические связи пересчитаны');
      await loadGraph();
    } catch (e) {
      notify(String(e), true);
    }
  }

  return (
    <div className="flex flex-col h-full gap-4">
      <div
        className="rounded-xl border p-3 space-y-2.5"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <select
              value={topicFilter}
              onChange={(e) => setTopicFilter(e.target.value)}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="">Все темы</option>
              {(status?.topics || []).map((t) => (
                <option key={t} value={t}>{t}</option>
              ))}
            </select>

            <select
              value={layoutName}
              onChange={(e) => setLayoutName(e.target.value as 'cose' | 'circle')}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value="cose">Силовая раскладка</option>
              <option value="circle">Круговая раскладка</option>
            </select>

            <select
              value={limitNodes}
              onChange={(e) => setLimitNodes(Number(e.target.value))}
              className="rounded-lg border px-2.5 py-1.5 text-sm"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <option value={60}>До 60 док.</option>
              <option value={120}>До 120 док.</option>
              <option value={250}>До 250 док.</option>
            </select>

            <button
              onClick={() => cyRef.current?.fit(undefined, 32)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-sm cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <Maximize2 className="w-4 h-4" />
              Вместить
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
            <span>
              Документов: {graph.doc_node_count ?? graph.nodes.length}
              {graph.entity_node_count ? ` · Сущностей: ${graph.entity_node_count}` : ''}
              {graph.topic_node_count ? ` · Тем: ${graph.topic_node_count}` : ''}
              {' · '}Связей: {graph.edges.length}
            </span>
            <button
              onClick={handleRebuildRelations}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
              style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
            >
              <RefreshCw className="w-3.5 h-3.5" />
              Пересчитать связи
            </button>
          </div>
        </div>

        {/* Layer toggles + legend */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t text-xs" style={{ borderColor: 'var(--border)' }}>
          <div className="flex flex-wrap items-center gap-3">
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input type="checkbox" checked={includeEntities} onChange={(e) => setIncludeEntities(e.target.checked)} />
              <span>+ Общие сущности (ИНН, телефоны, №)</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input type="checkbox" checked={includeTopics} onChange={(e) => setIncludeTopics(e.target.checked)} />
              <span>+ Темы</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input type="checkbox" checked={hideSemantic} onChange={(e) => setHideSemantic(e.target.checked)} />
              <span>Скрыть похожие по смыслу</span>
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-3" style={{ color: 'var(--text-muted)' }}>
            <span>● Документ</span>
            <span>◆ Сущность</span>
            <span>⬡ Тема</span>
            <span>Реквизиты: {breakdown.exact || 0}</span>
            <span>Сущности: {breakdown.entity_hub || 0}</span>
            <span>Смысл: {breakdown.semantic || 0}</span>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 flex-1 min-h-[480px]">
        <div
          className="lg:col-span-8 rounded-xl border min-h-[460px] relative overflow-hidden"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          <div ref={containerRef} className="w-full h-full min-h-[460px]" />
          {loadError ? (
            <div className="absolute inset-0 flex items-center justify-center p-6 text-center text-sm" style={{ color: 'var(--danger)' }}>
              Ошибка загрузки графа: {loadError}
            </div>
          ) : graph.nodes.length === 0 ? (
            <div className="absolute inset-0 flex items-center justify-center p-6 text-center text-sm" style={{ color: 'var(--text-muted)' }}>
              Граф пока пуст — загрузите документы во вкладке «Документы», чтобы увидеть связи.
            </div>
          ) : null}
        </div>

        <div
          className="lg:col-span-4 rounded-xl border p-4 flex flex-col justify-between"
          style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
        >
          {selectedEdge ? (
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold">Выбранная связь</h3>
                <button
                  onClick={() => setSelectedEdge(null)}
                  className="text-xs underline cursor-pointer"
                  style={{ color: 'var(--text-muted)' }}
                >
                  К узлу
                </button>
              </div>
              <div className="p-3 rounded-lg border text-xs space-y-1.5" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                <div><strong>Тип:</strong> {selectedEdge.relation_label || selectedEdge.relation_type}</div>
                {selectedEdge.shared_value && <div><strong>Общее значение:</strong> <code>{selectedEdge.shared_value}</code></div>}
                <div><strong>От:</strong> {selectedEdge.source_filename || selectedEdge.source}</div>
                <div><strong>К:</strong> {selectedEdge.target_filename || selectedEdge.target}</div>
              </div>
              <div className="flex gap-2">
                {!selectedEdge.source.startsWith('ent:') && !selectedEdge.source.startsWith('topic:') && (
                  <button
                    onClick={() => onOpenDoc(selectedEdge.source)}
                    className="flex-1 px-2.5 py-1.5 rounded-lg text-xs font-medium text-white cursor-pointer"
                    style={{ background: 'var(--accent)' }}
                  >
                    Открыть 1-й файл
                  </button>
                )}
                {!selectedEdge.target.startsWith('ent:') && !selectedEdge.target.startsWith('topic:') && (
                  <button
                    onClick={() => onOpenDoc(selectedEdge.target)}
                    className="flex-1 px-2.5 py-1.5 rounded-lg border text-xs font-medium cursor-pointer"
                    style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                  >
                    Открыть 2-й файл
                  </button>
                )}
              </div>
            </div>
          ) : !selectedNode ? (
            <div className="text-sm m-auto text-center" style={{ color: 'var(--text-muted)' }}>
              Нажмите на узел или линию связи графа, чтобы увидеть реквизиты, память и документы.
            </div>
          ) : (
            <div className="space-y-3 overflow-y-auto overflow-x-hidden max-h-[460px] min-w-0">
              <div className="flex items-start justify-between gap-2 min-w-0">
                <h3 className="text-sm font-semibold break-all min-w-0">{selectedNode.label || selectedNode.filename || selectedNode.id}</h3>
                {selectedNode.privacy_level === 'local_only' && (
                  <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium shrink-0" style={{ background: 'var(--danger-bg)', color: 'var(--danger)' }}>
                    <Lock className="w-3 h-3" />
                    local_only
                  </span>
                )}
              </div>
              <div className="text-xs space-y-1" style={{ color: 'var(--text-muted)' }}>
                <div>Раздел: {selectedNode.topic}</div>
                {selectedNode.node_type === 'document' && (
                  <>
                    <div>Сущностей: {selectedNode.entity_count ?? 0} · Тегов: {selectedNode.tag_count ?? 0} · Таблиц: {selectedNode.table_count ?? 0}</div>
                    <div>Память: {selectedNode.memory_count} · События: {selectedNode.event_count} · Задачи: {selectedNode.todo_count ?? 0}</div>
                  </>
                )}
              </div>
              {selectedNode.summary && (
                <p className="text-xs leading-relaxed p-2.5 rounded-lg border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                  {selectedNode.summary}
                </p>
              )}
              {(selectedNode.node_type === 'document' || !selectedNode.node_type) && (
                <button
                  onClick={() => onOpenDoc(selectedNode.id)}
                  className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg text-sm font-medium text-white cursor-pointer"
                  style={{ background: 'var(--accent)' }}
                >
                  <ExternalLink className="w-4 h-4" />
                  Открыть документ
                </button>
              )}
              <div className="pt-2 border-t space-y-1.5" style={{ borderColor: 'var(--border)' }}>
                <div className="text-xs font-semibold" style={{ color: 'var(--text-muted)' }}>
                  Связи узла ({graph.edges.filter((e) => e.source === selectedNode.id || e.target === selectedNode.id).length})
                </div>
                <div className="space-y-1.5">
                  {graph.edges
                    .filter((e) => e.source === selectedNode.id || e.target === selectedNode.id)
                    .map((e, idx) => {
                      const otherId = e.source === selectedNode.id ? e.target : e.source;
                      const otherNode = graph.nodes.find((n) => n.id === otherId);
                      const otherName = otherNode?.label || otherNode?.filename || (e.source === selectedNode.id ? e.target_filename : e.source_filename) || otherId.slice(0, 12);
                      return (
                        <button
                          key={`${otherId}-${e.relation_type}-${idx}`}
                          onClick={() => setSelectedNodeId(otherId)}
                          className="w-full text-left p-2 rounded-lg border text-xs cursor-pointer"
                          style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}
                        >
                          <div className="font-medium truncate">{otherName}</div>
                          <div className="truncate mt-0.5" style={{ color: 'var(--text-muted)' }}>
                            {e.relation_label || e.relation_type}{e.shared_value ? `: ${e.shared_value}` : ''}
                          </div>
                        </button>
                      );
                    })}
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
