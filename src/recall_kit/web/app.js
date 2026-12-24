// One hash per state: #/memory/mem_x?q=...&as=2026-10-25&by=codex
// Stored text only ever reaches the page as text nodes.

const $ = (id) => document.getElementById(id);
const main = $("main"), leaf = $("leaf"), book = document.querySelector(".book");
const TOKEN = document.querySelector("meta[name=recall-token]").content;
let info = null;

// ---- small tools -----------------------------------------------------------------
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked" || k === "disabled" || k === "hidden") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
  return el;
}
function svg(tag, attrs, ...kids) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  el.append(...kids);
  return el;
}
async function api(path, body) {
  const res = await fetch(`/api/${path}`, body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Recall-Token": TOKEN },
    body: JSON.stringify(body),
  }).catch(() => { throw new Error("recall-kit is not running. Start `rk ui` again."); });
  const data = await res.json().catch(() => ({ error: `The server answered ${res.status}` }));
  if (!res.ok) throw new Error(sentence(data.error));
  return data;
}
const sentence = (s) => s.charAt(0).toUpperCase() + s.slice(1);
const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const date = (iso) => `${+iso.slice(8, 10)} ${MONTHS[+iso.slice(5, 7) - 1].slice(0, 3)} ${iso.slice(0, 4)}`;
const time = (iso) => `${date(iso)}, ${iso.slice(11, 16)} UTC`;
const projectName = (slug) => (info.projects.find((p) => p.slug === slug) || { name: slug }).name;
const byName = (who) => (who === "you" || who === "cli" || who === "local" ? "You" : who);

const maskNames = (kinds) => kinds.map((k) => ({ email: "e-mail", amount: "amounts", link: "links", hidden: "chosen words" })[k] || k).join(", ");
const reason = (code) => sentence((code || "held back").replaceAll("-", " "));

// ---- address -------------------------------------------------------------------------
function where() {
  const [path, query] = location.hash.replace(/^#\/?/, "").split("?");
  const [view, id, ...rest] = path.split("/").map(decodeURIComponent);
  return { view: view in VIEWS ? view : "memory", id: id || null, rest, q: new URLSearchParams(query || "") };
}
function address(view, id, params) {
  const q = new URLSearchParams();
  for (const [k, v] of params instanceof URLSearchParams ? params : Object.entries(params || {})) if (v) q.set(k, v);
  return `#/${view}${id ? `/${encodeURIComponent(id)}` : ""}${q.size ? `?${q}` : ""}`;
}
const go = (...a) => { location.hash = address(...a); };
function setParams(changes) {
  const at = where();
  for (const [k, v] of Object.entries(changes)) v ? at.q.set(k, v) : at.q.delete(k);
  history.replaceState(null, "", address(at.view, null, at.q));
  render();
}

// ---- words ------------------------------------------------------------------------------
// longest common run of words, so a corrected sentence shows only what changed
const CUT = /(\s+|[,;()]|\.(?=\s|$))/;
function diff(a, b) {
  const x = a.split(CUT).filter(Boolean), y = b.split(CUT).filter(Boolean);
  const t = Array.from({ length: x.length + 1 }, () => new Uint16Array(y.length + 1));
  for (let i = x.length - 1; i >= 0; i--)
    for (let j = y.length - 1; j >= 0; j--)
      t[i][j] = x[i] === y[j] ? t[i + 1][j + 1] + 1 : Math.max(t[i + 1][j], t[i][j + 1]);
  const out = [];
  const add = (kind, text) => {
    const last = out[out.length - 1];
    last && last[0] === kind ? (last[1] += text) : out.push([kind, text]);
  };
  let i = 0, j = 0;
  while (i < x.length || j < y.length) {
    if (i < x.length && j < y.length && x[i] === y[j]) { add("same", x[i]); i++; j++; }
    else if (j >= y.length || (i < x.length && t[i + 1][j] >= t[i][j + 1])) add("del", x[i++]);
    else add("ins", y[j++]);
  }
  return out;
}
function changed(before, after) {
  const d = diff(before, after);
  const kept = d.filter((p) => p[0] === "same").reduce((n, p) => n + p[1].length, 0);
  if (kept < after.length * 0.4) return [after]; // rewritten: a word diff would be noise
  // old words first, then the new ones, with the spaces between them kept
  const out = [];
  for (let i = 0; i < d.length; i++) {
    if (d[i][0] === "same") { out.push(d[i][1]); continue; }
    let gone = "", came = "";
    while (i < d.length && (d[i][0] !== "same" || !d[i][1].trim())) {
      if (d[i][0] !== "ins") gone += d[i][1];
      if (d[i][0] !== "del") came += d[i][1];
      i++;
    }
    i--;
    if (/^\s/.test(gone || came)) out.push(" ");
    if (gone.trim()) out.push(h("del", {}, gone.trim()), /^[.,;)]/.test(came) || !came.trim() ? "" : " ");
    if (came.trim()) out.push(h("ins", {}, came.trim()));
    if (/\s$/.test(came || gone)) out.push(" ");
  }
  return out;
}
const against = (text, other) =>
  diff(other, text).filter((p) => p[0] !== "del").map(([k, s]) => (k === "ins" && s.trim() ? h("mark", {}, s) : s));
function matched(text, words) {
  if (!words.length) return [text];
  const stem = (w) => w.toLowerCase().replace(/(ing|ed|es|s|e)$/, "");
  const stems = words.map(stem).filter((w) => w.length > 1);
  return text.split(/([\p{L}\p{N}]+)/u).map((p) =>
    stems.includes(stem(p)) ? h("mark", {}, p) : p);
}

// ---- shared pieces -----------------------------------------------------------------------
const button = (label, onclick, kind = "") => h("button", { type: "button", class: `btn ${kind}`, onclick }, label);
const link = (label, onclick) => h("button", { type: "button", class: "link", onclick }, label);
const field = (label, input) => {
  input.id = input.id || `f${Math.random().toString(36).slice(2, 8)}`;
  return h("div", { class: "field" }, h("label", { for: input.id }, label), input);
};
const select = (value, options, onchange) =>
  h("select", { onchange: (e) => onchange && onchange(e.target.value) },
    options.map(([v, label]) => { const o = h("option", { value: v }, label); o.selected = v === (value || ""); return o; }));
