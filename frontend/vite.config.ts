import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import type { Plugin, ProxyOptions } from 'vite';
import { defineConfig } from 'vitest/config';

const FRONTEND_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(FRONTEND_DIR, '..');
const LEGACY_APP_JS = path.resolve(REPO_ROOT, 'downstream/web/static/js/app.js');
const DIST_OUT_DIR = path.resolve(REPO_ROOT, 'downstream/web/dist');

const LICENSE_FILENAMES = ['LICENSE', 'LICENSE.md', 'LICENSE.txt', 'LICENCE', 'LICENCE.md', 'LICENCE.txt'];

interface PackageNotice {
  name: string;
  version: string;
  license: string;
  licenseText: string;
}

function findEnclosingPackageDir(filePath: string): string | null {
  let current = path.dirname(filePath);
  for (;;) {
    const pkgJson = path.join(current, 'package.json');
    if (fs.existsSync(pkgJson)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(pkgJson, 'utf8')) as { name?: unknown };
        if (typeof parsed.name === 'string' && parsed.name.length > 0) {
          return current;
        }
      } catch {
        // Skip unreadable or stub package.json markers (e.g. {"type":"module"}).
      }
    }
    const parent = path.dirname(current);
    if (parent === current) {
      return null;
    }
    current = parent;
  }
}

export function buildThirdPartyLicensesText(moduleIds: Iterable<string>): string {
  const packages = new Map<string, PackageNotice>();
  for (const rawId of moduleIds) {
    const cleanId = rawId.split('?', 1)[0] ?? '';
    if (!cleanId || cleanId.startsWith('\0') || !cleanId.includes('node_modules')) {
      continue;
    }
    const pkgDir = findEnclosingPackageDir(cleanId);
    if (!pkgDir || !pkgDir.includes('node_modules')) {
      continue;
    }
    try {
      const parsed = JSON.parse(fs.readFileSync(path.join(pkgDir, 'package.json'), 'utf8')) as {
        name?: unknown;
        version?: unknown;
        license?: unknown;
      };
      const name = typeof parsed.name === 'string' ? parsed.name : path.basename(pkgDir);
      const version = typeof parsed.version === 'string' ? parsed.version : 'unknown';
      const key = `${name}@${version}`;
      if (packages.has(key)) {
        continue;
      }
      const licenseObj =
        parsed.license && typeof parsed.license === 'object' && 'type' in parsed.license
          ? (parsed.license as { type?: unknown })
          : null;
      const license =
        typeof parsed.license === 'string'
          ? parsed.license
          : typeof licenseObj?.type === 'string'
            ? licenseObj.type
            : 'UNKNOWN';
      let licenseText = '';
      for (const candidate of LICENSE_FILENAMES) {
        const candidatePath = path.join(pkgDir, candidate);
        if (fs.existsSync(candidatePath) && fs.statSync(candidatePath).isFile()) {
          licenseText = fs.readFileSync(candidatePath, 'utf8').trim();
          break;
        }
      }
      packages.set(key, { name, version, license, licenseText });
    } catch {
      // Ignore synthetic/non-package node_modules paths.
    }
  }

  const lines = [
    'DownStream Frontend - Third-Party Open Source Licenses',
    '======================================================',
    '',
  ];
  const sorted = [...packages.values()].sort((a, b) =>
    `${a.name}@${a.version}`.localeCompare(`${b.name}@${b.version}`),
  );
  if (sorted.length === 0) {
    lines.push('No third-party npm runtime packages are bundled in this build.', '');
  } else {
    for (const pkg of sorted) {
      lines.push(`${pkg.name} ${pkg.version} (${pkg.license})`, '-'.repeat(60));
      if (pkg.licenseText) {
        lines.push(pkg.licenseText);
      } else {
        lines.push(`License: ${pkg.license}`);
      }
      lines.push('');
    }
  }
  return lines.join('\n');
}

