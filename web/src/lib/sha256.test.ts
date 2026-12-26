import { createHash, randomBytes, webcrypto } from 'node:crypto';
import { afterEach, expect, it, vi } from 'vitest';
import { sha256Hex, sha256HexPureJs } from './sha256';

afterEach(() => vi.unstubAllGlobals());

it.each([
  ['', 'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'],
  ['abc', 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'],
  ['abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq',
    '248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1'],
])('matches the SHA-256 vector for %j without crypto', async (text, expected) => {
  vi.stubGlobal('crypto', undefined);
  expect(await sha256Hex(new TextEncoder().encode(text).buffer)).toBe(expected);
});

it('matches Node for UTF-8, padding boundaries and random binary blocks', async () => {
  vi.stubGlobal('crypto', webcrypto);
  for (const input of [new TextEncoder().encode('问数📊'), ...[55, 56, 64, 128, 2097165].map(n => randomBytes(n))]) {
    const bytes = new Uint8Array(input).buffer;
    const expected = createHash('sha256').update(input).digest('hex');
    expect(await sha256HexPureJs(bytes)).toBe(expected);
    expect(await sha256Hex(bytes)).toBe(expected);
  }
});

it('does not start a digest after abort and discards a late native digest', async () => {
  const digest = vi.fn(async () => new ArrayBuffer(32));
  vi.stubGlobal('crypto', { subtle: { digest } });
  const controller = new AbortController();
  const pending = sha256Hex(new ArrayBuffer(1), controller.signal);
  controller.abort('cancelled');
  for (const hash of [sha256Hex, sha256HexPureJs]) {
    await expect(hash(new ArrayBuffer(1), controller.signal)).rejects.toMatchObject({ name: 'AbortError' });
  }
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
  expect(digest).toHaveBeenCalledOnce();
});

it.each([1048577, 1048639, 1048640, 4 << 20])('allows cancellation after one MiB of %i bytes', async length => {
  const controller = new AbortController();
  const pending = sha256HexPureJs(new ArrayBuffer(length), controller.signal);
  controller.abort();
  await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
});