const tick = (label, checked, attrs = {}) =>
  h("label", { class: "check" }, h("input", { type: "checkbox", checked, ...attrs }), label);
const under = (...bits) => h("p", { class: "under" }, bits.filter(Boolean).map((b) => h("span", {}, b)));
const facts = (rows) => h("dl", {}, rows.filter((r) => r && r[1]).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
const failed = (e) => h("div", { class: "empty", role: "alert" }, h("p", {}, e.message), h("p", {}, link("Try again", () => render(true))));
const locked = () => info.read_only;
// the fallback embedder compares words and parts of words, which is not meaning
const closeness = () => (info.stats.embedder.startsWith("hashing") ? "Similarity" : "Meaning");

let noticeTimer;
function notice(text, action) {
  clearTimeout(noticeTimer);
  const hide = () => $("notice").replaceChildren();
  $("notice").replaceChildren(h("div", {}, text,
    action && link(action.label, async () => { hide(); try { await action.run(); } catch (e) { notice(e.message); } }),
    h("button", { type: "button", class: "link", onclick: hide, "aria-label": "Close message" }, "Close")));
  noticeTimer = setTimeout(hide, 20000);
}
const undoable = (operation, then) => operation && {
  label: "Undo",
  run: async () => { await api("undo", { operation }); notice("Undone"); await refresh(); if (then) location.hash = then; },
};
async function refresh() { info = await api("overview"); marks = null; await render(true); }

// run a change from a form in the leaf: one at a time, errors stay next to the button
function submit(buttonEl, errorEl, work) {
  return async (e) => {
    if (e) e.preventDefault();
    errorEl.textContent = "";
    buttonEl.disabled = true;
    try { await work(); } catch (err) { errorEl.textContent = err.message; } finally { buttonEl.disabled = false; }
  };
}
function form(label, fields, work, { kind = "", cancel } = {}) {
  const ok = h("button", { class: `btn ${kind}` }, label), err = h("p", { class: "error", role: "alert" });
  return h("form", { onsubmit: submit(ok, err, work) }, fields,
    h("div", { class: "actions" }, ok, cancel && button("Cancel", cancel, "plain")), err);
}

function showLeaf(asked, ...kids) {
  const at = where();
  leaf.className = asked ? "leaf asked" : "leaf";
  book.classList.toggle("has-leaf", asked);
  leaf.replaceChildren(h("a", { class: "back", href: address(at.view, null, at.q) }, "Back"), ...kids.flat(Infinity).filter(Boolean));
  leaf.scrollTop = 0;
}
function mark(id) {
  for (const a of main.querySelectorAll("a.open")) {
    const on = a.dataset.id === id;
    on ? a.setAttribute("aria-current", "true") : a.removeAttribute("aria-current");
    a.closest(".entry, .item").classList.toggle("on", on);
  }
}
const open = (view, id, ...kids) => h("a", { class: "open", "data-id": id, href: address(view, id, where().q) }, ...kids);

// ---- memory -----------------------------------------------------------------------------------
let marks = null, scrubTimer;
async function spine(at) {
  if (at.view !== "memory" || !info.history.first) return $("spine").replaceChildren();
  marks = marks || await api("timeline");
  const day = 864e5, first = Date.parse(info.history.first), last = Math.max(Date.parse(info.history.last), first + day);
  const days = Math.round((last - first) / day);
  const chosen = at.q.get("as");
  const value = chosen ? Math.round((Date.parse(chosen) - first) / day) : days;
  const old = $("spine").querySelector("input");
  if (old && document.activeElement === old) { // keep the handle while it is being moved
    label(value); return;
  }
  const y = (iso) => `${(1 - (Date.parse(iso) - first) / (last - first)) * 100}%`;
  const ticks = [];
  for (let d = new Date(first); d <= last; d = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1))) {
    const iso = d.toISOString().slice(0, 10);
    if (Date.parse(iso) - first > 5 * day || iso === info.history.first)
      ticks.push(svg("text", { x: 0, y: y(iso), dy: 4 }, MONTHS[d.getUTCMonth()].slice(0, 3)));
  }
  for (const m of marks) {
    const n = (m.added || 0) + (m.changed || 0), at = y(m.day);
    if (n) ticks.push(svg("line", { x1: 40, x2: 40 + Math.min(12 + n * 6, 64), y1: at, y2: at, "data-day": m.day }));
    if (m.forgotten) ticks.push(svg("circle", { cx: 46, cy: at, r: 4, "data-day": m.day }, svg("title", {}, `Forgotten on ${date(m.day)}`)));
  }
  const input = h("input", {
    type: "range", min: 0, max: days, value, "aria-label": "Show the memory as it was on",
    oninput: (e) => {
      const v = +e.target.value;
      label(v);
      clearTimeout(scrubTimer);
      scrubTimer = setTimeout(() => setParams({ as: v >= days ? null : iso(v) }), 160);
    },
  });
  input.value = value;
  const out = h("output", {}), back = link("Back to now", () => { input.blur(); setParams({ as: null }); });
  const iso = (v) => new Date(first + v * day).toISOString().slice(0, 10);
  function label(v) {
    const now = v >= days, box = $("spine"), text = now ? "Now" : date(iso(v));
    (box.querySelector("output") || out).textContent = text;
    (box.querySelector("input") || input).setAttribute("aria-valuetext", text);
    (box.querySelector(".link") || back).hidden = now;
    for (const t of box.querySelectorAll("[data-day]")) t.classList.toggle("later", !now && t.dataset.day > iso(v));
  }
  $("spine").replaceChildren(h("div", { class: "spine" }, out, back,
    h("div", { class: "track" }, svg("svg", { "aria-hidden": "true" }, svg("line", { class: "axis", x1: 40, x2: 40, y1: 0, y2: "100%" }), ...ticks), input)));
  label(value);
}

