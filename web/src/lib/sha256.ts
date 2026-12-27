// FIPS 180-4 §4.2.2, §6.2. All word sums wrap at 32 bits.
const K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function rotate(x: number, n: number) {
  return (x >>> n) | (x << (32 - n));
}

function compress(state: Uint32Array, w: Uint32Array, block: DataView, offset: number) {
  for (let i = 0; i < 16; i++) w[i] = block.getUint32(offset + i * 4);
  for (let i = 16; i < 64; i++) {
    const x = w[i - 15], y = w[i - 2];
    const s0 = rotate(x, 7) ^ rotate(x, 18) ^ (x >>> 3);
    const s1 = rotate(y, 17) ^ rotate(y, 19) ^ (y >>> 10);
    w[i] = w[i - 16] + s0 + w[i - 7] + s1;
  }
  let [a, b, c, d, e, f, g, h] = state;
  for (let i = 0; i < 64; i++) {
    const s1 = rotate(e, 6) ^ rotate(e, 11) ^ rotate(e, 25);
    const t1 = h + s1 + ((e & f) ^ (~e & g)) + K[i] + w[i];
    const s0 = rotate(a, 2) ^ rotate(a, 13) ^ rotate(a, 22);
    const t2 = s0 + ((a & b) ^ (a & c) ^ (b & c));
    h = g; g = f; f = e; e = (d + t1) | 0;
    d = c; c = b; b = a; a = (t1 + t2) | 0;
  }
  state[0] += a; state[1] += b; state[2] += c; state[3] += d;
  state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

function checkAbort(signal?: AbortSignal) {
  if (signal?.aborted) throw new DOMException('Cancelled', 'AbortError');
}

export async function sha256HexPureJs(bytes: ArrayBuffer, signal?: AbortSignal): Promise<string> {
  checkAbort(signal);
  const state = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const w = new Uint32Array(64);
  const input = new DataView(bytes);
  const length = bytes.byteLength;
  const remainder = length % 64;
  for (let offset = 0; offset < length - remainder; offset += 64) {
    compress(state, w, input, offset);
    // Yield after each complete MiB, including when only the padded tail remains.
    if ((offset + 64) % (1 << 20) === 0 && offset + 64 < length) {
      await new Promise<void>(resolve => setTimeout(resolve, 0));
      checkAbort(signal);
    }
  }
  checkAbort(signal);
  const tail = new DataView(new ArrayBuffer(remainder < 56 ? 64 : 128));
  new Uint8Array(tail.buffer).set(new Uint8Array(bytes, length - remainder));
  tail.setUint8(remainder, 0x80);
  tail.setBigUint64(tail.byteLength - 8, BigInt(length) * 8n);
  for (let offset = 0; offset < tail.byteLength; offset += 64) compress(state, w, tail, offset);
  checkAbort(signal);
  return Array.from(state, word => word.toString(16).padStart(8, '0')).join('');
}

export async function sha256Hex(bytes: ArrayBuffer, signal?: AbortSignal): Promise<string> {
  checkAbort(signal);
  const subtle = globalThis.crypto?.subtle;
  if (!subtle?.digest) return sha256HexPureJs(bytes, signal);
  const hash = await subtle.digest('SHA-256', bytes);
  checkAbort(signal);
  if (hash.byteLength !== 32) throw new Error('Invalid SHA-256 digest');
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, '0')).join('');
}