function thirdPartyLicensesPlugin(): Plugin {
  return {
    name: 'downstream-third-party-licenses',
    generateBundle(_options, bundle) {
      const moduleIds = new Set<string>();
      for (const item of Object.values(bundle)) {
        if (item.type === 'chunk') {
          for (const id of Object.keys(item.modules)) {
            moduleIds.add(id);
          }
        }
      }
      this.emitFile({
        type: 'asset',
        fileName: 'THIRD_PARTY_LICENSES.txt',
        source: buildThirdPartyLicensesText(moduleIds),
      });
    },
  };
}

export function createDevProxy(target: string): Record<string, ProxyOptions> {
  const staticPassthrough: ProxyOptions = {
    target,
    changeOrigin: false,
  };
  return {
    '/api': {
      target,
      changeOrigin: false,
      ws: true,
    },
    '/health': staticPassthrough,
    '/services': staticPassthrough,
    '/wordmark.svg': staticPassthrough,
    '/sw.js': staticPassthrough,
    '/manifest.webmanifest': staticPassthrough,
    '/apple-touch-icon.png': staticPassthrough,
    '/icon-16.png': staticPassthrough,
    '/icon-32.png': staticPassthrough,
    '/icon-192.png': staticPassthrough,
    '/icon-512.png': staticPassthrough,
  };
}

function normalizeManifestPlugin(): Plugin {
  const prefixes = new Set<string>([`${REPO_ROOT.split(path.sep).join('/')}/`]);
  try {
    prefixes.add(`${fs.realpathSync(REPO_ROOT).split(path.sep).join('/')}/`);
  } catch {
    // Keep lexical REPO_ROOT if realpath fails.
  }
  const normalizePath = (value: string): string => {
    const posix = value.split(path.sep).join('/');
    for (const prefix of prefixes) {
      if (posix.startsWith(prefix)) {
        return `../${posix.slice(prefix.length)}`;
      }
    }
    return value;
  };
  return {
    name: 'downstream-normalize-manifest',
    enforce: 'post',
    closeBundle() {
      const manifestPath = path.join(DIST_OUT_DIR, 'manifest.json');
      if (!fs.existsSync(manifestPath)) {
        return;
      }
      const raw = fs.readFileSync(manifestPath, 'utf8');
      const parsed = JSON.parse(raw) as Record<string, Record<string, unknown>>;
      const normalized: Record<string, Record<string, unknown>> = {};
      for (const [key, entry] of Object.entries(parsed)) {
        const nextEntry: Record<string, unknown> = { ...entry };
        if (typeof nextEntry['src'] === 'string') {
          nextEntry['src'] = normalizePath(nextEntry['src']);
        }
        for (const listKey of ['imports', 'dynamicImports'] as const) {
          const list = nextEntry[listKey];
          if (Array.isArray(list)) {
            nextEntry[listKey] = list.map((item: unknown) =>
              typeof item === 'string' ? normalizePath(item) : item,
            );
          }
        }
        normalized[normalizePath(key)] = nextEntry;
      }
      fs.writeFileSync(manifestPath, `${JSON.stringify(normalized, null, 2)}\n`, 'utf8');
    },
  };
}

const devProxyTarget = process.env['DOWNSTREAM_DEV_PROXY'] ?? 'http://127.0.0.1:8788';

export default defineConfig({
  plugins: [react(), thirdPartyLicensesPlugin(), normalizeManifestPlugin()],
  publicDir: false,
  resolve: {
    alias: {
      app: LEGACY_APP_JS,
    },
  },
  server: {
    fs: {
      allow: [REPO_ROOT],
    },
    proxy: createDevProxy(devProxyTarget),
  },
  build: {
    manifest: 'manifest.json',
    outDir: DIST_OUT_DIR,
    emptyOutDir: true,
    assetsInlineLimit: 0,
    cssTarget: ['chrome123', 'firefox120', 'safari17.5'],
    sourcemap: false,
    rolldownOptions: {
      preserveEntrySignatures: 'exports-only',
      output: {
        minifyInternalExports: false,
      },
    },
  },
  test: {
    environment: 'jsdom',
    include: ['src/**/*.test.{ts,tsx}'],
  },
});