function memoryTools(q) {
  let typing;
  const search = h("input", { type: "search", value: q.get("q") || "", placeholder: "Search or ask", "aria-label": "Search memory",
    oninput: (e) => { clearTimeout(typing); typing = setTimeout(() => setParams({ q: e.target.value.trim() }), 250); } });
  const pick = (label, key, options) => field(label, select(q.get(key), options, (v) => setParams({ [key]: v })));
  return h("div", { class: "tools" }, h("div", { class: "grow" }, search),
    pick("Project", "project", [["", "All"], ...info.projects.map((p) => [p.slug, p.name])]),
    pick("Type", "type", [["", "All"], ...info.types.map((t) => [t, sentence(t)])]),
    pick("Seen by", "by", [["", "You"], ...info.clients.map((c) => [c, c])]),
    tick("Include replaced", q.get("all") === "1", { onchange: (e) => setParams({ all: e.target.checked ? "1" : null }) }));
}
const memoryQuery = (q) => address("", null, {
  q: q.get("q"), project: q.get("project"), type: q.get("type"), client: q.get("by"), as_of: q.get("as"), status: q.get("all") ? "all" : "active",
}).replace("#/", "");

const VIEWS = {
  memory: {
    title: "Memory",
    shell: (at) => [
      h("div", { class: "head" }, h("h1", {}, "Memory"), !locked() && button("Add memory", () => go("memory", "new", where().q))),
      memoryTools(at.q),
    ],
    async list(at) {
      const data = await api(`memories${memoryQuery(at.q)}`);
      const items = data.items;
      if (!at.q.get("q")) items.sort((a, b) => (a.source.created < b.source.created ? 1 : -1));
      if (!items.length) {
        const empty = !info.stats.total && !at.q.size;
        return { first: null, body: h("p", { class: "empty" }, empty ? "Nothing saved yet." : "Nothing found.") };
      }
      const out = [];
      let month = null;
      for (const m of items) {
        const when = m.source.created, label = `${MONTHS[+when.slice(5, 7) - 1]} ${when.slice(0, 4)}`;
        if (!at.q.get("q") && label !== month) out.push(h("li", { class: "month" }, (month = label)));
        const old = m.status !== "active";
        out.push(h("li", { class: `entry${old ? " old" : ""}` },
          h("span", { class: "day num" }, at.q.get("q") ? date(when).slice(0, -5) : +when.slice(8, 10)),
          open("memory", m.id, h("p", { class: "say" }, m.content), under(
            m.project ? projectName(m.project) : null, m.source.written_by && byName(m.source.written_by),
            m.changed_since && "Replaced later", old && "Replaced", m.conflicts_with && h("strong", {}, "Contradicted"),
            m.quarantined && "Held back", m.matched_earlier_version && "Found through an older version", m.masked && `Masked: ${maskNames(m.masked)}`))));
      }
      return { first: items[0].id, body: h("ol", {}, out) };
    },
    leaf: (at, id, asked) => (id === "new" ? newMemory(asked) : memoryLeaf(at, id, asked)),
  },

  review: {
    title: "Review",
    shell: () => [h("div", { class: "head" }, h("h1", {}, "Review"))],
    async list() {
      const r = (this.data = await api("review"));
      if (!r.groups.length && !r.quarantined.length) return { first: null, body: h("p", { class: "empty" }, "Nothing to decide.") };
      const groups = r.groups.map((g) => {
        const newest = g.memories[0], oldest = g.memories[g.memories.length - 1];
        return h("li", { class: "item" }, open("review", g.ids[0], h("div", { class: "versus" }, g.memories.map((m) =>
          h("p", { class: "say" }, against(m.content, (m === newest ? oldest : newest).content)))),
          under(newest.project ? projectName(newest.project) : null, `Found ${date(g.detected)}`)));
      });
      const held = r.quarantined.map((m) => h("li", { class: "item" }, open("review", m.id, h("p", { class: "say" }, m.content),
        under(reason(m.quarantine_reason), m.source.written_by && byName(m.source.written_by), date(m.source.created)))));
      return {
        first: r.groups.length ? r.groups[0].ids[0] : r.quarantined[0].id,
        body: [groups.length && h("section", { class: "group" }, h("h2", {}, "Contradictions"), h("ul", {}, groups)),
          held.length && h("section", { class: "group" }, h("h2", {}, "Held back"), h("ul", {}, held))].filter(Boolean),
      };
    },
    leaf(at, id, asked) {
      const g = this.data.groups.find((x) => x.ids.includes(id));
      const m = this.data.quarantined.find((x) => x.id === id);
      if (g) return settleLeaf(g, asked);
      if (m) return heldLeaf(m, asked);
      showLeaf(asked, h("p", { class: "big" }, "This one is settled."));
    },
  },

  projects: {
    title: "Projects",
    shell: () => [h("div", { class: "head" }, h("h1", {}, "Projects"))],
    async list() {
      this.data = await api("projects");
      if (!this.data.length) return { first: null, body: h("p", { class: "empty" }, "No projects yet.") };
      return {
        first: this.data[0].slug,
        body: h("ul", {}, this.data.map((p) => {
          const next = p.followups[0];
          return h("li", { class: "item" }, open("projects", p.slug, h("p", { class: "say" }, p.project), under(
            sentence(p.status), p.open_blockers.length ? h("strong", {}, plural(p.open_blockers.length, "blocker")) : null,
            next && `${next.overdue ? "Overdue since" : "Due"} ${date(next.due || next.added)}`, `Updated ${date(p.last_update)}`)));
        })),
      };
    },
    leaf(at, id, asked) {
      const p = this.data.find((x) => x.slug === id);
      if (!p) return showLeaf(asked, h("p", { class: "big" }, "No such project."));
      const part = (title, rows) => rows.length ? h("section", {}, h("h2", {}, title), h("ul", { class: "lines" }, rows)) : null;
      const mem = (m) => h("li", {}, h("a", { href: address("memory", m.id) }, m.content), m.rationale && h("p", { class: "quiet small" }, m.rationale));
      showLeaf(asked, h("h2", { class: "big" }, p.project), h("p", {}, p.summary),
        facts([["Status", sentence(p.status)], ["Updated", date(p.last_update)],
          p.last_status_note && ["Last note", `${sentence(p.last_status_note.note)} (${date(p.last_status_note.at)})`]]),
        part("Blockers", p.open_blockers.map((b) => h("li", {}, b.text, h("p", { class: "quiet small" }, `Since ${date(b.added)}`)))),
        part("Next steps", p.next_steps.map((s) => h("li", {}, s.text))),
        part("Follow-ups", p.followups.map((f) => h("li", {}, f.text, f.due && h("p", { class: f.overdue ? "bad small" : "quiet small" }, `${f.overdue ? "Overdue since" : "Due"} ${date(f.due)}`)))),
        part("Decisions", p.recent_decisions.map(mem)), part("Background", p.context.map(mem)));
    },
  },

  agents: {
    title: "Agents",
    shell: () => [h("div", { class: "head" }, h("h1", {}, "Agents"))],
    async list() {
      this.data = await api("access");
      if (!this.data.clients.length) return { first: null, body: h("p", { class: "empty" }, "No agent has saved anything yet.") };
      return {
        first: (this.data.clients.find((c) => c.limited) || this.data.clients[0]).client,
        body: h("ul", {}, this.data.clients.map((c) => h("li", { class: "item" }, open("agents", c.client, h("p", { class: "say" }, c.client),
          under(c.sees === c.of ? "Sees everything" : `Sees ${c.sees} of ${c.of}`, (c.mask.length || c.terms.length) && `Masks ${maskNames([...c.mask, ...(c.terms.length ? ["hidden"] : [])])}`,
            `Saved ${c.wrote}`))))),
      };
    },
    leaf(at, id, asked) {
      const c = this.data.clients.find((x) => x.client === id);
      return c ? agentLeaf(c, this.data.tags, asked) : showLeaf(asked, h("p", { class: "big" }, "No such agent."));
    },
  },

  recall: {
    title: "Recall",
    shell(at) {
      const ask = h("input", { type: "search", value: at.q.get("q") || "", placeholder: "Ask what an agent would ask", "aria-label": "Question" });
      return [
        h("div", { class: "head" }, h("h1", {}, "Recall")),
        h("form", { class: "tools", onsubmit: (e) => { e.preventDefault(); setParams({ q: ask.value.trim() }); } },
          h("div", { class: "grow" }, ask),
          field("Asked by", select(at.q.get("by"), [["", "You"], ...info.clients.map((c) => [c, c])], (v) => setParams({ by: v, q: ask.value.trim() }))),
          h("button", { class: "btn" }, "Ask")),
      ];
    },
    async list(at) {
      const q = at.q.get("q");
      if (!q) {
        const { checks } = await api("checks");
        const some = checks.slice(0, 6);
        return { first: "checks", body: some.length ? h("section", { class: "group" }, h("h2", {}, "Saved questions"), h("ul", {}, some.map((c) =>
          h("li", { class: "item" }, h("a", { class: "open", href: address("recall", null, { q: c.query, by: at.q.get("by") }) }, h("p", { class: "say" }, c.query)))))) : h("p") };
      }
      const r = await api(`explain${address("", null, { q, client: at.q.get("by") }).replace("#/", "")}`);
      const kept = r.candidates.filter((c) => c.outcome === "returned"), left = r.candidates.filter((c) => c.outcome !== "returned").slice(0, 8);
      const why = { weak: "Too weak", withheld: "Outside this agent's view", quarantined: "Held back", undone: "Undone", "past-limit": "Below the first five" };
      const save = (expect) => async () => {
        try {
          const row = await api("checks/add", { query: q, expect });
          notice("Saved as a check", { label: "Undo", run: async () => { await api("checks/remove", { id: row.id }); await render(true); } });
          await render(true);
        } catch (e) { notice(e.message); }
      };
      const bar = (name, value, limit, on) => [h("span", {}, name),
        svg("svg", { viewBox: "0 0 100 10", preserveAspectRatio: "none", "aria-hidden": "true" }, svg("rect", { class: "rail", y: 3, width: 100, height: 4 }),
          svg("rect", { class: on ? "fill" : "short", y: 3, width: Math.max(0, Math.min(1, value)) * 100, height: 4 }), svg("line", { class: "notch", x1: limit * 100, x2: limit * 100, y1: 0, y2: 10, "vector-effect": "non-scaling-stroke" })),
        h("span", { class: "num" }, `${value.toFixed(2)}${on ? "" : `, needs ${limit.toFixed(2)}`}`)];
      const row = (c) => h("li", { class: `item${c.outcome === "replaced" ? " old" : ""}` },
        open("memory", c.id, h("p", { class: "say" }, matched(c.content, c.words))),
        h("div", { class: "bars" }, bar(closeness(), c.similarity, r.ranking.min_similarity, c.by_meaning), bar("Words", c.coverage, r.ranking.min_coverage, c.by_words)),
        c.outcome === "returned"
          ? h("p", { class: "under after" }, !locked() && link("Mark as right", save(c.id)))
          : under(c.outcome === "replaced" ? (c.led_to ? "Replaced, led to the current version" : "Replaced") : why[c.outcome]));
      for (const a of [kept, left]) a.forEach((c) => { c.el = row(c); });
      return {
        first: "checks",
        body: [h("section", { class: "group" }, h("h2", {}, "Returned"),
          kept.length ? h("ol", {}, kept.map((c) => c.el)) : h("p", { class: "empty" }, "Nothing.", " ", !locked() && link("Mark as right", save(null)))),
          left.length && h("section", { class: "group" }, h("h2", {}, "Left out"), h("ul", {}, left.map((c) => c.el)))].filter(Boolean),
      };
    },
    leaf: (at, id, asked) => checksLeaf(at, asked),
  },

  records: {
    title: "Records",
    shell(at) {
      const here = at.id && !(at.id in RECORDS) ? "receipts" : at.id || "activity";
      return [h("div", { class: "head" }, h("h1", {}, "Records")),
        h("nav", { class: "sub", "aria-label": "Records" }, Object.keys(RECORDS).map((k) =>
          h("a", { href: address("records", k), "aria-current": k === here && "page" }, sentence(k))))];
    },
    list: (at) => RECORDS[at.id && !(at.id in RECORDS) ? "receipts" : at.id || "activity"](),
    leaf: (at, id, asked) => (id && id.startsWith("fr_") ? receiptLeaf(at, id, asked) : null),
  },
};

