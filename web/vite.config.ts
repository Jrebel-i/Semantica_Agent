import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import react from '@vitejs/plugin-react';
import { defineConfig, type Plugin } from 'vite';

interface PackageJsonShape {
  version?: string;
}

function readPackageVersion(): string {
  const pkgPath = path.resolve(__dirname, 'package.json');
  const raw = fs.readFileSync(pkgPath, 'utf-8');
  const parsed = JSON.parse(raw) as PackageJsonShape;
  return parsed.version || '0.1.0';
}

function escapeHtmlAttr(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function buildMetaTags(meta: {
  app_version: string;
  git_sha: string;
  build_id: string;
  bundle_hash: string;
  built_at: string;
}): string {
  const serialized = JSON.stringify(meta).replace(/</g, '\\u003c');
  return [
    `<meta name="semantica-app-version" content="${escapeHtmlAttr(meta.app_version)}" />`,
    `<meta name="semantica-build-id" content="${escapeHtmlAttr(meta.build_id)}" />`,
    `<meta name="semantica-bundle-hash" content="${escapeHtmlAttr(meta.bundle_hash)}" />`,
    `<script>window.__SEMANTICA_BUILD__ = ${serialized};</script>`,
  ].join('\n    ');
}

function semanticaBuildMetaPlugin(): Plugin {
  const appVersion = process.env.SEMANTICA_APP_VERSION?.trim() || readPackageVersion();
  const gitSha = process.env.SEMANTICA_GIT_SHA?.trim() || 'dev';
  const buildId = process.env.SEMANTICA_BUILD_ID?.trim() || `${appVersion}+${gitSha}`;
  let latestManifest: {
    app_version: string;
    git_sha: string;
    build_id: string;
    bundle_hash: string;
    built_at: string;
    entry_files: string[];
  } | null = null;

  return {
    name: 'semantica-build-meta',
    transformIndexHtml: {
      order: 'pre',
      handler(html, ctx) {
        if (ctx.server) {
          const devMeta = {
            app_version: appVersion,
            git_sha: gitSha,
            build_id: buildId,
            bundle_hash: 'dev-server',
            built_at: new Date().toISOString(),
          };
          return html.replace('<!--SEMANTICA_BUILD_META-->', buildMetaTags(devMeta));
        }
        return html;
      },
    },
    generateBundle(_options, bundle) {
      const entryFiles = Object.keys(bundle)
        .filter((file) => file.startsWith('assets/') && (file.endsWith('.js') || file.endsWith('.css')))
        .sort();

      const hasher = createHash('sha256');
      for (const fileName of entryFiles) {
        const item = bundle[fileName];
        hasher.update(fileName);
        if (item.type === 'chunk') {
          hasher.update(item.code);
        } else if (item.type === 'asset') {
          hasher.update(
            typeof item.source === 'string' ? item.source : Buffer.from(item.source),
          );
        }
      }

      const bundleHash = hasher.digest('hex').slice(0, 12);
      latestManifest = {
        app_version: appVersion,
        git_sha: gitSha,
        build_id: buildId,
        bundle_hash: bundleHash,
        built_at: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
        entry_files: entryFiles,
      };

      this.emitFile({
        type: 'asset',
        fileName: 'build-meta.json',
        source: JSON.stringify(latestManifest, null, 2),
      });
    },
    writeBundle(options) {
      if (!latestManifest) {
        return;
      }
      const outDir = options.dir ? path.resolve(options.dir) : path.resolve(__dirname, 'dist');
      const indexPath = path.join(outDir, 'index.html');
      if (fs.existsSync(indexPath)) {
        const html = fs.readFileSync(indexPath, 'utf-8');
        if (html.includes('<!--SEMANTICA_BUILD_META-->')) {
          fs.writeFileSync(
            indexPath,
            html.replace('<!--SEMANTICA_BUILD_META-->', buildMetaTags(latestManifest)),
            'utf-8',
          );
        }
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), semanticaBuildMetaPlugin()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/healthz': 'http://127.0.0.1:8000',
      '/readyz': 'http://127.0.0.1:8000',
      '/build-meta.json': 'http://127.0.0.1:8000',
    },
  },
});
