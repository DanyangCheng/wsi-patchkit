const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.className = "";
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.open = false;
    this.type = "";
    this._textContent = "";
  }
  get textContent() {
    return this._textContent;
  }
  set textContent(value) {
    this._textContent = String(value);
  }
  set innerHTML(_) {
    throw new Error("innerHTML must never be used to render analysis content");
  }
  append(...nodes) {
    this.children.push(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = nodes;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  addEventListener(name, handler) {
    this.listeners[name] = handler;
  }
  findAll(predicate, results = []) {
    if (predicate(this)) results.push(this);
    for (const child of this.children) {
      if (child instanceof Element) child.findAll(predicate, results);
    }
    return results;
  }
  allText() {
    return [this._textContent, ...this.children.map((c) => (c instanceof Element ? c.allText() : String(c)))].join(" ");
  }
}

const source = fs.readFileSync("src/wsi_patchkit/web/static/analyses.js", "utf8");

function loadAnalyses({ clipboard } = {}) {
  let nextTimer = 1;
  const timers = new Map();
  const document = {
    createElement: (tag) => new Element(tag),
  };
  const window = {
    navigator: clipboard ? { clipboard } : {},
    setTimeout(fn) {
      const id = nextTimer++;
      timers.set(id, fn);
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  };
  vm.runInNewContext(source, { window, document, Promise });
  return {
    api: window.patchkitAnalyses,
    flushTimers() {
      for (const fn of [...timers.values()]) fn();
      timers.clear();
    },
  };
}

function setupRenderer(options) {
  const { api, flushTimers } = loadAnalyses(options);
  const section = new Element("details");
  const count = new Element("span");
  const list = new Element("div");
  const renderer = api.createRenderer({ section, count, list });
  return { api, renderer, section, count, list, flushTimers };
}

test("hides section when empty and renders all primitive blocks via textContent only", () => {
  const { renderer, section, count, list } = setupRenderer();
  renderer.render([]);
  assert.equal(section.hidden, true);
  assert.equal(count.textContent, "");
  assert.equal(list.children.length, 0);

  const sample = {
    id: "ki67",
    display_name: "Ki-67 量化结果",
    cache_token: "tok1",
    summary: "阳性率 42.8%",
    overlay_id: "nuclei",
    initially_expanded: true,
    blocks: [
      {
        type: "kv",
        title: "核心指标",
        items: [{ label: "阳性率", value: "42.8%", note: "< 50% 阈值" }],
      },
      {
        type: "table",
        title: "分区",
        columns: ["区域", "数值"],
        rows: [["核心", "45.2%"]],
      },
      {
        type: "text",
        tone: "warning",
        text: "<script>alert(1)</script> & < 1%",
      },
      {
        type: "list",
        items: ["说明 1", "说明 2"],
      },
    ],
    provenance: { pipeline: "quant-v1" },
  };

  renderer.render([sample], new Set());
  assert.equal(section.hidden, false);
  assert.equal(count.textContent, "(1)");
  assert.equal(list.children.length, 1);

  const card = list.children[0];
  assert.equal(card.open, true);
  const [notice] = card.findAll((el) => el.className === "analysis-edit-notice");
  assert.equal(notice.hidden, true);
  assert.match(card.allText(), /<script>alert\(1\)<\/script> & < 1%/);
  assert.match(card.allText(), /42\.8%/);
  assert.match(card.allText(), /quant-v1/);
});

test("preserves user collapse state across refreshes and toggles mask edit notice", () => {
  const { renderer, list } = setupRenderer();
  const base = {
    id: "qc",
    display_name: "质控",
    cache_token: "v1",
    overlay_id: "mask",
    initially_expanded: true,
    blocks: [{ type: "text", text: "first" }],
  };

  renderer.render([base], new Set());
  const firstCard = list.children[0];
  assert.equal(firstCard.open, true);
  firstCard.open = false;

  // Same token reuses card DOM node while updating edit notice.
  renderer.render([base], new Set(["mask"]));
  assert.equal(list.children[0], firstCard);
  assert.equal(firstCard.open, false);
  const [notice] = firstCard.findAll((el) => el.className === "analysis-edit-notice");
  assert.equal(notice.hidden, false);

  // Changed token rebuilds card while preserving the user's collapsed state.
  renderer.render([{ ...base, cache_token: "v2", blocks: [{ type: "text", text: "second" }] }], new Set());
  const updatedCard = list.children[0];
  assert.notEqual(updatedCard, firstCard);
  assert.equal(updatedCard.open, false);
  const [updatedNotice] = updatedCard.findAll((el) => el.className === "analysis-edit-notice");
  assert.equal(updatedNotice.hidden, true);
});

test("copy button writes formatted plain text without toggling details", async () => {
  const copied = [];
  const { renderer, list, flushTimers } = setupRenderer({
    clipboard: {
      async writeText(text) {
        copied.push(text);
      },
    },
  });
  renderer.render([
    {
      id: "summary",
      display_name: "定量摘要",
      summary: "正常",
      cache_token: "t1",
      blocks: [
        { type: "kv", title: "指标", items: [{ label: "密度", value: "120/mm²" }] },
        { type: "table", columns: ["A", "B"], rows: [["1", "2"]] },
      ],
    },
  ]);

  const card = list.children[0];
  const [button] = card.findAll((el) => el.className === "analysis-copy-button");
  let prevented = false;
  let stopped = false;
  button.listeners.click({
    preventDefault() { prevented = true; },
    stopPropagation() { stopped = true; },
  });
  await new Promise(setImmediate);

  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.equal(copied.length, 1);
  assert.match(copied[0], /定量摘要/);
  assert.match(copied[0], /密度: 120\/mm²/);
  assert.match(copied[0], /A\tB\n1\t2/);
  assert.equal(button.textContent, "已复制");
  flushTimers();
  assert.equal(button.textContent, "复制");
});
