// Stands in for the server on the demo page: app.js asks for /api/..., the store in this tab answers.
// Nothing leaves the browser. What a visitor changes is kept in localStorage until Reset.

import data from "./data.js";
import { Store, StoreError } from "./engine.js";

const KEY = "recall-kit-demo";
const storage = { // private windows and full disks: the page still works, it just forgets on reload
  read() { try { return localStorage.getItem(KEY); } catch { return null; } },
  write(text) { try { localStorage.setItem(KEY, text); } catch { this.clear(); } },
  clear() { try { localStorage.removeItem(KEY); } catch { /* nothing was kept */ } },
};

function start() {
  try {
    const kept = JSON.parse(storage.read());
    if (kept?.version === data.version) return kept.state;
  } catch { storage.clear(); }
  return structuredClone(data.state);
}

const save = () => storage.write(JSON.stringify({ version: data.version, state: store.s }));
let store;
try { store = new Store(data.rules, start(), { save, saved: () => storage.read() }); } catch {
  storage.clear();
  store = new Store(data.rules, structuredClone(data.state), { save, saved: () => storage.read() });
}

const reply = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
window.fetch = async (path, { method = "GET", body } = {}) => {
  const route = String(path).replace(/^\/api\//, "");
  try {
    if (method === "GET") return reply(store.get_(route));
    const out = store.post(route, JSON.parse(body));
    save();
    return reply(out);
  } catch (e) {
    if (e instanceof StoreError) return reply({ error: e.message }, e.message.includes("not found") ? 404 : 400);
    console.error(e);
    return reply({ error: "something went wrong; reset the demo" }, 500);
  }
};

addEventListener("storage", (e) => { if (e.key === KEY) store.load(start()); }); // another tab changed it
document.getElementById("reset").addEventListener("click", () => {
  storage.clear();
  location.hash = "#/memory";
  location.reload();
});
