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

test('正文太短或没有正文时不写时长', () => {
  assert.equal(readingMinutes(''), null);
  assert.equal(readingMinutes(null), null);
  assert.equal(readingMinutes('一句话的短讯。'), null);
  assert.equal(readingMinutes(`![图](https://example.com/${'x'.repeat(500)}.png)`), null);
  assert.equal(readingMinutes('字'.repeat(120)), 1);
});
