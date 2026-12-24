// The index in the page: SQLite FTS5 (unicode61, Porter stemming, BM25) and the feature-hashing
// vectors of embed.py, made to give the same ranks and scores as Python.

import { words } from "./rules.js";

// ---- tokens -------------------------------------------------------------------------------------
const TOKEN = /[\p{L}\p{N}\p{Co}\u0300-\u036f]+/gu;
function plain(token) {
  let out = "";
  for (const c of token.toLowerCase().normalize("NFC")) {
    const d = c.normalize("NFD");
    out += d.length === 2 && /[a-z]/.test(d[0]) ? d[0] : c;
  }
  return out.replace(/[\u0300-\u036f]/g, "");
}
const utf8 = new TextEncoder();

const vowel = (c, y) => "aeiou".includes(c) || (y && c === "y");
function measure(w, from, before) { // end of the next vowel-consonant run, or 0
  let i = from, cons = before;
  for (; i < w.length; i++) if (!(cons = !vowel(w[i], cons))) break;
  for (i++; i < w.length; i++) if ((cons = !vowel(w[i], cons))) return i + 1;
  return 0;
}
const m0 = (w) => measure(w, 0, false) > 0;
const m1 = (w) => { const n = measure(w, 0, false); return n > 0 && measure(w, n, true) > 0; };
const once = (w) => { const n = measure(w, 0, false); return n > 0 && measure(w, n, true) === 0; };
const hasVowel = (w) => [...w].some((c, i) => vowel(c, i > 0));
function shortEnd(w) {
  if ("wxy".includes(w[w.length - 1])) return false;
  let mask = 0, cons = false;
  for (const c of w) { cons = !vowel(c, cons); mask = ((mask << 1) + cons) & 7; }
  return mask === 5;
}
const STEP2 = [["ational", "ate"], ["tional", "tion"], ["enci", "ence"], ["anci", "ance"], ["izer", "ize"], ["logi", "log"],
  ["bli", "ble"], ["alli", "al"], ["entli", "ent"], ["eli", "e"], ["ousli", "ous"], ["ization", "ize"], ["ation", "ate"],
  ["ator", "ate"], ["alism", "al"], ["iveness", "ive"], ["fulness", "ful"], ["ousness", "ous"], ["aliti", "al"], ["iviti", "ive"], ["biliti", "ble"]];
const STEP3 = [["ical", "ic"], ["ness", ""], ["icate", "ic"], ["iciti", "ic"], ["ful", ""], ["ative", ""], ["alize", "al"]];
const STEP4 = ["al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement", "ment", "ent", "ion", "ou", "ism", "ate", "iti", "ous", "ive", "ize"];
const swap = (w, table) => {
  const hit = table.find(([end]) => w.length > end.length && w.endsWith(end));
  return hit && m0(w.slice(0, -hit[0].length)) ? w.slice(0, -hit[0].length) + hit[1] : w;
};

export function stem(token) {
  let w = String.fromCharCode(...utf8.encode(token)); // the stemmer works on bytes
  if (w.length < 3 || w.length > 64) return w;
  if (w.endsWith("s")) {
    if (w.endsWith("es")) w = (w.length > 4 && w.endsWith("sses")) || (w.length > 3 && w.endsWith("ies")) ? w.slice(0, -2) : w.slice(0, -1);
    else if (!w.endsWith("ss")) w = w.slice(0, -1);
  }
  let cut = false;
  if (w.length > 3 && w.endsWith("eed")) { if (m0(w.slice(0, -3))) w = w.slice(0, -1); }
  else for (const end of ["ed", "ing"])
    if (w.length > end.length && w.endsWith(end)) { if (hasVowel(w.slice(0, -end.length))) { w = w.slice(0, -end.length); cut = true; } break; }
  if (cut) {
    const last = w[w.length - 1];
    if (/(at|bl|iz)$/.test(w) && w.length > 2) w += "e";
    else if (!vowel(last, false) && !"lsz".includes(last) && last === w[w.length - 2]) w = w.slice(0, -1);
    else if (once(w) && shortEnd(w)) w += "e";
  }
  if (w.endsWith("y") && hasVowel(w.slice(0, -1))) w = `${w.slice(0, -1)}i`;
  w = swap(swap(w, STEP2), STEP3);
  const end = STEP4.filter((e) => w.length > e.length && w.endsWith(e)).sort((a, b) => b.length - a.length)[0];
  if (end) {
    const rest = w.slice(0, -end.length);
    if (m1(rest) && (end !== "ion" || /[st]$/.test(rest))) w = rest;
  }
  if (w.endsWith("e")) { const rest = w.slice(0, -1); if (m1(rest) || (once(rest) && !shortEnd(rest))) w = rest; }
  if (w.length > 1 && w.endsWith("ll") && m1(w.slice(0, -1))) w = w.slice(0, -1);
  return w;
}
export const tokens = (text) => (text.match(TOKEN) || []).map(plain).filter(Boolean).map(stem);

