// 单 `$` 的配对规则(issue #375):金额与 shell 变量不排成公式,真公式一个不少。
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkMathPaired from '../src/utils/remarkMathPaired.js';

const processor = unified().use(remarkParse).use(remarkGfm).use(remarkMathPaired);
function nodes(markdown, type) {
  const found = [];
  const visit = (node) => { if (node.type === type) found.push(node); node.children?.forEach(visit); };
  visit(processor.parse(markdown));
  return found;
}
const math = (markdown) => nodes(markdown, 'inlineMath').map((node) => node.value);
const text = (markdown) => nodes(markdown, 'text').map((node) => node.value).join('');

test('金额与 shell 变量不配成公式,原文一字不差', () => {
  for (const line of [
    'costs $1.50 per million input tokens and $7.50 per million output tokens',
    'Claude Opus 5 / $25,输入 $5 / $25 每百万 token',
    'GLM-5.2 ($0.32) and Krea 2 Large ($0.06), up from $0.03',
    'priced at $1.50/$7.50 per 1M tokens',
    'raised $350M at a $1B valuation',
    '从$5降到$3,再降到$1',
    '输入$0.3美元、输出$2.5美元',
    'reads $CLAUDE_EFFORT and $CLAUDE_PROJECT_DIR',
    'export $VAR and $EDITOR first',
    '5 dollars is $5',
  ]) {
    assert.deepEqual(math(line), [], line);
    assert.equal(text(line), line);
  }
});

test('真公式照旧', () => {
  assert.deepEqual(math('where $E=mc^2$ holds, since $2 + 2 = 4$ in 2026'), ['E=mc^2', '2 + 2 = 4']);
  assert.deepEqual(math('matrices $K$, $V$ and $O(N)$.'), ['K', 'V', 'O(N)']);
  assert.deepEqual(math('$x$'), ['x']);
  assert.deepEqual(math('a formula $a +\nb$ across lines'), ['a +\nb']);
  assert.deepEqual(math('inline $$x$$ here'), ['x']);
  assert.equal(nodes('$$\nx^2\n$$', 'math')[0].value, 'x^2');
});

test('含 LaTeX 命令时放宽:后面可以是数字,两侧可以留空', () => {
  assert.deepEqual(math('about $\\sim$10 ms, $\\approx$3x faster'), ['\\sim', '\\approx']);
  assert.deepEqual(math('rate $ \\alpha $ is small'), ['\\alpha']);
  assert.deepEqual(math('norm $\\left\\vert x\\right\\vert $ and $p(y\\vert x) $, bounded'), ['\\left\\vert x\\right\\vert ', 'p(y\\vert x) ']);
  assert.deepEqual(math('pay $5 for \\alpha and $7'), []);
});

test('金额不占掉后面真公式的 `$`,中间的加粗与链接照常解析', () => {
  assert.deepEqual(math('it costs $5 when $x > 1$ holds'), ['x > 1']);
  const mixed = '$3.74 for **Pro** and [Max](https://example.com) at $4.68';
  assert.deepEqual(math(mixed), []);
  assert.equal(nodes(mixed, 'strong').length, 1);
  assert.equal(nodes(mixed, 'link').length, 1);
  assert.deepEqual(math('costs \\$5 and \\$7, or $5 and \\$7'), []);
});

test('正文渲染与图片探测两条管线都用这一套,不再直接引 remark-math', () => {
  const view = readFileSync(new URL('../src/components/ReaderMarkdownView.jsx', import.meta.url), 'utf8');
  assert.match(view, /MARKDOWN_PLUGINS = \[[^\]]*\bremarkMathPaired\b/);
  assert.match(view, /\.use\(remarkMathPaired\)/);
  assert.doesNotMatch(view, /from 'remark-math'/);
});
