const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync("src/wsi_patchkit/web/static/annotations.js", "utf8")
  .replace("window.patchkitAnnotations = {createEditor};", `
    window.patchkitAnnotations = {
      createEditor, draftKey, classPaletteToken, readOrdinals, blankDraft,
      appendOperation, activeOperations, applyMask, previewFallbackTiles,
    };
  `);

function editorContext(globals = {}, windowOptions = {}) {
  const window = {addEventListener() {}, ...windowOptions};
  vm.runInNewContext(source, {window, AbortSignal, URLSearchParams, ...globals});
  return window.patchkitAnnotations;
}

test("prediction palette preserves class order and distinguishes class zero from missing coverage", () => {
  const {classPaletteToken, readOrdinals, applyMask} = editorContext();
  assert.equal(classPaletteToken([{item: {id: 42}}, {item: {id: 0}}]), "000001ff000002ff");
  const prediction = readOrdinals(new Uint8Array([0, 0, 2, 255, 0, 0, 0, 0, 0, 0, 1, 255]));
  const mask = new Uint8Array([0, 0, 0, 255, 0, 0, 0, 255, 0, 0, 0, 0]);
  const adjusted = prediction.slice();
  applyMask(adjusted, prediction, mask, "paint", 1);
  assert.deepEqual([...adjusted], [1, 1, 1]);
  applyMask(adjusted, prediction, mask, "restore_prediction");
  assert.deepEqual([...adjusted], [2, 0, 1]);
});

test("eraser clears only the matching effective class without revealing the original label", () => {
  const {applyMask} = editorContext();
  const prediction = Uint32Array.of(1, 2, 1, 0, 2);
  const adjusted = Uint32Array.of(2, 2, 1, 0, 2);
  const mask = new Uint8Array(adjusted.length * 4);
  for (let index = 0; index < 4; index++) mask[index * 4 + 3] = 255;
  applyMask(adjusted, prediction, mask, "erase", 2);
  assert.deepEqual([...adjusted], [0, 0, 1, 0, 2]);
  assert.deepEqual([...prediction], [1, 2, 1, 0, 2]);
});

test("zoom gaps reuse intersecting cached tiles from coarse to fine", () => {
  const {previewFallbackTiles} = editorContext();
  const coarse = {x: 0, y: 0, w: 512, h: 512, step: 2, prediction: [1]};
  const fine = {x: 256, y: 0, w: 256, h: 256, step: 1, prediction: [0]};
  const distant = {...coarse, x: 1024};
  const missing = {x: 256, y: 0, w: 512, h: 512, step: 2};
  assert.deepEqual(Array.from(previewFallbackTiles([missing], [fine, coarse, distant])), [coarse, fine]);
  assert.deepEqual(Array.from(previewFallbackTiles([fine], [coarse, distant])), []);
});

test("polygon changes and brush strokes share an ordered undo history", () => {
  const {blankDraft, appendOperation, activeOperations, draftKey} = editorContext();
  const draft = blankDraft();
  const polygon = {id: "p", type: "polygon", class_id: 0};
  const brush = {id: "b", type: "brush_stroke", class_id: 3};
  appendOperation(draft, polygon);
  appendOperation(draft, brush);
  appendOperation(draft, {...polygon, class_id: 2});
  assert.equal(activeOperations(draft)[0].class_id, 2);
  assert.equal(activeOperations(draft)[1], brush);
  draft.cursor--;
  assert.equal(activeOperations(draft)[0], polygon);
  appendOperation(draft, {id: "d", type: "delete_polygon", polygon_id: "p"});
  assert.equal(activeOperations(draft).length, 1);
  assert.equal(draft.operations.length, 3);
  assert.notEqual(draftKey("one", "slide", "layer", "r1"), draftKey("two", "slide", "layer", "r1"));
  assert.notEqual(draftKey("one", "slide", "layer", "r1"), draftKey("one", "slide", "layer", "r2"));
});

function element() {
  const listeners = new Map();
  const style = {setProperty(key, value) { this[key] = value; }};
  return {
    listeners, style, dataset: {}, value: "", textContent: "",
    setAttribute() {}, append() {}, replaceChildren() {}, closest() { return false; },
    getContext() { return {}; },
    addEventListener(name, handler) { listeners.set(name, handler); },
    emit(name, event) { return listeners.get(name)?.(event); },
  };
}

const blankServer = {schema_version: 1, cursor: 0, operations: [], version: null};
const response = (payload, status = 200, owner = "owner") => ({
  ok: status < 400, status, json: async () => payload,
  headers: new Map([["X-PatchKit-Mask-Owner", owner]]),
});
const tick = () => new Promise(setImmediate);

