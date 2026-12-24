// What ui.py answers, worked out in the page. Same paths, same fields, same rules as the Python store:
// tests/test_demo.py runs both side by side. Differences, all marked `demo` in the answers:
//   - there are no files, no git and no backups here, so nothing claims to have searched them
//   - receipts are not signed

import { Index, cosine, fuse, hash64 } from "./search.js";
import { Rules, compile, fold, normalize, same, strip, visible, words } from "./rules.js";

export class StoreError extends Error {}
const OWNER = "you";
const STATE = ["status", "superseded_by", "supersedes", "updated", "quarantined", "quarantine_reason", "pending_supersedes"];
const EMPTY = { status: "active", supersedes: [], superseded_by: null, tags: [], project: null, key: null, rationale: null,
  quarantined: false, quarantine_reason: null, pending_supersedes: [] };
const LIMITS = { min_similarity: [0, 1], min_coverage: [0, 1], vector_weight: [0, 10] };

// "Due today" goes by the day where the reader is
const localDay = (iso) => { const d = new Date(iso); return new Date(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate())).toISOString().slice(0, 10); };
const copy = (x) => structuredClone(x);
const uniq = (list) => [...new Set(list)];
function round(x, n) { // as in Python: an exact tie goes to the even digit
  const up = x.toFixed(n), exact = x.toFixed(60);
  if (!/^50*$/.test(exact.slice(exact.indexOf(".") + 1 + n))) return Number(up);
  const down = exact.slice(0, exact.indexOf(".") + 1 + n);
  return Number(/[02468]\.?$/.test(down) ? down : up);
}
const desc = (key) => (a, b) => { const x = key(a), y = key(b); for (let i = 0; i < x.length; i++) if (x[i] !== y[i]) return x[i] < y[i] ? 1 : -1; return 0; };
const asc = (key) => (a, b) => desc(key)(b, a);
const byId = (list) => [...list].sort();
const size = (text) => [...text].length;
const stem = (word) => word.toLowerCase().replace(/(ing|ed|es|s)$/, "") || word.toLowerCase();
const full = (m) => ({ ...copy(EMPTY), ...copy(m) });

export class Store {
  // saved(): the text this browser keeps between visits, or null. save(): write it now.
  constructor(rules, state, { now, hex, save, saved } = {}) {
    this.rules = new Rules(rules);
    this.now = now || (() => new Date().toISOString());
    this.hex = hex || ((n) => [...crypto.getRandomValues(new Uint8Array(n))].map((b) => b.toString(16).padStart(2, "0")).join(""));
    this.save = save || (() => {});
    this.saved = saved || (() => null);
    this.load(state);
  }

  load(state) {
    this.s = state;
    this.index = new Index(this.rules);
    for (const id of state.rows) this.index.upsert(this.get(id));
  }

  get ranking() { return { ...(this.s.tuning || this.rules.raw.ranking) }; }

  // ---- memories ------------------------------------------------------------------------------------
  find_(id) { return Object.hasOwn(this.s.memories, id) ? full(this.s.memories[id]) : null; }
  get(id) {
    const m = this.find_(id);
    if (!m) throw new StoreError(`memory ${id} not found`);
    return m;
  }
  all() { return byId(Object.keys(this.s.memories)).map((id) => full(this.s.memories[id])); }
  head(id) {
    let m = this.get(id);
    const seen = new Set([m.id]);
    while (m.superseded_by) {
      const next = this.find_(m.superseded_by);
      if (!next || seen.has(next.id)) break;
      seen.add(next.id);
      m = next;
    }
    return m;
  }
  chain(id) {
    const children = new Map();
    for (const m of this.all()) for (const p of [...m.supersedes, ...m.pending_supersedes]) children.set(p, [...(children.get(p) || []), m.id]);
    const seen = new Map(), todo = [id];
    while (todo.length) {
      const cur = todo.pop(), m = seen.has(cur) ? null : this.find_(cur);
      if (!m) continue;
      seen.set(cur, m);
      if (m.status === "retracted" && cur !== id) continue;
      todo.push(...(children.get(cur) || []), ...m.supersedes, ...m.pending_supersedes);
      if (m.superseded_by) todo.push(m.superseded_by);
    }
    return [...seen.values()].sort(asc((m) => [m.created]));
  }
  find({ type, project, status = "active", held = true } = {}) {
    return this.all().filter((m) => (held || !m.quarantined) && (!status || m.status === status) && (!type || m.type === type) && (!project || m.project === project))
      .sort(desc((m) => [m.updated]));
  }

  // ---- history: the sample's commits, then the steps made in this browser --------------------------
  write(m) { this.s.memories[m.id] = copy(m); this.dirty.add(m.id); }
  commit() {
    this.s.commits.push({ commit: null, date: this.now() });
    for (const id of this.dirty) {
      const m = this.s.memories[id];
      if (m) (this.s.past[id] = this.s.past[id] || []).push([this.s.commits.length - 1, copy(m)]);
    }
    this.dirty.clear();
  }
  change(work) {
    // all or nothing, like the journal in store.py
    const before = JSON.stringify(this.s);
    this.dirty = new Set();
    try { return work(this.now()); } catch (e) { this.load(JSON.parse(before)); throw e; } finally { this.s.rows = [...this.index.rows.keys()]; }
  }
  commitOf(id) {
    const rows = (this.s.past[id] || []).map(([n]) => this.s.commits[n].commit).filter(Boolean);
    return rows[rows.length - 1] || null;
  }

  // ---- audit log -------------------------------------------------------------------------------------
  audit(action, ids, actor, extra = {}) { this.s.audit.push({ ts: this.now(), action, ids, actor, ...extra }); }
  record(action, actor, { before, created, ...extra }) {
    const op = `op_${this.hex(5)}`, after = {};
    for (const i of uniq([...created, ...Object.keys(before)])) {
      const m = this.get(i);
      after[i] = { status: m.status, superseded_by: m.superseded_by, updated: m.updated, quarantined: m.quarantined };
    }
    this.audit(action, uniq([...created, ...Object.keys(before), ...(extra.pairs || [])]), actor, { op, before, created, after, ...extra });
    return op;
  }
  writers() {
    const out = {};
    for (const e of this.s.audit) for (const i of e.created?.length ? e.created : (e.ids || []).slice(0, 1)) out[i] ??= e.actor || "";
    return out;
  }

