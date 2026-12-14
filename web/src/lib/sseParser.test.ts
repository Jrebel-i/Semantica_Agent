import { describe, expect, it } from 'vitest';
import { CONTRACT_SSE_EVENTS, ContractSseStreamDecoder } from './sseParser';

describe('ContractSseStreamDecoder', () => {
  it.each(CONTRACT_SSE_EVENTS)('parses contract SSE event %s', (eventName) => {
    const decoder = new ContractSseStreamDecoder();
    const res = decoder.feedText(`event: ${eventName}\ndata: {"ok":true,"label":"中文测试"}\n\n`);
    expect(res.errors).toEqual([]);
    expect(res.frames).toEqual([
      {
        event: eventName,
        rawEvent: eventName,
        data: { ok: true, label: '中文测试' },
      },
    ]);
  });

  it('decodes split multi-byte UTF-8 chunks across frame boundaries', () => {
    const encoder = new TextEncoder();
    const raw = encoder.encode('event: message.delta\ndata: {"delta":"净销售额统计"}\n\n');
    const splitPoint = raw.indexOf(0xe9) + 1; // split inside a 3-byte UTF-8 character

    const decoder = new ContractSseStreamDecoder();
    const first = decoder.feedBytes(raw.slice(0, splitPoint));
    const second = decoder.feedBytes(raw.slice(splitPoint));

    expect(first.frames).toEqual([]);
    expect(second.errors).toEqual([]);
    expect(second.frames).toEqual([
      {
        event: 'message.delta',
        rawEvent: 'message.delta',
        data: { delta: '净销售额统计' },
      },
    ]);
  });

  it('reports malformed JSON frames without throwing', () => {
    const decoder = new ContractSseStreamDecoder();
    const res = decoder.feedText('event: sql.validated\ndata: {broken\n\n');
    expect(res.frames).toEqual([]);
    expect(res.errors).toHaveLength(1);
    expect(res.errors[0].rawEvent).toBe('sql.validated');
  });
});
