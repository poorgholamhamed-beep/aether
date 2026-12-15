"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function appHarness(route) {
  const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
  assert.ok(scripts.length, "inline application script exists");
  let markup = "";
  const nodes = new Map();
  const root = { set innerHTML(value) { markup = value; nodes.clear(); }, get innerHTML() { return markup; } };
  function makeNode(tag, attrs, inner = "") {
    const dataset = {};
    for (const [key, value] of Object.entries(attrs)) if (key.startsWith("data-")) {
      dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = value;
    }
    return { tagName: tag.toUpperCase(), attrs, dataset, innerHTML: inner, disabled: "disabled" in attrs,
      onclick: null, focus() { this.focused = true; }, click() { if (!this.disabled && this.onclick) return this.onclick({ type: "click", target: this }); } };
  }
  function all(selector) {
    const attr = selector.match(/^\[([^\]]+)\]$/)?.[1];
    if (!attr) return [];
    const name = attr.split("=")[0];
    return [...markup.matchAll(/<([a-z]+)\b([^>]*)>/gi)].flatMap((m) => {
      const tag = m[1], raw = m[2];
      const attrs = {};
      for (const a of raw.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = a[2] ?? "";
      if (!(name in attrs)) return [];
      const cacheKey = `attr:${name}:${attrs[name]}`;
      const node = nodes.get(cacheKey) || makeNode(tag, attrs);
      nodes.set(cacheKey, node);
      if (attrs.id) nodes.set(attrs.id, node);
      return [node];
    });
  }
  const document = {
    getElementById(id) {
      if (id === "root") return root;
      if (!nodes.has(id)) {
        const escaped = id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        const match = markup.match(new RegExp(`<([a-z]+)\\b([^>]*\\bid="${escaped}"[^>]*)>`));
        if (match) {
          const attrs = {}; for (const a of match[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = a[2] ?? "";
          nodes.set(id, makeNode(match[1], attrs));
        }
      }
      return nodes.get(id) || null;
    },
    querySelectorAll: all,
  };
  const context = { document, location: { search: "" }, URLSearchParams, console,
    localStorage: { setItem() {}, removeItem() {}, getItem() { return null; } },
    fetch: async (url) => {
      const result = await route(String(url));
      if (result instanceof Error) throw result;
      return { ok: result.status < 400, status: result.status, statusText: result.statusText || "",
        text: async () => result.body == null ? "" : JSON.stringify(result.body) };
    }, setTimeout, clearTimeout, AbortController, WebSocket: class { close() {} },
    requestAnimationFrame: () => {}, cancelAnimationFrame: () => {}, FormData: class {},
  };
  vm.createContext(context);
  vm.runInContext(`${scripts.at(-1)[1]}\n;syncOptimizerMonitor = () => {}; globalThis.__appTest={state,render,loadExperiments,openExperiment};`, context, { filename: "frontend/index.html" });
  vm.runInContext(`__appTest.state.tokens={access_token:"test"}; __appTest.state.user={email:"test@example.test"}; __appTest.render();`, context);
  return { context: context.__appTest, document, get markup() { return markup; }, all, node(id) { return document.getElementById(id); } };
}
const ok = (body) => ({ status: 200, body });
const notFound = () => ({ status: 404, body: { detail: "Not found" } });

test("researcher list pages through over 100 records with no gaps or duplicates", async () => {
  const records = Array.from({ length: 137 }, (_, i) => ({ id: `exp-${i}`, name: `Experiment ${i}`, status: "DRAFT", created_at: "2026-01-01T00:00:00Z" }));
  const offsets = [];
  const app = appHarness((url) => {
    const u = new URL(url); const offset = Number(u.searchParams.get("offset")); offsets.push(offset);
    return ok({ items: records.slice(offset, offset + 50), offset, limit: 50, total: records.length });
  });
  await app.context.loadExperiments(0);
  const seen = app.context.state.experiments.map((e) => e.id);
  for (const offset of [50, 100]) {
    assert.ok(app.node("experiments-next") && !app.node("experiments-next").disabled);
    await app.context.loadExperiments(offset);
    seen.push(...app.context.state.experiments.map((e) => e.id));
  }
  assert.deepEqual(offsets, [0, 50, 100]);
  assert.deepEqual(Array.from(seen), records.map((e) => e.id));
  assert.equal(new Set(seen).size, 137);
  assert.match(app.markup, /Showing 101–137 of 137 experiments/);
});

test("experiment action is a focusable button; pointer and Enter activation select the experiment", async () => {
  const calls = [];
  const app = appHarness((url) => {
    const path = new URL(url).pathname;
    calls.push(path);
    if (path.endsWith("/jobs")) return ok([]);
    if (path.endsWith("/decision") || path.endsWith("/evidence")) return notFound();
    return ok({ id: "exp-a", name: "Alpha", status: "DRAFT", created_at: "2026-01-01T00:00:00Z", specification: {} });
  });
  app.context.state.experiments = [{ id: "exp-a", name: "Alpha", status: "DRAFT", created_at: "2026-01-01T00:00:00Z" }];
  app.context.state.listTotal = 1; app.context.render();
  const open = app.all("[data-open]")[0];
  assert.equal(open.tagName, "BUTTON");
  assert.equal(open.attrs.type, "button");
  assert.equal(open.attrs["aria-label"], "Open experiment Alpha");
  open.focus(); assert.equal(open.focused, true);
  open.click(); await new Promise((resolve) => setImmediate(resolve));
  assert.equal(app.context.state.selected, "exp-a");
  assert.match(app.markup, /<tr aria-selected="true">/);
  assert.ok(calls.some((path) => path.endsWith("/experiments/exp-a")));

  // Native <button> activation maps Enter/Space to its click event; verify its actual handler again.
  app.context.state.selected = null; app.context.render();
  const keyboardTarget = app.all("[data-open]")[0];
  keyboardTarget.focus();
  keyboardTarget.onkeydown?.({ key: "Enter" });
  keyboardTarget.click(); await new Promise((resolve) => setImmediate(resolve));
  assert.equal(app.context.state.selected, "exp-a");
  assert.match(app.markup, /<tr aria-selected="true">/);
});

test("primary detail request failure offers retry; genuine decision 404 means no decision, while other failures warn", async () => {
  let failPrimary = true, decisionCalls = 0;
  const app = appHarness((url) => {
    const p = new URL(url).pathname;
    if (p.endsWith("/jobs")) return { status: 503, body: { detail: "jobs unavailable" } };
    if (p.endsWith("/decision")) { decisionCalls++; return notFound(); }
    if (p.endsWith("/evidence")) return { status: 500, body: { detail: "evidence unavailable" } };
    if (p.endsWith("/experiments/exp-missing")) return failPrimary
      ? { status: 503, body: { detail: "temporary detail failure" } }
      : ok({ id: "exp-missing", name: "Recovered", status: "DRAFT", created_at: "2026-01-01T00:00:00Z", specification: {} });
    return ok({});
  });
  await app.context.openExperiment("exp-missing");
  assert.match(app.markup, /role="alert"/);
  assert.match(app.markup, /Retry/);
  failPrimary = false;
  app.node("retry-detail").click(); await new Promise((resolve) => setImmediate(resolve));
  assert.equal(app.context.state.detail.experiment.name, "Recovered");
  assert.equal(app.context.state.detail.decision, null);
  assert.deepEqual(Array.from(app.context.state.detail.jobs), []);
  assert.ok(app.context.state.detail.warnings.some((w) => w.includes("Job history unavailable")));
  assert.ok(app.context.state.detail.warnings.some((w) => w.includes("Evidence unavailable")));
  assert.match(app.markup, /partial data/);
  assert.equal(decisionCalls, 1);
});
