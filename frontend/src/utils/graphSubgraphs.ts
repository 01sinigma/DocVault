import type { GraphEdge, GraphNode } from '../types';

export interface GraphSubgraph {
  id: string;
  title: string;
  mode: 'component' | 'folder';
  color: string;
  nodeIds: string[];
  docNodes: GraphNode[];
  edges: GraphEdge[];
  crossEdgeCount: number;
  topics: string[];
  relationCounts: Record<string, number>;
  verifiedCount: number;
  autoCount: number;
  proposedCount: number;
  isIsolatedGroup?: boolean;
}

export const SUBGRAPH_PALETTE = [
  '#2563eb',
  '#059669',
  '#d97706',
  '#7c3aed',
  '#db2777',
  '#0d9488',
  '#ea580c',
  '#4f46e5',
];

function summarizeSubgraphEdges(edges: GraphEdge[]) {
  const relationCounts: Record<string, number> = {};
  let verifiedCount = 0;
  let autoCount = 0;
  let proposedCount = 0;
  for (const e of edges) {
    relationCounts[e.relation_label || e.relation_type] =
      (relationCounts[e.relation_label || e.relation_type] || 0) + 1;
    if (e.status === 'verified') verifiedCount += 1;
    else if (e.status === 'proposed') proposedCount += 1;
    else autoCount += 1;
  }
  return { relationCounts, verifiedCount, autoCount, proposedCount };
}

function summarizeDocTopics(docNodes: GraphNode[]): string[] {
  const freq = new Map<string, number>();
  for (const n of docNodes) {
    const t = n.topic || 'Без_темы';
    freq.set(t, (freq.get(t) || 0) + 1);
  }
  return Array.from(freq.entries())
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .map(([t]) => t);
}

export interface SubgraphLabels {
  subgraphTitle: (idx: number) => string;
  isolatedTitle: string;
  topicLabel: (rawTopic: string) => string;
}

export function computeConnectedSubgraphs(
  nodes: GraphNode[],
  edges: GraphEdge[],
  labels?: SubgraphLabels,
): GraphSubgraph[] {
  if (nodes.length === 0) return [];

  const nodeMap = new Map(nodes.map((n) => [n.id, n]));
  const adj = new Map<string, Set<string>>();
  for (const n of nodes) adj.set(n.id, new Set());
  for (const e of edges) {
    if (nodeMap.has(e.source) && nodeMap.has(e.target)) {
      adj.get(e.source)?.add(e.target);
      adj.get(e.target)?.add(e.source);
    }
  }

  const visited = new Set<string>();
  const rawComponents: { memberIds: string[]; docNodes: GraphNode[]; edges: GraphEdge[] }[] = [];
  const isolatedDocNodes: GraphNode[] = [];

  for (const n of nodes) {
    if (visited.has(n.id)) continue;
    const queue = [n.id];
    const compIds: string[] = [];
    visited.add(n.id);
    while (queue.length > 0) {
      const cur = queue.shift()!;
      compIds.push(cur);
      for (const nb of adj.get(cur) || []) {
        if (!visited.has(nb)) {
          visited.add(nb);
          queue.push(nb);
        }
      }
    }

    const idSet = new Set(compIds);
    const compDocs = compIds
      .map((id) => nodeMap.get(id)!)
      .filter((x) => (x.node_type || 'document') === 'document');
    const compEdges = edges.filter((e) => idSet.has(e.source) && idSet.has(e.target));

    if (compIds.length === 1 && compEdges.length === 0 && compDocs.length === 1) {
      isolatedDocNodes.push(compDocs[0]);
      continue;
    }
    rawComponents.push({ memberIds: compIds, docNodes: compDocs, edges: compEdges });
  }

  rawComponents.sort(
    (a, b) =>
      b.docNodes.length - a.docNodes.length ||
      b.edges.length - a.edges.length ||
      b.memberIds.length - a.memberIds.length,
  );

  const result: GraphSubgraph[] = rawComponents.map((comp, idx) => {
    const topics = summarizeDocTopics(comp.docNodes);
    const shortTopics = topics
      .slice(0, 2)
      .map((t) => {
        const display = labels ? labels.topicLabel(t) : t;
        return display.split(' / ').pop()?.split('/').pop() || display;
      })
      .join(', ');
    const baseTitle = labels ? labels.subgraphTitle(idx + 1) : `Subgraph #${idx + 1}`;
    const title = shortTopics ? `${baseTitle} · ${shortTopics}` : baseTitle;
    const edgeStats = summarizeSubgraphEdges(comp.edges);
    return {
      id: `comp:${idx + 1}`,
      title,
      mode: 'component',
      color: SUBGRAPH_PALETTE[idx % SUBGRAPH_PALETTE.length],
      nodeIds: comp.memberIds,
      docNodes: comp.docNodes,
      edges: comp.edges,
      crossEdgeCount: 0,
      topics,
      ...edgeStats,
    };
  });

  if (isolatedDocNodes.length > 0) {
    result.push({
      id: 'comp:isolated',
      title: labels ? labels.isolatedTitle : 'Isolated nodes (no links)',
      mode: 'component',
      color: '#64748b',
      nodeIds: isolatedDocNodes.map((n) => n.id),
      docNodes: isolatedDocNodes,
      edges: [],
      crossEdgeCount: 0,
      topics: summarizeDocTopics(isolatedDocNodes),
      relationCounts: {},
      verifiedCount: 0,
      autoCount: 0,
      proposedCount: 0,
      isIsolatedGroup: true,
    });
  }

  return result;
}