function setupEditor({persisted = new Map(), fetch = async () => response(blankServer), owner = "owner"} = {}) {
  const elements = new Map();
  const byId = (id) => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  };
  const buttons = Object.fromEntries(["paint", "erase", "polygon", "select", "pan"].map((tool) => {
    const button = element();
    button.dataset.annotationTool = tool;
    return [tool, button];
  }));
  byId("annotation-panel").querySelectorAll = () => Object.values(buttons);
  byId("annotation-panel").hidden = false;
  let dockCollapsed = true;
  byId("annotation-panel").classList = {toggle() { dockCollapsed = !dockCollapsed; return dockCollapsed; }};
  byId("annotation-controls").hidden = true;
  byId("annotation-radius").value = "12";
  const indexedDB = {
    open() {
      const request = {};
      queueMicrotask(() => {
        request.result = {
          transaction() {
            const transaction = {
              objectStore: () => ({
                get(key) {
                  const read = {result: persisted.get(key)};
                  queueMicrotask(() => read.onsuccess?.());
                  return read;
                },
                put(value, key) { persisted.set(key, value); return {}; },
                delete(key) { persisted.delete(key); return {}; },
              }),
            };
            queueMicrotask(() => queueMicrotask(() => transaction.oncomplete()));
            return transaction;
          },
        };
        request.onsuccess();
      });
      return request;
    },
  };
  const viewer = {element: element(), canvas: element(), addHandler() {}};
  const target = element();
  viewer.canvas.contains = (node) => node === target;
  viewer.element.getBoundingClientRect = () => ({left: 0, top: 0});
  const captured = [];
  viewer.element.setPointerCapture = (id) => captured.push(id);
  viewer.element.hasPointerCapture = () => false;
  const item = {viewerElementToImageCoordinates: (point) => point};
  const layer = {
    record: {id: "mask", revision: "r1", encoding: "indexed"},
    classSettings: [
      {item: {id: 0, name: "A"}, color: [1, 2, 3], visible: true},
      {item: {id: 7, name: "B"}, color: [4, 5, 6], visible: true},
    ],
    checkbox: {checked: true},
    opacity: {value: "0.7"},
  };
  const document = Object.assign(element(), {getElementById: byId, createElement: element});
  const {createEditor} = editorContext({
    document, indexedDB, structuredClone, crypto: globalThis.crypto,
    requestAnimationFrame: () => 1,
    OpenSeadragon: {Point: class { constructor(x, y) { Object.assign(this, {x, y}); } }},
    Option: class {},
  }, {fetch, confirm: () => true, patchkitSession: Promise.resolve({user: {id: owner}})});
  const editor = createEditor({
    viewer, currentItem: () => item, currentSlide: () => ({id: "slide", width: 100, height: 100}),
    onActive() {}, onReplace() {},
  });
  const event = {target, isPrimary: true, button: 0, pointerId: 5, clientX: 10, clientY: 12,
    stopPropagation() {}, preventDefault() {}};
  return {editor, layer, byId, buttons, viewer, event, captured, persisted};
}