// ---- leaves ------------------------------------------------------------------------------------
async function memoryLeaf(at, id, asked) {
  const by = at.q.get("by");
  const m = await api(`memory/${encodeURIComponent(id)}${by ? `?client=${encodeURIComponent(by)}` : ""}`);
  if (at.late()) return;
  const v = m.versions.find((x) => x.id === id) || m.versions[m.versions.length - 1];
  const s = v.source, current = m.current === v.id;
  const mine = !by && !locked();
  const slot = h("div", {});
  const seen = (m.seen_by || []).map((c) => h("li", {}, h("a", { href: address("agents", c.client) }, c.client),
    c.withheld ? h("span", { class: "withheld" }, ` cannot see it (${c.withheld})`) : c.masked.length ? ` with ${maskNames(c.masked)} masked` : ""));
  const actions = () => slot.replaceChildren(...(mine ? [h("div", { class: "actions" },
    current && button("Correct", () => slot.replaceChildren(correctForm(v, actions))),
    button("Forget", () => forgetPlan(slot, v, actions), "plain"))] : []));
  showLeaf(asked, h("p", { class: "big" }, v.content),
    !current && h("p", { class: "bad" }, v.quarantined ? "Held back" : v.status === "retracted" ? "Undone" : "No longer current"),
    v.rationale && h("p", { class: "quiet" }, v.rationale),
    slot,
    facts([["Source", s.origin], ["Saved by", s.written_by && byName(s.written_by)], ["Saved", time(s.created)],
      ["Project", v.project && h("a", { href: address("projects", v.project) }, projectName(v.project))],
      ["Type", sentence(v.type)], ["Tags", v.tags.join(", ")], ["Confidence", String(v.confidence)],
      ["File", s.file && h("code", {}, s.file)], ["Commit", s.commit && h("code", { title: s.commit }, s.commit.slice(0, 10))]]),
    v.conflicts_with && !by && h("section", {}, h("p", {}, h("a", { href: address("review", v.id) }, "Contradicted by another memory"))),
    m.versions.length > 1 && h("section", {}, h("h2", {}, "Versions"), lineage(m)),
    seen.length > 0 && h("section", {}, h("h2", {}, "Seen by"), h("ul", { class: "lines" }, seen)));
  actions();
}
function lineage(m) {
  const list = [...m.versions].sort((a, b) => (a.created < b.created ? 1 : -1));
  return h("ol", { class: "lineage" }, list.map((v) => {
    const before = m.versions.find((x) => x.superseded_by === v.id);
    return h("li", { class: v.id === m.current ? "now" : v.status === "retracted" ? "undone" : "" },
      h("p", {}, before && v.status !== "retracted" ? changed(before.content, v.content) : v.content),
      h("div", { class: "quiet small" }, [date(v.created), v.source.written_by && byName(v.source.written_by), v.source.origin].filter(Boolean).join(", "),
        v.status === "retracted" && " (undone)"));
  }));
}
function correctForm(v, cancel) {
  const text = h("textarea", { value: v.content, required: true }), source = h("input", { type: "text", required: true, placeholder: "Call, 12 December" });
  const reason = h("input", { type: "text" });
  setTimeout(() => text.focus());
  return h("section", {}, form("Save correction", [field("New text", text), field("Source", source), field("Reason (optional)", reason)], async () => {
    const r = await api("correct", { id: v.id, content: text.value, source: source.value, reason: reason.value });
    await saved(r, "Corrected", address("memory", v.id));
  }, { cancel }));
}
async function saved(r, done, back) {
  const said = {
    duplicate: "Already saved", rejected_stale: "That is an older version of something newer", quarantined: "Held back for review",
    rejected_forgotten: r.message && sentence(r.message),
  }[r.status];
  await refresh();
  if (r.status === "quarantined") go("review", r.id);
  else if (r.id) go("memory", r.id);
  else if (said) throw new Error(said);
  notice(said || (r.conflicts ? "Saved. It contradicts another memory" : done), r.operation && undoable(r.operation, back));
}
function newMemory(asked) {
  const text = h("textarea", { required: true }), source = h("input", { type: "text", required: true, placeholder: "Call, 12 December" });
  const type = select("fact", info.types.map((t) => [t, sentence(t)])), project = select("", [["", "None"], ...info.projects.map((p) => [p.slug, p.name])]);
  showLeaf(asked, h("h2", {}, "Add memory"), form("Save", [field("Text", text), field("Source", source), field("Type", type), field("Project", project)],
    async () => saved(await api("remember", { content: text.value, source: source.value, type: type.value, project: project.value || null }), "Saved", address("memory"))));
  text.focus();
}
async function forgetPlan(slot, v, cancel) {
  let p;
  try { p = await api(`memory/${v.id}/plan`); } catch (e) { return notice(e.message); }
  const err = h("p", { class: "error", role: "alert" });
  const yes = button(p.versions.length > 1 ? `Forget all ${p.versions.length} versions` : "Forget for good", null, "danger");
  yes.addEventListener("click", submit(yes, err, async () => {
    const r = await api("forget", { id: v.id });
    history.replaceState(null, "", address("records", r.receipt));
    await refresh();
    notice(r.status === "forgotten" ? "Forgotten" : "Something is left. See the receipt");
  }));
  slot.replaceChildren(h("section", {}, h("h2", {}, "Forget"),
    h("ul", { class: "lines" }, p.versions.map((x) => h("li", { class: "say" }, x.content))),
    h("p", { class: "small" }, p.demo ? "Erased from the copy in this browser. Reset brings the sample data back." : `${plural(p.commits, "commit")} will be rewritten. This cannot be undone.`),
    p.mentions.length > 0 && h("section", {}, h("h2", {}, "Stays, but mentions it"), h("ul", { class: "lines" }, p.mentions.map((m) =>
      h("li", {}, m.where === "memory" ? h("a", { href: address("memory", m.ref) }, m.text) : `${sentence(m.where)}: ${m.text}`)))),
    p.backups.length > 0 && h("section", {}, h("h2", {}, "Still in backups"), h("ul", { class: "lines" }, p.backups.map((b) => h("li", {}, h("code", {}, b.name), b.sample && " (sample)")))),
    h("div", { class: "actions" }, yes, button("Cancel", cancel, "plain")), err));
}

