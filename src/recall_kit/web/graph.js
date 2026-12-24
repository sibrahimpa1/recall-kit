// The memory map: one hub per project, its memories in rings around it, lines between memories
// that contradict or replace each other. Positions depend only on the data, so nothing jumps.

const NS = "http://www.w3.org/2000/svg";
const MOST = 160; // newest first; more dots than this say nothing
const DOT = 15, STEP = 41, HUB = 24;

function el(tag, attrs, ...kids) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v);
  e.append(...kids.filter(Boolean));
  return e;
}

// ring 1 holds 8 dots, ring 2 holds 14, and so on
function rings(count) {
  const out = [];
  for (let ring = 1; out.length < count; ring++) {
    const r = HUB + 12 + ring * STEP, room = Math.floor((2 * Math.PI * r) / 58), n = Math.min(room, count - out.length);
    for (let i = 0; i < n; i++) {
      const a = (i / n) * 2 * Math.PI - Math.PI / 2 + ring * 0.45;
      out.push([Math.cos(a) * r, Math.sin(a) * r, r]);
    }
  }
  return out;
}

export function layout(items, wide, gap) {
  const groups = new Map();
  for (const m of items) groups.set(m.project || "", [...(groups.get(m.project || "") || []), m]);
  const hubs = [...groups].sort((a, b) => b[1].length - a[1].length || (a[0] < b[0] ? -1 : 1)).map(([project, list], i, all) => {
    const spots = rings(list.length), a = (i / all.length) * 2 * Math.PI + Math.PI;
    return { project, list, spots, r: spots[spots.length - 1][2] + DOT + 16, x: Math.cos(a) * 200 * wide, y: Math.sin(a) * 200 };
  });
  // pull to the middle, push apart until no two groups overlap
  for (let n = 0; n < 400; n++) {
    for (const p of hubs) { p.x *= 0.985; p.y *= 1 - 0.015 * wide * wide; }
    for (const p of hubs) for (const q of hubs) {
      if (p === q) continue;
      const dx = p.x - q.x || 0.01, dy = p.y - q.y || 0.01, d = Math.hypot(dx, dy), short = p.r + q.r + gap - d;
      if (short > 0) { p.x += (dx / d) * short / 2; p.y += (dy / d) * short / 2; q.x -= (dx / d) * short / 2; q.y -= (dy / d) * short / 2; }
    }
  }
  const at = new Map();
  for (const p of hubs) p.list.forEach((m, i) => at.set(m.id, { x: p.x + p.spots[i][0], y: p.y + p.spots[i][1] }));
  return { hubs, at };
}

/* options: names(project), href(id), faded(memory), icon(name), kind(memory), tip(memory) -> node */
export function map(memories, options) {
  const items = memories.slice(0, MOST), box = document.createElement("div");
  box.className = "map";
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.hidden = true;

  function draw(width) {
    const small = width < 520, { hubs, at } = small ? layout(items, 0.8, 42) : layout(items, 1.5, 12);
    const x0 = Math.min(...hubs.map((p) => p.x - p.r)), x1 = Math.max(...hubs.map((p) => p.x + p.r));
    const y0 = Math.min(...hubs.map((p) => p.y - p.r)) - 18, y1 = Math.max(...hubs.map((p) => p.y + p.r));
    box.style.height = `${Math.min(small ? 580 : 460, Math.max(260, (y1 - y0) * Math.min(1.1, width / (x1 - x0))))}px`;
    const lines = [], dots = [];
    for (const p of hubs) for (const m of p.list) {
      const a = at.get(m.id);
      lines.push(el("line", { class: `tie${options.faded(m) ? " faded" : ""}`, x1: p.x, y1: p.y, x2: a.x, y2: a.y }));
    }
    const curve = (a, b, cls) => {
      const mx = (a.x + b.x) / 2 + (b.y - a.y) * 0.22, my = (a.y + b.y) / 2 - (b.x - a.x) * 0.22;
      lines.push(el("path", { class: cls, d: `M${a.x} ${a.y}Q${mx} ${my} ${b.x} ${b.y}` }));
    };
    for (const m of items) {
      for (const other of m.conflicts_with || []) if (m.id < other && at.has(other)) curve(at.get(m.id), at.get(other), "clash");
      if (m.superseded_by && at.has(m.superseded_by)) curve(at.get(m.id), at.get(m.superseded_by), "later");
    }
    for (const m of items) {
      const { x, y } = at.get(m.id);
      const dot = el("a", { class: `node ${options.kind(m)}${options.faded(m) ? " faded" : ""}`, href: options.href(m.id), "data-id": m.id, "aria-label": m.content, tabindex: -1, transform: `translate(${x} ${y})` },
        el("circle", { class: "hit", r: 21 }), el("circle", { class: "ring", r: DOT + 5 }), el("circle", { class: "dot", r: DOT }));
      const i = options.icon(m);
      for (const [k, v] of Object.entries({ x: -8, y: -8, width: 16, height: 16 })) i.setAttribute(k, v);
      dot.append(i);
      dot.addEventListener("pointerenter", () => {
        tip.replaceChildren(options.tip(m));
        tip.hidden = false;
        const d = dot.getBoundingClientRect(), b = box.getBoundingClientRect(), half = tip.offsetWidth / 2;
        tip.style.left = `${Math.max(half + 8, Math.min(b.width - half - 8, d.left - b.left + d.width / 2))}px`;
        const above = d.top - b.top > tip.offsetHeight + 12;
        tip.style.top = `${above ? d.top - b.top - tip.offsetHeight - 6 : d.bottom - b.top + 6}px`;
      });
      dot.addEventListener("pointerleave", () => { tip.hidden = true; });
      dots.push(dot);
    }
    const names = hubs.map((p) => {
      const g = el("g", { class: "hub", transform: `translate(${p.x} ${p.y})` }, el("circle", { r: HUB }), el("text", { class: "count", dy: 5 }));
      g.lastChild.textContent = p.list.length;
      return g;
    });
    const fields = hubs.map((p) => el("circle", { class: "field-of", cx: p.x, cy: p.y, r: p.r - 6 }));
    const pic = el("svg", { viewBox: `${x0} ${y0} ${x1 - x0} ${y1 - y0}`, preserveAspectRatio: "xMidYMid meet" }, ...fields, ...lines, ...names, ...dots);
    const labels = hubs.map((p) => {
      const b = document.createElement("span");
      b.className = "hub-name";
      b.textContent = options.names(p.project);
      return b;
    });
    box.replaceChildren(pic, ...labels, tip);
    place(labels, hubs, { x0, y0, w: x1 - x0, h: y1 - y0 });
  }
  // names are HTML, so they keep their size however far the picture is scaled
  function place(labels, hubs, v) {
    const w = box.clientWidth, height = box.clientHeight, k = Math.min(w / v.w, height / v.h);
    const ox = (w - v.w * k) / 2, oy = (height - v.h * k) / 2;
    hubs.forEach((p, i) => {
      labels[i].style.left = `${ox + (p.x - v.x0) * k}px`;
      labels[i].style.top = `${oy + (p.y - p.r + 1 - v.y0) * k}px`;
    });
  }
  let was = 0;
  new ResizeObserver(() => {
    if (box.clientWidth && box.clientWidth !== was) { was = box.clientWidth; draw(was); options.drawn?.(); }
  }).observe(box);
  return { box, shown: items.length };
}
