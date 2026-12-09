import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { gunzipSync } from 'node:zlib';
import { gzipStaticBuild, precompressDir } from '../pwa/precompress.mjs';

test('precompressDir 为可压缩静态文本生成同名 .gz 旁文件并对齐秒级时间戳(含 .99975s 秒边界)', () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'dorami-precompress-'));
  try {
    mkdirSync(path.join(dir, 'assets'), { recursive: true });
    mkdirSync(path.join(dir, 'fonts', 'dorami-serif-v1'), { recursive: true });

    const cssPath = path.join(dir, 'assets', 'index-abc123.css');
    const jsPath = path.join(dir, 'assets', 'vendor-abc123.js');
    const fontCssPath = path.join(dir, 'fonts', 'dorami-serif-v1', 'dorami-serif.css');
    const woff2Path = path.join(dir, 'fonts', 'dorami-serif-v1', 'slice-000.woff2');
    const tinyPath = path.join(dir, 'assets', 'tiny.js');

    const cssBody = '.reader-shell { color: var(--dorami-ink); }\n'.repeat(80);
    const jsBody = 'export function renderRow(item) { return item.title; }\n'.repeat(80);
    const fontCssBody = '@font-face{font-family:"Dorami Serif";unicode-range:U+4e00-4e20;}\n'.repeat(60);

    writeFileSync(cssPath, cssBody);
    writeFileSync(jsPath, jsBody);
    writeFileSync(fontCssPath, fontCssBody);
    writeFileSync(woff2Path, Buffer.alloc(2048, 0x7f));
    writeFileSync(tinyPath, 'export default 1;\n');

    // 秒边界小数时间戳(1796731200.99975):Date 毫秒舍入会进位到下一秒,向下取整后原件与 .gz 必须同秒
    const boundarySec = 1796731200.99975;
    utimesSync(cssPath, boundarySec, boundarySec);

    const written = precompressDir(dir);
    assert.equal(written.length, 3);
    assert.ok(existsSync(`${cssPath}.gz`));
    assert.ok(existsSync(`${jsPath}.gz`));
    assert.ok(existsSync(`${fontCssPath}.gz`));
    assert.ok(!existsSync(`${woff2Path}.gz`), '二进制字体文件不应生成 .gz');
    assert.ok(!existsSync(`${tinyPath}.gz`), '小于最小阈值的微型文件不应生成 .gz');

    // 原件字节完整保留(裸机 dist.sha256 与非压缩探针依赖原文件)
    assert.equal(readFileSync(cssPath, 'utf8'), cssBody);
    assert.equal(gunzipSync(readFileSync(`${cssPath}.gz`)).toString('utf8'), cssBody);
    assert.equal(gunzipSync(readFileSync(`${fontCssPath}.gz`)).toString('utf8'), fontCssBody);
    assert.ok(statSync(`${cssPath}.gz`).size < statSync(cssPath).size);
    assert.equal(Math.floor(statSync(cssPath).mtimeMs / 1000), 1796731200);
    assert.equal(Math.floor(statSync(`${cssPath}.gz`).mtimeMs / 1000), 1796731200);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('gzipStaticBuild 在 build.write === false 内存构建下绝不触碰磁盘输出目录', () => {
  const dir = mkdtempSync(path.join(tmpdir(), 'dorami-precompress-nowrite-'));
  try {
    const distDir = path.join(dir, 'dist');
    mkdirSync(distDir, { recursive: true });
    const cssPath = path.join(distDir, 'index.css');
    writeFileSync(cssPath, '.x { color: red; }\n'.repeat(80));

    const plugin = gzipStaticBuild();
    plugin.configResolved({ root: dir, build: { outDir: 'dist', write: false } });
    plugin.closeBundle();

    assert.ok(!existsSync(`${cssPath}.gz`), 'write: false 时不得在磁盘生成 .gz');
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
