// Runs a list of steps against the browser store of the demo and prints the answers as JSON.
// stdin: { "job": "steps" | "text", ... }, see tests/test_demo.py
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const job = JSON.parse(readFileSync(0, "utf8"));
const load = (name) => import(pathToFileURL(`${job.dist}/${name}`).href);
const { default: data } = await load("data.js");
const { Store, StoreError } = await load("engine.js");
const { Rules, normalize } = await load("rules.js");
const { embed, tokens } = await load("search.js");

const out = [];
if (job.job === "steps") {
  let now = "", count = 0, kept = null;
  const store = new Store(data.rules, structuredClone(data.state), {
    now: () => now,
    hex: (n) => String(++count).padStart(2 * n, "0"),
    save: () => { kept = JSON.stringify(store.s); },
    saved: () => kept,
  });
  for (const step of job.steps) {
    now = step.now;
    try {
      out.push({ ok: step.body === undefined ? store.get_(step.path) : store.post(step.path, step.body) });
    } catch (e) {
      if (!(e instanceof StoreError)) throw e;
      out.push({ error: e.message });
    }
    if (step.reload) store.load(JSON.parse(JSON.stringify(store.s)));
  }
} else {
  const rules = new Rules(data.rules);
  for (const t of job.texts) out.push({ tokens: tokens(t), normal: normalize(t), screen: rules.screen(t), vec: embed(t, data.rules.embedder.dim) });
  for (const [a, b] of job.pairs) out.push({ differences: rules.differences(a, b), overlap: rules.overlap([a], b) });
}
process.stdout.write(JSON.stringify(out));