  // ---- contradictions ------------------------------------------------------------------------------
  pair(a, b) { return byId([a, b]); }
  addConflict(a, b, when) {
    const p = this.pair(a, b);
    if (!this.s.conflicts.some((c) => c[0] === p[0] && c[1] === p[1])) this.s.conflicts.push([...p, when]);
  }
  dropConflicts(id) { this.s.conflicts = this.s.conflicts.filter((c) => c[0] !== id && c[1] !== id); }
  conflictsFor(id) { return this.s.conflicts.filter((c) => c[0] === id || c[1] === id).sort(asc((c) => c)).map((c) => (c[0] === id ? c[1] : c[0])); }
  detect(m, exclude = []) {
    const vec = this.index.rows.get(m.id)?.vec || this.index.embed(m.content), out = [];
    for (const [id, row] of this.index.rows) {
      const other = this.get(id);
      if (exclude.includes(id) || id === m.id || other.status !== "active" || other.quarantined || other.type !== m.type || other.project !== m.project) continue;
      if (cosine(vec, row.vec) < this.rules.raw.embedder.conflict_similarity) continue;
      if (this.s.dismissed.some((p) => same(p, this.pair(m.id, id)))) continue;
      if (this.rules.differences(m.content, other.content).length) out.push(id);
    }
    return out;
  }
  held(m) { return Object.fromEntries(STATE.map((f) => [f, copy(m[f])])); }
  replace(olds, m, now) {
    m.supersedes = byId(uniq([...m.supersedes, ...olds.map((o) => o.id)]));
    this.write(m);
    for (const old of olds) {
      Object.assign(old, { status: "superseded", superseded_by: m.id, updated: now });
      this.write(old);
      this.dropConflicts(old.id);
    }
  }
  slot(key) { return this.all().filter((m) => m.key === key && m.status === "active" && !m.quarantined); }

  // ---- saving, correcting, settling -----------------------------------------------------------------
  checked(content, source, reason) {
    content = strip(content || ""); source = strip(source || "");
    if (!content) throw new StoreError("content is empty");
    if (size(content) > this.rules.raw.max_content) throw new StoreError(`content is longer than ${this.rules.raw.max_content} characters; save the one fact that matters`);
    if (!source) throw new StoreError("source is required: every memory must say where it came from");
    for (const [name, value] of [["source", source], ["reason", reason]])
      if (value && size(value) > this.rules.raw.max_field) throw new StoreError(`${name} is longer than ${this.rules.raw.max_field} characters`);
    return [content, source];
  }
  make(fields, now) { return full({ id: `mem_${this.hex(5)}`, created: now, updated: now, confidence: 0.9, ...fields }); }

  forgotten(text) { return this.s.buried.findLast((r) => r.digest && r.digest === this.digest(text)); }
  refused(gone) { return { status: "rejected_forgotten", message: `this was deleted on request on ${gone.ts.slice(0, 10)} and was not saved again` }; }

  remember({ content, source, type = "fact", project = null }) {
    project = strip(project || "") || null;
    [content, source] = this.checked(content, source);
    if (!this.rules.raw.types.includes(type)) throw new StoreError(`type must be one of ${this.rules.raw.types.join(", ")}`);
    return this.change((now) => {
      const gone = this.forgotten(content);
      if (gone) return this.refused(gone);
      const mark = normalize(content);
      for (const id of this.index.rows.keys()) {
        const old = this.get(id);
        if (old.status === "retracted" || normalize(old.content) !== mark) continue;
        if (old.status === "active") return { status: "duplicate", id, message: "already remembered" };
        const head = this.head(id);
        return { status: "rejected_stale", id, current: { id: head.id, content: head.content }, message: "this text was corrected earlier; pass force=true to re-assert it" };
      }
      const why = this.rules.screen(content, source, project);
      const m = this.make({ type, content, source, project, quarantined: Boolean(why), quarantine_reason: why }, now);
      this.write(m);
      const conflicts = why ? [] : this.detect(m);
      const operation = this.record("remember", OWNER, { before: {}, created: [m.id], quarantined: m.quarantined });
      this.commit();
      this.index.upsert(m);
      for (const other of conflicts) this.addConflict(m.id, other, now);
      const out = { status: why ? "quarantined" : "created", id: m.id, operation };
      if (conflicts.length) {
        out.conflicts = conflicts.map((id) => ({ id, content: this.get(id).content }));
        out.message = "possible conflict with existing memory; call correct() if one is stale";
      }
      if (why) out.message = `quarantined (${why}); excluded from recall until approved`;
      return out;
    });
  }

  correct({ id, content, source, reason }) {
    reason = reason || null;
    if (this.get(id).status === "superseded") throw new StoreError("this was changed since you opened it; look at the current version first");
    [content, source] = this.checked(content, source, reason);
    return this.change((now) => {
      const old = this.head(id);
      if (old.quarantined) throw new StoreError("cannot correct a quarantined memory; approve or forget it");
      if (content === old.content) return { status: "unchanged", id: old.id, message: "this is the current text already" };
      const gone = this.forgotten(content);
      if (gone) return this.refused(gone);
      const m = this.make({ type: old.type, content, source, confidence: Math.max(old.confidence, 0.9), tags: old.tags, project: old.project, key: old.key, rationale: reason }, now);
      const why = this.rules.screen(content, source, reason);
      if (why) {
        Object.assign(m, { quarantined: true, quarantine_reason: why, pending_supersedes: [old.id] });
        this.write(m);
        const operation = this.record("correct", OWNER, { before: {}, created: [m.id], quarantined: true });
        this.commit();
        this.index.upsert(m);
        return { status: "quarantined", id: m.id, current: old.id, operation, message: `quarantined (${why}); ${old.id} stays current until a person approves` };
      }
      const before = { [old.id]: this.held(old) };
      this.replace([old], m, now);
      const operation = this.record("correct", OWNER, { before, created: [m.id] });
      this.commit();
      this.index.upsert(old);
      this.index.upsert(m);
      const conflicts = this.detect(m, [old.id]), out = { status: "corrected", id: m.id, supersedes: old.id, operation, redirected_from: id === old.id ? null : id };
      for (const other of conflicts) this.addConflict(m.id, other, now);
      if (conflicts.length) {
        out.conflicts = conflicts.map((i) => ({ id: i, content: this.get(i).content }));
        out.message = "the new text disagrees with another memory";
      }
      return out;
    });
  }

  // What approving a held memory would take over from, as things stand now
  replacedBy(held) {
    const heads = held.pending_supersedes.filter((i) => this.find_(i)).map((i) => this.head(i));
    const found = new Map([...heads, ...(held.key ? this.slot(held.key) : [])].map((h) => [h.id, h]));
    return [...found.values()].filter((h) => h.id !== held.id);
  }

  approve({ id }) {
    return this.change((now) => {
      const m = this.get(id);
      if (!m.quarantined) throw new StoreError(`${id} is not quarantined`);
      const before = { [id]: this.held(m) }, olds = new Map(this.replacedBy(m).map((h) => [h.id, h]));
      Object.assign(m, { quarantined: false, quarantine_reason: null, updated: now });
      for (const h of olds.values()) before[h.id] = this.held(h);
      m.pending_supersedes = [];
      this.replace([...olds.values()], m, now);
      const operation = this.record("approve", OWNER, { before, created: [] });
      this.commit();
      for (const x of [m, ...olds.values()]) this.index.upsert(x);
      for (const other of this.detect(m, [...olds.keys()])) this.addConflict(id, other, now);
      return { status: "approved", id, superseded: byId(olds.keys()), operation };
    });
  }

