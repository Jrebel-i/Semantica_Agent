import type { ZoneADocumentListItem, ZoneAFolderNode } from '../lib/documentsApi';

export const SMALL_TREE_AUTO_EXPAND_LIMIT = 30;
export const SMALL_FOLDER_COUNT_LIMIT = 15;
export const ZONE_A_TREE_PAGE_SIZE = 50;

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

export function collectAllFolderPaths(
  nodes: ZoneAFolderNode[],
  matchingOnly: boolean,
): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  const walk = (node: ZoneAFolderNode) => {
    if (!matchingOnly || node.matching_count > 0) {
      expanded[node.path] = true;
    }
    for (const child of node.children ?? []) {
      walk(child);
    }
  };
  for (const node of nodes) {
    walk(node);
  }
  return expanded;
}

export function collectFolderPathSet(nodes: ZoneAFolderNode[]): Set<string> {
  const set = new Set<string>();
  const walk = (node: ZoneAFolderNode) => {
    set.add(node.path);
    for (const child of node.children ?? []) {
      walk(child);
    }
  };
  for (const node of nodes) {
    walk(node);
  }
  return set;
}

export function countFolderNodes(nodes: ZoneAFolderNode[]): number {
  let count = 0;
  const walk = (node: ZoneAFolderNode) => {
    count += 1;
    for (const child of node.children ?? []) {
      walk(child);
    }
  };
  for (const node of nodes) {
    walk(node);
  }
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
    const withDocs = collectAllFolderPaths(nodes, false);
    // Keep empty leaf folders collapsed on initial load unless they are the only folders.
    const pruned: Record<string, boolean> = {};
    const walk = (node: ZoneAFolderNode) => {
      if (node.doc_count > 0 || (node.children ?? []).length > 0) {
        pruned[node.path] = true;
      }
      for (const child of node.children ?? []) {
        walk(child);
      }
    };
    for (const node of nodes) walk(node);
    return Object.keys(pruned).length > 0 ? pruned : withDocs;
  }
  const firstFolder = items.find((item) => item.folder_path)?.folder_path;
  if (firstFolder) {
    return expandPathMap([firstFolder]);
  }
  return { [nodes[0].path]: true };
}

export function groupDocumentsByFolder(
  items: ZoneADocumentListItem[],
  knownFolders: Set<string>,
): {
  byFolder: Map<string, ZoneADocumentListItem[]>;
  rootItems: ZoneADocumentListItem[];
} {
  const byFolder = new Map<string, ZoneADocumentListItem[]>();
  const rootItems: ZoneADocumentListItem[] = [];
  for (const item of items) {
    if (item.folder_path && knownFolders.has(item.folder_path)) {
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
  const byFolder = new Map<string, ZoneADocumentListItem[]>();
  for (const item of items) {
    if (!item.folder_path) continue;
    const list = byFolder.get(item.folder_path);
    if (list) list.push(item);
    else byFolder.set(item.folder_path, [item]);
  }
  const allInScopeLoaded = opts.total <= items.length;
  const complete: Record<string, ZoneADocumentListItem[]> = {};
  const walk = (node: ZoneAFolderNode) => {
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
    for (const child of node.children ?? []) {
      walk(child);
    }
  };
  for (const node of nodes) walk(node);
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
  let hasAny = false;
  const walk = (node: ZoneAFolderNode): boolean => {
    hasAny = true;
    if (!expanded[node.path]) return false;
    return (node.children ?? []).every(walk);
  };
  return nodes.every(walk) && hasAny;
}
