import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const css = readFileSync(new URL('../src/index.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const rules = [...css.matchAll(/([^{};]+)\{([^{}]*)\}/g)].map(([, selector, body]) => ({ selector: selector.trim(), body }));
const linkRules = rules.filter(({ selector }) => /\.markdown-body\b.*\ba(?![\w-])/.test(selector));

test('正文链接先按词断行,超长的裸 URL 才从中间折(issue #375)', () => {
  assert.ok(linkRules.length >= 2);
  assert.match(linkRules.find(({ selector }) => selector === '.markdown-body a').body, /overflow-wrap\s*:\s*anywhere/);
  // 任何一条管正文链接的规则都不许改回逐字断
  for (const { selector, body } of linkRules) assert.doesNotMatch(body, /word-break\s*:\s*break-all/, selector);
});

test('表格单元格里的链接跟单元格规则走,不逐字断', () => {
  assert.match(linkRules.find(({ selector }) => selector === '.markdown-body :is(th, td) a').body, /overflow-wrap\s*:\s*inherit/);
});
