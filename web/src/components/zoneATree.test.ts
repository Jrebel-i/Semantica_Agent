import { describe, expect, it } from 'vitest';
import type { ZoneADocumentListItem, ZoneAFolderNode } from '../lib/documentsApi';
import {
  areAllFoldersExpanded,
  collectAllFolderPaths,
  collectAncestorPaths,
  countFolderNodes,
  defaultExpandedFolders,
  directFolderCount,
  expandPathMap,
  extractCompleteFolderDocs,
  folderNeedsFetch,
  foldersInOrder,
  groupDocumentsByFolder,
  documentSelection,
  shouldShowRootPager,
} from './zoneATree';

function collectFolderPathSet(nodes: ZoneAFolderNode[]) {
  return new Set(Array.from(foldersInOrder(nodes), node => node.path));
}

function folder(
  path: string,
  docCount: number,
  matchingCount = docCount,
  children: ZoneAFolderNode[] = [],
): ZoneAFolderNode {
  return {
    path,
    name: path.split('/').at(-1) ?? path,
    doc_count: docCount,
    matching_count: matchingCount,
    children,
  };
}

function doc(docId: string, folderPath: string, filename: string): ZoneADocumentListItem {
  return {
    doc_id: docId,
    project_id: 'proj_1',
    folder_path: folderPath,
    filename,
    title: filename,
    file_format: 'markdown',
    latest_version_id: `ver_${docId}`,
    latest_version_number: 1,
    published_version_id: null,
    migration_status: 'pending',
    is_deprecated: false,
    is_frozen: false,
    latest_task_id: null,
    partial_quarantine: false,
    quarantined_count: 0,
    updated_at_utc: '2026-12-21T00:00:00Z',
  };
}

