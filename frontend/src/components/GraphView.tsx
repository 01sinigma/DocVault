import { useEffect, useRef, useState } from 'react';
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

export function GraphView({ status, focusDocId, theme, onOpenDoc, notify }: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const cyRef = useRef<cytoscape.Core | null>(null);
  const [graph, setGraph] = useState<GraphData>({ nodes: [], edges: [] });
  const [topicFilter, setTopicFilter] = useState('');
  const [layoutName, setLayoutName] = useState<'cose' | 'circle'>('circle');
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(focusDocId);
  const [loadError, setLoadError] = useState<string | null>(null);

  async function loadGraph() {
    try {
      setLoadError(null);
      const qs = topicFilter ? `?topic=${encodeURIComponent(topicFilter)}` : '';
      const data = await apiGet<GraphData>(`/api/graph${qs}`);
      setGraph(data);
    } catch (e) {
      setLoadError(String(e));
      notify(String(e), true);
    }
  }

  useEffect(() => {
    loadGraph();
  }, [topicFilter]);

  useEffect(() => {
    if (focusDocId) setSelectedNodeId(focusDocId);
  }, [focusDocId]);

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const textColor = theme === 'dark' ? '#e2e8f0' : '#0f172a';
    const edgeColor = theme === 'dark' ? '#334155' : '#cbd5e1';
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
            topic: n.topic,
          },
        };
      }),
      ...graph.edges.map((e, i) => ({
        data: {
          id: `e_${i}_${e.source}_${e.target}`,
          source: e.source,
          target: e.target,
          label: e.relation_type,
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
            width: 26,
            height: 26,
            'border-width': 2,
            'border-color': theme === 'dark' ? '#0f172a' : '#ffffff',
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
            width: 34,
            height: 34,
          },
        },
        {
          selector: 'edge',
          style: {
            width: 1.5,
            'line-color': edgeColor,
            'target-arrow-color': edgeColor,
            'curve-style': 'bezier',
            opacity: 0.8,
          },
        },
      ],
      layout: (
        layoutName === 'cose'
          ? {
              name: 'cose',
              animate: false,
              idealEdgeLength: 130,
              nodeRepulsion: 8000,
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
      setSelectedNodeId(evt.target.id());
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
        className="rounded-xl border p-3 flex flex-wrap items-center justify-between gap-3"
        style={{ background: 'var(--surface)', borderColor: 'var(--border)' }}
      >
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

          <button
            onClick={() => cyRef.current?.fit(undefined, 32)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border text-sm cursor-pointer"
            style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)', color: 'var(--text)' }}
          >
            <Maximize2 className="w-4 h-4" />
            Вместить
          </button>
        </div>

        <div className="flex items-center gap-2 text-xs" style={{ color: 'var(--text-muted)' }}>
          <span>Узлов: {graph.nodes.length} · Связей: {graph.edges.length}</span>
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
          {!selectedNode ? (
            <div className="text-sm m-auto text-center" style={{ color: 'var(--text-muted)' }}>
              Нажмите на узел графа, чтобы увидеть сводку документа, счётчики памяти и событий.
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
                <div>Тема: {selectedNode.topic}</div>
                <div>Факты памяти: {selectedNode.memory_count}</div>
                <div>События: {selectedNode.event_count}</div>
              </div>
              {selectedNode.summary && (
                <p className="text-xs leading-relaxed p-2.5 rounded-lg border" style={{ background: 'var(--surface-alt)', borderColor: 'var(--border)' }}>
                  {selectedNode.summary}
                </p>
              )}
              <button
                onClick={() => onOpenDoc(selectedNode.id)}
                className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg text-sm font-medium text-white cursor-pointer"
                style={{ background: 'var(--accent)' }}
              >
                <ExternalLink className="w-4 h-4" />
                Открыть документ
              </button>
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
                            {e.relation_type}{e.shared_value ? `: ${e.shared_value}` : ''}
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
