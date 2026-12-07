const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  constructor() {
    this.value = "";
    this.hidden = true;
    this.dataset = {};
    this.children = [];
    this.listeners = {};
    this.scrollTop = 0;
    this.classList = { toggle() {} };
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  get firstElementChild() { return this.children[0]; }
  getBoundingClientRect() { return { top: 0, bottom: 500 }; }
  setAttribute() {}
  addEventListener(name, handler) { this.listeners[name] = handler; }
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
const elements = new Map();
const sandbox = {
  AbortController, URLSearchParams,
  location: { search: "" },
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
  },
  localStorage: { getItem() { return null; } },
  console: { warn() {} },
  fetch: (...args) => fetchImpl(...args),
};
vm.createContext(sandbox);
const source = fs.readFileSync("src/wsi_patchkit/web/static/app.js", "utf8")
  .replace('window.addEventListener("DOMContentLoaded", initialize);', `
    globalThis.testAPI = {
      connectSlideEvents, refreshSlideSelection, refreshSlideCatalog, applyLinkedRegion,
      loadMoreSlidesNearBottom, updateSlideSearch, slideFolder, closeSlideMenuOnOutsideClick,
      regionApplied: () => linkedRegionApplied,
      setup(filename) {
        pendingLinkedSlide = filename;
        const opened = [];
        openSlide = (record) => {
          pendingLinkedSlide = null;
          selectedSlideId = record.id;
          currentSlide = record;
          ++openSequence;
          opened.push(record);
        };
        return opened;
      }
    };
  `);
vm.runInContext(source, sandbox);
const api = sandbox.testAPI;
const flush = () => new Promise((resolve) => setImmediate(resolve));
const response = (records) => ({ ok: true, json: async () => records });

(async () => {
  const filename = "SCH_AO2664551-4-40625-51Claudin182-AIC2608371.kfb";
  const target = { id: `18.2_${filename}`, path: `18.2/${filename}` };
  sandbox.location.search = `?slide=${encodeURIComponent(filename)}`;
  const opened = api.setup(filename);
  const requests = [];
  fetchImpl = async (url) => {
    requests.push(new URL(url, "http://testserver"));
    const request = requests.at(-1);
    if (request.pathname === "/api/slide-selection") {
      const value = request.searchParams.get("slide");
      assert.ok(value === filename || value === target.id);
      return response(target);
    }
    if (request.pathname === `/api/slides/${encodeURIComponent(target.id)}/overlays`) {
      return response([]);
    }
    if (request.pathname === `/api/slides/${encodeURIComponent(target.id)}/analyses`) {
      return response([]);
    }
    assert.equal(request.pathname, "/api/slide-catalog");
    const folder = request.searchParams.get("folder");
    if (folder === "") return response({ folders: ["18.2"], records: [], has_more: false });
    if (folder === null) return response({ records: [target], has_more: false });
    assert.equal(folder, "18.2");
    if (request.searchParams.get("offset") === "0") {
      return response({ folders: ["nested"], records: [target], has_more: true });
    }
    return response({
      folders: [], records: [{ id: "next", path: "18.2/next.kfb" }], has_more: false,
    });
  };
  await api.refreshSlideSelection();
  assert.equal(opened[0], target);
  assert.deepEqual(requests.map((request) => request.pathname), ["/api/slide-selection"]);
  assert.equal(requests[0].searchParams.get("slide"), filename);
  api.applyLinkedRegion();
  assert.equal(api.regionApplied(), true, "filename links preserve crop-region targeting");

  api.connectSlideEvents();
  api.connectSlideEvents();
  assert.equal(connections.length, 1);
  assert.equal(connections[0].url, "/api/slide-events");
  const notify = connections[0].listeners["slides-changed"];
  notify();
  await flush();
  assert.deepEqual(requests.slice(1).map((request) => request.pathname), [
    "/api/slide-selection",
    `/api/slides/${encodeURIComponent(target.id)}/overlays`,
    `/api/slides/${encodeURIComponent(target.id)}/analyses`,
  ], "SSE with a closed picker refreshes the selection, overlays, and analyses");
  assert.equal(requests[1].searchParams.get("id_only"), "true");
  assert.equal(opened.length, 1);

  const menu = elements.get("#slide-menu");
  menu.hidden = false;
  api.refreshSlideCatalog();
  await flush();
  assert.equal(requests.at(-1).searchParams.get("folder"), "");
  assert.equal(requests.length, 5, "opening the picker does not fetch collapsed folders");
  const list = elements.get("#slide-list");
  const picker = { matches: (selector) => selector === ".slide-picker" };
  function toggleFolder() {
    const summary = list.firstElementChild.firstElementChild.firstElementChild;
    const event = {
      target: summary,
      preventDefault() {},
      composedPath: () => [summary, list, menu, picker, sandbox.document, sandbox.window],
    };
    summary.listeners.click(event);
    assert.notEqual(summary, list.firstElementChild.firstElementChild.firstElementChild);
    api.closeSlideMenuOnOutsideClick(event);
    assert.equal(menu.hidden, false, "rerendering a folder keeps the picker open");
  }
  toggleFolder();
  await flush();
  assert.equal(requests.at(-1).searchParams.get("folder"), "18.2");
  assert.equal(requests.at(-1).searchParams.get("limit"), "50");
  const branch = api.slideFolder("18.2");
  assert.equal(branch.records.size, 1);
  list.scrollTop = 80;
  api.loadMoreSlidesNearBottom();
  await flush();
  assert.equal(requests.at(-1).searchParams.get("offset"), "1");
  assert.deepEqual([...branch.records.keys()], [target.id, "next"]);
  assert.equal(list.scrollTop, 80);
  assert.equal(branch.hasMore, false);
  assert.deepEqual(Array.from(branch.folders), ["nested"]);

  elements.get("#slide-filter").value = "AIC2608371";
  api.updateSlideSearch();
  await flush();
  assert.equal(requests.at(-1).searchParams.get("q"), "AIC2608371");
  assert.equal(requests.at(-1).searchParams.has("folder"), false);
  elements.get("#slide-filter").value = "";
  api.updateSlideSearch();
  assert.equal(list.scrollTop, 80);
  assert.equal(branch.records.size, 2);

  const beforeChange = requests.length;
  notify();
  await flush();
  const updated = requests.slice(beforeChange);
  assert.ok(updated.some((request) => request.searchParams.get("folder") === "18.2"));
  assert.ok(updated.some((request) => request.pathname === "/api/slide-selection"));
  assert.ok(!updated.some((request) => request.searchParams.get("folder") === "18.2/nested"));
  assert.equal(branch.records.size, 2, "SSE preserves the amount already loaded");
  assert.equal(list.scrollTop, 80);
  toggleFolder();
  assert.equal(list.firstElementChild.firstElementChild.open, false);
  api.closeSlideMenuOnOutsideClick({ composedPath: () => [sandbox.document, sandbox.window] });
  assert.equal(menu.hidden, true, "a click outside still closes the picker");
  console.log("Slide selection, folder browsing, scroll loading and SSE tests passed");
})().catch((error) => { console.error(error); process.exitCode = 1; });
