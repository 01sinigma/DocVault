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

export const DARK_SUBGRAPH_PALETTE = [
  '#60a5fa',
  '#34d399',
  '#fbbf24',
  '#a78bfa',
  '#f472b6',
  '#2dd4bf',
  '#fb923c',
  '#818cf8',
];

export function getSubgraphPalette(theme: 'light' | 'dark' = 'light'): readonly string[] {
  return theme === 'dark' ? DARK_SUBGRAPH_PALETTE : SUBGRAPH_PALETTE;
}

export interface FocusNeighborhood {
  centerId: string;
  depth: number;
  nodeIds: Set<string>;
  hopByNode: Map<string, number>;
}

/** Compute a bounded BFS k-hop neighborhood matching backend get_graph_context semantics. */
export function computeFocusNeighborhood(
  nodes: GraphNode[],
  edges: GraphEdge[],
  centerId: string,
  depth = 1,
): FocusNeighborhood {
  const clampedDepth = Math.max(1, Math.min(3, Math.round(depth)));
  const hopByNode = new Map<string, number>();
  const nodeIds = new Set<string>();
  if (!centerId || nodes.length === 0) {
    return { centerId, depth: clampedDepth, nodeIds, hopByNode };
  }

  const validIds = new Set(nodes.map((n) => n.id));
  if (!validIds.has(centerId)) {
    return { centerId, depth: clampedDepth, nodeIds, hopByNode };
  }

  const adj = new Map<string, string[]>();
  for (const e of edges) {
    if (!validIds.has(e.source) || !validIds.has(e.target) || e.source === e.target) continue;
    const sList = adj.get(e.source);
    if (sList) sList.push(e.target);
    else adj.set(e.source, [e.target]);
    const tList = adj.get(e.target);
    if (tList) tList.push(e.source);
    else adj.set(e.target, [e.source]);
  }

  hopByNode.set(centerId, 0);
  nodeIds.add(centerId);
  let frontier = [centerId];

  for (let hop = 1; hop <= clampedDepth && frontier.length > 0; hop += 1) {
    const nextFrontier: string[] = [];
    for (const cur of frontier) {
      for (const nb of adj.get(cur) || []) {
        if (!hopByNode.has(nb)) {
          hopByNode.set(nb, hop);
          nodeIds.add(nb);
          nextFrontier.push(nb);
        }
      }
    }
    frontier = nextFrontier;
  }

  return { centerId, depth: clampedDepth, nodeIds, hopByNode };
}

/** Build a deterministic, collision-free Cytoscape element ID for a graph edge. */
export function getGraphEdgeElementId(edge: GraphEdge, seenIds?: Set<string>): string {
  const base =
    edge.relation_id > 0
      ? `rel_${edge.relation_id}_${edge.source}_${edge.target}_${edge.relation_type}`
      : `hub_${edge.source}_${edge.target}_${edge.relation_type}_${edge.shared_value}`;
  if (!seenIds) return base;
  let candidate = base;
  let seq = 1;
  while (seenIds.has(candidate)) {
    candidate = `${base}#${seq}`;
    seq += 1;
  }
  seenIds.add(candidate);
  return candidate;
}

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
  theme: 'light' | 'dark' = 'light',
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

  const palette = getSubgraphPalette(theme);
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
      color: palette[idx % palette.length],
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
      color: theme === 'dark' ? '#94a3b8' : '#64748b',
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
  theme: 'light' | 'dark' = 'light',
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

  const palette = getSubgraphPalette(theme);
  return entries.map((g, idx) => {
    const edgeStats = summarizeSubgraphEdges(g.internalEdges);
    return {
      id: `folder:${g.topic}`,
      title: topicLabelFn ? topicLabelFn(g.topic) : g.topic,
      mode: 'folder',
      color: palette[idx % palette.length],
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
