"use strict";

(() => {
  const TILE_SIZE = 256;
  const CACHE_LIMIT = 64;
  const FETCH_LIMIT = 6;
  const byId = (id) => document.getElementById(id);

  function openDraftStore() {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open("wsi-patchkit-annotations", 1);
      request.onupgradeneeded = () => request.result.createObjectStore("drafts");
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("草稿数据库被其他页面占用"));
    });
  }

  function draftTransaction(db, mode, operation) {
    return new Promise((resolve, reject) => {
      const transaction = db.transaction("drafts", mode);
      const request = operation(transaction.objectStore("drafts"));
      transaction.oncomplete = () => resolve(request.result);
      transaction.onabort = () => reject(transaction.error);
    });
  }

  function draftKey(account, slideId, layerId, revision) {
    return JSON.stringify([account, slideId, layerId, revision]);
  }

  function blankDraft() {
    return {schema_version: 1, cursor: 0, operations: []};
  }

  const editConflict = "服务器已有新版本，本地草稿已保留。可放弃草稿以载入服务器版本。";

  function maskEditUrl(slideId, {id, revision}) {
    return `/api/slides/${encodeURIComponent(slideId)}/overlays/${encodeURIComponent(id)}/mask-edits?${new URLSearchParams({revision})}`;
  }

  async function requestMaskEdit(url, owner, payload) {
    const options = {cache: "no-store", signal: AbortSignal.timeout(8000)};
    if (payload) Object.assign(options, {
      method: "PUT",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload),
    });
    let response;
    try {
      response = await window.fetch(url, options);
    } catch (_) {
      throw new Error("无法连接服务器，请检查网络后重试。");
    }
    if (!response.ok) {
      if (response.status === 409) {
        const error = await response.json().catch(() => null);
        throw new Error(error?.detail === "prediction revision has changed"
          ? "预测图层已更新，草稿仍保存在原版本。请刷新图层。"
          : editConflict);
      }
      if (response.status === 413) throw new Error("草稿超过服务器大小限制。");
      if (response.status === 400) throw new Error("服务器拒绝了掩码编辑数据。");
      throw new Error("无法访问服务器上的掩码编辑，请重试。");
    }
    if (response.headers.get("X-PatchKit-Mask-Owner") !== owner) {
      throw new Error("登录账号已变更，请刷新页面。");
    }
    const {version, ...draft} = await response.json().catch(() => null) || {};
    if ((version !== null && typeof version !== "string") || draft.schema_version !== 1
      || !Array.isArray(draft.operations) || !Number.isInteger(draft.cursor)
      || draft.cursor < 0 || draft.cursor > draft.operations.length) {
      throw new Error("服务器返回了无法读取的掩码编辑。");
    }
    return {draft, version, dirty: false};
  }

  function sameHistory(first, second) {
    return first.cursor === second.cursor
      && JSON.stringify(first.operations) === JSON.stringify(second.operations);
  }

  function cacheSnapshot(store, key, snapshot, previous) {
    if (snapshot.dirty) return store.put(snapshot, key);
    const read = store.get(key);
    read.onsuccess = () => {
      const cached = read.result;
      const unsent = cached?.dirty ? cached.draft : cached?.schema_version === 1 ? cached : null;
      // Another tab may have written its own draft during the server request.
      if (unsent && (!previous?.dirty || cached.version !== previous.version
        || !sameHistory(unsent, previous.draft))) return;
      if (snapshot.version) store.put(snapshot, key);
      else store.delete(key);
    };
    return read;
  }

  function newId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("");
  }

  function appendOperation(draft, operation) {
    draft.operations.splice(draft.cursor, draft.operations.length - draft.cursor, operation);
    draft.cursor++;
  }

  function activeOperations(draft) {
    const shapes = new Map();
    for (const operation of draft.operations.slice(0, draft.cursor)) {
      if (operation.type === "delete_polygon") shapes.delete(operation.polygon_id);
      else shapes.set(operation.id, operation);
    }
    return [...shapes.values()];
  }

  function boundsOf(operation) {
    let left = Infinity, top = Infinity, right = -Infinity, bottom = -Infinity;
    for (const [x, y] of operation.points) {
      left = Math.min(left, x);
      top = Math.min(top, y);
      right = Math.max(right, x);
      bottom = Math.max(bottom, y);
    }
    const radius = operation.radius_px ?? 0;
    return {left: left - radius, top: top - radius, right: right + radius, bottom: bottom + radius};
  }

  function intersects(tile, bounds) {
    return bounds.left < tile.x + tile.w && bounds.right > tile.x
      && bounds.top < tile.y + tile.h && bounds.bottom > tile.y;
  }

  function previewFallbackTiles(visible, cached) {
    const missing = visible.filter((tile) => !tile.prediction);
    return missing.length ? [...cached].filter((tile) => tile.prediction
      && missing.some(({x, y, w, h}) => intersects(tile, {
        left: x, top: y, right: x + w, bottom: y + h,
      }))).sort((a, b) => b.step - a.step) : [];
  }

  function classPaletteToken(classes) {
    // The IIIF style lists RGBA entries in the same order as public metadata.
    // Reserve zero for unavailable pixels, distinguished by PNG alpha.
    return classes.map((_, index) => (index + 1).toString(16).padStart(6, "0") + "ff").join("");
  }

  function readOrdinals(data) {
    const ordinals = new Uint32Array(data.length / 4);
    for (let index = 0; index < ordinals.length; index++) {
      const offset = index * 4;
      if (data[offset + 3]) {
        ordinals[index] = data[offset] * 65536 + data[offset + 1] * 256 + data[offset + 2];
      }
    }
    return ordinals;
  }

  function drawShape(context, operation, color) {
    const [first, ...rest] = operation.points;
    context.beginPath();
    context.fillStyle = color;
    context.strokeStyle = color;
    if (operation.type === "brush_stroke" && !rest.length) {
      context.arc(first[0], first[1], operation.radius_px, 0, Math.PI * 2);
      context.fill();
      return;
    }
    context.moveTo(...first);
    for (const point of rest) context.lineTo(...point);
    if (operation.type === "polygon") {
      context.closePath();
      context.fill("evenodd");
    } else {
      context.lineWidth = operation.radius_px * 2;
      context.lineCap = "round";
      context.lineJoin = "round";
      context.stroke();
    }
  }

  function applyMask(values, prediction, pixels, mode, ordinal) {
    for (let index = 0; index < values.length; index++) {
      if (pixels[index * 4 + 3] < 128) continue;
      if (mode === "erase") {
        if (values[index] === ordinal) values[index] = 0;
      } else {
        values[index] = mode === "restore_prediction" ? prediction[index] : ordinal;
      }
    }
  }

  function polygonContains(points, x, y) {
    let inside = false;
    for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
      const [ax, ay] = points[i], [bx, by] = points[j];
      if ((ay > y) !== (by > y) && x < (bx - ax) * (y - ay) / (by - ay) + ax) inside = !inside;
    }
    return inside;
  }

  function createEditor({viewer, currentItem, currentSlide, onReplace, onActive, onSaved = () => {}}) {
    const panel = byId("annotation-panel");
    const toggle = byId("annotation-toggle");
    const collapse = byId("annotation-collapse");
    const editorControls = byId("annotation-editor-controls");
    const maskTools = byId("annotation-mask-tools");
    const controls = byId("annotation-controls");
    const toolButtons = [...panel.querySelectorAll("[data-annotation-tool]")];
    const category = byId("annotation-class");
    const swatch = byId("annotation-color");
    const radius = byId("annotation-radius");
    const radiusControl = byId("annotation-radius-control");
    const undo = byId("annotation-undo");
    const redo = byId("annotation-redo");
    const submit = byId("annotation-submit");
    const discard = byId("annotation-discard");
    const status = byId("annotation-status");
    const canvas = document.createElement("canvas");
    canvas.className = "annotation-canvas";
    canvas.setAttribute("aria-hidden", "true");
    canvas.hidden = true;
    viewer.canvas.append(canvas);
    const context = canvas.getContext("2d");
    const maskCanvas = document.createElement("canvas");
    const maskContext = maskCanvas.getContext("2d", {willReadFrequently: true});

    let layer, slide, key, url, owner, activeClassId;
    let draft = blankDraft();
    // An unknown base is undefined. A confirmed absence on the server is null.
    let version;
    let dirty = false, syncing = "", notice = "";
    let tool = "paint";
    let loading = false, storageError = false, space = false;
    let frame = 0, hover = null, pointer = null, polygon = null, selected = null;
    let brushResize = null, suppressResizeMenu = false;
    let sequence = 0, dbPromise, replaced = null, order = 0;
    let hasComposite = false;
    const memory = new Map();
    const pendingSyncs = new Map();
    const tiles = new Map();
    const operationBounds = new WeakMap();

    function database() {
      dbPromise ??= openDraftStore();
      return dbPromise;
    }

    function cacheDraft(destination, snapshot) {
      const previous = memory.get(destination);
      memory.set(destination, snapshot);
      database().then((db) => draftTransaction(db, "readwrite", (store) => (
        cacheSnapshot(store, destination, snapshot, previous)
      ))).then(() => reportStorage(false), () => reportStorage(true));

      function reportStorage(failed) {
        if (destination !== key || memory.get(destination) !== snapshot || storageError === failed) return;
        storageError = failed;
        updateControls();
      }
    }

    function persist() {
      dirty = true;
      if (key) cacheDraft(key, {draft: structuredClone(draft), version, dirty});
    }

    function useDraft(snapshot) {
      draft = structuredClone(snapshot.draft);
      ({version, dirty} = snapshot);
    }

    function setReplacement(value) {
      const next = value ? layer : null;
      if (next === replaced) return;
      const previous = replaced;
      replaced = next;
      if (previous) onReplace(previous, false);
      if (next) onReplace(next, true);
    }

    function requestFrame() {
      if (!frame) frame = requestAnimationFrame(render);
    }

    function updateStatus(tileFailed = false, waitingForTiles = false) {
      const message = [layer?.record.display_name || layer?.record.id];
      if (loading) message.push("正在读取草稿");
      else {
        if (draft.cursor) message.push(`${draft.cursor} 项编辑`);
        if (syncing) message.push(syncing);
        else if (dirty) message.push("本地草稿待提交");
        else if (version) message.push("已提交到服务器");
      }
      if (notice) message.push(notice);
      if (storageError) message.push("本地缓存不可用，未提交的草稿只能保留在当前页面");
      if (tileFailed) message.push("部分预测瓦片读取失败");
      else if (waitingForTiles) message.push("正在读取预测瓦片");
      if (layer && (!layer.checkbox.checked || !Number(layer.opacity.value))) message.push("当前图层不可见");
      const setting = layer?.classSettings.find(({item}) => item.id === activeClassId);
      if (layer && !setting?.visible) {
        message.push("当前类别已隐藏");
      }
      if (tool === "erase" && setting) message.push(`擦除 ${setting.item.name}`);
      if (tool === "polygon") message.push("单击加点，回车完成");
      if (tool !== "pan") message.push("Alt + 拖动平移");
      if (brushResize) message.push(`笔刷半径 ${brushRadius()} px`);
      const text = message.filter(Boolean).join(" · ");
      if (status.textContent !== text) status.textContent = text;
    }

    function updateControls() {
      const busy = loading || Boolean(syncing);
      const setting = layer?.classSettings.find(({item}) => item.id === activeClassId);
      swatch.style.backgroundColor = setting ? `rgb(${setting.color.join(",")})` : "";
      radiusControl.hidden = !layer || !isBrushTool();
      undo.disabled = busy || draft.cursor === 0;
      redo.disabled = busy || draft.cursor === draft.operations.length;
      submit.disabled = busy || !key || !dirty || Boolean(polygon);
      discard.disabled = busy || !key || !dirty;
      category.disabled = busy;
      for (const button of toolButtons) button.disabled = busy;
      for (const button of toolButtons) button.setAttribute("aria-pressed", String(button.dataset.annotationTool === tool));
      updateStatus();
      requestFrame();
    }

    function cancelGesture() {
      const id = (pointer ?? brushResize)?.id;
      pointer = null;
      brushResize = null;
      if (id !== undefined && viewer.element.hasPointerCapture(id)) viewer.element.releasePointerCapture(id);
      polygon = null;
      hover = null;
    }

    function close() {
      if (!layer) return;
      sequence++;
      cancelGesture();
      setReplacement(false);
      for (const tile of tiles.values()) tile.controller?.abort();
      tiles.clear();
      layer = null;
      slide = null;
      key = null;
      url = null;
      selected = null;
      space = false;
      hasComposite = false;
      canvas.width = 0;
      canvas.height = 0;
      canvas.hidden = status.hidden = true;
      editorControls.disabled = true;
      maskTools.hidden = true;
      radiusControl.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      onActive(null);
    }

    async function open(nextLayer) {
      const nextSlide = currentSlide();
      if (!nextSlide || !currentItem() || nextLayer.record.encoding !== "indexed" || !nextLayer.classSettings.length) return;
      if (layer === nextLayer) return;
      close();
      const run = ++sequence;
      layer = nextLayer;
      slide = nextSlide;
      draft = blankDraft();
      version = undefined;
      dirty = false;
      notice = syncing = "";
      loading = true;
      storageError = false;
      category.replaceChildren(...layer.classSettings.map(({item}) => new Option(item.name, item.id)));
      activeClassId = layer.classSettings.find(({visible}) => visible)?.item.id ?? layer.classSettings[0].item.id;
      category.value = String(activeClassId);
      tool = "paint";
      canvas.hidden = status.hidden = false;
      editorControls.disabled = false;
      maskTools.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      onActive(layer);
      updateControls();
      let account;
      try {
        account = await window.patchkitSession;
      } catch (_) {
        if (run !== sequence) return;
        loading = false;
        storageError = true;
        notice = "无法获取登录状态，请刷新页面。";
        updateControls();
        return;
      }
      if (run !== sequence) return;
      const destination = draftKey(account?.user?.id ?? account?.username ?? null, slide.id, layer.record.id, layer.record.revision);
      key = destination;
      url = maskEditUrl(slide.id, layer.record);
      owner = account?.user?.id ?? "local";
      const pending = pendingSyncs.get(destination);
      if (pending) await pending.catch(() => {});
      if (run !== sequence) return;
      let saved = memory.get(destination);
      if (!saved?.dirty) {
        try {
          saved = await draftTransaction(await database(), "readonly", (store) => store.get(destination)) ?? saved;
        } catch (_) {
          if (run !== sequence) return;
          storageError = true;
        }
      }
      if (run !== sequence) return;
      if (saved?.schema_version === 1) saved = {draft: saved, version: undefined, dirty: true};
      if (saved?.draft?.schema_version === 1) {
        memory.set(destination, saved);
        useDraft(saved);
      }
      try {
        const remote = await requestMaskEdit(url, owner);
        if (run !== sequence) return;
        onSaved(layer, remote.version);
        if (!dirty || sameHistory(draft, remote.draft)) {
          useDraft(remote);
          cacheDraft(destination, remote);
        } else if (version === undefined && remote.version === null) {
          version = null;
        } else if (version !== remote.version) {
          notice = editConflict;
        }
      } catch (error) {
        if (run !== sequence) return;
        notice = error.message;
      }
      loading = false;
      updateControls();
    }

    async function syncDraft(message, action) {
      const run = sequence;
      const destination = key;
      const submittedLayer = layer;
      syncing = message;
      notice = "";
      updateControls();
      const task = action(url, owner).then((snapshot) => {
        cacheDraft(destination, snapshot);
        onSaved(submittedLayer, snapshot.version);
        return snapshot;
      });
      pendingSyncs.set(destination, task);
      try {
        const snapshot = await task;
        if (run === sequence) useDraft(snapshot);
      } catch (error) {
        if (run === sequence) notice = error.message;
      } finally {
        pendingSyncs.delete(destination);
        if (run === sequence) {
          syncing = "";
          updateControls();
        }
      }
    }

    async function sendDraft() {
      if (submit.disabled || pointer || brushResize) return;
      selected = null;
      const snapshot = structuredClone(draft);
      const base = version;
      await syncDraft("正在提交草稿", async (destination, accountId) => {
        let expected = base;
        if (expected === undefined) {
          const remote = await requestMaskEdit(destination, accountId);
          if (sameHistory(snapshot, remote.draft)) return remote;
          if (remote.version !== null) throw new Error(editConflict);
          expected = null;
        }
        return requestMaskEdit(destination, accountId, {...snapshot, version: expected});
      });
    }

    function commit(operation) {
      appendOperation(draft, operation);
      persist();
      updateControls();
    }

    function setTool(value) {
      cancelGesture();
      selected = null;
      tool = value;
      updateControls();
    }

    function changeStep(delta) {
      const cursor = draft.cursor + delta;
      if (loading || syncing || cursor < 0 || cursor > draft.operations.length) return;
      cancelGesture();
      selected = null;
      draft.cursor = cursor;
      persist();
      updateControls();
    }

    function finishPolygon() {
      if (!polygon || polygon.points.length < 3) return;
      const operation = polygon;
      polygon = null;
      commit(operation);
    }

    function deletePolygon() {
      if (!selected) return;
      const polygonId = selected;
      selected = null;
      commit({id: newId(), type: "delete_polygon", polygon_id: polygonId});
    }

    collapse.addEventListener("click", () => {
      const collapsed = panel.classList.toggle("is-collapsed");
      controls.hidden = collapsed;
      collapse.textContent = collapsed ? "›" : "‹";
      collapse.setAttribute("aria-expanded", String(!collapsed));
      collapse.setAttribute("aria-label", collapsed ? "展开绘图工具" : "收起绘图工具");
    });
    for (const button of toolButtons) button.addEventListener("click", () => setTool(button.dataset.annotationTool));
    category.addEventListener("change", () => {
      activeClassId = Number(category.value);
      const shape = activeOperations(draft).find(({id}) => id === selected);
      if (shape && shape.class_id !== activeClassId) {
        commit({...shape, class_id: activeClassId});
      } else updateControls();
    });
    radius.addEventListener("input", requestFrame);
    radius.addEventListener("change", () => { radius.value = String(brushRadius()); });
    undo.addEventListener("click", () => changeStep(-1));
    redo.addEventListener("click", () => changeStep(1));
    submit.addEventListener("click", sendDraft);
    discard.addEventListener("click", async () => {
      if (discard.disabled || !window.confirm("放弃本地草稿并载入服务器版本？")) return;
      cancelGesture();
      selected = null;
      await syncDraft("正在载入服务器版本", requestMaskEdit);
    });

    function screenPoint(event) {
      const rect = viewer.element.getBoundingClientRect();
      return new OpenSeadragon.Point(event.clientX - rect.left, event.clientY - rect.top);
    }

    function imagePoint(event) {
      const point = currentItem()?.viewerElementToImageCoordinates(screenPoint(event));
      return point && [point.x, point.y];
    }

    function inside([x, y]) { return x >= 0 && y >= 0 && x < slide.width && y < slide.height; }

    function clamped([x, y]) {
      return [Math.min(slide.width, Math.max(0, x)), Math.min(slide.height, Math.max(0, y))];
    }

    function brushRadius(value = Number(radius.value) || 12) {
      return Math.round(Math.max(1, Math.min(512, value)));
    }

    function isBrushTool() {
      return tool === "paint" || tool === "erase";
    }

    function findSelection(point, screen) {
      const shapes = activeOperations(draft).filter((operation) => operation.type === "polygon").reverse();
      const current = shapes.find(({id}) => id === selected);
      const candidates = current ? [current] : [];
      for (const shape of candidates) {
        const vertex = shape.points.findIndex(([x, y]) => {
          const p = currentItem().imageToViewerElementCoordinates(new OpenSeadragon.Point(x, y));
          return Math.hypot(p.x - screen.x, p.y - screen.y) <= 9;
        });
        if (vertex >= 0) return {shape, vertex};
      }
      return {shape: shapes.find(({points}) => polygonContains(points, ...point))};
    }

    function startPointer(event) {
      suppressResizeMenu = false;
      if (!layer || loading || syncing || !event.isPrimary
        || !viewer.canvas.contains(event.target) || event.target.closest(".openseadragon-overlay")) return;
      if (!pointer && !brushResize && event.altKey && event.button === 2 && isBrushTool()) {
        brushResize = {id: event.pointerId, startX: event.clientX, radius: brushRadius(), anchor: imagePoint(event)};
        suppressResizeMenu = true;
        event.preventDefault();
        event.stopPropagation();
        viewer.element.setPointerCapture(event.pointerId);
        updateStatus();
        requestFrame();
        return;
      }
      if (brushResize || space || event.altKey || tool === "pan" || event.button !== 0) return;
      const point = imagePoint(event);
      if (!point || !inside(point)) return;
      event.preventDefault();
      event.stopPropagation();
      if (tool === "polygon") {
        if (polygon?.points.length >= 3) {
          const a = currentItem().imageToViewerElementCoordinates(new OpenSeadragon.Point(...polygon.points[0]));
          const b = screenPoint(event);
          if (Math.hypot(a.x - b.x, a.y - b.y) < 9) {
            finishPolygon();
            return;
          }
        }
        polygon ??= {id: newId(), type: "polygon", class_id: activeClassId, points: []};
        polygon.points.push(point);
        updateControls();
        return;
      }
      if (tool === "select") {
        const {shape, vertex} = findSelection(point, screenPoint(event));
        selected = shape?.id ?? null;
        if (shape) {
          activeClassId = shape.class_id;
          category.value = String(activeClassId);
        }
        if (vertex !== undefined) {
          pointer = {id: event.pointerId, vertex, operation: {...shape, points: shape.points.slice()}};
        }
        updateControls();
      } else {
        const operation = {
          id: newId(), type: "brush_stroke", mode: tool, class_id: activeClassId,
          radius_px: brushRadius(), points: [point],
        };
        pointer = {id: event.pointerId, operation};
        requestFrame();
      }
      if (pointer) viewer.element.setPointerCapture(pointer.id);
    }

    function updatePointer(event) {
      if (brushResize?.id === event.pointerId) {
        event.stopPropagation();
        radius.value = String(brushRadius(brushResize.radius + event.clientX - brushResize.startX));
        updateStatus();
        requestFrame();
        return;
      }
      if (!layer || loading || space) return;
      hover = event.altKey && !pointer ? null : imagePoint(event);
      if (pointer?.id === event.pointerId) {
        event.stopPropagation();
        if (pointer.vertex !== undefined) {
          if (hover) pointer.operation.points[pointer.vertex] = clamped(hover);
        } else {
          const samples = event.getCoalescedEvents?.();
          for (const sample of samples?.length ? samples : [event]) {
            const point = imagePoint(sample);
            if (!point) continue;
            const next = clamped(point);
            const previous = pointer.operation.points.at(-1);
            if (Math.hypot(next[0] - previous[0], next[1] - previous[1]) >= 0.5) pointer.operation.points.push(next);
          }
        }
      }
      requestFrame();
    }

    function endPointer(event) {
      if (brushResize?.id === event.pointerId) {
        if (event.type === "pointerup") updatePointer(event);
        brushResize = null;
        hover = event.type === "pointerup" && !event.altKey ? imagePoint(event) : null;
        updateStatus();
        requestFrame();
        return;
      }
      if (!pointer || pointer.id !== event.pointerId) return;
      if (event.type === "pointerup") updatePointer(event);
      const {operation, vertex} = pointer;
      pointer = null;
      if (event.type !== "pointerup") {
        requestFrame();
        return;
      }
      if (vertex !== undefined) {
        const previous = activeOperations(draft).find(({id}) => id === operation.id);
        const [x, y] = operation.points[vertex], [px, py] = previous.points[vertex];
        if (x === px && y === py) { requestFrame(); return; }
      }
      commit(operation);
    }

    viewer.element.addEventListener("pointerdown", startPointer, true);
    viewer.element.addEventListener("pointermove", updatePointer, true);
    viewer.element.addEventListener("pointerup", endPointer, true);
    viewer.element.addEventListener("pointercancel", endPointer, true);
    viewer.element.addEventListener("lostpointercapture", endPointer, true);
    viewer.element.addEventListener("pointerleave", () => { hover = null; requestFrame(); });
    viewer.element.addEventListener("contextmenu", (event) => {
      if (!suppressResizeMenu || event.button !== 2) return;
      suppressResizeMenu = false;
      event.preventDefault();
      event.stopPropagation();
    }, true);
    viewer.element.addEventListener("dblclick", (event) => {
      if (layer && !space && tool !== "pan" && viewer.canvas.contains(event.target)) {
        event.preventDefault();
        event.stopPropagation();
      }
    }, true);

    document.addEventListener("keydown", (event) => {
      if (!layer || loading || syncing || event.target.closest("input, select, textarea, [contenteditable]")) return;
      if (event.key === "Alt" && !pointer) {
        hover = null;
        event.preventDefault();
        requestFrame();
      } else if (event.code === "Space" && !event.target.closest("button") && !pointer && !brushResize) {
        space = true;
        hover = null;
        event.preventDefault();
        requestFrame();
      } else if (event.key === "Escape" && (pointer || brushResize || polygon || selected)) {
        cancelGesture();
        selected = null;
        updateControls();
      } else if (event.key === "Enter" && !event.target.closest("button") && polygon) {
        finishPolygon();
        event.preventDefault();
      } else if (event.key === "Delete" && selected) {
        deletePolygon();
        event.preventDefault();
      } else if ((event.ctrlKey || event.metaKey) && ["z", "y"].includes(event.key.toLowerCase())) {
        changeStep(event.shiftKey || event.key.toLowerCase() === "y" ? 1 : -1);
        event.preventDefault();
      }
    });
    document.addEventListener("keyup", (event) => {
      if (event.code === "Space") space = false;
    });
    window.addEventListener("blur", () => {
      space = false;
      if (pointer || brushResize) { cancelGesture(); updateControls(); }
    });
    viewer.addHandler("viewport-change", requestFrame);
    viewer.addHandler("resize", requestFrame);

    function visibleTiles(item, width, height) {
      const corners = [[0, 0], [width, 0], [0, height], [width, height]]
        .map(([x, y]) => item.viewerElementToImageCoordinates(new OpenSeadragon.Point(x, y)));
      const step = Math.max(1, 2 ** Math.floor(Math.log2(1 / item.viewportToImageZoom(viewer.viewport.getZoom(true)))));
      const span = TILE_SIZE * step;
      const left = Math.max(0, Math.floor(Math.min(...corners.map(({x}) => x)) / span) * span);
      const top = Math.max(0, Math.floor(Math.min(...corners.map(({y}) => y)) / span) * span);
      const right = Math.min(slide.width, Math.ceil(Math.max(...corners.map(({x}) => x)) / span) * span);
      const bottom = Math.min(slide.height, Math.ceil(Math.max(...corners.map(({y}) => y)) / span) * span);
      const visible = [];
      for (let y = top; y < bottom; y += span) {
        for (let x = left; x < right; x += span) {
          const id = `${step}/${x}/${y}`;
          let tile = tiles.get(id);
          if (!tile) {
            const w = Math.min(span, slide.width - x), h = Math.min(span, slide.height - y);
            tile = {id, x, y, w, h, step, width: Math.ceil(w / step), height: Math.ceil(h / step)};
            tiles.set(id, tile);
          }
          tile.used = ++order;
          visible.push(tile);
        }
      }
      return visible;
    }

    async function loadTile(tile) {
      const source = [slide.id, layer.record.id, layer.record.revision].map(encodeURIComponent);
      const style = classPaletteToken(layer.classSettings);
      const url = `/iiif/3/${source[0]}/overlays/${source[1]}/revision/${source[2]}/style/${style}/`
        + `${tile.x},${tile.y},${tile.w},${tile.h}/${tile.width},${tile.height}/0/default.png`;
      const controller = new AbortController();
      tile.controller = controller;
      try {
        const response = await fetch(url, {signal: controller.signal});
        if (!response.ok) throw new Error(`预测瓦片 HTTP ${response.status}`);
        const image = await createImageBitmap(await response.blob(), {colorSpaceConversion: "none"});
        try {
          if (controller.signal.aborted) return;
          const decoded = document.createElement("canvas");
          decoded.width = tile.width;
          decoded.height = tile.height;
          const reader = decoded.getContext("2d", {willReadFrequently: true});
          reader.drawImage(image, 0, 0);
          tile.prediction = readOrdinals(reader.getImageData(0, 0, tile.width, tile.height).data);
        } finally {
          image.close();
        }
      } catch (_) {
        if (!controller.signal.aborted) tile.failedAt = Date.now();
      } finally {
        tile.controller = null;
        if (!controller.signal.aborted) requestFrame();
      }
    }

    function paintTile(tile, operations, palette, style) {
      if (tile.style === style && tile.operations.length === operations.length
        && operations.every((operation, index) => operation === tile.operations[index])) return;
      const output = tile.output ?? document.createElement("canvas");
      output.width = tile.width;
      output.height = tile.height;
      const painter = output.getContext("2d");
      const image = painter.createImageData(tile.width, tile.height);
      const values = operations.length ? tile.prediction.slice() : tile.prediction;
      for (const operation of operations) {
        maskCanvas.width = tile.width;
        maskCanvas.height = tile.height;
        const sx = tile.width / tile.w, sy = tile.height / tile.h;
        maskContext.setTransform(sx, 0, 0, sy, -tile.x * sx, -tile.y * sy);
        drawShape(maskContext, operation, "#fff");
        const pixels = maskContext.getImageData(0, 0, tile.width, tile.height).data;
        const ordinal = layer.classSettings.findIndex(({item}) => item.id === operation.class_id) + 1;
        if (!ordinal && operation.mode !== "restore_prediction") continue;
        applyMask(values, tile.prediction, pixels, operation.mode, ordinal);
      }
      for (let index = 0; index < values.length; index++) {
        const color = palette[values[index]];
        if (color) image.data.set(color, index * 4);
      }
      painter.putImageData(image, 0, 0);
      Object.assign(tile, {output, operations, style});
    }

    function renderComposite(item, width, height, operations) {
      const visible = visibleTiles(item, width, height);
      const fallback = hasComposite ? previewFallbackTiles(visible, tiles.values()) : [];
      const retained = new Set([...visible, ...fallback]);
      const unused = [];
      for (const [id, tile] of tiles) {
        if (retained.has(tile)) continue;
        if (tile.controller) { tile.controller.abort(); tiles.delete(id); }
        else unused.push(tile);
      }
      unused.sort((a, b) => a.used - b.used);
      const cacheLimit = Math.max(CACHE_LIMIT, retained.size);
      for (const tile of unused.slice(0, Math.max(0, tiles.size - cacheLimit))) tiles.delete(tile.id);

      let pending = visible.filter((tile) => tile.controller).length;
      for (const tile of visible) {
        if (pending >= FETCH_LIMIT) break;
        if (tile.prediction || tile.controller || (tile.failedAt && Date.now() - tile.failedAt < 5000)) continue;
        loadTile(tile);
        pending++;
      }

      const ready = visible.length > 0 && visible.every((tile) => tile.prediction);
      if (ready) hasComposite = true;
      if (!operations.length && !layer.record.mask_edit_version) {
        setReplacement(false);
        return;
      }
      setReplacement(hasComposite);
      if (hasComposite) {
        const palette = [null, ...layer.classSettings.map(({visible, color, alpha}) => visible ? [...color, alpha] : null)];
        const style = JSON.stringify(palette);
        context.globalAlpha = Number(layer.opacity.value);
        for (const tile of [...fallback, ...visible.filter((tile) => tile.prediction)]) {
          const relevant = operations.filter((operation) => {
            let bounds = operationBounds.get(operation);
            if (!bounds) {
              bounds = boundsOf(operation);
              if (operation !== pointer?.operation) operationBounds.set(operation, bounds);
            }
            return intersects(tile, bounds);
          });
          // An in-progress stroke mutates in place and must be rerasterized.
          if (relevant.includes(pointer?.operation)) tile.style = null;
          paintTile(tile, relevant, palette, style);
          // A transparent pixel in the replacement must clear the fallback too.
          if (fallback.length) context.clearRect(tile.x, tile.y, tile.w, tile.h);
          context.drawImage(tile.output, tile.x, tile.y, tile.w, tile.h);
        }
        context.globalAlpha = 1;
      }
      if (!hasComposite && !layer.record.mask_edit_version) {
        context.save();
        context.beginPath();
        context.rect(0, 0, slide.width, slide.height);
        context.clip();
        for (const operation of operations) {
          // The styled fallback has no class IDs to match. Apply erasure once
          // the indexed prediction and all preceding edits can be composed.
          if (operation.mode === "erase") continue;
          context.globalCompositeOperation = "destination-out";
          drawShape(context, operation, "#fff");
          if (operation.mode === "restore_prediction") continue;
          const setting = layer.classSettings.find(({item}) => item.id === operation.class_id);
          if (!setting?.visible) continue;
          context.globalCompositeOperation = "source-over";
          context.globalAlpha = Number(layer.opacity.value) * setting.alpha / 255;
          drawShape(context, operation, `rgb(${setting.color.join(",")})`);
          context.globalAlpha = 1;
        }
        context.restore();
      }
      updateStatus(visible.some(({failedAt, prediction}) => failedAt && !prediction), !ready);
    }

    function drawControls(item, pixelRatio, operations) {
      const toScreen = ([x, y]) => item.imageToViewerElementCoordinates(new OpenSeadragon.Point(x, y));
      context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
      const shape = polygon ?? operations.find(({id}) => id === selected);
      if (shape) {
        const points = shape.points.map(toScreen);
        context.beginPath();
        context.moveTo(points[0].x, points[0].y);
        for (const point of points.slice(1)) context.lineTo(point.x, point.y);
        if (polygon && hover && !space) {
          const next = toScreen(hover);
          context.lineTo(next.x, next.y);
        } else if (!polygon) context.closePath();
        const style = layer.classSettings.find(({item}) => item.id === shape.class_id);
        context.strokeStyle = style ? `rgb(${style.color.join(",")})` : "#6be2c5";
        context.lineWidth = 2;
        context.stroke();
        for (const point of points) {
          context.beginPath();
          context.arc(point.x, point.y, 4, 0, Math.PI * 2);
          context.fillStyle = "#fff";
          context.fill();
          context.stroke();
        }
      }
      const brushPoint = brushResize?.anchor ?? hover;
      if (brushPoint && !space && isBrushTool() && inside(brushPoint)) {
        const point = toScreen(brushPoint);
        const operation = pointer?.operation;
        const setting = layer.classSettings.find(({item}) => item.id === (operation?.class_id ?? activeClassId));
        const zoom = item.viewportToImageZoom(viewer.viewport.getZoom(true));
        context.beginPath();
        context.arc(point.x, point.y, Math.max(2, zoom * (operation?.radius_px ?? brushRadius())), 0, Math.PI * 2);
        if (tool === "erase") context.setLineDash([3, 3]);
        context.lineWidth = 3;
        context.strokeStyle = "#10151d";
        context.stroke();
        context.lineWidth = 1.5;
        context.strokeStyle = setting ? `rgb(${setting.color.join(",")})` : "#fff";
        context.stroke();
        if (tool === "erase") context.setLineDash([]);
      }
    }

    function render() {
      frame = 0;
      const item = currentItem();
      if (!layer || loading || !item) return;
      const {clientWidth: width, clientHeight: height} = viewer.element;
      if (!width || !height) return;
      const ratio = window.devicePixelRatio || 1;
      const pixelWidth = Math.round(width * ratio), pixelHeight = Math.round(height * ratio);
      if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
        canvas.width = pixelWidth;
        canvas.height = pixelHeight;
      }
      context.setTransform(1, 0, 0, 1, 0, 0);
      context.clearRect(0, 0, pixelWidth, pixelHeight);
      const operations = activeOperations(draft);
      if (pointer) {
        const index = operations.findIndex(({id}) => id === pointer.operation.id);
        if (index >= 0) operations[index] = pointer.operation;
        else operations.push(pointer.operation);
      }
      if (layer.checkbox.checked && Number(layer.opacity.value)) {
        const imageToScreen = (x, y) => item.imageToViewerElementCoordinates(new OpenSeadragon.Point(x, y));
        const origin = imageToScreen(0, 0);
        const x = imageToScreen(1, 0), y = imageToScreen(0, 1);
        context.setTransform((x.x - origin.x) * ratio, (x.y - origin.y) * ratio,
          (y.x - origin.x) * ratio, (y.y - origin.y) * ratio, origin.x * ratio, origin.y * ratio);
        context.imageSmoothingEnabled = false;
        renderComposite(item, width, height, operations);
      } else {
        setReplacement(false);
        hasComposite = false;
      }
      drawControls(item, ratio, operations);
    }

    return {open, close, refresh: updateControls, active: () => layer};
  }

  window.patchkitAnnotations = {createEditor};
})();