function settleLeaf(g, asked) {
  const start = g.suggested || "";
  const radio = (value, ...label) => { const i = h("input", { type: "radio", name: "pick", value }); i.checked = value === start; return h("label", { class: "pick" }, i, h("span", {}, label)); };
  const text = h("textarea", { value: g.memories[0].content }), source = h("input", { type: "text", placeholder: "Call, 12 December" });
  const extra = h("div", { hidden: true, class: "extra" }, field("New text", text), field("Source", source));
  const chosen = () => leaf.querySelector("input[name=pick]:checked")?.value;
  const f = form("Settle", [
    g.memories.map((m, i) => radio(m.id, h("span", { class: "say" }, against(m.content, g.memories[i ? 0 : g.memories.length - 1].content)),
      h("span", { class: "quiet small" }, h("br"), `${m.source.origin}${m.source.written_by ? `, saved by ${byName(m.source.written_by)}` : ""}`,
        m.id === g.suggested && [h("br"), `Suggested: ${g.because.toLowerCase()}`]))),
    radio("both", "Both are true"), radio("merge", "Write a new one"), extra,
  ], async () => {
    const pick = chosen();
    if (!pick) throw new Error("Choose one first");
    const body = pick === "both" ? { ids: g.ids, action: "both" }
      : pick === "merge" ? { ids: g.ids, action: "merge", content: text.value, source: source.value }
      : { ids: g.ids, action: "keep", keep: pick };
    const r = await api("resolve", body);
    history.replaceState(null, "", address("review"));
    await refresh();
    notice("Settled", undoable(r.operation, address("review", g.ids[0])));
  });
  f.addEventListener("change", () => { extra.hidden = chosen() !== "merge"; });
  showLeaf(asked, h("h2", {}, "Which is right?"), locked() ? [...f.querySelectorAll(".pick .say")] : f,
    !g.suggested && h("p", { class: "quiet small" }, `${g.because}.`));
}