export function computeFolderSubgraphs(
  nodes: GraphNode[],
  edges: GraphEdge[],
  topicLabelFn?: (rawTopic: string) => string,
): GraphSubgraph[] {
  const docGroups = new Map<string, GraphNode[]>();
  for (const n of nodes) {
    if ((n.node_type || 'document') !== 'document') continue;
    const topic = n.topic || 'Без_темы';
    const arr = docGroups.get(topic) || [];
    arr.push(n);
    docGroups.set(topic, arr);
  }

  const entries = Array.from(docGroups.entries()).map(([topic, docNodes]) => {
    const docIdSet = new Set(docNodes.map((d) => d.id));
    const internalEdges = edges.filter((e) => docIdSet.has(e.source) && docIdSet.has(e.target));
    const crossEdgeCount = edges.filter(
      (e) => (docIdSet.has(e.source) && !docIdSet.has(e.target)) || (!docIdSet.has(e.source) && docIdSet.has(e.target)),
    ).length;
    return { topic, docNodes, docIdSet, internalEdges, crossEdgeCount };
  });

  entries.sort(
    (a, b) => b.docNodes.length - a.docNodes.length || b.internalEdges.length - a.internalEdges.length || a.topic.localeCompare(b.topic),
  );

  return entries.map((g, idx) => {
    const edgeStats = summarizeSubgraphEdges(g.internalEdges);
    return {
      id: `folder:${g.topic}`,
      title: topicLabelFn ? topicLabelFn(g.topic) : g.topic,
      mode: 'folder',
      color: SUBGRAPH_PALETTE[idx % SUBGRAPH_PALETTE.length],
      nodeIds: Array.from(g.docIdSet),
      docNodes: g.docNodes,
      edges: g.internalEdges,
      crossEdgeCount: g.crossEdgeCount,
      topics: [g.topic],
      ...edgeStats,
    };
  });
}

export function buildNodeSubgraphLookup(subgraphs: GraphSubgraph[]): Map<string, GraphSubgraph> {
  const map = new Map<string, GraphSubgraph>();
  for (const sg of subgraphs) {
    for (const id of sg.nodeIds) {
      if (!map.has(id)) map.set(id, sg);
    }
  }
  return map;
}