// ---- vectors ------------------------------------------------------------------------------------
// BLAKE2b with an 8-byte digest, on pairs of 32-bit halves. Returns the first state word.
const IV = new Uint32Array([0xf3bcc908, 0x6a09e667, 0x84caa73b, 0xbb67ae85, 0xfe94f82b, 0x3c6ef372, 0x5f1d36f1, 0xa54ff53a,
  0xade682d1, 0x510e527f, 0x2b3e6c1f, 0x9b05688c, 0xfb41bd6b, 0x1f83d9ab, 0x137e2179, 0x5be0cd19]);
const SIGMA = ["0123456789abcdef", "ea489fd61c02b753", "b8c052fdae367194", "7931dcbe265a40f8", "905724afe1bc683d",
  "2c6a0b834d75fe19", "c51fed4a0763928b", "db7ec13950f4862a", "6fe9b308c2d714a5", "a2847615fb9e3cd0"];
const ORDER = [...SIGMA, SIGMA[0], SIGMA[1]].map((row) => [...row].map((c) => parseInt(c, 16)));
const MIX = [[0, 4, 8, 12], [1, 5, 9, 13], [2, 6, 10, 14], [3, 7, 11, 15], [0, 5, 10, 15], [1, 6, 11, 12], [2, 7, 8, 13], [3, 4, 9, 14]];
export function hash64(bytes) {
  const h = new Uint32Array(IV), v = new Uint32Array(32), m = new Uint32Array(32);
  h[0] ^= 0x01010008;
  const add = (a, lo, hi) => { const s = v[a] + lo; v[a + 1] = v[a + 1] + hi + (s > 0xffffffff ? 1 : 0); v[a] = s; };
  const turn = (d, a, n) => { // d = (d ^ a) rotated right by n
    const lo = v[d] ^ v[a], hi = v[d + 1] ^ v[a + 1];
    if (n === 32) { v[d] = hi; v[d + 1] = lo; }
    else if (n === 63) { v[d] = (lo << 1) | (hi >>> 31); v[d + 1] = (hi << 1) | (lo >>> 31); }
    else { v[d] = (lo >>> n) | (hi << (32 - n)); v[d + 1] = (hi >>> n) | (lo << (32 - n)); }
  };
  const blocks = Math.max(1, Math.ceil(bytes.length / 128));
  for (let b = 0; b < blocks; b++) {
    const last = b === blocks - 1, part = bytes.subarray(b * 128, b * 128 + 128);
    m.fill(0);
    part.forEach((x, i) => { m[i >> 2] |= x << ((i & 3) * 8); });
    v.set(h); v.set(IV, 16);
    v[24] ^= last ? bytes.length : (b + 1) * 128;
    if (last) { v[28] = ~v[28]; v[29] = ~v[29]; }
    for (const row of ORDER) MIX.forEach(([a, x, c, d], i) => {
      a *= 2; x *= 2; c *= 2; d *= 2;
      const p = row[2 * i] * 2, q = row[2 * i + 1] * 2;
      add(a, v[x], v[x + 1]); add(a, m[p], m[p + 1]); turn(d, a, 32);
      add(c, v[d], v[d + 1]); turn(x, c, 24);
      add(a, v[x], v[x + 1]); add(a, m[q], m[q + 1]); turn(d, a, 16);
      add(c, v[d], v[d + 1]); turn(x, c, 63);
    });
    for (let i = 0; i < 16; i++) h[i] ^= v[i] ^ v[i + 16];
  }
  return [h[0], h[1]];
}

function sum(list) { // Python adds floats with a running correction
  let total = 0, lost = 0;
  for (const x of list) {
    const t = total + x;
    lost += Math.abs(total) >= Math.abs(x) ? total - t + x : x - t + total;
    total = t;
  }
  return total + lost;
}

