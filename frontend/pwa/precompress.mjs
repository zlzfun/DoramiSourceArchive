import { existsSync, readdirSync, readFileSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { gzipSync } from 'node:zlib';

const COMPRESSIBLE_EXT = /\.(?:js|mjs|css|html|svg|json|webmanifest|txt|xml)$/i;
const MIN_BYTES = 256;

export function precompressDir(dir, { minBytes = MIN_BYTES, level = 9 } = {}) {
  if (!dir || !existsSync(dir)) return [];
  const written = [];
  const stack = [dir];
  while (stack.length > 0) {
    const current = stack.pop();
    for (const entry of readdirSync(current, { withFileTypes: true })) {
      const fullPath = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(fullPath);
        continue;
      }
      if (!entry.isFile() || entry.name.endsWith('.gz') || !COMPRESSIBLE_EXT.test(entry.name)) {
        continue;
      }
      const st = statSync(fullPath);
      if (st.size < minBytes) continue;
      const raw = readFileSync(fullPath);
      const gz = gzipSync(raw, { level });
      if (gz.length >= raw.length) continue;
      const gzPath = `${fullPath}.gz`;
      // Align both original and .gz to whole-second HTTP Last-Modified precision
      // so sub-millisecond rounding (.99975s) never makes .gz 1s newer than original.
      const atimeSec = Math.floor(st.atimeMs / 1000);
      const mtimeSec = Math.floor(st.mtimeMs / 1000);
      writeFileSync(gzPath, gz);
      utimesSync(fullPath, atimeSec, mtimeSec);
      utimesSync(gzPath, atimeSec, mtimeSec);
      written.push(gzPath);
    }
  }
  return written;
}

export function gzipStaticBuild() {
  let outDir = '';
  let shouldWrite = true;
  return {
    name: 'dorami-gzip-static',
    apply: 'build',
    configResolved(config) {
      shouldWrite = config.build.write !== false;
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      if (!shouldWrite) return;
      precompressDir(outDir);
    },
  };
}