  resolve({ ids, action, keep = null, content = null, source = null }) {
    ids = uniq(ids);
    if (!["keep", "merge", "both"].includes(action)) throw new StoreError("action must be keep, merge or both");
    if (ids.length < 2) throw new StoreError("a decision needs at least two memories");
    if (action === "keep" && !ids.includes(keep)) throw new StoreError("keep must be one of the ids");
    if (action === "merge") {
      [content, source] = this.checked(content, source);
      const why = this.rules.screen(content, source);
      if (why) throw new StoreError(`the merged text was not saved: it looks like ${why}`);
      const gone = this.forgotten(content);
      if (gone) throw new StoreError(this.refused(gone).message);
    }
    return this.change((now) => {
      const mems = ids.map((i) => this.get(i));
      const stale = mems.find((m) => m.status !== "active" || m.quarantined);
      if (stale) throw new StoreError(`${stale.id} is no longer current; reload and look again`);
      let before = Object.fromEntries(mems.map((m) => [m.id, this.held(m)])), created = [];
      const extra = {}, result = { status: "resolved", action };
      if (action === "both") {
        ids.forEach((a, i) => ids.slice(i + 1).forEach((b) => {
          const p = this.pair(a, b);
          this.undismiss(a, b);
          this.s.dismissed.push(p);
          this.s.conflicts = this.s.conflicts.filter((c) => c[0] !== p[0] || c[1] !== p[1]);
        }));
        this.s.dismissed.sort(asc((p) => p));
        before = {};
        extra.pairs = ids;
      } else {
        let winner, losers;
        if (action === "keep") { winner = mems.find((m) => m.id === keep); losers = mems.filter((m) => m.id !== keep); }
        else {
          const newest = [...mems].sort(desc((m) => [m.updated, m.id]))[0];
          winner = this.make({ type: newest.type, content, source, confidence: Math.max(...mems.map((m) => m.confidence)), tags: byId(uniq(mems.flatMap((m) => m.tags))), project: newest.project }, now);
          losers = mems; created = [winner.id];
        }
        const keys = uniq(mems.map((m) => m.key).filter(Boolean));
        if (!winner.key && keys.length === 1) { winner.key = keys[0]; extra.took_key = winner.id; }
        this.replace(losers, winner, now);
        for (const m of [...losers, winner]) this.index.upsert(m);
        this.dropConflicts(winner.id);
        for (const other of this.detect(winner, ids)) this.addConflict(winner.id, other, now);
        Object.assign(result, { id: winner.id, superseded: losers.map((m) => m.id) });
      }
      result.operation = this.record(action, OWNER, { before, created, ...extra });
      this.commit();
      return result;
    });
  }
  undismiss(a, b) { this.s.dismissed = this.s.dismissed.filter((p) => !same(p, this.pair(a, b))); }

  blocked(e) {
    for (const [id, was] of Object.entries(e.after || {})) {
      const m = this.find_(id);
      if (!m) return "part of it was deleted";
      if (Object.entries(was).some(([f, v]) => !same(m[f], v))) return "changed again since";
    }
    return (e.pairs || []).some((i) => !this.find_(i)) ? "part of it was deleted" : null;
  }
  undo({ operation }) {
    return this.change((now) => {
      const log = this.s.audit, e = log.find((x) => x.op === operation && this.rules.raw.undoable.includes(x.action));
      if (!e) throw new StoreError(`operation ${operation} not found`);
      if (log.some((x) => x.undoes === operation)) throw new StoreError("already undone");
      const why = this.blocked(e);
      if (why) throw new StoreError(`cannot undo: ${why}`);
      const touched = [], pairs = e.pairs || [];
      for (const [id, was] of Object.entries(e.before || {})) {
        const m = Object.assign(this.get(id), copy(was));
        if (e.took_key === id) m.key = null;
        touched.push(m);
      }
      for (const id of e.created || []) touched.push(Object.assign(this.get(id), { status: "retracted", updated: now }));
      touched.forEach((m) => this.write(m));
      pairs.forEach((a, i) => pairs.slice(i + 1).forEach((b) => this.undismiss(a, b)));
      this.audit("undo", touched.length ? touched.map((m) => m.id) : pairs, OWNER, { undoes: operation });
      this.commit();
      for (const m of touched) { this.index.upsert(m); this.dropConflicts(m.id); }
      for (const id of [...touched.filter((m) => m.status === "active" && !m.quarantined).map((m) => m.id), ...pairs])
        for (const other of this.detect(this.get(id))) this.addConflict(id, other, now);
      return { status: "undone", operation, action: e.action, ids: e.ids };
    });
  }

  // ---- reading ---------------------------------------------------------------------------------------
  item(m, score = null, live = true) {
    const out = { id: m.id, citation: `[mem:${m.id}]`, type: m.type, content: m.content, status: m.status, confidence: m.confidence, project: m.project, tags: m.tags,
      source: { origin: m.source, file: this.commitOf(m.id) && `memories/${m.id}.md`, commit: this.commitOf(m.id), created: m.created, updated: m.updated, written_by: this.writers()[m.id] ?? null } };
    if (m.key) out.key = m.key;
    if (m.rationale) out.rationale = m.rationale;
    if (m.superseded_by) out.superseded_by = m.superseded_by;
    if (m.quarantined) Object.assign(out, { quarantined: true, quarantine_reason: m.quarantine_reason });
    if (score !== null) out.score = round(score, 4);
    const conflicts = live ? this.conflictsFor(m.id) : [];
    if (conflicts.length) out.conflicts_with = conflicts;
    return out;
  }

  // Two current memories that disagree: the one updated later goes first
  newerFirst(items) {
    const at = new Map(items.map((t) => [t.m.id, t])), out = [], placed = new Set();
    const put = (t) => { out.push(t); placed.add(t.m.id); };
    for (const t of items) {
      if (placed.has(t.m.id)) continue;
      const rivals = this.conflictsFor(t.m.id).filter((c) => at.has(c) && !placed.has(c)).map((c) => at.get(c));
      for (const r of rivals.sort(desc((x) => [x.updated]))) if (r.updated > t.updated) put(r);
      put(t);
    }
    return out;
  }

  scores(index, query) {
    if (!strip(query)) return new Map([...index.rows.keys()].map((id) => [id, 0]));
    return fuse(index.signals(query), this.ranking, this.rules.raw.rrf_k);
  }

