// Run the real package script against tiny copies of both referenced projects.
import { spawnSync } from 'node:child_process';
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';

const web = path.resolve(import.meta.dirname, '..');
const root = mkdtempSync(path.join(web, '.typecheck-'));
const files = ['src/probe.ts', 'vite.config.ts'];
const valid = 'export const probe: string = "ok";\n';
const invalid = 'export const probe: string = 42;\n';

function check(broken) {
  for (const file of files) {
    writeFileSync(path.join(root, file), file === broken ? invalid : valid);
  }
  const result = spawnSync(process.execPath, [process.env.npm_execpath, 'run', 'typecheck'], {
    cwd: root, encoding: 'utf8', env: { ...process.env, FORCE_COLOR: '0' },
  });
  if (result.error) throw result.error;
  const output = (result.stdout + result.stderr).replaceAll('\\', '/');
  const detected = result.status > 0 && output.split('\n').some(
    (line) => line.includes(broken + '(') && line.includes('TS2322'),
  );
  if (broken ? !detected : result.status !== 0) {
    throw new Error(`Unexpected typecheck result for ${broken ?? 'valid projects'}\n${output}`);
  }
}

try {
  for (const name of ['package.json', 'tsconfig.json', 'tsconfig.app.json', 'tsconfig.node.json']) {
    copyFileSync(path.join(web, name), path.join(root, name));
  }
  mkdirSync(path.join(root, 'src'));
  check(null);
  for (const file of files) check(file);
  check(null);
  console.log('Both TypeScript projects reject invalid assignments and recover.');
} finally {
  rmSync(root, { recursive: true, force: true });
}
