// @vitest-environment node
import { createHash } from 'node:crypto';
import { expect, it } from 'vitest';
import capturedYaml from './mapping-ledger-yaml.json';
import ledger, { createMappingLedger } from './mapping-ledger';

it('reproduces the captured S06 ledger including key order, YAML and the final newline', () => {
  // SHA-256 of web/src/test/mapping-ledger.json from the native format migration (#132).
  const raw = JSON.stringify(ledger, null, 2) + '\n';
  expect(createHash('sha256').update(raw).digest('hex')).toBe(
    '5507ec443b79ba4da0cc57e33899455d60a54fda5c33f98a87fa7a3928a6373d',
  );
});

it('pairs each captured YAML document with exactly one ledger entry in order', () => {
  expect(ledger.items.map(item => item.ref)).toStrictEqual(Object.keys(capturedYaml));
});

it('gives every nested collection a distinct owner within and across ledgers', () => {
  const seen = new Set<object>();
  function visit(value: unknown) {
    if (value === null || typeof value !== 'object') return;
    expect(seen.has(value)).toBe(false);
    seen.add(value);
    Object.values(value).forEach(visit);
  }
  for (const sample of [ledger, createMappingLedger(), createMappingLedger()]) {
    expect(sample).toStrictEqual(ledger);
    visit(sample);
  }
});
