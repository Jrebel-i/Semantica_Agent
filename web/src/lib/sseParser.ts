export const CONTRACT_SSE_EVENTS = [
  'session.ready',
  'tool.call',
  'tool.result',
  'hitl.clarification',
  'plan.proposed',
  'clarification.resumed',
  'sql.validated',
  'gap.reported',
  'message.delta',
  'run.completed',
  'run.failed',
  'run.cancelled',
] as const;

export type ContractSseEventName = (typeof CONTRACT_SSE_EVENTS)[number];

export interface ParsedSseFrame {
  event: ContractSseEventName | 'unknown';
  rawEvent: string;
  data: Record<string, unknown>;
}

export interface SseParseResult {
  frames: ParsedSseFrame[];
  errors: Array<{ rawEvent: string; reason: string }>;
}

const KNOWN_EVENTS = new Set<string>(CONTRACT_SSE_EVENTS);

export class ContractSseStreamDecoder {
  private fragments: string[] = [];
  private suffix = '';
  private decoder = new TextDecoder('utf-8');
  private pending?: Uint8Array;
  private used = 0;

  feedBytes(chunk: Uint8Array): SseParseResult {
    // UTF-8 encodes LF only as 0x0A. Without it no event can finish. Copy
    // small fragments because the transport may reuse its buffer immediately.
    if (this.used + chunk.length <= 8192 && !chunk.includes(10)) {
      this.pending ??= new Uint8Array(8192);
      this.pending.set(chunk, this.used);
      this.used += chunk.length;
      return { frames: [], errors: [] };
    }
    return this.consume(this.decodePending() + this.decoder.decode(chunk, { stream: true }));
  }

  feedText(chunk: string): SseParseResult {
    return this.consume(this.decodePending() + chunk);
  }

  private decodePending() {
    if (!this.used) return '';
    const bytes = this.pending!.subarray(0, this.used);
    this.used = 0;
    return this.decoder.decode(bytes, { stream: true });
  }

  private consume(chunk: string): SseParseResult {
    const result: SseParseResult = { frames: [], errors: [] };
    if (this.suffix.endsWith('\r') && chunk.startsWith('\n')) this.suffix = this.suffix.slice(0, -1);
    const text = this.suffix + chunk.replace(/\r\n/g, '\n');
    let start = 0;
    for (let end = text.indexOf('\n\n'); end !== -1; end = text.indexOf('\n\n', start)) {
      this.emit(text.slice(start, end), result);
      start = end + 2;
    }
    // The next delimiter needs at most the final two characters of this tail.
    this.suffix = text.slice(start);
    if (this.suffix.length > 1024) {
      this.fragments.push(this.suffix.slice(0, -2));
      this.suffix = this.suffix.slice(-2);
    }
    return result;
  }

  flush(): SseParseResult {
    const result = this.consume(this.decodePending() + this.decoder.decode());
    // A whitespace-only prefix still belongs to the next line on reuse.
    if (!this.suffix.trim() && !this.fragments.some(part => part.trim())) return result;
    this.emit(this.suffix, result);
    this.suffix = '';
    return result;
  }

  private emit(tail: string, result: SseParseResult) {
    if (this.fragments.length) {
      tail = this.fragments.join('') + tail;
      this.fragments.length = 0;
    }
    const parsed = parseSingleBlock(tail);
    if ('frame' in parsed) result.frames.push(parsed.frame);
    else if ('error' in parsed) result.errors.push(parsed.error);
  }
}

function parseSingleBlock(
  block: string,
): { frame: ParsedSseFrame } | { error: { rawEvent: string; reason: string } } | Record<string, never> {
  let rawEvent = 'message';
  let first: string | undefined;
  let rest: string[] | undefined;
  for (let start = 0; start < block.length;) {
    const newline = block.indexOf('\n', start);
    const end = newline < 0 ? block.length : newline;
    if (block.startsWith('event:', start)) rawEvent = block.slice(start + 6, end).trim();
    else if (block.startsWith('data:', start)) {
      const value = block.slice(start + 5, end).trimStart();
      if (first === undefined) first = value;
      else (rest ??= [first]).push(value);
    }
    start = end + 1;
  }
  if (first === undefined) return {};
  const rawJson = rest ? rest.join('\n') : first;
  try {
    const parsed = JSON.parse(rawJson) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return {
        error: { rawEvent, reason: 'SSE data payload must be a JSON object' },
      };
    }
    return {
      frame: {
        event: KNOWN_EVENTS.has(rawEvent) ? (rawEvent as ContractSseEventName) : 'unknown',
        rawEvent,
        data: parsed as Record<string, unknown>,
      },
    };
  } catch {
    return {
      error: { rawEvent, reason: 'Malformed JSON in SSE data frame' },
    };
  }
}

// A clean EOF and a network interruption both resume at the last committed event.
// Never flush an incomplete block from a disconnected transport.
export async function* readSse(body: ReadableStream<Uint8Array>, signal: AbortSignal) {
  const reader = body.getReader();
  const decoder = new ContractSseStreamDecoder();
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  try {
    while (!signal.aborted) {
      const result = await reader.read().catch(() => null);
      if (signal.aborted || !result || result.done) return;
      const { frames, errors } = decoder.feedBytes(result.value);
      if (errors.length) throw new Error('Invalid event stream');
      if (frames.length) yield frames;
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    cancel();
  }
}
