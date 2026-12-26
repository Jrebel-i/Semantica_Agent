// @vitest-environment node
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { build } from 'vite';
import { expect, it } from 'vitest';

// #113: change the final output after normal chunks have been generated.
it.each(['', ' ', '中文\n'])('hashes the delivered JS and CSS including late suffix %j', async suffix => {
  const root = mkdtempSync(join(tmpdir(), 'semantica-build-'));
  try {
    writeFileSync(join(root, 'index.html'), '<!--SEMANTICA_BUILD_META--><script type="module" src="/main.js"></script>');
    writeFileSync(join(root, 'main.js'), 'import "./main.css"; document.body.dataset.ready = "1";');
    writeFileSync(join(root, 'main.css'), 'body { color: green; }');
    await build({
      root, configFile: join(import.meta.dirname, '..', 'vite.config.ts'), logLevel: 'silent',
      plugins: [{
        name: 'test-final-output', enforce: 'post',
        generateBundle(_, bundle) {
          for (const entry of Object.values(bundle)) {
            if (entry.type === 'chunk') entry.code += '/*' + suffix + '*/\n';
            else if (entry.fileName.endsWith('.css')) entry.source += '\n/*' + suffix + '*/ ';
          }
        },
      }],
    });
    const dist = join(root, 'dist');
    const html = readFileSync(join(dist, 'index.html'), 'utf8');
    const manifest = JSON.parse(readFileSync(join(dist, 'build-meta.json'), 'utf8'));
    const files = readdirSync(join(dist, 'assets')).map(name => 'assets/' + name).sort();
    expect(files).toHaveLength(2);
    expect(manifest.entry_files).toEqual(files);
    const hash = createHash('sha256');
    for (const file of files) {
      expect(html).toContain('/' + file);
      const bytes = readFileSync(join(dist, file));
      expect(bytes.toString()).toContain('/*' + suffix + '*/');
      hash.update(file).update(bytes);
    }
    expect(manifest.bundle_hash).toBe(hash.digest('hex').slice(0, 12));
    expect(html).toContain('name="semantica-bundle-hash" content="' + manifest.bundle_hash + '"');
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
