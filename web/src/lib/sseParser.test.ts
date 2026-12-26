import { describe, expect, it } from 'vitest';
import { CONTRACT_SSE_EVENTS, ContractSseStreamDecoder, type SseParseResult } from './sseParser';

function decode(chunks: Uint8Array[]) {
  const decoder = new ContractSseStreamDecoder();
  const result: SseParseResult = { frames: [], errors: [] };
  for (const chunk of chunks) {
    const { frames, errors } = decoder.feedBytes(chunk);
    result.frames.push(...frames);
    result.errors.push(...errors);
  }
  return result;
}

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

  it('preserves complete events and errors at every byte cut, including within CRLF and UTF-8', () => {
    const expected = {
      frames: [
        { event: 'message.delta', rawEvent: 'message.delta', data: { delta: '净销售额📊' } },
        { event: 'unknown', rawEvent: 'extension', data: { seq: 4 } },
      ],
      errors: [{ rawEvent: 'sql.validated', reason: 'Malformed JSON in SSE data frame' }],
    };
    for (const eol of ['\n', '\r\n']) {
      const input = new TextEncoder().encode([
        ': keep-alive', '', 'event: message.delta', 'data: {"delta":', 'data: "净销售额📊"}', '',
        'event: sql.validated', 'data: {broken', '', 'event: extension', 'data: {"seq":4}', '',
        'event: run.completed', 'data: {"seq":5}', '',
      ].join(eol));
      // A disconnected stream must not commit the last, unterminated event.
      for (let i = 0; i <= input.length; i++) {
        expect(decode([input.subarray(0, i), input.subarray(i)])).toEqual(expected);
      }
      expect(decode(Array.from(input, b => Uint8Array.of(b)))).toEqual(expected);
    }
  });

  it('explicit flush completes only the pending block once for every trailing line ending', () => {
    for (const tail of ['', '\r', '\n', '\r\n']) {
      const decoder = new ContractSseStreamDecoder();
      for (const char of 'event: run.completed\r\ndata: {"seq":5}' + tail) {
        expect(decoder.feedText(char)).toEqual({ frames: [], errors: [] });
      }
      expect(decoder.flush()).toEqual({
        frames: [{ event: 'run.completed', rawEvent: 'run.completed', data: { seq: 5 } }],
        errors: [],
      });
      expect(decoder.flush()).toEqual({ frames: [], errors: [] });
    }
  });

  it('preserves an unfinished whitespace prefix when flush is followed by more input', () => {
    for (const prefix of [' ', '\t', '  \t']) {
      const decoder = new ContractSseStreamDecoder();
      decoder.feedText(prefix);
      expect(decoder.flush()).toEqual({ frames: [], errors: [] });
      expect(decoder.feedText('data: {"ignored":true}\n\n')).toEqual({ frames: [], errors: [] });
    }
  });

  it('copies reusable byte buffers and keeps byte/text ordering through explicit flush', () => {
    const encoder = new TextEncoder();
    const value = '净额📊'.repeat(2000);
    for (const size of [1, 31, 1024, 8192, 8193]) {
      const decoder = new ContractSseStreamDecoder();
      decoder.feedText('event: message.delta\ndata: {"delta":"');
      const data = encoder.encode(value);
      const scratch = new Uint8Array(size);
      let premature = 0;
      for (let i = 0; i < data.length; i += size) {
        const part = data.subarray(i, i + size);
        scratch.set(part);
        const { frames, errors } = decoder.feedBytes(scratch.subarray(0, part.length));
        premature += frames.length + errors.length;
        scratch.fill(0);
      }
      expect(premature).toBe(0);
      decoder.feedText('。');
      decoder.feedBytes(encoder.encode('"}'));
      expect(decoder.flush()).toEqual({
        frames: [{ event: 'message.delta', rawEvent: 'message.delta', data: { delta: value + '。' } }],
        errors: [],
      });
    }
  });

  it('retains every field at the text spill boundary including a split blank line', () => {
    for (const end of ['\n', '\r\n']) for (const length of [1023, 1024, 1025, 2049]) {
      const payload = 'a'.repeat(length);
      const text = [
        ': ignored', 'event: run.failed', 'event: message.delta ', 'data:', 'data: {',
        'data: "delta":"' + payload + '"', 'data: }', '', '',
      ].join(end);
      const cuts = [1023, 1024, 1025, ...Array.from({ length: 6 }, (_, i) => text.length - 1 - i)];
      for (const cut of cuts) {
        const decoder = new ContractSseStreamDecoder();
        expect(decoder.feedText(text.slice(0, cut))).toEqual({ frames: [], errors: [] });
        expect(decoder.feedText(text.slice(cut))).toEqual({ frames: [{
          event: 'message.delta', rawEvent: 'message.delta', data: { delta: payload },
        }], errors: [] });
        expect(decoder.flush()).toEqual({ frames: [], errors: [] });
      }
    }
  });
});
