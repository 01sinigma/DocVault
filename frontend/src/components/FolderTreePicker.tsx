import { useMemo, useRef, useState } from 'react';
import { ChevronDown, ChevronRight, Folder, FolderOpen, FolderPlus, Pencil, Search, Trash2, X } from 'lucide-react';
import { useI18n } from '../i18n';
import type { FolderNode } from '../types';

interface Props {
  folders: FolderNode[];
  selectedPath: string;
  onSelect: (path: string) => void;
  totalDocumentsCount?: number;
  showAllOption?: boolean;
  onCreateFolder?: (parentPath: string) => void;
  onRenameFolder?: (path: string) => void;
  onDeleteFolder?: (node: FolderNode) => void;
}

function normalizeNodePath(raw: string): string {
  return (raw || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
}

export function FolderTreePicker({
  folders,
  selectedPath,
  onSelect,
  totalDocumentsCount,
  showAllOption = true,
  onCreateFolder,
  onRenameFolder,
  onDeleteFolder,
}: Props) {
  const { t, topicLabel } = useI18n();
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [filterQuery, setFilterQuery] = useState('');
  const itemRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  const { nodeByPath, childrenMap, rootParents } = useMemo(() => {
    const byPath = new Map<string, FolderNode>();
    for (const f of folders) {
      const p = normalizeNodePath(f.path);
      if (p && !byPath.has(p)) {
        byPath.set(p, {
          ...f,
          path: p,
          parent_path: normalizeNodePath(f.parent_path || ''),
        });
      }
    }

    const children: Record<string, FolderNode[]> = {};
    const orphans: FolderNode[] = [];

    for (const node of byPath.values()) {
      const parent = node.parent_path;
      if (!parent) {
        (children[''] ||= []).push(node);
      } else if (byPath.has(parent) && parent !== node.path) {
        (children[parent] ||= []).push(node);
      } else {
        orphans.push(node);
      }
    }

    if (orphans.length > 0) {
      (children[''] ||= []).push(...orphans);
    }

    return { nodeByPath: byPath, childrenMap: children, rootParents: children[''] || [] };
  }, [folders]);

  const matchingPaths = useMemo(() => {
    const q = filterQuery.trim().toLowerCase();
    if (!q) return null;
    const allowed = new Set<string>();
    for (const node of nodeByPath.values()) {
      const display = (node.depth <= 1 ? topicLabel(node.path) : node.display_name || node.name).toLowerCase();
      const fullDisplay = topicLabel(node.path).toLowerCase();
      const hay = `${node.path.toLowerCase()} ${display} ${fullDisplay}`;
      if (hay.includes(q)) {
        allowed.add(node.path);
        let curParent = node.parent_path;
        let guard = 0;
        while (curParent && guard < 16) {
          guard += 1;
          allowed.add(curParent);
          curParent = nodeByPath.get(curParent)?.parent_path || '';
        }
      }
    }
    return allowed;
  }, [filterQuery, nodeByPath, topicLabel]);

  const orderedNodes = useMemo(() => {
    const list: FolderNode[] = [];
    const visited = new Set<string>();
    const isSearching = matchingPaths !== null;

    const walk = (kids: FolderNode[]) => {
      for (const node of kids) {
        if (visited.has(node.path)) continue;
        if (matchingPaths && !matchingPaths.has(node.path)) continue;
        visited.add(node.path);
        list.push(node);
        if (isSearching || !collapsed[node.path]) {
          walk(childrenMap[node.path] || []);
        }
      }
    };

    walk(rootParents);
    return list;
  }, [childrenMap, rootParents, collapsed, matchingPaths]);

  const normalizedSelected = normalizeNodePath(selectedPath);

  const visibleKeys = useMemo(() => {
    const keys = orderedNodes.map((n) => n.path);
    return showAllOption ? ['', ...keys] : keys;
  }, [orderedNodes, showAllOption]);

  function focusKey(key: string) {
    const el = itemRefs.current[key];
    if (el) el.focus();
  }

  function handleNodeKeyDown(e: React.KeyboardEvent, key: string, node?: FolderNode) {
    const idx = visibleKeys.indexOf(key);
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (idx >= 0 && idx + 1 < visibleKeys.length) focusKey(visibleKeys[idx + 1]);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (idx > 0) focusKey(visibleKeys[idx - 1]);
    } else if (e.key === 'Home') {
      e.preventDefault();
      if (visibleKeys.length > 0) focusKey(visibleKeys[0]);
    } else if (e.key === 'End') {
      e.preventDefault();
      if (visibleKeys.length > 0) focusKey(visibleKeys[visibleKeys.length - 1]);
    } else if (e.key === 'ArrowRight' && node) {
      const kids = childrenMap[node.path] || [];
      if (kids.length > 0) {
        e.preventDefault();
        if (collapsed[node.path]) {
          setCollapsed((prev) => ({ ...prev, [node.path]: false }));
        } else {
          focusKey(kids[0].path);
        }
      }
    } else if (e.key === 'ArrowLeft' && node) {
      const kids = childrenMap[node.path] || [];
      if (kids.length > 0 && !collapsed[node.path]) {
        e.preventDefault();
        setCollapsed((prev) => ({ ...prev, [node.path]: true }));
      } else if (node.parent_path && visibleKeys.includes(node.parent_path)) {
        e.preventDefault();
        focusKey(node.parent_path);
      }
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      onSelect(key);
    }
  }

  return (
    <div className="space-y-1 text-xs">
      {folders.length > 8 && (
        <div className="relative mb-1.5">
          <Search className="pointer-events-none absolute top-2 left-2 h-3 w-3" style={{ color: 'var(--text-muted)' }} />
          <input
            type="text"
            value={filterQuery}
            onChange={(e) => setFilterQuery(e.target.value)}
            placeholder={t('filterDocsPlaceholder')}
            aria-label={t('archiveFoldersHeader')}
            className="w-full rounded-md border py-1 pr-6 pl-6.5 text-[11px] outline-none"
            style={{ borderColor: 'var(--border)', background: 'var(--bg)', color: 'var(--text)' }}
          />
          {filterQuery && (
            <button
              type="button"
              onClick={() => setFilterQuery('')}
              aria-label={t('docPickerClearAria')}
              className="absolute top-1 right-1.5 rounded p-0.5 hover:bg-black/10"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      )}

      <div role="tree" aria-label={t('archiveFoldersHeader')} className="space-y-0.5">
        {showAllOption && (
          <button
            ref={(el) => {
              itemRefs.current[''] = el;
            }}
            type="button"
            role="treeitem"
            aria-selected={normalizedSelected === ''}
            aria-level={1}
            onClick={() => onSelect('')}
            onKeyDown={(e) => handleNodeKeyDown(e, '')}
            className="flex w-full items-center justify-between rounded-md px-2 py-1.5 text-left font-medium transition-colors outline-none focus-visible:ring-1"
            style={{
              background: normalizedSelected === '' ? 'var(--accent-soft)' : 'transparent',
              color: normalizedSelected === '' ? 'var(--accent)' : 'var(--text)',
            }}
          >
            <span className="flex items-center gap-1.5 truncate">
              <FolderOpen className="h-3.5 w-3.5 shrink-0" />
              {t('allDocuments')}
            </span>
            {totalDocumentsCount !== undefined && (
              <span className="rounded px-1.5 py-0.5 text-[11px]" style={{ background: 'var(--surface-alt)', color: 'var(--text-muted)' }}>
                {totalDocumentsCount}
              </span>
            )}
          </button>
        )}

        {orderedNodes.map((node) => {
          const hasKids = (childrenMap[node.path] || []).some((k) => !matchingPaths || matchingPaths.has(k.path));
          const isSel = normalizedSelected === node.path;
          const isCollapsed = matchingPaths ? false : Boolean(collapsed[node.path]);
          const indentPx = Math.max(0, (Math.max(1, node.depth) - 1) * 14);
          const displayName = node.depth <= 1 ? topicLabel(node.path) : node.display_name || node.name;
          const fullDisplay = topicLabel(node.path);
          return (
            <div
              key={node.path}
              role="treeitem"
              aria-selected={isSel}
              aria-expanded={hasKids ? !isCollapsed : undefined}
              aria-level={Math.max(1, node.depth)}
              className="group flex items-center gap-1 rounded-md pr-1 transition-colors"
              style={{
                paddingLeft: `${6 + indentPx}px`,
                background: isSel ? 'var(--accent-soft)' : 'transparent',
                color: isSel ? 'var(--accent)' : 'var(--text)',
              }}
            >
              {hasKids ? (
                <button
                  type="button"
                  tabIndex={-1}
                  aria-expanded={!isCollapsed}
                  aria-label={t('toggleSubfolderAria')}
                  onClick={(e) => {
                    e.stopPropagation();
                    setCollapsed((prev) => ({ ...prev, [node.path]: !prev[node.path] }));
                  }}
                  className="rounded p-0.5 hover:bg-black/5"
                >
                  {isCollapsed ? <ChevronRight className="h-3 w-3" /> : <ChevronDown className="h-3 w-3" />}
                </button>
              ) : (
                <span className="w-4 shrink-0" />
              )}

              <button
                ref={(el) => {
                  itemRefs.current[node.path] = el;
                }}
                type="button"
                onClick={() => onSelect(node.path)}
                onKeyDown={(e) => handleNodeKeyDown(e, node.path, node)}
                className="flex min-w-0 flex-1 items-center gap-1.5 py-1.5 text-left outline-none focus-visible:underline"
                title={`${fullDisplay} (${node.path})`}
              >
                {isSel ? <FolderOpen className="h-3.5 w-3.5 shrink-0" /> : <Folder className="h-3.5 w-3.5 shrink-0" />}
                <span className="truncate font-medium">{displayName}</span>
              </button>

              {onCreateFolder && node.depth < 4 && (
                <button
                  type="button"
                  title={t('createSubfolderInTitle', { path: fullDisplay })}
                  aria-label={t('createSubfolderInTitle', { path: fullDisplay })}
                  onClick={(e) => {
                    e.stopPropagation();
                    onCreateFolder(node.path);
                  }}
                  className={`${isSel ? 'inline-flex' : 'hidden group-focus-within:inline-flex group-hover:inline-flex dv-touch-reveal'} rounded p-1 hover:bg-black/10`}
                >
                  <FolderPlus className="h-3 w-3" />
                </button>
              )}
              {onRenameFolder && (
                <button
                  type="button"
                  title={t('renameFolderTitle', { path: fullDisplay })}
                  aria-label={t('renameFolderTitle', { path: fullDisplay })}
                  onClick={(e) => {
                    e.stopPropagation();
                    onRenameFolder(node.path);
                  }}
                  className={`${isSel ? 'inline-flex' : 'hidden group-focus-within:inline-flex group-hover:inline-flex dv-touch-reveal'} rounded p-1 hover:bg-black/10`}
                >
                  <Pencil className="h-3 w-3" />
                </button>
              )}
              {onDeleteFolder && (
                <button
                  type="button"
                  title={t('deleteFolderTitle', { path: fullDisplay })}
                  aria-label={t('deleteFolderTitle', { path: fullDisplay })}
                  onClick={(e) => {
                    e.stopPropagation();
                    onDeleteFolder(node);
                  }}
                  className={`${isSel ? 'inline-flex' : 'hidden group-focus-within:inline-flex group-hover:inline-flex dv-touch-reveal'} rounded p-1 dv-hover`}
                  style={{ color: 'var(--danger)' }}
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              )}

              <span className="ml-0.5 shrink-0 text-[11px]" style={{ color: 'var(--text-muted)' }}>
                {node.total_doc_count}
              </span>
            </div>
          );
        })}

        {orderedNodes.length === 0 && filterQuery.trim() && (
          <div className="px-2 py-2 text-[11px]" style={{ color: 'var(--text-muted)' }}>
            {t('docPickerNoMatch')}
          </div>
        )}
      </div>
    </div>
  );
}