function heldLeaf(m, asked) {
  const err = h("p", { class: "error", role: "alert" }), slot = h("div", {});
  const ok = button("Approve", null, "plain");
  ok.addEventListener("click", submit(ok, err, async () => {
    const r = await api("approve", { id: m.id });
    history.replaceState(null, "", address("review"));
    await refresh();
    notice("Approved", undoable(r.operation, address("review", m.id)));
  }));
  const actions = () => slot.replaceChildren(h("div", { class: "actions" }, button("Forget", () => forgetPlan(slot, m, actions)), ok), err);
  showLeaf(asked, h("p", { class: "big" }, m.content), h("p", { class: "bad" }, reason(m.quarantine_reason)), slot,
    facts([["Source", m.source.origin], ["Saved by", m.source.written_by && byName(m.source.written_by)], ["Saved", time(m.source.created)], ["Project", m.project && projectName(m.project)]]),
    m.replaces.length > 0 && h("section", {}, h("h2", {}, "Approving replaces"), h("ul", { class: "lines" }, m.replaces.map((o) => h("li", { class: "say" }, o.content)))));
  if (!locked()) actions();
}

function agentLeaf(c, tags, asked) {
  const group = (legend, boxes) => h("fieldset", { class: "field" }, h("legend", {}, legend), h("div", { class: "row" }, boxes));
  const box = (name, value, on, label = value) => tick(label, on, { name, value });
  const words = h("input", { type: "text", value: c.terms.join(", "), placeholder: "Separate with commas" });
  const picked = (name) => [...leaf.querySelectorAll(`input[name=${name}]:checked`)].map((i) => i.value);
  const orNull = (list, all) => (list.length === all ? null : list);
  const entry = () => ({
    projects: orNull(picked("project"), info.projects.length), unfiled: picked("unfiled").length > 0, types: orNull(picked("type"), info.types.length),
    hide_tags: picked("tag"), mask: picked("mask"), terms: words.value.split(",").map((w) => w.trim()).filter(Boolean),
  });
  const { client, limited, sees, of, wrote, ...before } = c;
  const shown = h("ul", { class: "lines" }), title = h("h2", {}, "What it gets");
  const preview = async () => {
    try {
      const rows = locked() ? [] : await api("access/preview", { client, entry: entry() });
      title.textContent = `What it gets: ${rows.filter((r) => !r.withheld).length} of ${rows.length}`;
      shown.replaceChildren(...rows.sort((a, b) => !!a.withheld - !!b.withheld).map((r) =>
        h("li", { class: r.withheld ? "withheld" : "" }, h("span", { class: "say" }, r.content.split(/(\[(?:email|phone|amount|link|hidden)\])/).map((p, i) => (i % 2 && !r.withheld ? h("mark", {}, p) : p))),
          r.withheld && h("div", { class: "small" }, `Withheld: ${r.withheld}`))));
    } catch (e) { title.textContent = e.message; }
  };
  const save = async (value, text) => {
    await api("access/save", { client, entry: value });
    await refresh();
    notice(text, { label: "Undo", run: async () => { await api("access/save", { client, entry: limited ? before : null }); await refresh(); } });
  };
  const all = (list) => new Set(list);
  const projects = c.projects ? all(c.projects) : null, types = c.types ? all(c.types) : null;
  const f = form("Save", [
    group("Projects", [...info.projects.map((p) => box("project", p.slug, !projects || projects.has(p.slug), p.name)), box("unfiled", "1", c.unfiled, "No project")]),
    group("Types", info.types.map((t) => box("type", t, !types || types.has(t), sentence(t)))),
    tags.length > 0 && group("Hide tags", tags.map((t) => box("tag", t, c.hide_tags.includes(t)))),
    group("Mask", [["email", "E-mail"], ["phone", "Phone"], ["amount", "Amounts"], ["link", "Links"]].map(([v, l]) => box("mask", v, c.mask.includes(v), l))),
    field("Mask these words", words),
  ], () => save(entry(), "Saved"));
  if (limited) f.querySelector(".actions").append(button("Remove limits", () => save(null, "Limits removed").catch((e) => notice(e.message)), "plain"));
  let timer;
  f.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(preview, 200); });
  if (locked()) f.querySelectorAll("input, button").forEach((i) => { i.disabled = true; });
  showLeaf(asked, h("h2", { class: "big" }, client), f, !locked() && h("section", {}, title, shown));
  preview();
}