  recall(query, { k = 5, type, project, replaced = false, held = false, as_of, allow } = {}) {
    if (as_of) return this.recallAt(query, { k, type, project, replaced, as_of, allow });
    const best = new Map(), via = new Map();
    for (const [id, score] of this.scores(this.index, query)) {
      let m = this.get(id);
      if (m.status !== "active" && !replaced) {
        const head = this.head(id);
        if (head.id === id || head.status !== "active") continue;
        if (!via.has(head.id)) via.set(head.id, id);
        m = head;
      }
      if ((m.quarantined && !held) || m.status === "retracted") continue;
      if (allow && !(allow(m) && allow(this.head(m.id)))) continue;
      if ((type && m.type !== type) || (project && m.project !== project)) continue;
      if (!best.has(m.id) || score > best.get(m.id).score) best.set(m.id, { score, updated: m.updated, m });
    }
    const items = this.newerFirst([...best.values()].sort(desc((t) => [round(t.score, 6), t.updated])));
    const results = items.slice(0, k).map((t) => this.item(t.m, t.score));
    for (const r of results) if (via.has(r.id) && via.get(r.id) !== r.id) r.matched_earlier_version = via.get(r.id);
    return { query, results };
  }

  recallAt(query, { k, type, project, replaced, as_of, allow }) {
    const moment = as_of.length === 10 ? `${as_of}T23:59:59+00:00` : as_of, limit = Date.parse(moment);
    if (Number.isNaN(limit)) throw new StoreError(`as_of must be YYYY-MM-DD or an ISO timestamp, got '${as_of}'`);
    const second = (iso) => Math.floor(Date.parse(iso) / 1000);
    const rev = this.s.commits.findLastIndex((c) => second(c.date) <= Math.floor(limit / 1000));
    const out = { query, as_of: moment, snapshot_commit: rev < 0 ? null : this.s.commits[rev].commit };
    if (rev < 0) return { ...out, results: [], message: "the store has no history at or before that moment" };
    const then = new Map(), index = new Index(this.rules);
    for (const id of byId(Object.keys(this.s.past))) {
      const row = this.s.past[id].findLast(([n]) => n <= rev);
      if (row?.[1]) { const m = full(row[1]); then.set(id, m); index.upsert(m); }
    }
    const results = [];
    for (const [id, score] of [...this.scores(index, query)].sort((a, b) => b[1] - a[1])) {
      const m = then.get(id), current = this.find_(id);
      if (m.quarantined || m.status === "retracted" || (m.status !== "active" && !replaced)) continue;
      if ((type && m.type !== type) || (project && m.project !== project)) continue;
      if (allow && !(allow(m) && (!current || allow(this.head(id))))) continue;
      const item = this.item(m, score, false);
      item.source.commit = out.snapshot_commit;
      if (!current || current.status !== "active") item.changed_since = true;
      results.push(item);
    }
    return { ...out, results: results.slice(0, k) };
  }

  history(id, held = true) {
    const versions = this.chain(id).filter((v) => held || !v.quarantined);
    if (!versions.length) throw new StoreError(`memory ${id} not found`);
    return { current: versions.find((v) => v.status === "active" && !v.quarantined)?.id ?? null, versions: versions.map((v) => ({ ...this.item(v), created: v.created })) };
  }

  groups() {
    const links = new Map(), found = {}, mems = {};
    for (const [a, b, when] of this.s.conflicts) {
      const [ma, mb] = [this.find_(a), this.find_(b)];
      if (!ma || !mb || ma.status !== "active" || mb.status !== "active") continue;
      mems[a] = ma; mems[b] = mb;
      for (const [x, y] of [[a, b], [b, a]]) {
        links.set(x, (links.get(x) || new Set()).add(y));
        if (when > (found[x] || "")) found[x] = when;
      }
    }
    const out = [], seen = new Set();
    for (const start of [...links.keys()].sort(desc((i) => [mems[i].updated]))) {
      if (seen.has(start)) continue;
      const member = new Set(), todo = [start];
      while (todo.length) { const cur = todo.pop(); if (!member.has(cur)) { member.add(cur); seen.add(cur); todo.push(...links.get(cur)); } }
      const list = [...member].map((i) => mems[i]).sort(desc((m) => [m.updated, m.id]));
      const [keep, because] = suggestion(list);
      out.push({ ids: list.map((m) => m.id), detected: byId([...member].map((i) => found[i])).pop(), memories: list.map((m) => this.item(m)),
        differences: this.rules.differences(list[list.length - 1].content, list[0].content), suggested: keep ? keep.id : null, because });
    }
    return out;
  }
  conflicts() {
    const out = [];
    for (const [a, b, detected] of this.s.conflicts) {
      const [ma, mb] = [this.find_(a), this.find_(b)];
      if (!ma || !mb || ma.status !== "active" || mb.status !== "active") continue;
      const [newer, older] = ma.updated >= mb.updated ? [ma, mb] : [mb, ma];
      out.push({ detected, newer: this.item(newer), older: this.item(older), suggestion: `if ${older.id} is stale: correct('${older.id}', ...) or forget('${older.id}')` });
    }
    return out;
  }
  heldBack() {
    return this.all().filter((m) => m.quarantined && m.status === "active")
      .map((m) => ({ ...this.item(m), replaces: this.replacedBy(m).map((o) => this.item(o)) }))
      .sort(desc((i) => [i.source.updated]));
  }

  // ---- what each client may see ----------------------------------------------------------------------
  view(client) { return new View(this, client, this.s.access[client]); }
  clients() {
    const skip = new Set(this.rules.raw.not_clients);
    return byId(uniq([...Object.keys(this.s.access), ...Object.values(this.writers()).filter((w) => !skip.has(w)), ...this.s.reads.map((r) => r.client)]));
  }
  setAccess({ client, entry = null }) {
    return this.change(() => {
      if (entry === null) {
        if (!this.s.access[client]) throw new StoreError(`${client} has no limits set`);
        delete this.s.access[client];
        this.audit("access", [], OWNER, { client, removed: true });
        this.commit();
        return { status: "removed" };
      }
      const view = new View(this, client, entry);
      this.s.access[client] = view.public();
      this.audit("access", [], OWNER, { client });
      this.commit();
      return view.public();
    });
  }

