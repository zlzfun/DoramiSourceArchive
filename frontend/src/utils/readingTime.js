// 阅读时长(issue #375):汉字 / 假名 / 谚文按字、其余文字按词,两种速率分开算再相加。
// 图片、链接地址、裸 URL 与引用式链接定义不是读的内容,先去掉。
const CJK_CHARS_PER_MINUTE = 400;
const WORDS_PER_MINUTE = 230;
const MIN_CHARS = 100;

const CJK = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/gu;
const WORD = /[\p{L}\p{N}_]+(?:['’.,-][\p{L}\p{N}_]+)*/gu;

function readableText(markdown) {
  return markdown
    .replace(/!\[[^\]]{0,500}\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]{0,500})\]\([^)]*\)/g, '$1')
    .replace(/^ {0,3}\[[^\]\n]+\]:.*$/gm, ' ')
    .replace(/https?:\/\/[^\s<>()（）]+/g, ' ');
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