async function checksLeaf(at, asked) {
  const r = await api("checks");
  if (at.late()) return;
  let tried = null, timer;
  const box = h("div", {});
  const names = { min_similarity: [`${closeness()} needed`, 0, 1, 0.01], min_coverage: ["Words needed", 0, 1, 0.05], vector_weight: [`Weight of ${closeness().toLowerCase()}`, 0, 5, 0.25] };
  const values = { ...r.ranking };
  const same = () => Object.keys(names).every((k) => values[k] === r.ranking[k]);
  const err = h("p", { class: "error", role: "alert" }), save = button("Save"), found = h("p", { class: "small" });
  const inputs = Object.entries(names).map(([k, [label, min, max, step]]) => {
    const i = h("input", { type: "range", min, max, step, id: `set-${k}`, disabled: locked() }), o = h("output", { class: "num", for: `set-${k}` });
    const show = () => { i.value = values[k]; o.textContent = values[k].toFixed(2); };
    i.addEventListener("input", () => { values[k] = +i.value; o.textContent = values[k].toFixed(2); found.textContent = ""; clearTimeout(timer); timer = setTimeout(test, 150); });
    show();
    return { show, el: h("div", { class: "set" }, h("label", { for: `set-${k}` }, label), o, i) };
  });
  const test = async () => {
    try { tried = same() ? null : await api(`checks?${new URLSearchParams(values)}`); err.textContent = ""; draw(); } catch (e) { err.textContent = e.message; }
  };
  const put = async (ranking, text) => {
    const before = same() && !ranking ? r.ranking : { ...r.ranking };
    await api("tuning", { ranking });
    await render(true);
    notice(text, { label: "Undo", run: async () => { await api("tuning", { ranking: before }); await render(true); } });
  };
  save.addEventListener("click", submit(save, err, () => put({ ...values }, "Recall settings saved")));
  const find = button("Suggest", null, "plain");
  find.addEventListener("click", submit(find, err, async () => {
    const s = await api("checks/suggest");
    Object.assign(values, s.suggested);
    inputs.forEach((i) => i.show());
    await test();
    found.textContent = `Passes ${s.new_passed} of ${s.total}. On questions it was not tuned on: ${s.held_out} of ${s.total}.`;
    save.disabled = same();
  }));
  const state = (ok) => (ok ? "Right" : h("span", { class: "bad" }, "Wrong"));
  function draw() {
    save.disabled = same();
    const rows = (tried || r).checks;
    const total = tried ? `${tried.passed} to ${tried.new_passed} of ${tried.total} right` : `${r.passed} of ${r.total} right`;
    box.replaceChildren(h("h2", {}, `Checks: ${total}`), rows.length ? h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Question"), h("th", {}, tried ? "Before" : "Result"), tried && h("th", {}, "After"))),
      h("tbody", {}, rows.map((c) => h("tr", {}, h("td", {}, h("a", { href: address("recall", null, { q: c.query }) }, c.query), h("div", { class: "quiet small" }, c.expect_text || (c.expect ? c.expect : "Should find nothing"))),
        h("td", {}, state(c.ok)), tried && h("td", {}, state(c.new_ok)))))) : h("p", {}, "Ask something, then mark the right answer."));
  }
  const isDefault = Object.keys(names).every((k) => r.ranking[k] === r.default[k]);
  showLeaf(asked, h("section", {}, h("h2", {}, "Settings"), inputs.map((i) => i.el),
    !locked() && h("div", { class: "actions" }, save, r.total >= 4 && find, !isDefault && button("Defaults", () => put(null, "Back to the defaults").catch((e) => notice(e.message)), "plain")), found, err), h("section", {}, box));
  draw();
}

const layerTable = (layers) => h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Where"), h("th", { class: "r" }, "Searched"), h("th", { class: "r" }, "Found"))),
  h("tbody", {}, layers.map((l) => h("tr", {}, h("td", {}, l.name), h("td", { class: "r num" }, `${l.looked_at.toLocaleString("en-GB")} ${l.unit}`), h("td", { class: `r num${l.ok ? "" : " bad"}` }, l.found.length || "None")))));
async function receiptLeaf(at, id, asked) {
  const r = await api(`receipts/${encodeURIComponent(id)}`);
  if (at.late()) return;
  if (r.demo) return demoReceipt(r, asked);
  showLeaf(asked, h("p", { class: "big" }, !r.genuine ? "This receipt was changed." : !r.ok ? "Something is left." : r.complete ? "Gone everywhere." : "Gone from the store, still in a backup."),
    facts([["Receipt", h("code", {}, r.receipt)], ["Forgotten", time(r.ts)], ["Signature", r.genuine ? "Valid" : h("span", { class: "bad" }, "Does not match")]]),
    h("section", {}, h("h2", {}, "Checked just now"), layerTable(r.layers)),
    r.backups.length > 0 && h("section", {}, h("h2", {}, "Backups that still hold it"), h("ul", { class: "lines" }, r.backups.map((b) => h("li", {}, h("code", {}, b.name), h("p", { class: "quiet small" }, `${date(b.created)}. Remove it with: rk backup scrub`))))));
}

// The static demo (demo/) has no files, git or backups to search, and nothing to sign with. It says so.
function demoReceipt(r, asked) {
  const here = r.demo === "browser";
  showLeaf(asked, h("p", { class: "big" }, !r.ok ? "Something is left." : here ? "Gone from this browser." : "Gone from the sample store, still in a backup."),
    facts([["Receipt", h("code", {}, r.receipt)], ["Forgotten", time(r.ts)], ["Signature", "None, this is a demo receipt"]]),
    h("section", {}, h("h2", {}, here ? "Checked just now" : "Checked when the sample was made"), layerTable(r.layers)),
    here && h("section", {}, h("h2", {}, "Not searched"), h("ul", { class: "lines" },
      h("li", {}, "Files, git history and backups. The demo has none."),
      r.sample && h("li", {}, "The sample data this page was loaded with. Reset uses it again."))),
    r.backups.length > 0 && h("section", {}, h("h2", {}, "Sample backups that list it"), h("ul", { class: "lines" }, r.backups.map((b) => h("li", {}, h("code", {}, b.name), h("p", { class: "quiet small" }, date(b.created)))))));
}