  // ---- who was given what, as in notices.py. No agent asks anything here, so nothing gets delivered ----
  change_(view, row, seqs) {
    const gone = { change: "withdrawn", id: row.id, read: row.last }, old = this.find_(row.id);
    if (!old) return gone;
    let now = this.head(old.id);
    if (old.status === "retracted") {
      const back = old.supersedes.map((i) => this.find_(i)).filter((m) => m?.status === "active");
      if (back.length !== 1) return gone;
      now = back[0];
    }
    if (now.status !== "active" || now.quarantined || view.refusal(now)) return gone;
    if (now.id === old.id || (seqs.get(now.id) || 0) > row.seq) return null;
    const out = { ...gone, change: "corrected", now: view.item(this.item(now)) };
    if (!view.refusal(old)) out.was = view.redact(old.content)[0];
    return out;
  }
  notices(name) {
    const view = this.view(name), rows = this.s.reads.filter((r) => r.client === name), seqs = new Map(rows.map((r) => [r.id, r.seq]));
    return rows.toReversed().map((r) => [r, this.change_(view, r, r.told ? new Map() : seqs)]).filter(([, c]) => c)
      .map(([r, c]) => ({ ...c, told: r.told, text: this.find_(r.id)?.content ?? null }));
  }
  waiting(ids) {
    const names = byId(uniq(this.s.reads.filter((r) => ids.includes(r.id) && !r.told).map((r) => r.client)));
    return names.filter((n) => this.notices(n).some((c) => !c.told && ids.includes(c.id)));
  }
  readers(ids) {
    const late = this.waiting(ids);
    return Object.fromEntries(this.s.reads.filter((r) => ids.includes(r.id)).map((r) => [r.client, { id: r.id, last: r.last, times: r.times, told: r.told, waiting: late.includes(r.client) }]));
  }
  told(res) {
    const old = res.superseded || res.supersedes || res.ids || [];
    return { ...res, tells: this.waiting([old].flat()) };
  }

  // ---- why recall answered what it did ------------------------------------------------------------
  explain(query, allow) {
    const ranking = this.ranking, sig = this.index.signals(query), fused = fuse(sig, ranking, this.rules.raw.rrf_k);
    const order = strip(query) ? this.recall(query, { allow }).results.map((r) => r.id) : [];
    const rank = new Map(sig.keyword.map(([id], n) => [id, n + 1])), sims = new Map(sig.vector);
    const asked = uniq(words(query.toLowerCase())).filter((w) => !this.rules.stopwords.has(w));
    const hits = new Map(asked.map((w) => [w, new Set(this.index.words(w).map(([id]) => id))]));
    const near = sig.vector.slice(0, 8).filter(([, s]) => s > 0).map(([id]) => id);
    const rows = uniq([...order, ...fused.keys(), ...sig.keyword.slice(0, 12).map(([id]) => id), ...near]).map((id) => {
      const m = this.get(id), head = this.head(id), similarity = sims.get(id) || 0, coverage = sig.coverage.get(id) || 0;
      const by_meaning = similarity >= ranking.min_similarity, by_words = coverage >= ranking.min_coverage;
      const outcome = allow && !(allow(m) && allow(head)) ? "withheld" : m.quarantined ? "quarantined" : order.includes(id) ? "returned"
        : !(by_meaning || by_words) ? "weak" : m.status === "retracted" ? "undone" : m.status !== "active" ? "replaced" : "past-limit";
      return { id, content: m.content, project: m.project, status: m.status, outcome, position: order.includes(id) ? order.indexOf(id) + 1 : null,
        led_to: head.id !== id && order.includes(head.id) ? head.id : null, similarity: round(similarity, 3), coverage: round(coverage, 3),
        keyword_rank: rank.get(id) ?? null, words: asked.filter((w) => hits.get(w).has(id)), by_meaning, by_words, score: round(fused.get(id) || 0, 4) };
    });
    return { query, words: asked, ranking, candidates: rows.sort(asc((r) => [r.position || 99, -r.score, -r.similarity])) };
  }

  addCheck({ query, expect = null }) {
    query = strip(query);
    if (!query || size(query) > 300) throw new StoreError("a check needs a question of at most 300 characters");
    const why = this.rules.screen(query);
    if (why) throw new StoreError(`the question was not saved: it looks like ${why}`);
    if (expect !== null) this.get(expect);
    if (this.s.checks.some((c) => c.query.toLowerCase() === query.toLowerCase())) throw new StoreError("there is already a check with this question");
    return this.change((now) => {
      const row = { id: `chk_${this.hex(4)}`, query, expect, created: now };
      this.s.checks.push(row);
      this.s.checks.sort(asc((c) => [c.created, c.query]));
      this.audit("check", [row.id], OWNER);
      this.commit();
      return row;
    });
  }
  removeCheck({ id }) {
    if (!this.s.checks.some((c) => c.id === id)) throw new StoreError(`check '${id}' not found`);
    return this.change(() => {
      this.s.checks = this.s.checks.filter((c) => c.id !== id);
      this.audit("check-removed", [id], OWNER);
      this.commit();
      return { status: "removed" };
    });
  }

  bench() {
    const follow = (id) => { try { return this.head(id).id; } catch { return id; } };
    const heads = new Map(this.all().map((m) => [m.id, this.get(follow(m.id))]));
    return this.s.checks.map((c) => ({ c, sig: this.index.signals(c.query), want: c.expect ? follow(c.expect) : null, heads }));
  }
  grade({ sig, want, heads }, ranking) {
    const best = new Map();
    for (const [id, raw] of fuse(sig, ranking, this.rules.raw.rrf_k)) {
      const m = heads.get(id), score = round(raw, 6);
      if (m && m.status === "active" && !m.quarantined && score > (best.get(m.id)?.score ?? 0)) best.set(m.id, { score, updated: m.updated, m });
    }
    const got = this.newerFirst([...best.values()].sort(desc((t) => [t.score, t.updated]))).map((t) => t.m.id);
    const top = got[0] ?? null;
    return want === null ? { ok: !got.length, rank: null, top } : { ok: top === want, rank: got.includes(want) ? got.indexOf(want) + 1 : null, top };
  }
  report(proposed, bench = this.bench()) {
    const now = this.ranking, text = (row, f) => { const m = row[f] && this.find_(row[f]); if (m) row[`${f}_text`] = m.content; };
    const checks = bench.map((b) => {
      const row = { ...b.c, expect: b.want, ...this.grade(b, now) };
      if (proposed) { const n = this.grade(b, proposed); Object.assign(row, { new_ok: n.ok, new_rank: n.rank, new_top: n.top }); }
      ["expect", "top", "new_top"].forEach((f) => text(row, f));
      return row;
    });
    const out = { ranking: now, default: { ...this.rules.raw.ranking }, embedder: this.rules.raw.embedder.name, total: checks.length, passed: checks.filter((r) => r.ok).length, checks };
    return proposed ? { ...out, proposed, new_passed: checks.filter((r) => r.new_ok).length } : out;
  }
  suggest() {
    const bench = this.bench(), base = this.rules.raw.ranking;
    if (bench.length < 4) throw new StoreError("a suggestion needs at least 4 checks");
    const steps = (first, rest) => uniq([first, ...rest]).sort((a, b) => a - b), range = (from, to, by) => Array.from({ length: to - from }, (_, i) => (from + i) / by);
    const grid = [];
    for (const s of steps(base.min_similarity, range(3, 13, 20))) for (const c of steps(base.min_coverage, range(2, 9, 10))) for (const w of steps(base.vector_weight, [0.5, 1, 1.5, 2, 3]))
      grid.push({ min_similarity: round(s, 2), min_coverage: round(c, 2), vector_weight: w });
    const distance = (r) => Math.abs(r.min_similarity - base.min_similarity) + Math.abs(r.min_coverage - base.min_coverage) + Math.abs(r.vector_weight - base.vector_weight) / 5;
    grid.sort((a, b) => distance(a) - distance(b));
    const table = grid.map((r) => bench.map((b) => +this.grade(b, r).ok)), totals = table.map((row) => row.reduce((a, b) => a + b, 0));
    const first = (list) => list.indexOf(Math.max(...list)), best = grid[first(totals)];
    const held_out = bench.reduce((n, _, i) => n + table[first(totals.map((t, g) => t - table[g][i]))][i], 0);
    return { suggested: best, held_out, tried: grid.length, ...this.report(best, bench) };
  }
  setTuning({ ranking = null }) {
    if (ranking) for (const [f, [low, high]] of Object.entries(LIMITS))
      if (!(typeof ranking[f] === "number" && ranking[f] >= low && ranking[f] <= high)) throw new StoreError(`${f} must be between ${low} and ${high}`);
    return this.change(() => {
      this.s.tuning = ranking && { ...ranking };
      this.audit("tuning", [], OWNER, { settings: this.s.tuning });
      this.commit();
      return this.ranking;
    });
  }

