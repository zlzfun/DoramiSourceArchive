// remark-math + 更严的单 `$` 配对(issue #375)。
//
// remark-math 把同一段里任意两个 `$` 配成一段行内公式,`$1.50 per million … $7.50`、`$5 / $25`、`$VAR and $EDITOR`
// 都会被排成斜体公式。这里在配对那一刻先往前看一遍:不像公式就不配,`$` 留作普通字符,中间的加粗 / 链接照常解析,
// 后面真公式的 `$` 也不会被占掉。规则同 Pandoc:起始 `$` 右边、收尾 `$` 左边不能是空白,收尾 `$` 后面不能紧跟数字。
// 含 LaTeX 命令(`\alpha`)的放宽:后面可以是数字(`$\sim$10`),两侧可以留空(论文提取器会写出 `$\vert x\vert $`);
// 只剩「左边空、右边紧跟数字」这种金额写法不配。
// `$$…$$` 不经这里判断,行为与 remark-math 相同。
import remarkMath from 'remark-math';

const DOLLAR = 36;
const BACKSLASH = 92;
// micromark 的字符码:null = 结尾,负数 = 换行 / 制表符,32 = 空格
const isBlank = (code) => code === null || code < 0 || code === 32;
const isDigit = (code) => code >= 48 && code <= 57;
const isLatin = (code) => (code >= 65 && code <= 90) || (code >= 97 && code <= 122);

function tokenizePair(effects, ok, nok) {
  let opening = 0;
  let closing = 0;
  let first = null;
  let last = null;
  let hasCommand = false;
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
    if (opening > 1) return accept(code);
    first = code;
    return inside(code);
  }

  function inside(code) {
    if (code === null) return nok(code);
    if (code === DOLLAR) {
      effects.consume(code);
      closing = 1;
      return close;
    }
    if (last === BACKSLASH && isLatin(code)) hasCommand = true;
    last = code;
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
      last = DOLLAR;
      return inside(code);
    }
    if (last === BACKSLASH) return nok(code);   // `\$` 是转义的美元号
    const paired = hasCommand
      ? !(isBlank(last) && isDigit(code))
      : !isBlank(first) && !isBlank(last) && !isDigit(code);
    return paired ? accept(code) : nok(code);
  }

  function accept(code) {
    effects.exit('mathTextPairing');
    return ok(code);
  }
}

const PAIR = { partial: true, tokenize: tokenizePair };

export default function remarkMathPaired(options) {
  remarkMath.call(this, options);
  const syntax = this.data().micromarkExtensions.find((extension) => extension?.text?.[DOLLAR]);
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
