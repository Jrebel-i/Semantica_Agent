// Free-form diagnostics may include embedded JSON. Withhold the entire field on a match.
const endpoint = /:\/\/|::|\.(?:internal|corp|local|lan|svc)\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|\[[0-9a-f:]+\](?::\d{1,5})?|(?:^|[^0-9a-f:])(?:[0-9a-f]{1,4}:){3,}[0-9a-f]{0,4}(?=$|[^0-9a-f:])|\b[a-z][\w.-]*:\d{1,5}\b/i;
const sensitiveKey = /(?:password|passwd|passphrase|secret|token|credential|authorization|cookie|jwt|hmac|auth[_-]?code|oauth[_-]?code|(?:api|dev|dtb|pull|access|private|master|signing|session|client|auth|service|platform|litellm|encrypt(?:ion)?)[_-]?key|(?:litellm|platform|user)[_-]?sk|access[_-]?id)$/i;
const credential = /\bsk-|\bbearer\s|\bbasic\s+[a-z0-9+/=]{8,}|(?:^|[^a-z0-9_-])[a-z0-9_-]*?(?:password|passwd|passphrase|secret|token|credential|authorization|cookie|jwt|hmac|auth[_-]?code|oauth[_-]?code|(?:api|dev|dtb|pull|access|private|master|signing|session|client|auth|service|platform|litellm|encrypt(?:ion)?)[_-]?key|(?:litellm|platform|user)[_-]?sk|access[_-]?id)["']?\s*[:=]/i;

function hasSensitiveJson(value: unknown, depth = 0): boolean {
  if (depth > 8 || value == null) return false;
  if (typeof value === 'string') return sensitiveRaw(value, depth + 1);
  if (Array.isArray(value)) return value.some((item) => hasSensitiveJson(item, depth + 1));
  if (typeof value === 'object') {
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      if (sensitiveKey.test(k) || hasSensitiveJson(v, depth + 1)) return true;
    }
  }
  return false;
}

function sensitiveRaw(text: string, depth = 0): boolean {
  const unescaped = text.replaceAll('\\', '');
  if (endpoint.test(text) || endpoint.test(unescaped) || credential.test(text) || credential.test(unescaped)) {
    return true;
  }
  if (depth < 4) {
    const start = text.indexOf('{');
    const end = text.lastIndexOf('}');
    if (start >= 0 && end > start) {
      try {
        if (hasSensitiveJson(JSON.parse(text.slice(start, end + 1)), depth + 1)) return true;
      } catch {
        // Malformed/truncated JSON is already covered by regex checks above.
      }
    }
  }
  return false;
}

function sensitive(text:string) {
  return sensitiveRaw(text);
}

export function modelLabel(id: string) {
  const name = id.split('#')[0];
  return sensitive(name) ? '受保护的模型' : name;
}

export function operationText(text: string) {
  if (!text) return '';
  return sensitive(text) || text.includes('#') ? '包含敏感信息，已隐藏' : text;
}

export function operationFailure(res: {code:string;requestId:string|null}) {
  return `操作未完成，请核对配置与权限。${/^[A-Z0-9_]+$/.test(res.code) ? res.code : ''}${res.requestId ? ` (request_id: ${operationText(res.requestId)})` : ''}`;
}