test("Alt gestures pan or resize without writing drafts, while strokes retain their settings", async () => {
  const {editor, layer, byId, buttons, viewer, event, captured, persisted} = setupEditor();
  await editor.open(layer);
  assert.equal(byId("annotation-editor-controls").disabled, false);
  assert.equal(byId("annotation-mask-tools").hidden, false);
  byId("annotation-collapse").emit("click");
  assert.equal(byId("annotation-controls").hidden, false);
  assert.equal(byId("annotation-mask-tools").hidden, false);
  assert.equal(byId("annotation-radius-control").hidden, false);
  for (const tool of ["polygon", "select", "pan"]) {
    buttons[tool].emit("click");
    assert.equal(byId("annotation-radius-control").hidden, true);
  }
  buttons.paint.emit("click");
  assert.equal(byId("annotation-radius-control").hidden, false);
  const panEvent = {
    ...event, altKey: true,
    stopPropagation() { assert.fail("Alt drag must reach the viewer"); },
    preventDefault() { assert.fail("Alt pointer gesture must reach the viewer"); },
  };
  viewer.element.emit("pointerdown", panEvent);
  viewer.element.emit("pointermove", {...panEvent, clientX: 30});
  // Releasing Alt before the mouse button still finishes the same pan gesture.
  viewer.element.emit("pointerup", {...panEvent, type: "pointerup", altKey: false, clientX: 40});
  assert.deepEqual(captured, []);
  assert.equal(byId("annotation-undo").disabled, true);
  const resizeEvent = {...event, altKey: true, button: 2};
  viewer.element.emit("pointerdown", resizeEvent);
  viewer.element.emit("pointermove", {...resizeEvent, clientX: 40});
  assert.equal(byId("annotation-radius").value, "42");
  assert.match(byId("annotation-status").textContent, /笔刷半径 42 px/);
  viewer.element.emit("pointermove", {...resizeEvent, clientX: -10});
  assert.equal(byId("annotation-radius").value, "1");
  viewer.element.emit("pointermove", {...resizeEvent, clientX: 800});
  assert.equal(byId("annotation-radius").value, "512");
  viewer.element.emit("pointerup", {...resizeEvent, type: "pointerup", altKey: false, clientX: 30});
  assert.equal(byId("annotation-radius").value, "32");
  assert.equal(byId("annotation-undo").disabled, true);
  assert.equal(persisted.size, 0);
  let menuSuppressed = false;
  const menu = {...resizeEvent, altKey: false, preventDefault() { menuSuppressed = true; }};
  viewer.element.emit("contextmenu", menu);
  assert.equal(menuSuppressed, true);
  menuSuppressed = false;
  viewer.element.emit("pointerdown", {...resizeEvent, altKey: false});
  viewer.element.emit("contextmenu", menu);
  assert.equal(menuSuppressed, false);
  viewer.element.emit("pointerdown", event);
  byId("annotation-class").value = "7";
  byId("annotation-class").emit("change");
  viewer.element.emit("pointerup", {...event, type: "pointerup", clientX: 20});
  assert.deepEqual(captured, [5, 5]);
  await tick();
  const [{draft}] = persisted.values();
  assert.equal(draft.operations.length, 1);
  assert.equal(draft.operations[0].class_id, 0);
  assert.equal(draft.operations[0].radius_px, 32);
  assert.deepEqual(draft.operations[0].points, [[10, 12], [20, 12]]);
  byId("annotation-undo").emit("click");
  await tick();
  editor.close();
  assert.equal(byId("annotation-panel").hidden, false);
  assert.equal(byId("annotation-editor-controls").disabled, true);
  assert.equal(byId("annotation-mask-tools").hidden, true);
  assert.equal(byId("annotation-controls").hidden, false);
  assert.equal(byId("annotation-radius-control").hidden, true);
  await editor.open(layer);
  assert.equal(byId("annotation-undo").disabled, true);
  assert.equal(byId("annotation-redo").disabled, false);
  byId("annotation-redo").emit("click");
  assert.match(byId("annotation-status").textContent, /1 项编辑/);
  buttons.erase.emit("click");
  assert.equal(byId("annotation-radius-control").hidden, false);
  byId("annotation-class").value = "7";
  byId("annotation-class").emit("change");
  viewer.element.emit("pointerdown", event);
  byId("annotation-class").value = "0";
  byId("annotation-class").emit("change");
  viewer.element.emit("pointerup", {...event, type: "pointerup", clientX: 20});
  await tick();
  const [{draft: updated}] = persisted.values();
  assert.equal(updated.operations[1].mode, "erase");
  assert.equal(updated.operations[1].class_id, 7);
  byId("annotation-undo").emit("click");
  assert.match(byId("annotation-status").textContent, /1 项编辑/);
});

function stroke({viewer, event}) {
  viewer.element.emit("pointerdown", event);
  viewer.element.emit("pointerup", {...event, type: "pointerup", clientX: 20});
}

