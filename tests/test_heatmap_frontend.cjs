// Exercise the actual viewer code with a deterministic DOM/Canvas and viewport.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.style = {}; this.dataset = {};
    this.events = {}; this.value = ''; this.checked = false;
    this.context = { arcs: [], fills: 0, strokes: 0, setTransform() {},
      beginPath() { this.arcs = []; }, moveTo() {},
      arc(...args) { this.arcs.push(args); },
      fill() { this.fills++; }, stroke() { this.strokes++; } };
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  querySelector() { return null; }
  setAttribute() {}
  addEventListener(event, callback) { this.events[event] = callback; }
  getContext() { this.context.arcs = []; return this.context; }
  remove() { this.removed = true; }
}
const elements = new Map();
const document = {
  querySelector(selector) {
    if (!elements.has(selector)) elements.set(selector, new Element());
    return elements.get(selector);
  },
  querySelectorAll() { return []; },
  createElement(tag) { return new Element(tag); },
  createTextNode(text) { return text; },
};
const tileRequests = [];
let timer;
let zoom = 0.1;
let requestCount = 0;
let fetchImpl;
const item = {
  viewportToImageZoom() { return zoom; },
  imageToViewerElementCoordinates(p) { return {x: p.x * zoom, y: p.y * zoom}; },
  viewportToImageRectangle() { return {x: 0, y: 0, width: 100, height: 100}; },
};
const viewer = {
  addTiledImage(options) { tileRequests.push(options); },
  container: {clientWidth: 100, clientHeight: 100}, canvas: new Element(),
  viewport: {getZoom() { return zoom; }, getBounds() { return {}; }},
  world: {getItemCount() { return 1; }, getItemAt() { return item; }},
};
const slide = {
  id: 'case', width: 100, height: 100, mpp: [0.25, 0.5],
  levels: [{downsample: [1, 1]}, {downsample: [4, 4]}],
  overlays: [{id: 'nuclei', display_name: 'Nuclei', encoding: 'objects',
    revision: 'r1', initially_visible: true, default_opacity: 0.5,
    classes: [{id: 0, name: 'Nucleus', rgba: [255, 0, 0, 128]}]}],
};
const sandbox = {
  document, AbortController, URLSearchParams,
  localStorage: {getItem() { return null; }},
  OpenSeadragon: {Point: class {constructor(x,y) {this.x=x; this.y=y;}}},
  window: {devicePixelRatio: 2, addEventListener() {},
    clearTimeout() { timer = null; }, setTimeout(fn) {timer = fn; return 1;}},
  fetch: async (...args) => {requestCount++; return fetchImpl(...args);},
};
vm.createContext(sandbox);
let source = fs.readFileSync('src/wsi_patchkit/web/static/app.js', 'utf8');
source = source.replace('window.addEventListener("DOMContentLoaded", initialize);', `
  globalThis.testAPI = {
    setup(v,s) { viewer=v; currentSlide=s; populateOverlayControls(); },
    controls: () => overlayControls, maskSelection: cropMaskSelection, loadInitiallyVisibleOverlays,
    entries: detectionItems, drawDetections, updateDetections, fetchDetections, clearDetections
  };
`);
vm.runInContext(source, sandbox);
const api = sandbox.testAPI;

const record = {
  id: 'heat', encoding: 'heatmap', revision: 'r1', initially_visible: true,
  quantity: 'Probability', unit: '1', default_opacity: 0.6,
  display: {vmin: 0, vmax: 1, normalization: 'linear',
    colormap: [[0, 0, 255, 255], [255, 0, 0, 255]]},
};
api.setup(viewer, {...slide, overlays: [record]});
api.loadInitiallyVisibleOverlays();
assert.equal(tileRequests.length, 1, 'initially visible heatmap loads');
function styleOf(request) {
  const token = request.tileSource.match(/style\/(h[^/]+)\//)[1];
  return JSON.parse(Buffer.from(token.slice(1), 'hex').toString());
}
assert.deepEqual(styleOf(tileRequests[0]), {vmin: 0, vmax: 1});
const row = elements.get('#overlay-list').children[0];
const [header, opacity, colorbar, description, limits, apply, reset, status] = row.children;
assert.match(colorbar.style.background, /linear-gradient/);
assert.match(description.textContent, /Probability.*0 – 1/);
const lower = limits.children[0].children[0];
const upper = limits.children[1].children[0];
upper.value = '2';
apply.events.click();
assert.equal(styleOf(tileRequests.at(-1)).vmax, 2);
assert.equal(record.display.vmax, 1, 'local changes preserve upstream defaults');
assert.match(description.textContent, /0 – 2/);
const count = tileRequests.length;
lower.value = '3';
apply.events.click();
assert.equal(tileRequests.length, count, 'invalid ranges do not reload');
assert.match(status.textContent, /有效色阶/);
lower.value = '';
apply.events.click();
assert.equal(tileRequests.length, count, 'empty limits are invalid');
reset.events.click();
assert.equal(styleOf(tileRequests.at(-1)).vmax, 1);
assert.equal(lower.value, '0');
assert.equal(upper.value, '1');
assert.equal(status.textContent, '');
const controls = api.controls().get('heat');
controls.opacity.value = '0.3';
controls.opacity.events.input();
controls.checkbox.checked = false;
controls.checkbox.events.change();
controls.checkbox.checked = true;
controls.checkbox.events.change();
assert.equal(styleOf(tileRequests.at(-1)).vmax, 1);
document.querySelector('#crop-masks').checked = true;
document.querySelector('#crop-mask-mode').value = 'visible';
assert.deepEqual(JSON.parse(JSON.stringify(api.maskSelection())), {overlay_ids: [], overlay_class_ids: {}},
  'heatmaps are not exported as class masks');
api.setup(viewer, {...slide, overlays: []});
assert.equal(api.controls().size, 0);
console.log('Heatmap frontend tests passed');
