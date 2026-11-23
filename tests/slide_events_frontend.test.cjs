const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  constructor() {
    this.value = "";
    this.dataset = {};
    this.classList = { toggle() {} };
  }
  append() {}
  replaceChildren() {}
  setAttribute() {}
  addEventListener() {}
  querySelectorAll() { return []; }
  querySelector() { return new Element(); }
}

const connections = [];
class EventSource {
  constructor(url) {
    this.url = url;
    this.listeners = {};
    connections.push(this);
  }
  addEventListener(name, callback) { this.listeners[name] = callback; }
}

let fetchImpl;
let retry;
const elements = new Map();
const sandbox = {
  document: {
    querySelectorAll() { return []; },
    querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, new Element());
      return elements.get(selector);
    },
    createElement() { return new Element(); },
  },
  window: {
    EventSource,
    addEventListener() {},
    clearTimeout() { retry = null; },
    setTimeout(callback) { retry = callback; return 1; },
  },
  localStorage: { getItem() { return null; } },
  console: { warn() {} },
  fetch: (...args) => fetchImpl(...args),
};
vm.createContext(sandbox);
const source = fs.readFileSync("src/wsi_patchkit/web/static/app.js", "utf8")
  .replace('window.addEventListener("DOMContentLoaded", initialize);', `
    globalThis.testAPI = {
      connectSlideEvents, refreshSlides,
      records: () => [...slides.values()],
      setup() { slideUploadButton.disabled = true; }
    };
  `);
vm.runInContext(source, sandbox);
const api = sandbox.testAPI;
const flush = () => new Promise((resolve) => setImmediate(resolve));
const response = (records) => ({ ok: true, json: async () => records });

(async () => {
  api.setup();
  api.connectSlideEvents();
  api.connectSlideEvents();
  assert.equal(connections.length, 1);
  assert.equal(connections[0].url, "/api/slide-events");

  let resolveFirst;
  let calls = 0;
  fetchImpl = (url) => {
    assert.equal(url, "/api/slides");
    calls++;
    if (calls === 1) return new Promise((resolve) => { resolveFirst = resolve; });
    return Promise.resolve(response([{ id: "new", path: "renamed.png" }]));
  };
  const notify = connections[0].listeners["slides-changed"];
  const pending = notify();
  await notify();
  await notify();
  assert.equal(calls, 1, "overlapping SSE messages share the active request");
  resolveFirst(response([]));
  await pending;
  assert.equal(calls, 2, "a change during the active request triggers reconciliation");
  assert.equal(api.records()[0].path, "renamed.png");

  fetchImpl = async () => response([{ id: "new", path: "updated.png" }]);
  await notify();
  assert.equal(api.records()[0].path, "updated.png");

  fetchImpl = async () => { throw new Error("temporary network failure"); };
  await notify();
  assert.equal(typeof retry, "function");
  fetchImpl = async () => response([]);
  await retry();
  await flush();
  assert.equal(api.records().length, 0);
  assert.equal(retry, null);
  console.log("Slide SSE refresh tests passed");
})().catch((error) => { console.error(error); process.exitCode = 1; });
