// @vitest-environment node
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { expect, it } from 'vitest';
import { expandContract, factorContract } from './contract-aliases.mjs';

function requests(field, root = 'operations') {
  const operations = ['one', 'two', 'three', 'four'].map(name => `    ${name}: {
        requestBody: {
            /** Body */
            body: ${field.replace('%', name)};
        };
    };`);
  return `export interface ${root} {\n${operations.join('\n')}\n}\n`;
}

const sample = requests('components["schemas"]["%"]');
it.each([
  ['/** Body */', '/** 文档\n             * @description 差异\n             */'],
  ['body:', 'readonly body?:'],
  ['["two"];', '["two"] | null;'],
  ['["one"];', '["one"] | string;'],
  ['export interface', 'export type More = number;\nexport interface'],
])('preserves the variant %s → %s and its exact source', (before, after) => {
  const raw = sample.replace(before, after);
  const shared = factorContract(raw);
  expect(shared).toContain('type JsonRequest<ContractPayload>');
  expect(shared).not.toContain('export type JsonRequest');
  expect(expandContract(shared)).toBe(raw);
  expect(factorContract(shared)).toBe(shared);
  expect(expandContract(shared.replace('body: ContractPayload', 'body?: ContractPayload'))).not.toBe(raw);
});

it.each([
  'export type JsonRequest = string;\n' + sample,
  'export interface ContractPayload {}\n' + sample,
  requests('components["schemas"]["%"]', 'operations<components>'),
  requests('this'),
  requests('<T>() => T'),
  requests('`x\n            y`'),
  requests('`x${string}`'),
  requests('string').replaceAll('/** Body */', '/** first\nsecond */'),
  requests('string').replaceAll('requestBody', 'parameters')
    .replaceAll('body: string;', 'query?: never; header?: never; path; cookie?: never;'),
])('leaves conflicting or unsupported input unchanged %#', input => {
  expect(factorContract(input)).toBe(input);
});

it('preserves the previous output if the rebuilt aliases lose information', () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'contract-failure-'));
  const web = path.resolve(import.meta.dirname, '..');
  try {
    for (const dir of ['scripts', 'src/api', 'contract']) {
      fs.mkdirSync(path.join(root, dir), { recursive: true });
    }
    fs.symlinkSync(path.join(web, 'node_modules'), path.join(root, 'node_modules'), 'junction');
    const script = 'scripts/check-contract.mjs';
    fs.copyFileSync(path.join(web, script), path.join(root, script));
    fs.writeFileSync(path.join(root, 'scripts/contract-aliases.mjs'), [
      'export const factorContract = input => input.slice(1);',
      'export const expandContract = input => input;',
    ].join('\n'));
    fs.writeFileSync(path.join(root, 'contract/openapi.json'), JSON.stringify({
      openapi: '3.1.0', info: { title: 'Example', version: '1' }, paths: {},
    }));
    const output = path.join(root, 'src/api/schema.generated.ts');
    fs.writeFileSync(output, sample);
    const result = spawnSync(process.execPath, [script, '--write'], { cwd: root, encoding: 'utf8' });
    expect(result.status).not.toBe(0);
    expect(result.stderr).toContain('OpenAPI alias expansion failed');
    expect(fs.readFileSync(output, 'utf8')).toBe(sample);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}, 20_000);
