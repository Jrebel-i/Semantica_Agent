import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';

const vendor = new URL('../../backend/src/semantica_agent/_vendor/ossie/', import.meta.url);
const output = new URL('../src/generated/ossieContract.generated.json', import.meta.url);
const read = path => readFileSync(new URL(path, vendor), 'utf8');
const version = '0.3.0.dev0';
const revision = 'f215e7758e62353d44f76c88f92343f33fbce4eb';
const pins = read('README.md');
assert(pins.includes(revision) && pins.includes(`Ossie ${version}`), 'Review Ossie version and revision');

function schema(path, sha256) {
  const bytes = readFileSync(new URL(path, vendor));
  assert.equal(createHash('sha256').update(bytes).digest('hex'), sha256, path);
  assert(pins.includes(`| ${path} | \`${sha256}\``), `Check README digest for ${path}`);
  const text = bytes.toString('utf8');
  const { required, $schema } = JSON.parse(text);
  assert.equal($schema, 'https://json-schema.org/draft/2020-12/schema');
  return { path, sha256, required, text };
}

function sample(path) {
  return { path, text: readFileSync(new URL(`../src/components/adp/${path}`, import.meta.url), 'utf8') };
}

const resource = {
  version, revision, draft: 'JSON Schema Draft 2020-12',
  schemas: {
    ontology: schema('ontology/ontology.json', '4e4732da74596b03a8ecc10f01fb98c612ce5c75c0e050619b16283c27689923'),
    semantic: schema('core-spec/ossie-schema.json', '32f10006a1ecfe6024ac152c3eeac31828f5d289d41153a4e1348db5bbd1b4f4'),
    mapping: schema('ontology/mapping.json', 'dfeb28d3be05d1bd0645dfdd42924155c17c3b5ab6ad10ae297e6e8c8f7909bd'),
  },
  templates: {
    ontology: sample('ontology/air.ontology.yaml'),
    semantic: {
      path: 'semantic_models/air_order.semantic_model.yaml',
      text: `version: ${version}
name: air_order
datasets:
- name: orders
  source: demo.air.eligible_orders
  fields:
  - name: order_code
    expression: {sql: order_no}
  nonportable_extensions:
  - vendor_name: SEMANTICA
    data: {schema_version: 1, grain: [order_code]}
`,
    },
    mapping: sample('mappings/air_order.mapping.yaml'),
    knowledge: { path: 'knowledge/air/order.md', text: '# 订单编号\n\n订单编号用于区分订单。\n' },
  },
  LICENSE: read('LICENSE'), NOTICE: read('NOTICE'),
};
const content = JSON.stringify(resource, null, 2) + '\n';
if (process.argv.includes('--check')) {
  if (readFileSync(output, 'utf8') !== content) throw Error('Run node scripts/generate-ossie-contract.mjs');
  console.log('Offline Ossie contract verified (3 schemas, 4 templates, LICENSE and NOTICE)');
} else {
  mkdirSync(new URL('.', output), { recursive: true });
  writeFileSync(output, content);
}
