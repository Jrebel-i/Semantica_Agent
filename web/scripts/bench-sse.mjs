// Node >=22.18 can load both unmodified TypeScript decoders.
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { ContractSseStreamDecoder as Candidate, readSse } from '../src/lib/sseParser.ts';

if (!process.argv[2]) throw new Error('Usage: node scripts/bench-sse.mjs /path/to/base/web/src/lib/sseParser.ts');
const { ContractSseStreamDecoder: Baseline, readSse: readBaseline } = await import(pathToFileURL(process.argv[2]));
const encoder = new TextEncoder();

function decode(Decoder, chunks) {
  const decoder = new Decoder();
  return [...chunks.map(chunk => decoder.feedBytes(chunk)), decoder.flush()];
}

// Compare each delivery, including intermediate errors and explicit final flush.
let cases = 0;
for (const text of [
  ': keep-alive\n\nevent: message.delta\ndata: {"delta":\ndata: "订单📊"}\n\n' +
    'event: sql.validated\ndata: {broken\n\nevent: extension\ndata: {"seq":4}\n\nevent: run.completed\ndata: {"seq":5}\n',
  'event: run.failed\ndata: {"code":"retrieval_failed"}\n\n',
  'event: session.ready\ndata: null\n\n',
]) {
  for (const newline of ['\n', '\r\n']) {
    const bytes = encoder.encode(text.replaceAll('\n', newline));
    for (let i = 0; i <= bytes.length; i++) {
      for (let j = i; j <= bytes.length; j++) {
        const chunks = [bytes.subarray(0, i), bytes.subarray(i, j), bytes.subarray(j)];
        assert.deepEqual(decode(Candidate, chunks), decode(Baseline, chunks));
        cases++;
      }
    }
  }
}
console.log(JSON.stringify({ node: process.version, differential_cases: cases }));

// Expose the transport's batch error policy separately from decoder equality.
// Observations only: a future choice to deliver valid prefixes can change this.
async function beforeError(read, chunks) {
  const stream = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  let delivered = 0;
  try {
    for await (const batch of read(stream, new AbortController().signal)) delivered += batch.length;
  } catch (error) {
    if (error.message === 'Invalid event stream') return delivered;
    throw error;
  }
  throw new Error('Malformed event did not raise a stream error');
}
const valid = 'event: message.delta\ndata: {"delta":"净额"}\n\n';
const broken = 'event: run.failed\ndata: {\n\n';
for (const [build, read] of [['baseline', readBaseline], ['candidate', readSse]]) {
  console.log(JSON.stringify({
    build, delivered_before_error: {
      split: await beforeError(read, [valid, broken]), combined: await beforeError(read, [valid + broken]),
    },
  }));
}

const evidence = {
  seq: 3, run_id: 'x', message_id: 'm', session_id: 's', tool: 'search_knowledge',
  citations: Array.from({ length: 8 }, (_, i) => ({
    zone: 'A', ref: '文档.md#L1-20', excerpt: '订单金额', detail: '订单金额'.repeat(2048), id: 'cite-' + i,
  })),
};
function measure(Decoder, chunks, expected) {
  const decoder = new Decoder();
  const frames = [];
  const start = performance.now();
  for (const chunk of chunks) {
    const result = decoder.feedBytes(chunk);
    if (result.errors.length) throw new Error(result.errors[0].reason);
    if (result.frames.length) frames.push(...result.frames);
  }
  const elapsed = performance.now() - start;
  assert.deepEqual(frames, expected);
  return elapsed;
}

function compare(event, payloads) {
  const expected = payloads.map(data => ({ event, rawEvent: event, data }));
  const bytes = encoder.encode(payloads.map(data =>
    'event: ' + event + '\r\ndata: ' + JSON.stringify(data) + '\r\n\r\n',
  ).join(''));
  for (const chunkBytes of [16384, 1024, 128, 32, 8]) {
    const chunks = [];
    for (let i = 0; i < bytes.length; i += chunkBytes) chunks.push(bytes.subarray(i, i + chunkBytes));
    const decoders = [Baseline, Candidate];
    const timings = [[], []];
    // Average fast, millisecond-scale cases over a fixed number of fresh
    // streams to make scheduler interruptions less prominent in the median.
    const streams = payloads.length > 1 || chunkBytes >= 1024 ? 16 : 1;
    for (let i = 0; i < 9; i++) {
      for (const j of [i % 2, 1 - i % 2]) {
        let time = 0;
        for (let n = 0; n < streams; n++) time += measure(decoders[j], chunks, expected);
        if (i >= 2) timings[j].push(time / streams);
      }
    }
    const [before, after] = timings.map(samples => samples.sort((a, b) => a - b)[3]);
    console.log(JSON.stringify({
      event, frames: expected.length, total_bytes: bytes.length, chunk_bytes: chunkBytes,
      samples: 7, streams_per_sample: streams, baseline_ms: before, candidate_ms: after, speedup: before / after,
    }));
  }
}

compare('message.delta', Array.from({ length: 512 }, (_, i) => ({
  seq: i + 1, run_id: 'x', message_id: 'm', session_id: 's', delta: '订单金额',
})));
compare('tool.result', [evidence]);
