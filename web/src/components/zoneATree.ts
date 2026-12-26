import type { ZoneADocumentListItem, ZoneAFolderNode } from '../lib/documentsApi';

export const SMALL_TREE_AUTO_EXPAND_LIMIT = 30;
export const SMALL_FOLDER_COUNT_LIMIT = 15;
export const ZONE_A_TREE_PAGE_SIZE = 50;

// Keep the ordered migration list and its row checks tied to the same immutable snapshot.
export function documentSelection(paths: Record<string, string>) {
  const ids = Object.keys(paths);
  const includes = (id: unknown) => typeof id === 'string' && (ids.length <= 32
    ? ids.includes(id)
    : Object.prototype.propertyIsEnumerable.call(paths, id));
  return { ids, includes };
}

export function collectAncestorPaths(folderPath: string): string[] {
  const clean = folderPath.trim().replace(/^\/+|\/+$/g, '');
  if (!clean) return [];
  const parts = clean.split('/').filter(Boolean);
  const result: string[] = [];
  let acc = '';
  for (const part of parts) {
    acc = acc ? `${acc}/${part}` : part;
    result.push(acc);
  }
  return result;
}

export function expandPathMap(paths: Iterable<string>): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  for (const path of paths) {
    for (const ancestor of collectAncestorPaths(path)) {
      expanded[ancestor] = true;
    }
  }
  return expanded;
}

// Preserve the server's pre-order. An expanded child of a collapsed parent
// must never start an automatic fetch until its parent is opened.
export function* foldersInOrder(nodes: ZoneAFolderNode[], expanded?: Record<string, boolean>) {
  const stack = nodes.slice().reverse();
  while (stack.length) {
    const node = stack.pop()!;
    if (expanded && !expanded[node.path]) continue;
    yield node;
    const children = node.children ?? [];
    for (let i = children.length - 1; i >= 0; i--) stack.push(children[i]);
  }
}

export function collectAllFolderPaths(
  nodes: ZoneAFolderNode[],
  matchingOnly: boolean,
): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  for (const node of foldersInOrder(nodes)) {
    if (!matchingOnly || node.matching_count > 0) expanded[node.path] = true;
  }
  return expanded;
}

export function collectFolderPathSet(nodes: ZoneAFolderNode[]): Set<string> {
  const paths = new Set<string>();
  for (const node of foldersInOrder(nodes)) paths.add(node.path);
  return paths;
}

export function countFolderNodes(nodes: ZoneAFolderNode[]): number {
  let count = 0;
  for (const _ of foldersInOrder(nodes)) count++;
  return count;
}

export function directFolderCount(node: ZoneAFolderNode, useMatching: boolean): number {
  const total = useMatching ? node.matching_count : node.doc_count;
  const childSum = (node.children ?? []).reduce(
    (sum, child) => sum + (useMatching ? child.matching_count : child.doc_count),
    0,
  );
  return Math.max(0, total - childSum);
}

export function defaultExpandedFolders(
  nodes: ZoneAFolderNode[],
  items: ZoneADocumentListItem[],
  totalDocs: number,
): Record<string, boolean> {
  if (!nodes.length) return {};
  if (totalDocs <= SMALL_TREE_AUTO_EXPAND_LIMIT && countFolderNodes(nodes) <= SMALL_FOLDER_COUNT_LIMIT) {
    // Keep empty leaf folders collapsed on initial load unless they are the only folders.
    const pruned: Record<string, boolean> = {};
    for (const node of foldersInOrder(nodes)) {
      if (node.doc_count > 0 || (node.children ?? []).length > 0) {
        pruned[node.path] = true;
      }
    }
    return Object.keys(pruned).length > 0 ? pruned : collectAllFolderPaths(nodes, false);
  }
  const firstFolder = items.find((item) => item.folder_path)?.folder_path;
  if (firstFolder) {
    return expandPathMap([firstFolder]);
  }
  return { [nodes[0].path]: true };
}

export function groupDocumentsByFolder(
  items: ZoneADocumentListItem[],
  knownFolders?: Pick<Set<string>, 'has'>,
): {
  byFolder: Map<string, ZoneADocumentListItem[]>;
  rootItems: ZoneADocumentListItem[];
} {
  const byFolder = new Map<string, ZoneADocumentListItem[]>();
  const rootItems: ZoneADocumentListItem[] = [];
  for (const item of items) {
    if (item.folder_path && (!knownFolders || knownFolders.has(item.folder_path))) {
      const list = byFolder.get(item.folder_path);
      if (list) list.push(item);
      else byFolder.set(item.folder_path, [item]);
    } else {
      rootItems.push(item);
    }
  }
  return { byFolder, rootItems };
}

export function folderNeedsFetch(
  node: ZoneAFolderNode,
  opts: {
    selectedFolder: string;
    total: number;
    loadedCount: number;
    useMatching: boolean;
    cached: boolean;
  },
): boolean {
  if (opts.cached) return false;
  if (directFolderCount(node, opts.useMatching) <= 0) return false;
  if (opts.selectedFolder === node.path) return false;
  if (opts.selectedFolder === '' && opts.total <= opts.loadedCount) return false;
  if (
    opts.selectedFolder !== '' &&
    node.path.startsWith(`${opts.selectedFolder}/`) &&
    opts.total <= opts.loadedCount
  ) {
    return false;
  }
  return true;
}

export function extractCompleteFolderDocs(
  nodes: ZoneAFolderNode[],
  items: ZoneADocumentListItem[],
  opts: {
    selectedFolder: string;
    total: number;
    useMatching: boolean;
  },
): Record<string, ZoneADocumentListItem[]> {
  const { byFolder } = groupDocumentsByFolder(items);
  const allInScopeLoaded = opts.total <= items.length;
  const complete: Record<string, ZoneADocumentListItem[]> = {};
  for (const node of foldersInOrder(nodes)) {
    const direct = directFolderCount(node, opts.useMatching);
    const directDocs = byFolder.get(node.path) ?? [];
    const inScope =
      opts.selectedFolder === '' ||
      node.path === opts.selectedFolder ||
      node.path.startsWith(`${opts.selectedFolder}/`);
    if (inScope && allInScopeLoaded) {
      complete[node.path] = directDocs;
    } else if (direct > 0 && directDocs.length >= direct) {
      complete[node.path] = directDocs;
    }
  }
  return complete;
}

export function shouldShowRootPager(
  folders: ZoneAFolderNode[],
  opts: {
    selectedFolder: string;
    total: number;
    totalPages: number;
    rootLoadedCount: number;
    useMatching: boolean;
    selectedLeafHasInlinePager: boolean;
  },
): boolean {
  if (opts.totalPages <= 1) return false;
  if (opts.selectedLeafHasInlinePager) return false;
  if (folders.length === 0) return true;
  if (opts.selectedFolder !== '') return true;
  const folderTotal = folders.reduce(
    (sum, node) => sum + (opts.useMatching ? node.matching_count : node.doc_count),
    0,
  );
  const rootDirectCount = Math.max(0, opts.total - folderTotal);
  return rootDirectCount > opts.rootLoadedCount;
}

export function areAllFoldersExpanded(
  nodes: ZoneAFolderNode[],
  expanded: Record<string, boolean>,
): boolean {
  for (const node of foldersInOrder(nodes)) {
    if (!expanded[node.path]) return false;
  }
  return nodes.length > 0;
}