describe('zoneATree pure helpers', () => {
  it('checks exactly the document IDs sent in a migration, including names inherited by plain objects', () => {
    const keys = ['', '1', '中文', '__proto__', 'constructor', 'toString'];
    for (const count of [0, 32, 33]) for (let mask = 0; mask < 1 << keys.length; mask++) {
      const selected = keys.filter((_, i) => mask & (1 << i));
      const ids = [...selected, ...Array.from({ length: count }, (_, i) => 'doc-' + i)];
      const paths = Object.fromEntries(ids.map(id => [id, '']));
      Object.defineProperty(paths, 'hidden', { value: 'a.md' });
      const selection = documentSelection(paths);
      expect(selection.ids).toEqual(Object.keys(paths));
      for (const id of [...keys, 'doc-0', 'hidden', 1, null, undefined]) {
        expect(selection.includes(id)).toBe(selection.ids.some(key => key === id));
      }
    }
  });

  it('walks only open branches in display order for every expansion subset', () => {
    const nodes = [
      folder('a', 3, 2, [
        folder('a/b', 2, 1, [folder('a/b/c', 1, 0)]),
        folder('a/d', 1, 1),
      ]),
      folder('x', 0),
    ];
    const paths = ['a', 'a/b', 'a/b/c', 'a/d', 'x'];
    const all = Object.fromEntries(paths.map(path => [path, true]));
    expect(countFolderNodes(nodes)).toBe(paths.length);
    expect([...collectFolderPathSet(nodes)]).toEqual(paths);
    expect(collectAllFolderPaths(nodes, false)).toEqual(all);
    expect(collectAllFolderPaths(nodes, true)).toEqual({ a: true, 'a/b': true, 'a/d': true });
    for (let mask = 0; mask < 2 ** paths.length; mask++) {
      const expanded = Object.fromEntries(paths.map((path, i) => [path, Boolean(mask & (1 << i))]));
      const visible = paths.filter(path => collectAncestorPaths(path).every(part => expanded[part]));
      expect(Array.from(foldersInOrder(nodes, expanded), node => node.path)).toEqual(visible);
      expect(areAllFoldersExpanded(nodes, expanded)).toBe(visible.length === paths.length);
    }
    expect(areAllFoldersExpanded([], {})).toBe(false);
  });

  it('partitions each page independently of unknown folders and preserves original item order', () => {
    const paths = ['a', 'a/b', 'a/b', 'unknown', ''];
    const nodes = [folder('a', 3, 3, [folder('a/b', 2)])];
    const known = collectFolderPathSet(nodes);
    const docs = paths.map((path, i) => doc(String(i), path, i + '.md'));
    for (let mask = 0; mask < 2 ** docs.length; mask++) {
      const page = docs.filter((_, i) => mask & (1 << i));
      const { byFolder, rootItems } = groupDocumentsByFolder(page, known);
      const complete = extractCompleteFolderDocs(nodes, page, {
        selectedFolder: '', useMatching: false, total: docs.length,
      });
      expect(rootItems).toEqual(page.filter(item => !known.has(item.folder_path)));
      for (const path of known) {
        const items = page.filter(item => item.folder_path === path);
        expect(byFolder.get(path) ?? []).toEqual(items);
        const all = docs.filter(item => item.folder_path === path);
        expect(complete[path]).toEqual(items.length === all.length ? all : undefined);
      }
    }
  });

  it.each([
    ['', []],
    ['  /  ', []],
    ['air', ['air']],
    ['air/rules', ['air', 'air/rules']],
    [
      'business-scenarios/air/operating-analysis/profitability/order-profit-components',
      [
        'business-scenarios',
        'business-scenarios/air',
        'business-scenarios/air/operating-analysis',
        'business-scenarios/air/operating-analysis/profitability',
        'business-scenarios/air/operating-analysis/profitability/order-profit-components',
      ],
    ],
  ])('collectAncestorPaths(%j)', (input, expected) => {
    expect(collectAncestorPaths(input)).toEqual(expected);
  });

  it('computes directFolderCount excluding descendant counts and clamps at 0', () => {
    const orderProfit = folder('business-scenarios/air/order-profit-components', 14, 2);
    const airNode = folder('business-scenarios/air', 22, 5, [
      orderProfit,
      folder('business-scenarios/air/other', 8, 3),
    ]);
    const deep = folder('business-scenarios', 22, 5, [airNode]);
    expect(directFolderCount(deep, false)).toBe(0);
    expect(directFolderCount(airNode, false)).toBe(0);
    expect(directFolderCount(orderProfit, false)).toBe(14);
    expect(directFolderCount(orderProfit, true)).toBe(2);

    const mixed = folder('mixed', 5, 3, [folder('mixed/sub', 2, 1)]);
    expect(directFolderCount(mixed, false)).toBe(3);
    expect(directFolderCount(mixed, true)).toBe(2);

    const inconsistent = folder('bad', 1, 0, [folder('bad/sub', 3, 2)]);
    expect(directFolderCount(inconsistent, false)).toBe(0);
    expect(directFolderCount(inconsistent, true)).toBe(0);
  });

  it('auto-expands small trees with docs while keeping empty leaf folders folded', () => {
    const nodes = [
      folder('air', 2, 2, [
        folder('air/rules', 1, 1),
        folder('air/empty', 0, 0),
        folder('air/archive', 1, 1),
      ]),
    ];
    expect(defaultExpandedFolders(nodes, [doc('d1', 'air/rules', 'a.md')], 2)).toEqual({
      air: true,
      'air/rules': true,
      'air/archive': true,
    });
  });

  it('auto-expands only the first active document branch for large (>30 doc) trees', () => {
    const nodes = [
      folder('business-scenarios', 22, 22, [
        folder('business-scenarios/air', 22, 22, [
          folder('business-scenarios/air/order-profit-components', 14, 14),
        ]),
      ]),
      folder('metric-semantics', 131, 131),
    ];
    const items = [doc('d1', 'business-scenarios/air/order-profit-components', 'NDC航段奖励.md')];
    expect(defaultExpandedFolders(nodes, items, 153)).toEqual({
      'business-scenarios': true,
      'business-scenarios/air': true,
      'business-scenarios/air/order-profit-components': true,
    });
  });

  it('groups known-folder items under their folders and keeps root or unknown-folder items in rootItems', () => {
    const nodes = [folder('air', 1, 1, [folder('air/rules', 1, 1)])];
    const known = collectFolderPathSet(nodes);
    const { byFolder, rootItems } = groupDocumentsByFolder(
      [
        doc('d1', 'air/rules', 'spec.md'),
        doc('d2', '', 'readme.md'),
        doc('d3', 'orphan/path', 'legacy.md'),
      ],
      known,
    );
    expect(byFolder.get('air/rules')?.map((item) => item.doc_id)).toEqual(['d1']);
    expect(rootItems.map((item) => item.doc_id)).toEqual(['d2', 'd3']);
  });

  it('determines when expanding a folder needs an incremental fetch', () => {
    const leaf14 = folder('business-scenarios/air/order-profit-components', 14, 14);
    const parentOnly = folder('business-scenarios', 22, 22, [leaf14, folder('business-scenarios/other', 8, 8)]);

    // Parent with 0 direct docs never needs a direct file fetch
    expect(
      folderNeedsFetch(parentOnly, {
        selectedFolder: '',
        total: 153,
        loadedCount: 50,
        useMatching: false,
        cached: false,
      }),
    ).toBe(false);

    // Small project fully loaded into treeData.items needs no extra fetch
    expect(
      folderNeedsFetch(leaf14, {
        selectedFolder: '',
        total: 14,
        loadedCount: 14,
        useMatching: false,
        cached: false,
      }),
    ).toBe(false);

    // Large project with selectedFolder === '' and truncated items needs fetch
    expect(
      folderNeedsFetch(leaf14, {
        selectedFolder: '',
        total: 153,
        loadedCount: 50,
        useMatching: false,
        cached: false,
      }),
    ).toBe(true);

    // Already selected folder does not need a duplicate fetch
    expect(
      folderNeedsFetch(leaf14, {
        selectedFolder: leaf14.path,
        total: 14,
        loadedCount: 14,
        useMatching: false,
        cached: false,
      }),
    ).toBe(false);

    // Already cached folder does not need another fetch
    expect(
      folderNeedsFetch(leaf14, {
        selectedFolder: '',
        total: 153,
        loadedCount: 50,
        useMatching: false,
        cached: true,
      }),
    ).toBe(false);
  });

  it('tracks expand-all and matching-only folder path collection', () => {
    const nodes = [folder('a', 2, 1, [folder('a/b', 1, 1), folder('a/c', 1, 0)])];
    expect(collectAllFolderPaths(nodes, true)).toEqual({ a: true, 'a/b': true });
    expect(expandPathMap(['a/c'])).toEqual({ a: true, 'a/c': true });
    expect(areAllFoldersExpanded(nodes, { a: true, 'a/b': true })).toBe(false);
    expect(areAllFoldersExpanded(nodes, { a: true, 'a/b': true, 'a/c': true })).toBe(true);
  });

  it('extractCompleteFolderDocs caches complete folders and excludes truncated large folders', () => {
    const nodes = [
      folder('business-scenarios', 2, 2, [
        folder('business-scenarios/order-profit-components', 2, 2),
      ]),
      folder('metric-semantics', 131, 131),
      folder('empty-dir', 0, 0),
    ];
    const truncatedItems = [
      doc('d1', 'business-scenarios/order-profit-components', 'NDC航段奖励.md'),
      doc('d2', 'business-scenarios/order-profit-components', 'VCC后返.md'),
      doc('d3', 'metric-semantics', 'gmv.md'),
    ];
    const partialCache = extractCompleteFolderDocs(nodes, truncatedItems, {
      selectedFolder: '',
      total: 133,
      useMatching: false,
    });
    expect(Object.keys(partialCache)).toEqual(['business-scenarios/order-profit-components']);
    expect(partialCache['business-scenarios/order-profit-components'].map((d) => d.doc_id)).toEqual(['d1', 'd2']);

    const fullCache = extractCompleteFolderDocs(
      [folder('air', 1, 1, [folder('air/rules', 1, 1), folder('air/empty', 0, 0)])],
      [doc('d1', 'air/rules', 'spec.md')],
      { selectedFolder: '', total: 1, useMatching: false },
    );
    expect(Object.keys(fullCache).sort()).toEqual(['air', 'air/empty', 'air/rules']);
    expect(fullCache['air/empty']).toEqual([]);
  });

  it.each([
    {
      name: '153-doc folder tree at root hides global root pager',
      folders: [folder('business-scenarios', 22), folder('metric-semantics', 131)],
      opts: { selectedFolder: '', total: 153, totalPages: 4, rootLoadedCount: 0, useMatching: false, selectedLeafHasInlinePager: false },
      expected: false,
    },
    {
      name: 'selected leaf folder with inline pager hides bottom pager',
      folders: [folder('metric-semantics', 131)],
      opts: { selectedFolder: 'metric-semantics', total: 131, totalPages: 3, rootLoadedCount: 0, useMatching: false, selectedLeafHasInlinePager: true },
      expected: false,
    },
    {
      name: 'flat folderless repo with >50 docs shows bottom pager',
      folders: [],
      opts: { selectedFolder: '', total: 80, totalPages: 2, rootLoadedCount: 50, useMatching: false, selectedLeafHasInlinePager: false },
      expected: true,
    },
    {
      name: 'hybrid repo with >50 root-level folderless docs shows bottom pager',
      folders: [folder('air', 10)],
      opts: { selectedFolder: '', total: 90, totalPages: 2, rootLoadedCount: 40, useMatching: false, selectedLeafHasInlinePager: false },
      expected: true,
    },
    {
      name: 'single-page tree never shows bottom pager',
      folders: [],
      opts: { selectedFolder: '', total: 10, totalPages: 1, rootLoadedCount: 10, useMatching: false, selectedLeafHasInlinePager: false },
      expected: false,
    },
  ])('shouldShowRootPager: $name', ({ folders, opts, expected }) => {
    expect(shouldShowRootPager(folders, opts)).toBe(expected);
  });
});