  // ---- forgetting: this browser's copy only ---------------------------------------------------------
  // A keyed digest, so the same text is recognised without being kept. The key is made in this browser
  // and stays in it. It is no signature and proves nothing to anyone.
  digest(text) {
    this.s.key ??= this.hex(16);
    return hash64(new TextEncoder().encode(`${this.s.key}|${normalize(text)}`)).map((x) => x.toString(16).padStart(8, "0")).join("");
  }
  mentions(victims) {
    const ids = victims.map((m) => m.id), texts = victims.map((m) => m.content), out = [];
    const look = (where, ref, text, shares) => shares && out.push({ where, ref, text, shares });
    for (const m of this.all()) if (!ids.includes(m.id)) look("memory", m.id, m.content, this.rules.overlap(texts, m.content));
    for (const [slug, p] of Object.entries(this.s.projects)) for (const line of p.lines) look("project", slug, line.replace(/^[- ]+|[- ]+$/g, ""), this.rules.overlap(texts, line));
    for (const c of this.s.checks) look("check", c.id, c.query, ids.includes(c.expect) ? "expects this memory" : this.rules.overlap(texts, c.query));
    return out;
  }
  backups(ids) {
    return Object.entries(this.s.backups).sort(desc((b) => [b[0]])).map(([name, b]) => ({ name, created: b.created, ids: byId(b.ids.filter((i) => ids.includes(i))), sample: true })).filter((b) => b.ids.length);
  }
  // A correction that is still held back never became a version: throwing it out leaves the memory it wanted to replace
  family(id) {
    const m = this.get(id);
    return m.quarantined && m.pending_supersedes.length ? [m] : this.chain(id);
  }
  plan(id) {
    const victims = this.family(id);
    return { id, demo: true, versions: victims.map((m) => ({ id: m.id, content: m.content, status: m.status, created: m.created })), mentions: this.mentions(victims), backups: this.backups(victims.map((m) => m.id)), readers: byId(uniq(this.s.reads.filter((r) => victims.some((m) => m.id === r.id)).map((r) => r.client))) };
  }
  forget({ id }) {
    const victims = this.family(id);
    const ids = victims.map((m) => m.id), texts = victims.map((m) => m.content), sample = ids.some((i) => this.commitOf(i));
    const receipt = this.change((now) => {
      const mentions = this.mentions(victims).filter((m) => m.where !== "check"), digests = victims.map((m) => this.digest(m.content));
      victims.forEach((m, i) => this.s.buried.push({ id: m.id, digest: digests[i], ts: now }));
      this.s.checks = this.s.checks.filter((c) => !ids.includes(c.expect) && !this.rules.overlap(texts, c.query));
      this.s.dismissed = this.s.dismissed.filter((p) => !p.some((i) => ids.includes(i)));
      for (const i of ids) { delete this.s.memories[i]; delete this.s.past[i]; this.dropConflicts(i); }
      this.index.delete(ids);
      const row = { receipt: `fr_${this.hex(5)}`, ts: now, actor: OWNER, ids, demo: "browser", sample, mentions: mentions.map(({ where, ref }) => ({ where, ref })) };
      this.s.receipts.push(row);
      this.audit("forget", ids, OWNER, { cascade: true, receipt: row.receipt });
      this.commit();
      return row;
    });
    this.save();
    receipt.layers = this.look(ids, texts);
    receipt.ok = receipt.layers.every((l) => l.ok);
    return { status: receipt.ok ? "forgotten" : "incomplete", ids, receipt: receipt.receipt, demo: true };
  }
  // Look for it again in everything this page holds. With the text, right after the deletion, the raw
  // copy in the browser's storage is read as well.
  look(ids, texts = []) {
    const gone = new Set(ids), marks = new Set(this.s.buried.filter((r) => gone.has(r.id) && r.digest).map((r) => r.digest)), out = [];
    const layer = (name, looked_at, unit, found) => out.push({ name, looked_at, unit, found: byId(uniq(found)), ok: !found.length });
    const bad = (m) => gone.has(m.id) || marks.has(this.digest(m.content));
    layer("Memories on this page", Object.keys(this.s.memories).length, "memories", this.all().filter(bad).map((m) => m.id));
    const past = Object.entries(this.s.past).flatMap(([id, rows]) => rows.filter((r) => r[1]).map((r) => ({ ...r[1], id })));
    layer("Earlier versions on this page", past.length, "versions", past.filter(bad).map((m) => m.id));
    layer("Search index on this page", this.index.rows.size, "rows", [...this.index.rows.keys()].filter((i) => gone.has(i)));
    const raw = this.saved();
    if (raw !== null) layer("Copy saved in this browser", size(raw), "characters", texts.filter((t) => raw.includes(JSON.stringify(t).slice(1, -1))).map(() => "text")
      .concat(ids.filter((i) => raw.includes(`"${i}":{"id"`))));
    return out;
  }
  receiptOf(id) {
    const r = this.s.receipts.find((x) => x.receipt === id);
    if (!r) throw new StoreError(`receipt '${id}' not found`);
    const layers = r.demo === "browser" ? this.look(r.ids) : r.layers, backups = this.backups(r.ids);
    return { receipt: id, ts: r.ts, ids: r.ids, readers: this.readers(r.ids), demo: r.demo || "sample", sample: r.sample ?? true, layers, backups, ok: layers.every((l) => l.ok) };
  }

