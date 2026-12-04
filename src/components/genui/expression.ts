export type GenUiScalar = string | number | boolean;
export type GenUiStateMap = Record<string, GenUiScalar>;

const MAX_EXPR_LENGTH = 512;
const MAX_EVAL_DEPTH = 24;
const FORBIDDEN_KEYS = new Set(['__proto__', 'prototype', 'constructor', 'window', 'globalThis', 'Function', 'eval']);

type Token =
  | { type: 'num'; value: number }
  | { type: 'str'; value: string }
  | { type: 'ident'; value: string }
  | { type: 'op'; value: string }
  | { type: 'punct'; value: string };

const MULTI_OPS = ['===', '!==', '==', '!=', '<=', '>=', '&&', '||'];
const SINGLE_OPS = new Set(['+', '-', '*', '/', '%', '<', '>', '!', '?', ':']);
const PUNCTS = new Set(['(', ')', ',', '.']);

function tokenize(src: string): Token[] {
  const tokens: Token[] = [];
  let i = 0;
  while (i < src.length) {
    const ch = src[i];
    if (/\s/.test(ch)) {
      i++;
      continue;
    }

    if (/[0-9]/.test(ch) || (ch === '.' && /[0-9]/.test(src[i + 1] ?? ''))) {
      let end = i;
      let sawDot = ch === '.';
      end++;
      while (end < src.length) {
        const c = src[end];
        if (/[0-9]/.test(c)) {
          end++;
        } else if (c === '.' && !sawDot) {
          sawDot = true;
          end++;
        } else {
          break;
        }
      }
      const n = Number(src.slice(i, end));
      if (!Number.isFinite(n)) throw new Error('Invalid number');
      tokens.push({ type: 'num', value: n });
      i = end;
      continue;
    }

    if (ch === '"' || ch === "'") {
      const quote = ch;
      let out = '';
      i++;
      let closed = false;
      while (i < src.length) {
        const c = src[i];
        if (c === '\\' && i + 1 < src.length) {
          out += src[i + 1];
          i += 2;
          continue;
        }
        if (c === quote) {
          i++;
          closed = true;
          break;
        }
        out += c;
        i++;
      }
      if (!closed) throw new Error('Unterminated string');
      tokens.push({ type: 'str', value: out });
      continue;
    }

    if (/[A-Za-z_$]/.test(ch)) {
      let end = i + 1;
      while (end < src.length && /[A-Za-z0-9_$]/.test(src[end])) {
        end++;
      }
      tokens.push({ type: 'ident', value: src.slice(i, end) });
      i = end;
      continue;
    }

    let matchedMulti = '';
    for (const op of MULTI_OPS) {
      if (src.startsWith(op, i)) {
        matchedMulti = op;
        break;
      }
    }
    if (matchedMulti) {
      tokens.push({ type: 'op', value: matchedMulti });
      i += matchedMulti.length;
      continue;
    }

    if (SINGLE_OPS.has(ch)) {
      tokens.push({ type: 'op', value: ch });
      i++;
      continue;
    }

    if (PUNCTS.has(ch)) {
      tokens.push({ type: 'punct', value: ch });
      i++;
      continue;
    }

    throw new Error(`Unexpected char: ${ch}`);
  }
  return tokens;
}

function toNum(v: GenUiScalar): number {
  if (typeof v === 'number') return Number.isFinite(v) ? v : 0;
  if (typeof v === 'boolean') return v ? 1 : 0;
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
}

function toBool(v: GenUiScalar): boolean {
  return Boolean(v);
}

