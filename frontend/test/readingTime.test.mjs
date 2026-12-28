// 阅读时长(issue #375):中文按字、英文按词;图片与链接地址不算字数。
import test from 'node:test';
import assert from 'node:assert/strict';
import { readingMinutes } from '../src/utils/readingTime.js';

const words = (count) => Array.from({ length: count }, () => 'reasoning').join(' ');

test('中文按 400 字 / 分,英文按 230 词 / 分,混排相加', () => {
  assert.equal(readingMinutes('字'.repeat(2000)), 5);
  assert.equal(readingMinutes(words(1380)), 6);
  assert.equal(readingMinutes(`${'字'.repeat(800)} ${words(460)}`), 4);
});

test('带连字符、小数与撇号的算一个词', () => {
  assert.equal(readingMinutes(Array.from({ length: 460 }, () => "state-of-the-art").join(' ')), 2);
  assert.equal(readingMinutes(Array.from({ length: 460 }, () => "it's").join(' ')), 2);
  assert.equal(readingMinutes(Array.from({ length: 460 }, () => '1,024.5').join(' ')), 2);
});

test('图片、链接地址、裸 URL 与链接定义不计入', () => {
  const body = '字'.repeat(800);
  const url = `https://example.com/${'a-very-long-path/'.repeat(400)}`;
  assert.equal(readingMinutes(`${body}\n\n![配图说明](${url})\n\n[链接](${url})\n\n${url}\n\n[ref]: ${url}`), 2);
});

// 599 字 = 1 分钟、600 字 = 2 分钟:多算或漏算一个字就会变
const under = '字'.repeat(599);
const over = '字'.repeat(600);

test('图片说明整段不计,多长都一样;链接文字照算', () => {
  assert.equal(readingMinutes(`${under}\n\n![${'说明'.repeat(900)}](a.png)`), 1);
  assert.equal(readingMinutes(`${under}\n\n![图][ref]`), 1);
  assert.equal(readingMinutes(`${under}\n\n![图 [一] 说明](a_(01).png "题注")`), 1);
  assert.equal(readingMinutes(`${under}\n\n![说明]( https://a.test/image.png )`), 1);
  assert.equal(readingMinutes(`${under}\n\n![说明](https://a.test/Foo_\\(2026\\).png)`), 1);
  assert.equal(readingMinutes(`${under}\n\n[字](https://a.test/x_(1) "题注")`), 2);
  assert.equal(readingMinutes(`${under}\n\n[字][ref]`), 2);
  assert.equal(readingMinutes(`${under}\n\n[^1]: 注`), 2);
});

test('没闭合的括号、紧跟中文的网址不会吞掉后面的正文', () => {
  assert.equal(readingMinutes(`[地址](https://example.org/abc\n\n${over}\n\n[原文](id)`), 2);
  assert.equal(readingMinutes(`\`arr[i](\`\n\n${over}\n\n(完)`), 2);
  assert.equal(readingMinutes(`最新指南 https://a.b/guide。${over}`), 2);
});

test('成片没闭合的标记也只扫一遍', () => {
  for (const unit of ['![x](', '[', '[a](b "', '[[a]']) {
    const started = performance.now();
    readingMinutes(unit.repeat(200000 / unit.length));
    // 平方级写法在这个长度要 5 秒以上,线性的只要几毫秒
    assert.ok(performance.now() - started < 1500, unit);
  }
});

test('正文太短或没有正文时不写时长', () => {
  assert.equal(readingMinutes(''), null);
  assert.equal(readingMinutes(null), null);
  assert.equal(readingMinutes('一句话的短讯。'), null);
  assert.equal(readingMinutes(`![图](https://example.com/${'x'.repeat(500)}.png)`), null);
  assert.equal(readingMinutes('字'.repeat(99)), null);
  assert.equal(readingMinutes('字'.repeat(100)), 1);
});