  // ---- the rest of the page ------------------------------------------------------------------------
  resume(slug) {
    const { data: p, commit } = this.s.projects[slug], today = localDay(this.now()), open = (list, flag) => list.filter((x) => !x[flag]);
    const current = (type) => this.find({ type, project: slug, held: false }).slice(0, 5).map((m) => this.item(m));
    return copy({ project: p.name, slug, status: p.status, summary: p.summary || "", last_update: p.updated,
      days_since_update: Math.round((Date.parse(today) - Date.parse(localDay(p.updated))) / 864e5), last_status_note: p.status_log[p.status_log.length - 1] || null,
      open_blockers: open(p.blockers, "resolved"), next_steps: open(p.next_steps, "done"),
      followups: open(p.followups, "done").sort(asc((f) => [f.due])).map((f) => ({ ...f, overdue: f.due < today })),
      recent_decisions: current("decision"), context: current("project"), source: { file: `projects/${slug}.md`, commit } });
  }
  operations(limit) {
    const undone = new Set(this.s.audit.filter((e) => e.action === "undo").map((e) => e.undoes));
    return this.s.audit.slice(-limit).reverse().map((e) => {
      const row = {};
      for (const f of ["ts", "action", "ids", "actor", "op", "client", "receipt", "undoes"]) if (e[f] !== undefined && e[f] !== null) row[f] = e[f];
      if (row.op && !this.rules.raw.undoable.includes(e.action)) delete row.op;
      else if (row.op) {
        const blocked = undone.has(e.op) ? "already undone" : this.blocked(e);
        row.undoable = !blocked;
        if (blocked) row.blocked = blocked;
      }
      return row;
    });
  }
  overview() {
    const mems = this.all(), by_type = {}, dates = this.s.commits.map((c) => c.date.slice(0, 10)).sort();
    for (const m of mems) if (m.status === "active") by_type[m.type] = (by_type[m.type] || 0) + 1;
    return {
      stats: { active: mems.filter((m) => m.status === "active").length, superseded: mems.filter((m) => m.status === "superseded").length,
        quarantined: mems.filter((m) => m.quarantined && m.status === "active").length, by_type, embedder: this.rules.raw.embedder.name },
      history: { first: dates[0] ?? null, last: dates[dates.length - 1] ?? null }, demo: true, read_only: false,
      waiting: this.groups().length + this.heldBack().length, projects: byId(Object.keys(this.s.projects)).map((slug) => ({ slug, name: this.s.projects[slug].data.name })),
      clients: this.clients(), types: this.rules.raw.types,
    };
  }
  timeline() {
    const kinds = { remember: "added", correct: "changed", keep: "changed", merge: "changed", forget: "forgotten" }, days = {};
    for (const e of this.s.audit) if (kinds[e.action]) { const d = (days[e.ts.slice(0, 10)] ??= {}); d[kinds[e.action]] = (d[kinds[e.action]] || 0) + 1; }
    return Object.keys(days).sort().map((day) => ({ day, ...days[day] }));
  }
  memories(q) {
    const text = strip(q.get("q") || ""), as_of = q.get("as_of") || undefined, status = q.get("status") ?? "active", view = q.get("client") ? this.view(q.get("client")) : null;
    const narrow = { type: q.get("type") || undefined, project: q.get("project") || undefined }, everything = status !== "active";
    let items, meta = {};
    if (text || as_of) {
      const opts = { ...narrow, as_of, replaced: status === "all" };
      const res = view ? view.recall(text, { ...opts, k: 50 }) : this.recall(text, { ...opts, k: text ? 50 : 1000, held: everything });
      items = res.results;
      for (const f of ["as_of", "snapshot_commit", "message"]) if (f in res) meta[f] = res[f];
    } else {
      items = this.find({ ...narrow, status: everything ? null : "active", held: everything && !view }).filter((m) => m.status !== "retracted").map((m) => this.item(m));
      if (view) items = items.filter((i) => view.sees(i.id)).map((i) => view.item(i));
    }
    return { items: status === "quarantined" ? items.filter((i) => i.quarantined) : items, ...meta };
  }
  memory(id, client) {
    if (client) return this.view(client).history(id);
    const out = this.history(id), m = this.get(id), readers = this.readers(out.versions.map((v) => v.id));
    return { ...out, seen_by: this.clients().map((name) => { const v = this.view(name), withheld = v.refusal(m); return { client: name, withheld, masked: withheld ? [] : v.redact(m.content)[1], read: readers[name] ?? null }; }) };
  }
  access() {
    const wrote = Object.values(this.writers()), named = Object.fromEntries(Object.entries(this.s.projects).map(([s, p]) => [s, p.data.name]));
    const used = [...this.find().map((m) => m.project).filter(Boolean), ...Object.values(this.s.access).flatMap((v) => v.projects || [])];
    return { projects: byId(uniq([...Object.keys(named), ...used])).map((slug) => ({ slug, name: named[slug] || slug })), clients: this.clients().map((name) => {
      const v = this.view(name), rows = v.preview();
      return { ...v.public(), limited: name in this.s.access, sees: rows.filter((r) => !r.withheld).length, of: rows.length, wrote: wrote.filter((w) => w === name).length, notices: this.notices(name) };
    }), tags: byId(uniq(this.find().flatMap((m) => m.tags))) };
  }
  health() {
    const ids = new Set(Object.keys(this.s.memories)), rows = this.index.rows, links = this.all().flatMap((m) => [...m.supersedes, m.superseded_by].filter((r) => r && !ids.has(r)).map((r) => `${m.id}->${r}`));
    const found = { missing_from_index: [...ids].filter((i) => !rows.has(i)), orphan_index_rows: [...rows.keys()].filter((i) => !ids.has(i)), dangling_links: links };
    return { ok: Object.values(found).every((l) => !l.length), ...found,
      labels: { missing_from_index: "Memories missing from the search index", orphan_index_rows: "Search rows without a memory", dangling_links: "Links to nothing" } };
  }