const VERBS = { remember: "Saved", correct: "Corrected", keep: "Settled", merge: "Merged", both: "Kept both", approve: "Approved", undo: "Undid", forget: "Forgot", access: "Changed access", check: "Added a check", "check-removed": "Removed a check", tuning: "Changed recall settings", project: "Updated a project", import: "Imported" };
const RECORDS = {
  async activity() {
    // a run of the same small step by the same person on one day is one line
    const rows = [];
    for (const e of await api("operations")) {
      const last = rows[rows.length - 1];
      if (last && !e.op && !e.receipt && !e.client && last.action === e.action && last.actor === e.actor && last.ts.slice(0, 10) === e.ts.slice(0, 10)) last.times = (last.times || 1) + 1;
      else rows.push({ ...e });
    }
    if (!rows.length) return { first: null, body: h("p", { class: "empty" }, "Nothing yet.") };
    return { first: null, body: h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Who"), h("th", {}, "What"), h("td", {}))),
      h("tbody", {}, rows.map((e) => h("tr", {}, h("td", { class: "num" }, h("span", { title: time(e.ts) }, date(e.ts))), h("td", {}, byName(e.actor)),
        h("td", {}, e.receipt ? h("a", { href: address("records", e.receipt) }, "Forgot") : e.ids?.length && e.ids[0].startsWith("mem_") ? h("a", { href: address("memory", e.ids[0]) }, VERBS[e.action] || sentence(e.action)) : e.action === "project" ? h("a", { href: address("projects", e.ids[0]) }, VERBS.project) : VERBS[e.action] || sentence(e.action.replaceAll("-", " ")), e.client && ` for ${e.client}`, e.times && `, ${e.times} times`),
        h("td", { class: "r" }, e.undoable && !locked() ? link("Undo", async () => { try { await api("undo", { operation: e.op }); await refresh(); notice("Undone"); } catch (err) { notice(err.message); } }) : e.blocked === "already undone" ? "Undone" : null)))))) };
  },
  async receipts() {
    const rows = await api("receipts");
    if (!rows.length) return { first: null, body: h("p", { class: "empty" }, "Nothing was forgotten yet.") };
    return { first: rows[0].receipt, body: h("ul", {}, rows.map((r) => h("li", { class: "item" }, open("records", r.receipt, h("p", { class: "say" }, `Forgotten ${date(r.ts)}`),
      under(byName(r.actor), plural(r.ids.length, "memory", "memories"), r.demo && "Demo receipt", h("code", {}, r.receipt)))))) };
  },
  async backups() {
    const rows = await api("backups");
    if (!rows.length) return { first: null, body: h("p", { class: "empty" }, "No backups yet. Make one with ", h("code", {}, "rk backup create"), ".") };
    return { first: null, body: h("ul", {}, rows.map((b) => h("li", { class: "item" }, h("div", { class: "open" }, h("p", { class: "say" }, date(b.created)),
      under(plural(b.memories, "memory", "memories"), b.forgotten.length ? h("strong", {}, `Still holds ${b.forgotten.length} forgotten`) : null, !b.found && "File not found", b.sample && "Sample", h("code", {}, b.name)))))) };
  },
  async health() {
    const d = await api("health");
    const names = d.labels || { missing_from_index: "Files missing from the index", orphan_index_rows: "Index rows without a file", orphan_fts_rows: "Search rows without a file", orphan_vectors: "Vectors without a file", content_mismatch: "Index text that differs from the file", wrong_file_name: "Files with the wrong name", dangling_links: "Links to nothing", uncommitted_changes: "Changes not in git" };
    return { first: null, body: h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, d.ok ? "All good" : "Run rk reindex, then rk doctor"), h("th", { class: "r" }, "Found"))),
      h("tbody", {}, Object.entries(names).map(([k, label]) => h("tr", {}, h("td", {}, label), h("td", { class: `r num${d[k].length ? " bad" : ""}` }, d[k].length || "None"))),
        "interrupted_write" in d && h("tr", {}, h("td", {}, "Interrupted write"), h("td", { class: "r" }, d.interrupted_write ? "Yes" : "None"))))) };
  },
};

// ---- render -------------------------------------------------------------------------------------
let shown = {}, turn = 0;
async function render(force = false) {
  // a slow answer must not replace what the person has opened since
  const at = where(), mine = ++turn, late = (at.late = () => mine !== turn);
  if (!info) {
    try { info = await api("overview"); } catch (e) { return main.replaceChildren(failed(e)); }
    $("demo").hidden = !info.demo;
  }
  $("nav").replaceChildren(...Object.entries(VIEWS).map(([k, v]) =>
    h("a", { href: address(k), "aria-current": k === at.view && "page" }, v.title, k === "review" && info.waiting > 0 && h("span", { class: "num" }, info.waiting))));
  document.title = `${VIEWS[at.view].title}, recall-kit`;
  const view = VIEWS[at.view];
  const part = at.view === "records" ? at.id || "" : "";
  const shellKey = `${at.view}|${part}|${at.view === "memory" ? "" : at.q.get("by") || ""}`;
  const listKey = `${shellKey}|${at.q}`;
  spine(at).catch(() => {});
  try {
    if (shown.shell !== shellKey) {
      main.replaceChildren(...view.shell(at), h("div", { id: "list", "aria-busy": "true" }, h("p", { class: "quiet" }, "Loading")));
      shown = { shell: shellKey };
    } else {
      // filters changed from elsewhere (back button, a link): keep the controls in step
      const search = main.querySelector("input[type=search]");
      if (search && document.activeElement !== search) search.value = at.q.get("q") || "";
    }
    if (force || shown.list !== listKey) {
      const { first, body } = await view.list(at);
      if (late()) return;
      shown.list = listKey; shown.first = first;
      $("list").replaceChildren(...[body].flat());
      $("list").removeAttribute("aria-busy");
    }
  } catch (e) { if (!late()) { shown.list = null; $("list")?.replaceChildren(failed(e)); hideLeaf(); } return; }
  const asked = Boolean(at.id) && !(at.view === "records" && at.id in RECORDS);
  const id = asked ? at.id : shown.first;
  mark(id);
  if (!id) return hideLeaf();
  const leafKey = `${at.view}|${id}|${at.q.get("by")}|${asked}`;
  if (!force && shown.leaf === leafKey) return;
  try {
    await view.leaf(at, id, asked);
    if (late()) return;
    shown.leaf = leafKey;
    if (asked && matchMedia("(max-width: 860px)").matches) scrollTo(0, 0);
  } catch (e) { if (!late()) showLeaf(asked, h("p", { class: "big", role: "alert" }, e.message)); }
}
function hideLeaf() { leaf.className = ""; leaf.replaceChildren(); book.classList.remove("has-leaf"); shown.leaf = null; }

addEventListener("hashchange", () => render());
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) {
    const s = main.querySelector("input[type=search]");
    if (s) { e.preventDefault(); s.focus(); }
  }
});
render();
