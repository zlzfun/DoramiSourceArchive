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

test('第二个金额的 `$` 不跟后面真公式的起始 `$` 配对,夹在中间的链接与代码还在', () => {
  const link = '$350M to $1B [source](https://a.test) ($n=2$).';
  assert.deepEqual(math(link), ['n=2']);
  assert.equal(nodes(link, 'link').length, 1);
  const code = 'Price: $10K–$25K. Run `$HOME`.';
  assert.deepEqual(math(code), []);
  assert.deepEqual(nodes(code, 'inlineCode').map((node) => node.value), ['$HOME']);
  assert.deepEqual(math('价格 $5 / $25，随后以$O(n)$计算。'), ['O(n)']);
  assert.deepEqual(math('$5 / $25 ($n=2$)'), ['n=2']);
  assert.deepEqual(math('from $5 to $25, i.e. "$n=2$" or *$k$*'), ['n=2', 'k']);
  assert.deepEqual(math('若$ x^2 $，则$y$。'), ['y']);
  assert.deepEqual(math('| 价格 | 复杂度 |\n|---|---|\n| $5 / $25，随后以$O(n)$计算 | $m$ |'), ['O(n)', 'm']);
});

test('第二个金额前留了空格(含不换行空格)、全角数字、路径变量都不配', () => {
  for (const line of ['$350M–$ 1B', '$350M–$\u00a01B', 'from $1M to US$ 2M', '输入$5、输出$２５', 'PATH="$HOME/.local/bin:$PATH"']) {
    assert.deepEqual(math(line), [], line);
  }
  assert.deepEqual(math('since $2 + 2 = 4$ 2026 and $6N$ 512'), ['2 + 2 = 4', '6N']);
  assert.deepEqual(math('概率 $P(下雨)$ 与 $x_{最大}$'), ['P(下雨)', 'x_{最大}']);
  assert.deepEqual(math('给定 $P(下雨|x_{t})$ 时'), ['P(下雨|x_{t})']);
  assert.deepEqual(math('约 $5 (合 36 元，另见$x$)'), ['x']);
});

test('不写反斜杠的函数名不算英文正文', () => {
  for (const formula of ['O(n log log n)', 'O(mn log n)', 'x^*=arg max_x p(x)', 'a mod gcd(a, b)']) {
    assert.deepEqual(math(`takes $${formula}$ time`), [formula]);
  }
  assert.deepEqual(math('$O(n log log n)$+$O(n)$'), ['O(n log log n)', 'O(n)']);
  assert.deepEqual(math('from $5 per million tokens,plus$n$ more'), ['n']);
});

test('反斜杠按奇偶算:双反斜杠是换行命令,不是转义的 `$`', () => {
  assert.deepEqual(math('$x\\\\$ end'), ['x\\\\']);
  assert.deepEqual(math('$x\\$ end'), []);
  assert.deepEqual(math('$x\\\\alpha$5'), []);
  assert.deepEqual(math('$x\\alpha$5'), ['x\\alpha']);
});

test('重复注册、从已冻结的 processor 派生都不会漏掉判断', () => {
  const base = unified().use(remarkParse).use(remarkMathPaired).freeze();
  for (const parser of [base, base(), base().use(remarkMathPaired)]) {
    const [paragraph] = parser.parse('$5 / $25').children;
    assert.deepEqual(paragraph.children.map((node) => node.type), ['text']);
  }
});

test('正文渲染与图片探测两条管线都用这一套,不再直接引 remark-math', () => {
  const view = readFileSync(new URL('../src/components/ReaderMarkdownView.jsx', import.meta.url), 'utf8');
  assert.match(view, /MARKDOWN_PLUGINS = \[[^\]]*\bremarkMathPaired\b/);
  assert.match(view, /\.use\(remarkMathPaired\)/);
  assert.doesNotMatch(view, /from 'remark-math'/);
  // 论文渲染的验收脚本要与产品同一套,不然会误报通过
  const script = readFileSync(new URL('../../scripts/validate_paper_render.mjs', import.meta.url), 'utf8');
  assert.match(script, /remarkMathPaired\.js'/);
  assert.doesNotMatch(script, /'remark-math'/);
});
