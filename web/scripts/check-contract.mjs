import { execFile, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { promisify } from 'node:util';

const webDir = path.resolve(import.meta.dirname, '..');
const contractPath = path.join(webDir, 'contract', 'openapi.json');
const generatedPath = path.join(webDir, 'src', 'api', 'schema.generated.ts');
const cliBin = path.join(webDir, 'node_modules', '.bin', 'openapi-typescript');
const [, , mode, ...options] = process.argv;
const write = mode === '--write' && !(options.length === 1 && options[0] === '--check');

// Keep the original CLI semantics for custom output, flags, help and version.
// A standalone --check verifies the default (factored) output without writing.
if (write && options.length) {
  const args = ['contract/openapi.json', '-o', 'src/api/schema.generated.ts', ...options];
  const cli = spawnSync(cliBin, args, { cwd: webDir, stdio: 'inherit' });
  if (cli.error) throw cli.error;
  process.exit(cli.status ?? 1);
}

if (!fs.existsSync(contractPath)) throw Error('Missing contract/openapi.json');
if (!write && !fs.existsSync(generatedPath)) {
  throw Error('Missing generated schema. Run "pnpm types:gen".');
}

// Verify both directions independently of the CLI. Rebuild the aliases from
// their expansion to reject changes to the private declarations and their uses.
async function verifySaved() {
  const { expandContract, factorContract } = await import('./contract-aliases.mjs');
  if (!fs.existsSync(generatedPath)) return;
  const saved = fs.readFileSync(generatedPath, 'utf8');
  const expanded = expandContract(saved);
  if (factorContract(expanded) === saved) return expanded;
}

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'semantica-contract-'));
try {
  const tmpOut = path.join(tmpDir, 'schema.generated.ts');
  // Always wait for the CLI before removing its output directory.
  const [cli, saved] = await Promise.allSettled([
    promisify(execFile)(cliBin, [contractPath, '-o', tmpOut], { cwd: webDir }),
    verifySaved(),
  ]);
  if (cli.status === 'rejected') throw cli.reason;
  const raw = fs.readFileSync(tmpOut, 'utf8');
  if (saved.status === 'rejected' || saved.value !== raw) {
    if (!write) throw Error('Generated API types are out of sync. Run "pnpm types:gen".');
    const { expandContract, factorContract } = await import('./contract-aliases.mjs');
    const next = factorContract(raw);
    if (next !== raw && expandContract(next) !== raw) throw Error('OpenAPI alias expansion failed');
    const dir = path.dirname(generatedPath);
    fs.mkdirSync(dir, { recursive: true });
    const staging = fs.mkdtempSync(path.join(dir, '.schema-'));
    try {
      const staged = path.join(staging, 'schema.generated.ts');
      fs.writeFileSync(staged, next, 'utf8');
      fs.renameSync(staged, generatedPath);
    } finally {
      fs.rmSync(staging, { recursive: true, force: true });
    }
  }
  console.log('OpenAPI TypeScript contract check passed.');
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