test("offline drafts survive reload and submit their history and undo cursor when reconnected", async () => {
  let online = false, remote = blankServer;
  const uploads = [];
  const fetch = async (url, options) => {
    assert.equal(url, "/api/slides/slide/overlays/mask/mask-edits?revision=r1");
    assert.equal(options.cache, "no-store");
    if (!online) throw new TypeError("offline");
    if (options.method === "PUT") {
      assert.equal(options.headers["Content-Type"], "application/json");
      const payload = JSON.parse(options.body);
      assert.equal(payload.version, remote.version);
      uploads.push(payload);
      remote = {...payload, version: "saved"};
    }
    return response(remote);
  };
  const first = setupEditor({fetch});
  await first.editor.open(first.layer);
  stroke(first);
  first.byId("annotation-undo").emit("click");
  await tick();

  const reloaded = setupEditor({fetch, persisted: first.persisted});
  await reloaded.editor.open(reloaded.layer);
  assert.equal(reloaded.byId("annotation-redo").disabled, false);
  assert.equal(reloaded.byId("annotation-submit").disabled, false);
  await reloaded.byId("annotation-submit").emit("click");
  assert.match(reloaded.byId("annotation-status").textContent, /无法连接服务器/);
  assert.equal(reloaded.byId("annotation-submit").disabled, false);
  online = true;
  await reloaded.byId("annotation-submit").emit("click");
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0].cursor, 0);
  assert.equal(uploads[0].operations.length, 1);
  assert.equal(reloaded.byId("annotation-submit").disabled, true);
  assert.match(reloaded.byId("annotation-status").textContent, /已提交到服务器/);
  await tick();

  online = false;
  const cached = setupEditor({fetch, persisted: first.persisted});
  await cached.editor.open(cached.layer);
  assert.equal(cached.byId("annotation-redo").disabled, false);
  assert.equal(cached.byId("annotation-submit").disabled, true);
  const otherAccount = setupEditor({fetch, persisted: first.persisted, owner: "other"});
  await otherAccount.editor.open(otherAccount.layer);
  assert.equal(otherAccount.byId("annotation-redo").disabled, true);
  online = true;
  const otherBrowser = setupEditor({fetch});
  await otherBrowser.editor.open(otherBrowser.layer);
  assert.equal(otherBrowser.byId("annotation-redo").disabled, false);
  assert.equal(otherBrowser.byId("annotation-submit").disabled, true);
});

test("conflicting writes keep the local draft until the user restores the server version", async () => {
  let remote = blankServer;
  const fetch = async (_, options) => {
    if (options.method === "PUT") {
      const payload = JSON.parse(options.body);
      assert.equal(payload.version, null);
      return response({detail: "mask edit version has changed"}, 409);
    }
    return response(remote);
  };
  const {editor, layer, byId, persisted, viewer, event} = setupEditor({fetch});
  await editor.open(layer);
  stroke({viewer, event});
  remote = {...blankServer, version: "updated"};
  await byId("annotation-submit").emit("click");
  assert.match(byId("annotation-status").textContent, /服务器已有新版本/);
  assert.equal(byId("annotation-undo").disabled, false);
  assert.equal([...persisted.values()][0].dirty, true);
  await byId("annotation-discard").emit("click");
  await tick();
  assert.equal(byId("annotation-undo").disabled, true);
  assert.equal(byId("annotation-discard").disabled, true);
  assert.equal([...persisted.values()][0].version, "updated");
});

test("legacy local histories are preserved without assuming the server version as their base", async () => {
  const oldDraft = {schema_version: 1, cursor: 0, operations: [{id: "old"}]};
  const key = JSON.stringify(["owner", "slide", "mask", "r1"]);
  const persisted = new Map([[key, oldDraft]]);
  const fetch = async (_, {method}) => {
    assert.equal(method, undefined);
    return response({...blankServer, version: "existing"});
  };
  const {editor, layer, byId} = setupEditor({fetch, persisted});
  await editor.open(layer);
  assert.equal(byId("annotation-redo").disabled, false);
  await byId("annotation-submit").emit("click");
  assert.match(byId("annotation-status").textContent, /服务器已有新版本/);
  assert.deepEqual(persisted.get(key), oldDraft);
});

test("a completed submission does not clear another tab's pending local edit", async () => {
  let resolveUpload;
  const fetch = async (_, {method, body}) => {
    if (method === "PUT") {
      return new Promise((resolve) => {
        resolveUpload = () => resolve(response({...JSON.parse(body), version: "saved"}));
      });
    }
    return response(blankServer);
  };
  const first = setupEditor({fetch});
  const second = setupEditor({fetch, persisted: first.persisted});
  await first.editor.open(first.layer);
  await second.editor.open(second.layer);
  stroke(first);
  const upload = first.byId("annotation-submit").emit("click");
  stroke(second);
  await tick();
  const [unsent] = first.persisted.values();
  first.editor.close();
  resolveUpload();
  await upload;
  await tick();
  assert.equal([...first.persisted.values()][0], unsent);
});

test("a stale account tab does not apply or cache edits returned for another account", async () => {
  const {editor, layer, byId, persisted} = setupEditor({
    fetch: async () => response({...blankServer, version: "other-edit"}, 200, "other"),
  });
  await editor.open(layer);
  assert.match(byId("annotation-status").textContent, /登录账号已变更/);
  assert.equal(byId("annotation-submit").disabled, true);
  assert.equal(persisted.size, 0);
});
