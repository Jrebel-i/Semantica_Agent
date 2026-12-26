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
    writeFileSync(path.join(root, file), broken.includes(file) ? invalid : valid);
  }
  const result = spawnSync(process.execPath, [process.env.npm_execpath, 'run', 'typecheck'], {
    cwd: root, encoding: 'utf8', env: { ...process.env, FORCE_COLOR: '0' },
  });
  if (result.error) throw result.error;
  const output = (result.stdout + result.stderr).replaceAll('\\', '/');
  const detected = files.filter(file => output.split('\n').some(
    line => line.includes(file + '(') && line.includes('TS2322')),
  );
  if ((broken.length ? !(result.status > 0) : result.status !== 0) || detected.join() !== broken.join()) {
    throw new Error(`Unexpected typecheck result for ${broken.join() || 'valid projects'}\n${output}`);
  }
}

try {
  for (const name of ['package.json', 'tsconfig.json', 'tsconfig.app.json', 'tsconfig.node.json']) {
    copyFileSync(path.join(web, name), path.join(root, name));
  }
  mkdirSync(path.join(root, 'src'));
  // #112: every subset of failing projects, including both at once and recovery.
  for (let mask = 0; mask < 2 ** files.length; mask++) {
    check(files.filter((_, i) => mask & (1 << i)));
  }
  check([]);
  console.log('Both TypeScript projects reject invalid assignments and recover.');
} finally {
  rmSync(root, { recursive: true, force: true });
}