const seen = new Map();
function bucket(feature, dim) {
  let hit = seen.get(feature);
  if (!hit) {
    const [lo, hi] = hash64(utf8.encode(feature));
    seen.set(feature, (hit = [((hi % dim) * (2 ** 32 % dim) + (lo % dim)) % dim, hi >>> 31 ? 1 : -1]));
  }
  return hit;
}
export function embed(text, dim) {
  const vec = new Array(dim).fill(0), list = text.toLowerCase().normalize("NFKD").replace(/[\u0300-\u036f]/g, "").match(/[\p{L}\p{N}]+/gu) || [];
  const put = (feature, weight) => { const [i, sign] = bucket(feature, dim); vec[i] += sign * weight; };
  for (const w of list) put(`w:${w}`, 1);
  for (let i = 1; i < list.length; i++) put(`b:${list[i - 1]}_${list[i]}`, 0.7);
  for (const w of list) {
    const parts = [..."#", ...w, "#"];
    for (let i = 0; i < parts.length - 2; i++) put(`c:${parts.slice(i, i + 3).join("")}`, 0.35);
  }
  const norm = Math.sqrt(sum(vec.map((x) => x * x))) || 1;
  return vec.map((x) => x / norm);
}
export const cosine = (a, b) => sum(a.map((x, i) => x * b[i]));

// ---- the index ------------------------------------------------------------------------------------
const K1 = 1.2, B = 0.75;
export class Index {
  constructor(rules) {
    this.rules = rules;
    this.rows = new Map(); // id -> { doc, vec }, in the order they were written
  }

  upsert(m) {
    const doc = [m.content, (m.tags || []).join(" "), m.project || ""].map(tokens);
    this.rows.delete(m.id);
    this.rows.set(m.id, { doc, size: doc.reduce((n, c) => n + c.length, 0), vec: this.embed(m.content).map(Math.fround) });
  }

  delete(ids) { for (const id of ids) this.rows.delete(id); }

  embed(text) { return embed(text, this.rules.raw.embedder.dim); }

  topic(query) { return words(query).filter((w) => !this.rules.stopwords.has(w.toLowerCase())); }

  // How often a phrase (one word, or the parts of one like net_45) occurs in each memory
  hits(word) {
    const phrase = tokens(word), out = new Map();
    if (!phrase.length) return out;
    for (const [id, { doc }] of this.rows) {
      let n = 0;
      for (const col of doc) for (let i = 0; i + phrase.length <= col.length; i++) if (phrase.every((t, j) => col[i + j] === t)) n++;
      if (n) out.set(id, n);
    }
    return out;
  }

  words(query) {
    const phrases = this.topic(query).map((w) => this.hits(w));
    const total = this.rows.size, average = [...this.rows.values()].reduce((n, r) => n + r.size, 0) / total;
    const out = [];
    for (const [id, { size }] of this.rows) {
      if (!phrases.some((p) => p.has(id))) continue;
      let score = 0;
      for (const p of phrases) {
        const idf = Math.log((total - p.size + 0.5) / (p.size + 0.5)), n = p.get(id) || 0;
        score += (idf <= 0 ? 1e-6 : idf) * ((n * (K1 + 1)) / (n + K1 * (1 - B + (B * size) / average)));
      }
      out.push([id, score]);
    }
    return out.sort((a, b) => b[1] - a[1]);
  }

  coverage(query) {
    const asked = [...new Set(this.topic(query).map((w) => w.toLowerCase()))], out = new Map();
    if (!asked.length || !this.rows.size) return out;
    const found = asked.map((w) => [...this.hits(w).keys()]);
    const weights = found.map((ids) => 1 + Math.log(1 + this.rows.size / (1 + ids.length)));
    const total = sum(weights);
    found.forEach((ids, i) => ids.forEach((id) => out.set(id, (out.get(id) || 0) + weights[i] / total)));
    return out;
  }

  similar(query) {
    const q = this.embed(query);
    return [...this.rows].map(([id, r]) => [id, cosine(q, r.vec)]).sort((a, b) => b[1] - a[1]);
  }

  signals(query) {
    return { keyword: this.words(query), vector: this.similar(query), coverage: this.coverage(query) };
  }
}

// Reciprocal-rank fusion behind the relevance gate, as in tuning.py
export function fuse(sig, ranking, k) {
  const sims = new Map(sig.vector), out = new Map();
  const relevant = ([id]) => (sims.get(id) || 0) >= ranking.min_similarity || (sig.coverage.get(id) || 0) >= ranking.min_coverage;
  for (const [rows, weight] of [[sig.keyword, 1], [sig.vector, ranking.vector_weight]])
    rows.filter(relevant).forEach(([id], rank) => out.set(id, (out.get(id) || 0) + weight / (k + rank + 1)));
  return out;
}
