import { useMemo, useState } from 'react';
import { ChevronDown, ChevronRight, Folder, FolderOpen, FolderPlus, Pencil } from 'lucide-react';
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
}

export function FolderTreePicker({
  folders,
  selectedPath,
  onSelect,
  totalDocumentsCount,
  showAllOption = true,
  onCreateFolder,
  onRenameFolder,
}: Props) {
  const { t, topicLabel } = useI18n();
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  const childrenMap = useMemo(() => {
    const map: Record<string, FolderNode[]> = {};
    for (const f of folders) {
      const parent = f.parent_path || '';
      (map[parent] ||= []).push(f);
    }
    return map;
  }, [folders]);

  const orderedNodes = useMemo(() => {
    const list: FolderNode[] = [];
    const walk = (parent: string) => {
      const kids = childrenMap[parent] || [];
      for (const node of kids) {
        list.push(node);
        if (!collapsed[node.path]) {
          walk(node.path);
        }
      }
    };
    walk('');
    return list;
  }, [childrenMap, collapsed]);

  return (
    <div className="space-y-0.5 text-xs">
      {showAllOption && (
        <button
          type="button"
          onClick={() => onSelect('')}
          className="flex w-full items-center justify-between rounded-md px-2 py-1.5 text-left font-medium transition-colors"
          style={{
            background: selectedPath === '' ? 'var(--accent-soft)' : 'transparent',
            color: selectedPath === '' ? 'var(--accent)' : 'var(--text)',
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
        const hasKids = (childrenMap[node.path] || []).length > 0;
        const isSel = selectedPath === node.path;
        const isCollapsed = Boolean(collapsed[node.path]);
        const indentPx = Math.max(0, (node.depth - 1) * 14);
        const displayName = node.depth === 1 ? topicLabel(node.path) : node.name;
        const fullDisplay = topicLabel(node.path);
        return (
          <div
            key={node.path}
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
              type="button"
              onClick={() => onSelect(node.path)}
              className="flex min-w-0 flex-1 items-center gap-1.5 py-1.5 text-left"
              title={`${fullDisplay} (${node.path})`}
            >
              {isSel ? <FolderOpen className="h-3.5 w-3.5 shrink-0" /> : <Folder className="h-3.5 w-3.5 shrink-0" />}
              <span className="truncate font-medium">{displayName}</span>
            </button>

            {onCreateFolder && node.depth < 4 && (
              <button
                type="button"
                title={t('createSubfolderInTitle', { path: fullDisplay })}
                onClick={(e) => {
                  e.stopPropagation();
                  onCreateFolder(node.path);
                }}
                className="hidden rounded p-1 hover:bg-black/10 group-hover:inline-flex"
              >
                <FolderPlus className="h-3 w-3" />
              </button>
            )}
            {onRenameFolder && (
              <button
                type="button"
                title={t('renameFolderTitle', { path: fullDisplay })}
                onClick={(e) => {
                  e.stopPropagation();
                  onRenameFolder(node.path);
                }}
                className="hidden rounded p-1 hover:bg-black/10 group-hover:inline-flex"
              >
                <Pencil className="h-3 w-3" />
              </button>
            )}

            <span className="ml-0.5 shrink-0 text-[11px]" style={{ color: 'var(--text-muted)' }}>
              {node.total_doc_count}
            </span>
          </div>
        );
      })}
    </div>
  );
}
