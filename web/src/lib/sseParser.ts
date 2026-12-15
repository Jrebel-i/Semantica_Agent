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
  private buffer = '';
  private decoder = new TextDecoder('utf-8');

  feedBytes(chunk: Uint8Array): SseParseResult {
    const text = this.decoder.decode(chunk, { stream: true });
    return this.feedText(text);
  }

  feedText(chunk: string): SseParseResult {
    // A transport chunk can split either CRLF in the SSE delimiter.
    if (this.buffer.endsWith('\r') && chunk.startsWith('\n')) this.buffer = this.buffer.slice(0,-1);
    this.buffer += chunk.replace(/\r\n/g, '\n');
    return this.drainCompleteBlocks();
  }

  flush(): SseParseResult {
    const tail = this.decoder.decode();
    if (tail) {
      this.buffer += tail.replace(/\r\n/g, '\n');
    }
    const result = this.drainCompleteBlocks();
    if (this.buffer.trim()) {
      const parsed = parseSingleBlock(this.buffer);
      this.buffer = '';
      if ('frame' in parsed) {
        result.frames.push(parsed.frame);
      } else if ('error' in parsed) {
        result.errors.push(parsed.error);
      }
    }
    return result;
  }

  private drainCompleteBlocks(): SseParseResult {
    const frames: ParsedSseFrame[] = [];
    const errors: Array<{ rawEvent: string; reason: string }> = [];

    let delimiterIdx = this.buffer.indexOf('\n\n');
    while (delimiterIdx !== -1) {
      const block = this.buffer.slice(0, delimiterIdx);
      this.buffer = this.buffer.slice(delimiterIdx + 2);
      const parsed = parseSingleBlock(block);
      if ('frame' in parsed) {
        frames.push(parsed.frame);
      } else if ('error' in parsed) {
        errors.push(parsed.error);
      }
      delimiterIdx = this.buffer.indexOf('\n\n');
    }

    return { frames, errors };
  }
}

function parseSingleBlock(
  block: string,
): { frame: ParsedSseFrame } | { error: { rawEvent: string; reason: string } } | Record<string, never> {
  const lines = block.split('\n');
  let rawEvent = 'message';
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    if (line.startsWith('event:')) {
      rawEvent = line.slice('event:'.length).trim();
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice('data:'.length).trimStart());
    }
  }

  if (dataLines.length === 0) {
    return {};
  }

  const rawJson = dataLines.join('\n');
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