const MATH_FUNCS: Record<string, (...args: GenUiScalar[]) => GenUiScalar> = {
  round: (x, d) => {
    const n = toNum(x);
    if (d === undefined) return Math.round(n);
    const p = 10 ** Math.max(0, Math.min(6, Math.trunc(toNum(d))));
    return Math.round(n * p) / p;
  },
  floor: (x) => Math.floor(toNum(x)),
  ceil: (x) => Math.ceil(toNum(x)),
  abs: (x) => Math.abs(toNum(x)),
  min: (...xs) => (xs.length ? Math.min(...xs.map(toNum)) : 0),
  max: (...xs) => (xs.length ? Math.max(...xs.map(toNum)) : 0),
  sqrt: (x) => Math.sqrt(Math.max(0, toNum(x))),
  pow: (a, b) => Math.pow(toNum(a), toNum(b)),
  sin: (x) => Math.sin(toNum(x)),
  cos: (x) => Math.cos(toNum(x)),
  tan: (x) => Math.tan(toNum(x)),
  log: (x) => Math.log(Math.max(1e-12, toNum(x))),
  exp: (x) => Math.exp(Math.min(50, toNum(x))),
  clamp: (x, lo, hi) => Math.min(toNum(hi), Math.max(toNum(lo), toNum(x))),
  fixed: (x, d = 1) => toNum(x).toFixed(Math.max(0, Math.min(6, Math.trunc(toNum(d))))),
  len: (x) => String(x).length,
};

class SafeParser {
  private pos = 0;
  private depth = 0;

  constructor(
    private readonly tokens: Token[],
    private readonly state: GenUiStateMap
  ) {}

  private peek(): Token | undefined {
    return this.tokens[this.pos];
  }

  private consume(): Token | undefined {
    return this.tokens[this.pos++];
  }

  private enter(): void {
    this.depth++;
    if (this.depth > MAX_EVAL_DEPTH) throw new Error('Max expression depth exceeded');
  }

  private leave(): void {
    this.depth--;
  }

  parse(): GenUiScalar {
    if (this.tokens.length === 0) return '';
    const val = this.parseTernary();
    if (this.pos < this.tokens.length) throw new Error('Unexpected trailing token');
    return val;
  }

  private parseTernary(): GenUiScalar {
    this.enter();
    try {
      const cond = this.parseOr();
      const t = this.peek();
      if (t?.type === 'op' && t.value === '?') {
        this.consume();
        const yes = this.parseTernary();
        const colon = this.consume();
        if (!colon || colon.type !== 'op' || colon.value !== ':') {
          throw new Error('Expected :');
        }
        const no = this.parseTernary();
        return toBool(cond) ? yes : no;
      }
      return cond;
    } finally {
      this.leave();
    }
  }

  private parseOr(): GenUiScalar {
    let left = this.parseAnd();
    while (this.peek()?.type === 'op' && this.peek()?.value === '||') {
      this.consume();
      const right = this.parseAnd();
      left = toBool(left) || toBool(right);
    }
    return left;
  }

  private parseAnd(): GenUiScalar {
    let left = this.parseEquality();
    while (this.peek()?.type === 'op' && this.peek()?.value === '&&') {
      this.consume();
      const right = this.parseEquality();
      left = toBool(left) && toBool(right);
    }
    return left;
  }

  private parseEquality(): GenUiScalar {
    let left = this.parseRelational();
    while (
      this.peek()?.type === 'op' &&
      (this.peek()?.value === '==' ||
        this.peek()?.value === '!=' ||
        this.peek()?.value === '===' ||
        this.peek()?.value === '!==')
    ) {
      const op = this.consume()!.value as string;
      const right = this.parseRelational();
      if (op === '==' || op === '===') {
        left = left === right;
      } else {
        left = left !== right;
      }
    }
    return left;
  }

  private parseRelational(): GenUiScalar {
    let left = this.parseAdditive();
    while (
      this.peek()?.type === 'op' &&
      (this.peek()?.value === '<' ||
        this.peek()?.value === '<=' ||
        this.peek()?.value === '>' ||
        this.peek()?.value === '>=')
    ) {
      const op = this.consume()!.value as string;
      const right = this.parseAdditive();
      const l = toNum(left);
      const r = toNum(right);
      if (op === '<') left = l < r;
      else if (op === '<=') left = l <= r;
      else if (op === '>') left = l > r;
      else left = l >= r;
    }
    return left;
  }

  private parseAdditive(): GenUiScalar {
    let left = this.parseMultiplicative();
    while (this.peek()?.type === 'op' && (this.peek()?.value === '+' || this.peek()?.value === '-')) {
      const op = this.consume()!.value as string;
      const right = this.parseMultiplicative();
      if (op === '+') {
        if (typeof left === 'string' || typeof right === 'string') {
          left = `${left}${right}`;
        } else {
          left = toNum(left) + toNum(right);
        }
      } else {
        left = toNum(left) - toNum(right);
      }
    }
    return left;
  }

