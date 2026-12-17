import { afterEach, expect, it, vi } from 'vitest';
import { downloadOssie, previewOssie } from './semanticsApi';

afterEach(() => vi.unstubAllGlobals());

it.each([
  ['proj_dw', 'proj_dw'],
  ['a/b', 'a%2Fb'],
  ['a?preview=true#', 'a%3Fpreview%3Dtrue%23'],
])('encodes %s as one project segment for both export operations', async (id, segment) => {
  const fetch = vi.fn(async () => Response.json({ code: 'RELEASE_NOT_FOUND' }, { status: 404 }));
  vi.stubGlobal('fetch', fetch);
  const { signal } = new AbortController();
  const path = `/api/v1/knowledge/${segment}/export/ossie`;
  const digest = 'a'.repeat(64);
  await previewOssie(id, signal, 'mapping', 'one&preview=true');
  await downloadOssie(id, 'one&preview=true', signal, 'mapping', digest);
  expect(fetch).toHaveBeenNthCalledWith(1, `${path}?preview=true&scope=mapping&release_id=one%26preview%3Dtrue`, expect.anything());
  expect(fetch).toHaveBeenNthCalledWith(2, `${path}?release_id=one%26preview%3Dtrue&scope=mapping&expected_sha256=${digest}`, expect.anything());
});
