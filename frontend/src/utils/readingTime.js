// 阅读时长(issue #375):汉字 / 假名 / 谚文按字、其余文字按词,两种速率分开算再相加。
// 图片(连同说明)、链接地址、裸 URL 与引用式链接定义不是读的内容,先去掉。
const CJK_CHARS_PER_MINUTE = 400;
const WORDS_PER_MINUTE = 230;
const MIN_CHARS = 100;

const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/gu;
const WORD = /[\p{L}\p{N}_]+(?:['’.,-][\p{L}\p{N}_]+)*/gu;

// 方括号与圆括号都认一层嵌套。重复项之间总隔着一个括号,扫描遇到配不上的括号就停,不会反复回头。
const LABEL = String.raw`\[([^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*)\]`;
const TARGET = String.raw`\(\s{0,4}(?:<[^<>\n]*>|[^()\s]*(?:\([^()\s]*\)[^()\s]*)*)(?:\s+(?:"[^"]*"|'[^']*'))?\s{0,4}\)`;
const REFERENCE = String.raw`\[[^\[\]\n]*\]`;
const IMAGE = new RegExp(`!${LABEL}(?:${TARGET}|${REFERENCE})`, 'g');
const LINK = new RegExp(`${LABEL}(?:${TARGET}|${REFERENCE})`, 'g');
const DEFINITION = /^ {0,3}\[(?!\^)[^[\]\n]+\]:[ \t]*\S+(?:[ \t]+["'(].*)?$/gm;
const BARE_URL = /https?:\/\/[^\s<>()\u0080-\uffff]+/g;

// 图片与链接不跨空行,逐段处理:一处没闭合的括号最多影响它自己那一段
function readableText(markdown) {
  return markdown.split(/\n\s*\n/).map((block) => block
    .replace(/\\[[\]()]/g, '\\')   // 转义的括号不参与配对;留个反斜杠,地址不会从这里断开
    .replace(DEFINITION, ' ')
    .replace(IMAGE, ' ')
    .replace(LINK, '$1')
    .replace(BARE_URL, ' ')).join('\n');
}

// 正文太短(不足 100 字)时返回 null:不值得写时长
export function readingMinutes(markdown) {
  if (!markdown) return null;
  const text = readableText(markdown);
  if (text.replace(/\s/g, '').length < MIN_CHARS) return null;
  const cjk = text.match(CJK)?.length ?? 0;
  const words = text.replace(CJK, ' ').match(WORD)?.length ?? 0;
  return Math.max(1, Math.round(cjk / CJK_CHARS_PER_MINUTE + words / WORDS_PER_MINUTE));
}
