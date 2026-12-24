// The text rules of safety.py and access.py. Patterns arrive from Python; `compile` gives \w, \d, \s
// and \b the meaning they have there, which is Unicode and not ASCII.

const WORD = "\\p{L}\\p{N}_";
const SPACE = " \\t\\n\\r\\f\\v\\x1c-\\x1f\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000";
const EDGE = `(?:(?<![${WORD}])(?=[${WORD}])|(?<=[${WORD}])(?![${WORD}]))`;

export function compile({ source, flags = "" }, more = "g") {
  let out = "", set = false;
  for (let i = 0; i < source.length; i++) {
    const c = source[i];
    if (c === "\\") {
      const next = source[++i];
      if (next === "b" && !set) out += EDGE;
      else if (next === "w") out += set ? WORD : `[${WORD}]`;
      else if (next === "d") out += "\\p{Nd}";
      else if (next === "s") out += set ? SPACE : `[${SPACE}]`;
      else if (next === "S") out += `[^${SPACE}]`;
      else out += c + next;
    } else if (c === "." && !set) out += "[^\\n]";
    else {
      if (c === "[" && !set) set = true;
      else if (c === "]" && set) set = false;
      out += c;
    }
  }
  return new RegExp(out, `u${flags}${more}`);
}

const WORDS = compile({ source: "\\w+" });
const SPACES = compile({ source: "\\s+" });
const ENDS = new RegExp(`^[${SPACE}]+|[${SPACE}]+$`, "gu");

export const words = (text) => text.match(WORDS) || [];
export const strip = (text) => text.replace(ENDS, "");
export const visible = (text) => text.replace(/\p{Cf}/gu, "");
export const fold = (text) => visible(text.normalize("NFKC"));
// Without case, layout and punctuation, but with the signs that carry meaning: $400 is not €400
const SIGN = compile({ source: "(?<=\\w)[+#]+(?!\\w)|%|(?<!\\S)-(?=\\d)" });
export function normalize(text) {
  const plain = fold(text).toLowerCase(), signs = new Set();
  for (const m of plain.matchAll(SIGN)) for (let i = 0; i < m[0].length; i++) signs.add(m.index + i);
  let out = "", i = 0;
  for (const c of plain) {
    if (/[\p{L}\p{N}_]/u.test(c)) out += c;
    else if (/\p{M}/u.test(c)) out += /[\ufe00-\ufe0f]/.test(c) ? "" : c;
    else out += signs.has(i) || (/[\p{Sc}\p{Sm}\p{So}]/u.test(c) && !"+|~©®".includes(c)) ? ` ${c} ` : " ";
    i += c.length;
  }
  return strip(out.replace(SPACES, " "));
}
export const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const sorted = (set) => [...set].sort();

export class Rules {
  constructor(raw) {
    this.raw = raw;
    this.injection = raw.injection.map(([name, p]) => [name, compile(p, "")]);
    this.number = compile(raw.number);
    this.negation = compile(raw.negation, "");
    this.masks = Object.entries(raw.masks).map(([kind, p]) => [kind, compile(p)]);
    this.telling = compile(raw.telling);
    this.date = compile({ source: `^(?:${raw.date.source})$` }, "");
    this.stopwords = new Set(raw.stopwords);
    this.textKeys = new Set(raw.text_keys);
  }

  // Why a text is held back, or null
  screen(...texts) {
    for (const text of texts) {
      if (!text) continue;
      if (/[\u{E0000}-\u{E007F}]/u.test(text)) return "hidden-text";
      const plain = fold(text);
      const hit = this.injection.find(([, p]) => p.test(plain));
      if (hit) return hit[0];
    }
    return null;
  }

  differences(a, b) {
    if (normalize(a) === normalize(b)) return [];
    const out = [];
    const add = (kind, left, right) => {
      if (!left.size || !right.size || same(sorted(left), sorted(right))) return;
      const only = (x, y) => { const rest = sorted(x).filter((v) => !y.has(v)); return (rest.length ? rest : sorted(x)).join(", "); };
      out.push({ kind, a: only(left, right), b: only(right, left) });
    };
    const numbers = (text) => new Set(text.match(this.number) || []);
    add("number", numbers(a), numbers(b));
    const [wa, wb] = [a, b].map((t) => new Set(normalize(t).split(" ")));
    for (const [kind, names] of [["day", this.raw.days], ["month", this.raw.months]]) {
      const [x, y] = [wa, wb].map((w) => new Set(names.filter((v) => w.has(v) || w.has(`${v}s`))));
      add(kind, x, y);
    }
    for (const [x, y] of this.raw.opposites) {
      const [p, q] = [wa, wb].map((w) => `${w.has(x)},${w.has(y)}`);
      if ((p === "true,false" && q === "false,true") || (p === "false,true" && q === "true,false"))
        out.push({ kind: "opposite", a: wa.has(x) ? x : y, b: wb.has(x) ? x : y });
    }
    const [na, nb] = [a, b].map((t) => t.match(this.negation));
    if (!na !== !nb) out.push({ kind: "negation", a: na ? na[0] : "stated as true", b: nb ? nb[0] : "stated as true" });
    return out;
  }

  // The first telling thing `other` shares with any of the texts: a code, an address, five words in a row
  overlap(texts, other) {
    const plain = (t) => t.toLowerCase().replace(/\.+$/, "");
    const theirs = new Set((other.match(this.telling) || []).map(plain));
    const runs = (text) => {
      const w = words(text).map((x) => x.toLowerCase());
      return w.slice(4).map((_, i) => w.slice(i, i + 5).join(" "));
    };
    const known = new Set(runs(other));
    for (const text of texts) {
      for (const token of text.match(this.telling) || [])
        if (theirs.has(plain(token)) && !this.date.test(plain(token))) return token;
      const run = runs(text).find((r) => known.has(r));
      if (run) return run;
    }
    return null;
  }
}
