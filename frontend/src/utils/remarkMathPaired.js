// remark-math + 更严的单 `$` 配对(issue #375)。
//
// remark-math 把同一段里任意两个 `$` 配成一段行内公式,`$1.50 per million … $7.50`、`$5 / $25`、`$VAR and $EDITOR`
// 都会被排成斜体公式。这里在配对那一刻先往前看一遍,由 `looksLikeMath` 判断:不像公式就不配,`$` 留作普通字符,
// 中间的加粗 / 链接照常解析,后面真公式的 `$` 也不会被占掉。
// `$$…$$` 不经这里判断,行为与 remark-math 相同。
import remarkMath from 'remark-math';

const DOLLAR = 36;
const isBlank = (code) => code !== null && (code < 0 || /\s/.test(String.fromCharCode(code)));

const COMMAND = /(?:^|[^\\])(?:\\\\)*\\[A-Za-z]/;
const ESCAPED_END = /(?:^|[^\\])(?:\\\\)*\\$/;
const LINK_OR_CODE = /`|\]\((?:https?:|\/|#)/i;
const DIGIT_FIRST = /^\p{Nd}/u;
const AMOUNT_FIRST = /^\d[\d,.]*\s?(?:(?:[KMBT]|million|billion|trillion)\b|[-–—~]\s*$)/i;
const BRACKETED = /[({][^(){}]*[)}]/g;
const CJK_TEXT = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\u3001-\u303f\uff01-\uff0c\uff1a-\uff1f]/u;
const WORDS = /[A-Za-z]{2}\s+[A-Za-z]{2}/;
const FUNCTIONS = /(?:^|[^A-Za-z])(?:arg|max|min|log|ln|lg|exp|sin|cos|tan|lim|sup|inf|det|dim|mod|gcd|sgn|poly|polylog)(?![A-Za-z])/g;
const OPENS_NEXT = /[([:/“‘]$|\s["'*_]+$/;

// 去掉成对的括号(含嵌套)后还有中文 = 夹着正文
function hasLooseCjk(text) {
  let bare = text;
  for (let depth = 0; depth < 4 && CJK_TEXT.test(bare); depth += 1) bare = bare.replace(BRACKETED, '');
  return CJK_TEXT.test(bare);
}

// text = 两个 `$` 之间的原文;after = 收尾 `$` 之后(跳过空白)的第一个字符;gap = 中间有没有空白
export function looksLikeMath(text, after, gap) {
  if (ESCAPED_END.test(text) || LINK_OR_CODE.test(text)) return false;
  const digitAfter = DIGIT_FIRST.test(after);
  // 含 LaTeX 命令的放宽:后面可以是数字(`$\sim$10`),两侧可以留空(论文提取器会写出 `$\vert x\vert $`);
  // 只剩「左边空、右边紧跟数字」这种金额写法不配
  if (COMMAND.test(text)) return !(/\s$/.test(text) && digitAfter && !gap);
  // 其余同 Pandoc:内侧不留空白,收尾后不紧跟数字
  if (/^\s|\s$/.test(text) || (digitAfter && !gap)) return false;
  // 金额区间第二个 `$` 后面留了空格(`$350M–$ 1B`)
  if (digitAfter && AMOUNT_FIRST.test(text)) return false;
  // 夹着正文的不是公式:中文只能出现在括号里(`x_{最大}`、`P(下雨)`),不能有连着的两个英文词(`log` / `max` 这类函数名不算),
  // 也不能停在开括号 / 引号 / 强调号上——那个 `$` 是后面公式的开头
  return !hasLooseCjk(text) && !WORDS.test(text.replace(FUNCTIONS, ' ')) && !OPENS_NEXT.test(text);
}

function tokenizePair(effects, ok, nok) {
  let opening = 0;
  let closing = 0;
  let text = '';
  let gap = false;
  return start;

  function start(code) {
    effects.enter('mathTextPairing');
    return open(code);
  }

  function open(code) {
    if (code === DOLLAR) {
      effects.consume(code);
      opening += 1;
      return open;
    }
    return opening > 1 ? accept(code) : inside(code);
  }

  function inside(code) {
    if (code === null) return nok(code);
    if (code === DOLLAR) {
      effects.consume(code);
      closing = 1;
      return close;
    }
    text += code < 0 ? ' ' : String.fromCharCode(code);   // 负数 = 换行 / 制表符
    effects.consume(code);
    return inside;
  }

  function close(code) {
    if (code === DOLLAR) {
      effects.consume(code);
      closing += 1;
      return close;
    }
    // 与 remark-math 一致:连续几个 `$` 与起始个数不等时是内容,不是收尾
    if (closing > 1) {
      text += '$'.repeat(closing);
      return inside(code);
    }
    return beyond(code);
  }

  function beyond(code) {
    if (isBlank(code)) {
      effects.consume(code);
      gap = true;
      return beyond;
    }
    return looksLikeMath(text, code === null ? '' : String.fromCharCode(code), gap) ? accept(code) : nok(code);
  }

  function accept(code) {
    effects.exit('mathTextPairing');
    return ok(code);
  }
}

const PAIR = { partial: true, tokenize: tokenizePair };

export default function remarkMathPaired(options) {
  const registered = this.data().micromarkExtensions?.length ?? 0;
  remarkMath.call(this, options);
  // 只改这一次注册进来的那份:从已有 processor 派生时,前面的扩展是复制来的
  const syntax = this.data().micromarkExtensions.slice(registered).find((extension) => extension?.text?.[DOLLAR]);
  const mathText = syntax.text[DOLLAR];
  syntax.text = {
    ...syntax.text,
    [DOLLAR]: {
      ...mathText,
      tokenize(effects, ok, nok) {
        return effects.check(PAIR, mathText.tokenize.call(this, effects, ok, nok), nok);
      },
    },
  };
}
