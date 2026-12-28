import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const block = (selector) => {
  const at = css.indexOf(`${selector} {`);
  assert.ok(at >= 0, `index.css 里找不到 ${selector}`);
  return css.slice(at, css.indexOf('}', at));
};

test('正文链接先按词断行,超长的裸 URL 才从中间折(issue #375)', () => {
  const link = block('.markdown-body a');
  assert.doesNotMatch(link, /word-break\s*:\s*break-all/);
  assert.match(link, /overflow-wrap\s*:\s*anywhere/);
});

test('表格单元格里的链接跟单元格规则走,不逐字断', () => {
  assert.match(block('.markdown-body :is(th, td) a'), /overflow-wrap\s*:\s*inherit/);
});