  // ---- routes, as in ui.py ----------------------------------------------------------------------------
  get_(path) {
    const [route, query] = path.split("?"), q = new URLSearchParams(query), [name, id, more] = route.split("/").map(decodeURIComponent);
    const client = q.get("client");
    switch (more ? `${name}/*/${more}` : id && name !== "checks" ? `${name}/*` : route) {
      case "overview": return this.overview();
      case "timeline": return this.timeline();
      case "memories": return this.memories(q);
      case "memory/*": return this.memory(id, client);
      case "memory/*/plan": return this.plan(id);
      case "review": return { groups: this.groups(), conflicts: this.conflicts(), quarantined: this.heldBack() };
      case "projects": return byId(Object.keys(this.s.projects)).map((slug) => this.resume(slug));
      case "operations": return this.operations(200);
      case "access": return this.access();
      case "explain": { const v = client && this.view(client); return this.explain([...(q.get("q") || "")].slice(0, 300).join(""), v ? (m) => !v.refusal(m) : undefined); }
      case "checks": {
        const given = Object.keys(LIMITS).map((f) => [f, q.get(f)]);
        return given.some(([, v]) => v) ? this.report(Object.fromEntries(given.map(([f, v]) => [f, +v]))) : this.report();
      }
      case "checks/suggest": return this.suggest();
      case "receipts": return copy(this.s.receipts).sort(desc((r) => [r.ts])).map((r) => ({ ...r, demo: r.demo || "sample" }));
      case "receipts/*": return this.receiptOf(id);
      case "backups": {
        const gone = this.s.buried.map((r) => r.id);
        return Object.entries(this.s.backups).sort(desc((b) => [b[0]])).map(([n, b]) => ({ name: n, created: b.created, memories: b.ids.length, forgotten: byId(b.ids.filter((i) => gone.includes(i))), found: true, sample: true }));
      }
      case "health": return this.health();
      default: throw new StoreError(`${path} not found`);
    }
  }
  post(path, body) {
    const work = { remember: "remember", correct: "correct", resolve: "resolve", approve: "approve", forget: "forget", undo: "undo",
      "access/save": "setAccess", "checks/add": "addCheck", "checks/remove": "removeCheck", tuning: "setTuning" }[path];
    if (path === "access/preview") return new View(this, body.client, body.entry).preview();
    if (!work) throw new StoreError(`${path} not found`);
    const out = this[work](body);
    return ["correct", "resolve", "approve", "forget", "undo"].includes(work) ? this.told(out) : out;
  }
}

function suggestion(list) {
  const newest = list[0], surer = list.slice(1).reduce((a, b) => (b.confidence > a.confidence ? b : a));
  const g = (x) => String(Number(x.toPrecision(6)));
  if (surer.confidence >= newest.confidence + 0.15) return [null, `The older one was saved with more confidence (${g(surer.confidence)} against ${g(newest.confidence)})`];
  const days = Math.floor((Date.parse(newest.updated) - Date.parse(list[1].updated)) / 864e5);
  return [newest, days ? `Newer by ${days} day${days === 1 ? "" : "s"}` : "Saved last"];
}

const words_ = (term) => strip(term).split(compile({ source: "\\s+" })).map((w) => w.replace(/[\\^$.*+?()[\]{}|/]/g, "\\$&"));

// One client's part of the store, as in access.py
class View {
  constructor(store, client, entry = {}) {
    const names = (f) => (entry[f] ? uniq(entry[f].map(strip).filter(Boolean)) : null);
    Object.assign(this, { store, client, projects: names("projects"), unfiled: entry.unfiled ?? true, types: names("types"),
      hide_tags: names("hide_tags") || [], mask: names("mask") || [], terms: names("terms") || [] });
    this.hidden = this.terms.map((t) => compile({ source: `(?<!\\w)${words_(t).join("\\s+")}(?!\\w)`, flags: "i" }));
  }
  public() { const { client, projects, unfiled, types, hide_tags, mask, terms } = this; return { client, projects, unfiled, types, hide_tags, mask, terms }; }
  refusal(m) {
    if (m.project === null ? !this.unfiled : this.projects && !this.projects.includes(m.project)) return m.project ? `project ${m.project}` : "no project";
    if (this.types && !this.types.includes(m.type)) return `type ${m.type}`;
    const tags = m.tags.map((t) => t.toLowerCase()), hidden = this.hide_tags.find((t) => tags.includes(t.toLowerCase()));
    return hidden ? `tag ${hidden}` : null;
  }
  sees(id) { const m = this.store.find_(id); return Boolean(m) && !this.refusal(m); }
  redact(text) {
    const kinds = new Set(), given = text, put = (pattern, kind) => { text = text.replace(pattern, () => { kinds.add(kind); return `[${kind}]`; }); };
    text = visible(text);
    for (const [kind, pattern] of this.store.rules.masks) if (this.mask.includes(kind)) put(pattern, kind);
    for (const pattern of this.hidden) put(pattern, "hidden");
    return [kinds.size ? text : given, [...kinds]];
  }
  tree(value, key = "") {
    if (Array.isArray(value)) return value.map((v) => this.tree(v, key));
    if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, this.tree(v, k)]));
    return typeof value === "string" && this.store.rules.textKeys.has(key) ? this.redact(value)[0] : value;
  }
  item(item) {
    item = { ...item };
    if (item.conflicts_with) {
      item.conflicts_with = item.conflicts_with.filter((i) => this.sees(i));
      if (!item.conflicts_with.length) delete item.conflicts_with;
    }
    for (const ref of ["matched_earlier_version", "superseded_by"]) if (item[ref] && !this.sees(item[ref])) delete item[ref];
    if (!this.mask.length && !this.terms.length) return item;
    const kinds = uniq([item.content, item.rationale, item.source?.origin].flatMap((t) => this.redact(t || "")[1]));
    item = this.tree(item);
    if (kinds.length) item.masked = byId(kinds);
    return item;
  }
  // Words of the question that match only masked text would confirm a guess, so they are taken out
  recall(query, opts) {
    const allow = (m) => !this.refusal(m), stop = this.store.rules.stopwords;
    let res = this.store.recall(query, { ...opts, allow });
    if ((this.mask.length || this.terms.length) && strip(query)) {
      const wide = this.store.recall(query, { ...opts, k: 50, allow }).results, asked = new Map(words(fold(query)).filter((w) => !stop.has(w.toLowerCase())).map((w) => [stem(w), w]));
      const drop = new Set();
      for (const r of wide) {
        const text = [r.content, ...r.tags, r.project || ""].join(" \n"), shown = new Set(words(fold(this.redact(text)[0])).map(stem)), secret = new Set(words(fold(text)).map(stem).filter((w) => !shown.has(w)));
        for (const [s, w] of asked) if (secret.has(s)) drop.add(w);
      }
      if (drop.size) {
        const rest = words(fold(query)).filter((w) => !drop.has(w)).join(" ");
        if (words(rest).some((w) => !stop.has(w.toLowerCase()))) res = this.store.recall(rest, { ...opts, allow });
        else res = { ...res, results: [] };
      }
    }
    return { ...res, query, results: res.results.map((r) => this.item(r)) };
  }
  history(id) {
    const m = this.store.find_(id);
    if (!m || this.refusal(m) || this.refusal(this.store.head(id))) throw new StoreError(`memory ${id} not found`);
    const h = this.store.history(id, false);
    return { ...h, versions: h.versions.filter((v) => this.sees(v.id)).map((v) => this.item(v)) };
  }
  preview() {
    return this.store.find({ held: false }).map((m) => {
      const withheld = this.refusal(m), [content, a] = this.redact(m.content), [origin, b] = this.redact(m.source);
      return { id: m.id, project: m.project, tags: m.tags, type: m.type, content: withheld ? m.content : content, origin: withheld ? m.source : origin, withheld, masked: withheld ? [] : byId(uniq([...a, ...b])) };
    });
  }
}
