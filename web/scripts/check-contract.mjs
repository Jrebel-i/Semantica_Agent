import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const webDir = path.resolve(import.meta.dirname, '..');
const contractPath = path.join(webDir, 'contract', 'openapi.json');
const generatedPath = path.join(webDir, 'src', 'api', 'schema.generated.ts');

if (!fs.existsSync(contractPath)) {
  console.error(`Missing OpenAPI contract at ${contractPath}`);
  process.exit(1);
}

if (!fs.existsSync(generatedPath)) {
  console.error(`Missing generated schema at ${generatedPath}. Run "pnpm types:gen".`);
  process.exit(1);
}

const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'semantica-contract-'));
try {
  const tmpOut = path.join(tmpDir, 'schema.generated.ts');
  const cliBin = path.join(webDir, 'node_modules', '.bin', 'openapi-typescript');
  execFileSync(cliBin, [contractPath, '-o', tmpOut], { cwd: webDir, stdio: 'pipe' });

  const actual = fs.readFileSync(generatedPath, 'utf-8');
  const expected = fs.readFileSync(tmpOut, 'utf-8');
  if (actual !== expected) {
    console.error(
      'Generated TypeScript API types are out of sync with contract/openapi.json. Run "pnpm types:gen".',
    );
    process.exit(1);
  }
  console.log('OpenAPI TypeScript contract check passed.');
} finally {
  fs.rmSync(tmpDir, { recursive: true, force: true });
}