  private parseMultiplicative(): GenUiScalar {
    let left = this.parseUnary();
    while (
      this.peek()?.type === 'op' &&
      (this.peek()?.value === '*' || this.peek()?.value === '/' || this.peek()?.value === '%')
    ) {
      const op = this.consume()!.value as string;
      const right = this.parseUnary();
      const l = toNum(left);
      const r = toNum(right);
      if (op === '*') left = l * r;
      else if (op === '/') left = r === 0 ? 0 : l / r;
      else left = r === 0 ? 0 : l % r;
    }
    return left;
  }

  private parseUnary(): GenUiScalar {
    const t = this.peek();
    if (t?.type === 'op' && (t.value === '-' || t.value === '+' || t.value === '!')) {
      this.consume();
      const v = this.parseUnary();
      if (t.value === '-') return -toNum(v);
      if (t.value === '+') return toNum(v);
      return !toBool(v);
    }
    return this.parsePrimary();
  }

  private parsePrimary(): GenUiScalar {
    const t = this.consume();
    if (!t) throw new Error('Unexpected end of expression');
    if (t.type === 'num' || t.type === 'str') return t.value;

    if (t.type === 'punct' && t.value === '(') {
      const v = this.parseTernary();
      const close = this.consume();
      if (!close || close.type !== 'punct' || close.value !== ')') {
        throw new Error('Expected )');
      }
      return v;
    }

    if (t.type === 'ident') {
      if (FORBIDDEN_KEYS.has(t.value)) throw new Error('Forbidden identifier');
      if (t.value === 'true') return true;
      if (t.value === 'false') return false;
      if (t.value === 'PI') return Math.PI;

      // Support Math.round(...) etc. or simple state dotted key lookup like user.name
      let name = t.value;
      while (this.peek()?.type === 'punct' && this.peek()?.value === '.') {
        this.consume();
        const seg = this.consume();
        if (!seg || seg.type !== 'ident' || FORBIDDEN_KEYS.has(seg.value)) {
          throw new Error('Invalid member access');
        }
        name = `${name}.${seg.value}`;
      }

      if (this.peek()?.type === 'punct' && this.peek()?.value === '(') {
        this.consume();
        const args: GenUiScalar[] = [];
        if (!(this.peek()?.type === 'punct' && this.peek()?.value === ')')) {
          while (true) {
            args.push(this.parseTernary());
            if (this.peek()?.type === 'punct' && this.peek()?.value === ',') {
              this.consume();
              continue;
            }
            break;
          }
        }
        const close = this.consume();
        if (!close || close.type !== 'punct' || close.value !== ')') {
          throw new Error('Expected ) after args');
        }
        const fnKey = name.startsWith('Math.') ? name.slice(5) : name;
        const fn = MATH_FUNCS[fnKey];
        if (!fn) throw new Error(`Unknown function: ${name}`);
        return fn(...args);
      }

      if (Object.prototype.hasOwnProperty.call(this.state, name)) {
        return this.state[name];
      }
      return 0;
    }

    throw new Error('Unexpected token');
  }
}

export function evalExpression(expr: string, state: GenUiStateMap): GenUiScalar {
  const trimmed = (expr || '').trim();
  if (!trimmed || trimmed.length > MAX_EXPR_LENGTH) return '';
  try {
    const tokens = tokenize(trimmed);
    const parser = new SafeParser(tokens, state);
    return parser.parse();
  } catch {
    return '';
  }
}

export function interpolateString(template: string, state: GenUiStateMap): string {
  if (!template || !template.includes('{{')) return template;
  return template.replace(/\{\{([\s\S]*?)\}\}/g, (_, expr: string) => {
    const val = evalExpression(expr, state);
    if (typeof val === 'number') {
      if (!Number.isFinite(val)) return '0';
      return Number.isInteger(val) ? String(val) : String(Number(val.toFixed(4)));
    }
    return String(val);
  });
}
