(() => {
  "use strict";

  const cropSizeStorageKey = "wsi-patchkit.crop-size";
  const menuButton = document.querySelector("#slide-menu-button");
  const menu = document.querySelector("#slide-menu");
  const currentSlideLabel = document.querySelector("#current-slide");
  const slideFilter = document.querySelector("#slide-filter");
  const slideCount = document.querySelector("#slide-count");
  const slideList = document.querySelector("#slide-list");
  const slideEmpty = document.querySelector("#slide-empty");
  const slideUploadButton = document.querySelector("#slide-upload-button");
  const slideUploadInput = document.querySelector("#slide-upload-input");
  const slideUploadStatus = document.querySelector("#slide-upload-status");
  const slider = document.querySelector("#zoom-slider");
  const zoomLabel = document.querySelector("#zoom-label");
  const coordinateLabel = document.querySelector("#coordinate-label");
  const emptyState = document.querySelector("#empty-state");
  const statusMessage = document.querySelector("#status-message");
  const scale = document.querySelector("#scale");
  const scaleLabel = document.querySelector("#scale-label");
  const scaleBar = document.querySelector("#scale-bar");
  const cropTool = document.querySelector("#crop-tool");
  const cropPanel = document.querySelector("#crop-panel");
  const cropClose = document.querySelector("#crop-close");
  const cropX = document.querySelector("#crop-x");
  const cropY = document.querySelector("#crop-y");
  const cropWidth = document.querySelector("#crop-width");
  const cropHeight = document.querySelector("#crop-height");
  const cropLevel = document.querySelector("#crop-level");
  const cropLevelMpp = document.querySelector("#crop-level-mpp");
  const cropFormat = document.querySelector("#crop-format");
  const cropFilename = document.querySelector("#crop-filename");
  const cropSave = document.querySelector("#crop-save");
  const cropStatus = document.querySelector("#crop-status");
  const cropOverlay = document.querySelector("#crop-overlay");
  const cropOverlaySize = document.querySelector("#crop-overlay-size");
  const overlayPanel = document.querySelector("#overlay-panel");
  const overlayDockToggle = document.querySelector("#overlay-dock-toggle");
  const overlayDockBody = document.querySelector("#overlay-dock-body");
  const overlayCount = document.querySelector("#overlay-count");
  const overlayList = document.querySelector("#overlay-list");
  const analysisSection = document.querySelector("#analysis-section");
  const analysisCount = document.querySelector("#analysis-count");
  const analysisList = document.querySelector("#analysis-list");
  const annotationToggle = document.querySelector("#annotation-toggle");

  let selectedSlideId = null;
  let currentSlide = null;
  let viewer = null;
  let openSequence = 0;
  let slideRequestController = null;
  const expandedFolders = new Set();
  const cropListeners = new Set();
  function notifyCropChange() { for (const listener of cropListeners) listener(); }
  let cropActive = false;
  let cropOverlayAdded = false;
  let overlayItems = new Map();
  let overlayControls = new Map();
  let annotationEditor = null;
  let previewOverlayId = null;
  let overlayRefreshSequence = 0;
  let analysisRefreshSequence = 0;
  const analysisRenderer = window.patchkitAnalyses?.createRenderer({
    section: analysisSection,
    count: analysisCount,
    list: analysisList,
  }) || null;
  const detectionItems = new Map();
  let detectionTimer = null;

  function clearDetections() {
    window.clearTimeout(detectionTimer);
    for (const entry of detectionItems.values()) {
      entry.controller?.abort();
      entry.canvas.remove();
    }
    detectionItems.clear();
  }

  function detectionZoom() {
    const item = currentItem();
    if (!item || !currentSlide?.mpp) return null;
    const zoom = item.viewportToImageZoom(viewer.viewport.getZoom(true));
    const level = currentSlide.levels[Math.min(1, currentSlide.levels.length - 1)];
    const threshold = Math.min(...level.downsample);
    return Number.isFinite(zoom) && zoom > 0 && 1 / zoom <= threshold * (1 + 1e-6)
      ? zoom : null;
  }

  function drawDetections(entry) {
    const canvas = entry.canvas;
    const width = viewer.container.clientWidth;
    const height = viewer.container.clientHeight;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    const item = currentItem();
    if (!entry.checkbox.checked || !detectionZoom() || !item) return;
    const radius = Number(entry.radius.value);
    // The image-to-screen map is affine. Compute it once per frame rather than
    // invoking OpenSeadragon's coordinate helpers for every nucleus.
    const origin = item.imageToViewerElementCoordinates(new OpenSeadragon.Point(0, 0));
    const unitX = item.imageToViewerElementCoordinates(new OpenSeadragon.Point(1, 0));
    const unitY = item.imageToViewerElementCoordinates(new OpenSeadragon.Point(0, 1));
    const groups = new Map(entry.settings.map((s) => [s.item.id, []]));
    for (const [classId, x, y] of entry.points) {
      const px = x / currentSlide.mpp[0];
      const py = y / currentSlide.mpp[1];
      const point = {
        x: origin.x + px * (unitX.x - origin.x) + py * (unitY.x - origin.x),
        y: origin.y + px * (unitX.y - origin.y) + py * (unitY.y - origin.y),
      };
      if (point.x >= -radius && point.y >= -radius &&
          point.x <= width + radius && point.y <= height + radius) {
        groups.get(classId)?.push(point);
      }
    }
    for (const setting of entry.settings) {
      if (!setting.visible) continue;
      context.globalAlpha = Number(entry.opacity.value) * setting.alpha / 255;
      context.fillStyle = context.strokeStyle = `rgb(${setting.color.join(",")})`;
      context.lineWidth = 1.5;
      context.beginPath();
      for (const p of groups.get(setting.item.id)) {
        context.moveTo(p.x + radius, p.y);
        context.arc(p.x, p.y, radius, 0, Math.PI * 2);
      }
      if (entry.shape.value === "hollow") context.stroke();
      else context.fill();
    }
  }

  async function fetchDetections(entry) {
    entry.controller?.abort();
    if (!entry.checkbox.checked || !detectionZoom()) return;
    const controller = new AbortController();
    entry.controller = controller;
    const slide = currentSlide;
    const item = currentItem();
    const zoom = detectionZoom();
    const rect = item.viewportToImageRectangle(viewer.viewport.getBounds(true));
    const padding = 32 / zoom;
    const queryBounds = [
      Math.max(0, rect.x - padding) * slide.mpp[0],
      Math.max(0, rect.y - padding) * slide.mpp[1],
      Math.min(slide.width, rect.x + rect.width + padding) * slide.mpp[0],
      Math.min(slide.height, rect.y + rect.height + padding) * slide.mpp[1],
    ];
    if (queryBounds[0] >= queryBounds[2] || queryBounds[1] >= queryBounds[3]) {
      entry.points = [];
      drawDetections(entry);
      return;
    }
    entry.status.textContent = "正在加载局部检测点…";
    const points = [];
    try {
      let cursor = 0;
      do {
        const params = new URLSearchParams({
          bounds_um: queryBounds.join(","), downsample: String(1 / zoom),
          revision: entry.record.revision, after: String(cursor), limit: "10000",
        });
        const response = await fetch(
          `/api/slides/${encodeURIComponent(slide.id)}/detections/` +
          `${encodeURIComponent(entry.record.id)}/points?${params}`,
          { signal: controller.signal },
        );
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const result = await response.json();
        if (controller.signal.aborted || currentSlide !== slide) return;
        points.push(...result.points);
        cursor = result.next_cursor;
        // Draw after all pages arrive, avoiding repeated full redraws in dense regions.
      } while (cursor !== null);
      entry.points = points;
      drawDetections(entry);
      entry.status.textContent = `局部 ${entry.points.length.toLocaleString()} 个点`;
    } catch (error) {
      if (error.name !== "AbortError" && !controller.signal.aborted && currentSlide === slide) {
        entry.status.textContent = `检测点加载失败：${error.message}`;
      }
    }
  }

  function updateDetections() {
    window.clearTimeout(detectionTimer);
    for (const entry of detectionItems.values()) {
      entry.controller?.abort();
      if (!detectionZoom() || !entry.checkbox.checked) {
        entry.points = [];
        entry.status.textContent = entry.checkbox.checked
          ? "放大至 Level 0–1 显示检测点" : "检测图层已关闭";
      }
      drawDetections(entry);
    }
    detectionTimer = window.setTimeout(() => {
      for (const entry of detectionItems.values()) fetchDetections(entry);
    }, 120);
  }

  function makePanelMovable(panel) {
    const handle = panel.querySelector("[data-panel-drag-handle]");
    if (!handle) return;
    let offsetX = 0;
    let offsetY = 0;

    const move = (event) => {
      const width = panel.offsetWidth;
      const height = panel.offsetHeight;
      const left = Math.min(
        Math.max(0, event.clientX - offsetX),
        Math.max(0, window.innerWidth - width),
      );
      const top = Math.min(
        Math.max(0, event.clientY - offsetY),
        Math.max(0, window.innerHeight - height),
      );
      panel.style.left = `${left}px`;
      panel.style.top = `${top}px`;
    };

    const end = (event) => {
      handle.classList.remove("dragging");
      if (handle.hasPointerCapture(event.pointerId)) {
        handle.releasePointerCapture(event.pointerId);
      }
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", end);
      handle.removeEventListener("pointercancel", end);
    };

    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.target.closest("button, input, select")) return;
      const bounds = panel.getBoundingClientRect();
      panel.style.position = "fixed";
      panel.style.left = `${bounds.left}px`;
      panel.style.top = `${bounds.top}px`;
      panel.style.right = "auto";
      offsetX = event.clientX - bounds.left;
      offsetY = event.clientY - bounds.top;
      handle.classList.add("dragging");
      handle.setPointerCapture(event.pointerId);
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", end);
      handle.addEventListener("pointercancel", end);
      event.preventDefault();
    });
  }

  for (const panel of document.querySelectorAll(
    ".slide-menu, .crop-panel",
  )) {
    makePanelMovable(panel);
  }

  function loadCropSize() {
    try {
      const value = JSON.parse(localStorage.getItem(cropSizeStorageKey));
      if (
        Number.isInteger(value?.width) &&
        value.width > 0 &&
        Number.isInteger(value?.height) &&
        value.height > 0
      ) {
        return value;
      }
    } catch (_) {
      // Storage may be unavailable or contain data from an older version.
    }
    return { width: 1024, height: 1024 };
  }

  function saveCropSize(size) {
    try {
      localStorage.setItem(cropSizeStorageKey, JSON.stringify(size));
    } catch (_) {
      // Keep the in-memory preference when persistent storage is unavailable.
    }
  }

  let preferredCropSize = loadCropSize();
  let cropRegion = { x: 0, y: 0, ...preferredCropSize };
  const pendingCropJobs = new Map();
  let latestCropResult = null;

  function showStatus(message, loading = false) {
    statusMessage.textContent = message;
    emptyState.hidden = false;
    const spinner = emptyState.querySelector(".spinner");
    spinner.hidden = !loading;
  }

  function hideStatus() {
    emptyState.hidden = true;
  }

  function currentItem() {
    return viewer && viewer.world.getItemCount() ? viewer.world.getItemAt(0) : null;
  }

  function heatmapStyleToken(display) {
    return "h" + Array.from(JSON.stringify({vmin: display.vmin, vmax: display.vmax}), (c) =>
      c.charCodeAt(0).toString(16).padStart(2, "0")).join("");
  }

  function overlayTileSource(slideId, overlayId, revision, style, editVersion) {
    const editPath = editVersion ? `edit/${encodeURIComponent(editVersion)}/` : "";
    return (
      `/iiif/3/${encodeURIComponent(slideId)}/overlays/` +
      `${encodeURIComponent(overlayId)}/revision/${encodeURIComponent(revision)}/` +
      `${editPath}style/${style}/info.json`
    );
  }

  function setOverlayOpacity(overlayId, opacity) {
    const entry = overlayItems.get(overlayId);
    if (!entry) return;
    entry.opacity = opacity;
    if (entry.item) entry.item.setOpacity(previewOverlayId === overlayId ? 0 : opacity);
  }

  function loadOverlay(record, opacity, style) {
    const existing = overlayItems.get(record.id);
    const editVersion = record.mask_edit_version;
    if (existing && existing.revision === record.revision
      && existing.style === style && existing.editVersion === editVersion) {
      setOverlayOpacity(record.id, opacity);
      return;
    }
    const slideId = currentSlide?.id;
    if (!slideId) return;
    if (existing?.item) viewer.world.removeItem(existing.item);
    const entry = { revision: record.revision, editVersion, style, opacity, item: null };
    overlayItems.set(record.id, entry);
    viewer.addTiledImage({
      tileSource: overlayTileSource(slideId, record.id, record.revision, style, editVersion),
      opacity: previewOverlayId === record.id ? 0 : opacity,
      index: viewer.world.getItemCount(),
      success: (event) => {
        if (currentSlide?.id !== slideId || overlayItems.get(record.id) !== entry) {
          viewer.world.removeItem(event.item);
          return;
        }
        entry.item = event.item;
        event.item.setOpacity(previewOverlayId === record.id ? 0 : entry.opacity);
      },
      error: () => {
        if (currentSlide?.id === slideId && overlayItems.get(record.id) === entry) {
          overlayItems.delete(record.id);
        }
      },
    });
  }

  function sameOverlayDefinition(first, second) {
    return Boolean(first && second
      && JSON.stringify({...first, mask_edit_version: undefined})
        === JSON.stringify({...second, mask_edit_version: undefined}));
  }

  function setMaskEditVersion(record, version) {
    if (version) record.mask_edit_version = version;
    else delete record.mask_edit_version;
  }

  function renderAnalyses() {
    if (!analysisRenderer) return;
    const edited = new Set(
      (currentSlide?.overlays || [])
        .filter((record) => Boolean(record.mask_edit_version))
        .map((record) => record.id),
    );
    analysisRenderer.render(currentSlide?.analyses || [], edited);
  }

  function displaySavedMask(controls, version) {
    if (overlayControls.get(controls.record.id) !== controls
      || (controls.record.mask_edit_version ?? null) === version) return;
    overlayRefreshSequence++;
    setMaskEditVersion(controls.record, version);
    const record = currentSlide?.overlays.find(({id}) => id === controls.record.id);
    if (record) setMaskEditVersion(record, version);
    renderAnalyses();
    controls.updateOverlay();
  }

  function replaceMaskPreview(controls, replace) {
    const id = controls.record.id;
    previewOverlayId = replace ? id : null;
    setOverlayOpacity(id, controls.checkbox.checked ? Number(controls.opacity.value) : 0);
    if (!replace && controls.checkbox.checked) controls.updateOverlay();
  }

  function populateOverlayControls() {
    const previous = overlayControls;
    overlayControls = new Map();
    const overlays = currentSlide?.overlays || [];
    const records = new Map(overlays.map(record => [record.id, record]));
    const editing = annotationEditor?.active();
    if (editing && !sameOverlayDefinition(records.get(editing.record.id), editing.record)) {
      annotationEditor.close();
    }
    for (const [id, controls] of previous) {
      const record = records.get(id);
      if (sameOverlayDefinition(record, controls.record)) continue;
      const tile = overlayItems.get(id)?.item;
      if (tile) viewer.world.removeItem(tile);
      overlayItems.delete(id);
      const detection = detectionItems.get(id);
      detection?.controller?.abort();
      detection?.canvas.remove();
      detectionItems.delete(id);
    }
    const rows = overlays.map((record) => {
      const old = previous.get(record.id);
      if (sameOverlayDefinition(old?.record, record)) {
        setMaskEditVersion(old.record, record.mask_edit_version);
        overlayControls.set(record.id, old);
        return old.row;
      }
      const settings = old?.record.encoding === record.encoding ? old : null;
      const row = document.createElement("div");
      row.className = "overlay-row";
      const header = document.createElement("div");
      header.className = "overlay-row-header";
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = settings?.checkbox.checked ?? Boolean(record.initially_visible);
      checkbox.dataset.overlayId = record.id;
      label.append(checkbox, document.createTextNode(record.display_name || record.id));
      header.append(label);

      const opacityLabel = document.createElement("label");
      opacityLabel.className = "overlay-opacity";
      opacityLabel.append(document.createTextNode("透明度"));
      const opacity = document.createElement("input");
      opacity.type = "range";
      opacity.min = "0";
      opacity.max = "1";
      opacity.step = "0.01";
      opacity.value = settings?.opacity.value ?? String(record.default_opacity ?? 0.7);
      opacityLabel.append(opacity);

      const legend = document.createElement("div");
      legend.className = "overlay-legend";
      const oldClasses = new Map(settings?.classSettings.map(setting => [setting.item.id, setting]));
      const classSettings = (record.classes || []).map((item) => {
        const oldClass = oldClasses.get(item.id);
        const customColor = oldClass?.color.some((value, i) => value !== oldClass.item.rgba[i]);
        const customVisibility = oldClass && oldClass.visible !== (oldClass.item.rgba[3] > 0);
        return {
          item,
          color: customColor ? oldClass.color : item.rgba.slice(0, 3),
          alpha: item.rgba[3] || 255,
          visible: customVisibility ? oldClass.visible : item.rgba[3] > 0,
          checkbox: null,
        };
      });
      const heatmapDisplay = record.encoding === "heatmap"
        ? {...record.display, colormap: record.display.colormap.map(color => color.slice())} : null;
      if (heatmapDisplay && settings?.heatmapDisplay) {
        const {vmin, vmax} = settings.heatmapDisplay;
        const defaults = settings.record.display;
        if ((vmin !== defaults.vmin || vmax !== defaults.vmax) &&
            (heatmapDisplay.normalization !== "log" || vmin > 0)) {
          Object.assign(heatmapDisplay, {vmin, vmax});
        }
      }
      const styleValue = () => heatmapDisplay ? heatmapStyleToken(heatmapDisplay) : classSettings.map(({ color, alpha, visible }) =>
        [...color, visible ? alpha : 0]
          .map((channel) => channel.toString(16).padStart(2, "0"))
          .join(""),
      ).join("");
      const updateOverlay = () => {
        if (annotationEditor?.active()?.record.id === record.id) annotationEditor.refresh();
        if (record.encoding === "objects") {
          const entry = detectionItems.get(record.id);
          if (entry) drawDetections(entry);
          return;
        }
        if (checkbox.checked) loadOverlay(record, Number(opacity.value), styleValue());
      };
      const controls = {record, row, checkbox, opacity, classSettings, heatmapDisplay, updateOverlay};
      overlayControls.set(record.id, controls);
      const classActions = document.createElement("div");
      classActions.className = "overlay-class-actions";
      const selectAll = document.createElement("button");
      selectAll.type = "button";
      selectAll.textContent = "全选";
      selectAll.setAttribute("aria-label", `${record.display_name || record.id} 类别全选`);
      selectAll.addEventListener("click", () => {
        for (const setting of classSettings) {
          setting.visible = true;
          setting.checkbox.checked = true;
        }
        updateOverlay();
      });
      const invertSelection = document.createElement("button");
      invertSelection.type = "button";
      invertSelection.textContent = "反选";
      invertSelection.setAttribute("aria-label", `${record.display_name || record.id} 类别反选`);
      invertSelection.addEventListener("click", () => {
        for (const setting of classSettings) {
          setting.visible = !setting.visible;
          setting.checkbox.checked = setting.visible;
        }
        updateOverlay();
      });
      classActions.append(selectAll, invertSelection);
      for (const setting of classSettings) {
        const entry = document.createElement("div");
        entry.className = "overlay-class";
        const classLabel = document.createElement("label");
        const visible = document.createElement("input");
        visible.type = "checkbox";
        visible.checked = setting.visible;
        setting.checkbox = visible;
        visible.setAttribute("aria-label", `显示 ${setting.item.name}`);
        classLabel.append(visible, document.createTextNode(setting.item.name));
        const color = document.createElement("input");
        color.type = "color";
        color.value = `#${setting.color.map((channel) =>
          channel.toString(16).padStart(2, "0"),
        ).join("")}`;
        color.setAttribute("aria-label", `${setting.item.name} 颜色`);
        visible.addEventListener("change", () => {
          setting.visible = visible.checked;
          updateOverlay();
        });
        color.addEventListener("change", () => {
          setting.color = [1, 3, 5].map((offset) =>
            Number.parseInt(color.value.slice(offset, offset + 2), 16),
          );
          updateOverlay();
        });
        entry.append(classLabel, color);
        legend.append(entry);
      }

      checkbox.addEventListener("change", () => {
        if (annotationEditor?.active()?.record.id === record.id) annotationEditor.refresh();
        if (record.encoding === "objects") {
          updateDetections();
          return;
        }
        const value = Number(opacity.value);
        if (checkbox.checked && previewOverlayId !== record.id) loadOverlay(record, value, styleValue());
        else setOverlayOpacity(record.id, 0);
      });
      opacity.addEventListener("input", () => {
        if (annotationEditor?.active()?.record.id === record.id) annotationEditor.refresh();
        if (record.encoding === "objects") {
          updateOverlay();
          return;
        }
        if (checkbox.checked) {
          const value = Number(opacity.value);
          if (previewOverlayId !== record.id) loadOverlay(record, value, styleValue());
          setOverlayOpacity(record.id, value);
        }
      });
      row.append(header, opacityLabel);
      if (heatmapDisplay) {
        const colorbar = document.createElement("div");
        colorbar.className = "heatmap-colorbar";
        const description = document.createElement("small");
        const refreshLegend = () => {
          colorbar.style.background = `linear-gradient(to right, ${heatmapDisplay.colormap.map(
            c => `rgba(${c[0]},${c[1]},${c[2]},${c[3] / 255})`).join(",")})`;
          description.textContent = `${record.quantity} · ${record.unit} · ${heatmapDisplay.vmin} – ${heatmapDisplay.vmax} (${heatmapDisplay.normalization})`;
        };
        const limits = document.createElement("div");
        limits.className = "heatmap-limits";
        const inputs = ["vmin", "vmax"].map((key, index) => {
          const label = document.createElement("label");
          label.textContent = index === 0 ? "下限" : "上限";
          const input = document.createElement("input");
          input.type = "number";
          input.step = "any";
          input.value = String(heatmapDisplay[key]);
          input.setAttribute("aria-label", `${record.display_name || record.id} ${label.textContent}`);
          label.append(input);
          limits.append(label);
          return input;
        });
        const apply = document.createElement("button");
        apply.type = "button";
        apply.textContent = "应用色阶";
        const status = document.createElement("small");
        status.setAttribute("role", "status");
        apply.addEventListener("click", () => {
          const [low, high] = inputs.map(input => input.value.trim() === "" ? NaN : Number(input.value));
          if (!Number.isFinite(low) || !Number.isFinite(high) || !Number.isFinite(high - low) || low >= high ||
              (heatmapDisplay.normalization === "log" && low <= 0)) {
            status.textContent = "请输入有效色阶：下限小于上限，对数下限须大于 0";
            return;
          }
          Object.assign(heatmapDisplay, {vmin: low, vmax: high});
          status.textContent = "";
          refreshLegend();
          updateOverlay();
        });
        const reset = document.createElement("button");
        reset.type = "button";
        reset.textContent = "恢复上游默认";
        reset.addEventListener("click", () => {
          Object.assign(heatmapDisplay, record.display);
          inputs[0].value = String(heatmapDisplay.vmin);
          inputs[1].value = String(heatmapDisplay.vmax);
          status.textContent = "";
          refreshLegend();
          updateOverlay();
        });
        refreshLegend();
        row.append(colorbar, description, limits, apply, reset, status);
      } else {
        row.append(classActions, legend);
      }
      if (record.encoding === "objects") {
        const radiusLabel = document.createElement("label");
        radiusLabel.className = "overlay-opacity";
        radiusLabel.textContent = "圆半径（屏幕 px）";
        const radius = document.createElement("input");
        radius.type = "number";
        radius.min = "1";
        radius.max = "24";
        radius.step = "0.5";
        radius.value = settings?.radius.value ?? "4";
        radiusLabel.append(radius);
        const shapeLabel = document.createElement("label");
        shapeLabel.className = "overlay-opacity";
        shapeLabel.textContent = "圆样式";
        const shape = document.createElement("select");
        for (const [value, name] of [["filled", "实心"], ["hollow", "空心"]]) {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = name;
          shape.append(option);
        }
        if (settings) shape.value = settings.shape.value;
        Object.assign(controls, {radius, shape});
        shapeLabel.append(shape);
        const status = document.createElement("small");
        status.className = "detection-status";
        status.textContent = "放大至 Level 0–1 显示检测点";
        const canvas = document.createElement("canvas");
        canvas.className = "detection-canvas";
        canvas.setAttribute("aria-hidden", "true");
        viewer.canvas.append(canvas);
        detectionItems.set(record.id, {
          record, checkbox, opacity, radius, shape, status, canvas,
          settings: classSettings, points: [], controller: null,
        });
        radius.addEventListener("change", () => {
          const value = Number(radius.value);
          radius.value = String(Number.isFinite(value) ? Math.max(1, Math.min(24, value)) : 4);
          updateOverlay();
        });
        shape.addEventListener("change", updateOverlay);
        row.append(radiusLabel, shapeLabel, status);
      }
      if (annotationEditor && record.encoding === "indexed" && classSettings.length) {
        const action = document.createElement("button");
        action.type = "button";
        action.className = "annotation-layer-action";
        action.textContent = "编辑此图层";
        action.setAttribute("aria-pressed", "false");
        action.addEventListener("click", () => annotationEditor.open(controls));
        controls.annotationAction = action;
        row.append(action);
      }
      return row;
    });
    if (!rows.length) {
      const empty = document.createElement("p");
      empty.className = "overlay-empty";
      empty.textContent = "当前切片没有图层";
      rows.push(empty);
    }
    overlayList.replaceChildren(...rows);
    overlayCount.textContent = overlays.length ? `(${overlays.length})` : "";
    renderAnalyses();
    updateAnnotationAvailability();
  }

  function editableLayers() {
    return [...overlayControls.values()].filter(({annotationAction}) => annotationAction);
  }

  function updateAnnotationAvailability(active = annotationEditor?.active()) {
    if (!annotationEditor) return;
    annotationToggle.disabled = !currentItem() || editableLayers().length === 0;
    for (const controls of editableLayers()) {
      controls.annotationAction.disabled = annotationToggle.disabled;
      controls.annotationAction.setAttribute("aria-pressed", String(controls === active));
    }
  }

  function setLayerDockExpanded(expanded) {
    overlayPanel.classList.toggle("is-collapsed", !expanded);
    overlayDockBody.hidden = !expanded;
    const label = expanded ? "收起分析与图层" : "展开分析与图层";
    overlayDockToggle.setAttribute("aria-expanded", String(expanded));
    overlayDockToggle.setAttribute("aria-label", label);
    overlayDockToggle.title = label;
    overlayDockToggle.textContent = expanded ? "›" : "‹";
  }

  function displayOverlays() {
    for (const controls of overlayControls.values()) {
      if (controls.record.encoding !== "objects") controls.updateOverlay();
    }
    updateDetections();
  }

  async function refreshOverlays() {
    const slide = currentSlide;
    if (!slide) return;
    const sequence = ++overlayRefreshSequence;
    const id = encodeURIComponent(slide.id);
    const response = await fetch(`/api/slides/${id}/overlays`, { cache: "no-store" });
    if (!response.ok || currentSlide !== slide || sequence !== overlayRefreshSequence) return;
    const overlays = await response.json();
    if (currentSlide !== slide || sequence !== overlayRefreshSequence
      || JSON.stringify(overlays) === JSON.stringify(slide.overlays || [])) return;
    slide.overlays = overlays;
    populateOverlayControls();
    if (currentItem()) displayOverlays();
    notifyCropChange();
  }

  async function refreshAnalyses() {
    const slide = currentSlide;
    if (!slide) return;
    const sequence = ++analysisRefreshSequence;
    const id = encodeURIComponent(slide.id);
    const response = await fetch(`/api/slides/${id}/analyses`, { cache: "no-store" });
    if (!response.ok || currentSlide !== slide || sequence !== analysisRefreshSequence) return;
    const analyses = await response.json();
    if (currentSlide !== slide || sequence !== analysisRefreshSequence
      || JSON.stringify(analyses) === JSON.stringify(slide.analyses || [])) return;
    slide.analyses = analyses;
    renderAnalyses();
  }

  function niceScaleLength(targetMicrometres) {
    const exponent = 10 ** Math.floor(Math.log10(targetMicrometres));
    const normalized = targetMicrometres / exponent;
    const step = normalized < 2 ? 1 : normalized < 5 ? 2 : 5;
    return step * exponent;
  }

  function updateViewportStatus() {
    const item = currentItem();
    if (!item || !currentSlide) return;
    const contentSize = item.getContentSize();
    if (contentSize.x !== currentSlide.width || contentSize.y !== currentSlide.height) {
      zoomLabel.textContent = "缩放 —";
      coordinateLabel.textContent = "x — · y —";
      scale.hidden = true;
      return;
    }

    const imageZoom = item.viewportToImageZoom(viewer.viewport.getZoom(true));
    if (!Number.isFinite(imageZoom) || imageZoom <= 0) {
      zoomLabel.textContent = "缩放 —";
      scale.hidden = true;
      return;
    }
    slider.value = String(Math.log2(imageZoom));

    if (!currentSlide?.mpp) {
      zoomLabel.textContent = `缩放 ${(imageZoom * 100).toFixed(0)}%`;
      scale.hidden = true;
      return;
    }

    const baseMpp = (currentSlide.mpp[0] + currentSlide.mpp[1]) / 2;
    const screenMpp = baseMpp / imageZoom;
    if (!Number.isFinite(screenMpp) || screenMpp <= 0) {
      scale.hidden = true;
      return;
    }
    zoomLabel.textContent =
      `缩放 ${(imageZoom * 100).toFixed(0)}% · ${screenMpp.toFixed(3)} µm/px`;

    const physicalLength = niceScaleLength(screenMpp * 120);
    const barWidth = Math.max(45, Math.min(180, physicalLength / screenMpp));
    scaleBar.style.width = `${barWidth}px`;
    scaleLabel.textContent =
      physicalLength >= 1000
        ? `${(physicalLength / 1000).toLocaleString()} mm`
        : `${physicalLength.toLocaleString()} µm`;
    scale.hidden = false;
  }

  function setImageZoom(imageZoom) {
    const item = currentItem();
    if (!item) return;
    const viewportZoom = item.imageToViewportZoom(imageZoom);
    viewer.viewport.zoomTo(viewportZoom);
    viewer.viewport.applyConstraints();
  }

  function setCropStatus(message, type = "") {
    cropStatus.textContent = message;
    cropStatus.className = `crop-status ${type}`.trim();
  }

  function updateCropQueueStatus() {
    if (pendingCropJobs.size) {
      const jobs = [...pendingCropJobs.values()];
      const running = jobs.filter((job) => job.status === "running").length;
      const queued = jobs.filter((job) => job.status === "queued").length;
      const checking = jobs.length - running - queued;
      const parts = [];
      if (running) parts.push(`${running} 个处理中`);
      if (queued) parts.push(`${queued} 个排队中`);
      if (checking) parts.push(`${checking} 个等待状态`);
      setCropStatus(`状态：${parts.join(" · ")}`);
      return;
    }
    if (latestCropResult) {
      setCropStatus(latestCropResult.message, latestCropResult.type);
    }
  }

  async function pollCropJob(slideId, jobId) {
    const job = pendingCropJobs.get(jobId);
    if (!job) return;
    try {
      const response = await fetch(
        `/api/slides/${encodeURIComponent(slideId)}/crops/${encodeURIComponent(jobId)}`,
      );
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || `HTTP ${response.status}`);
      if (result.status === "completed") {
        pendingCropJobs.delete(jobId);
        latestCropResult = {
          message: `已保存到服务器：${result.filename}`,
          type: "success",
        };
        updateCropQueueStatus();
        return;
      }
      if (["failed", "cancelled"].includes(result.status)) {
        pendingCropJobs.delete(jobId);
        latestCropResult = {
          message: `${result.filename} 保存失败：${result.error || "未知错误"}`,
          type: "error",
        };
        updateCropQueueStatus();
        return;
      }
      job.status = result.status;
      updateCropQueueStatus();
    } catch (error) {
      job.status = "checking";
      updateCropQueueStatus();
    }
    window.setTimeout(() => pollCropJob(slideId, jobId), 500);
  }

  function updateCropOverlay() {
    const item = currentItem();
    if (!item || !cropActive) return;
    const level = selectedCropLevel();
    if (!level) return;
    const imageRect = new OpenSeadragon.Rect(
      cropRegion.x * level.downsample[0],
      cropRegion.y * level.downsample[1],
      cropRegion.width * level.downsample[0],
      cropRegion.height * level.downsample[1],
    );
    const viewportRect = item.imageToViewportRectangle(imageRect);
    cropOverlay.hidden = false;
    cropOverlaySize.textContent =
      `Level ${cropLevel.value || 0}: ${cropRegion.width.toLocaleString()} × ${cropRegion.height.toLocaleString()} px`;
    if (cropOverlayAdded) {
      viewer.updateOverlay(cropOverlay, viewportRect);
    } else {
      viewer.addOverlay({ element: cropOverlay, location: viewportRect });
      cropOverlayAdded = true;
    }
  }

  let linkedRegionApplied = false;
  let pendingLinkedSlide = null;

  let linkedSlideId = null;

  function applyLinkedRegion() {
    const params = new URLSearchParams(location.search);
    const requestedSlide = params.get("slide");
    if (linkedRegionApplied || (
      requestedSlide && linkedSlideId !== currentSlide?.id
    )) return;
    linkedRegionApplied = true;
    if (params.get("crop") === "1") setCropActive(true);
    const keys = ["x", "y", "width", "height", "level"];
    if (!keys.every(key => params.has(key))) return;
    const values = Object.fromEntries(keys.map(key => [key, Number(params.get(key))]));
    if (!Object.values(values).every(Number.isSafeInteger)) return;
    const level = currentSlide.levels?.find(level => level.level === values.level);
    if (!level || values.x < 0 || values.y < 0 || values.width < 1 || values.height < 1 ||
        values.x + values.width > level.width || values.y + values.height > level.height) return;
    cropLevel.value = String(values.level);
    setCropActive(true);
    setCropRegion(values);
    const item = currentItem();
    viewer.viewport.fitBounds(item.imageToViewportRectangle(new OpenSeadragon.Rect(
      values.x * level.downsample[0], values.y * level.downsample[1],
      values.width * level.downsample[0], values.height * level.downsample[1],
    )), true);
  }

  function selectedCropLevel() {
    return currentSlide?.levels?.find(
      (level) => level.level === Number(cropLevel.value),
    );
  }

  function updateCropLevelMpp() {
    const level = selectedCropLevel();
    const mpp = level?.mpp || (
      currentSlide?.mpp && level?.downsample
        ? currentSlide.mpp.map((value, axis) => value * level.downsample[axis])
        : null
    );
    if (!mpp) {
      cropLevelMpp.textContent = "MPP 未知";
      return;
    }
    const format = (value) => Number(value.toPrecision(4)).toString();
    cropLevelMpp.textContent = mpp[0] === mpp[1]
      ? `MPP ${format(mpp[0])} µm/px`
      : `MPP x ${format(mpp[0])} · y ${format(mpp[1])} µm/px`;
  }

  function populateCropLevels() {
    if (!currentSlide) return;
    const previous = cropLevel.value;
    const levels = currentSlide.levels || [];
    cropLevel.replaceChildren(
      ...levels.map((level) => {
        const option = document.createElement("option");
        option.value = String(level.level);
        option.textContent = `Level ${level.level} (${level.width} × ${level.height})`;
        return option;
      }),
    );
    cropLevel.value = levels.some((level) => String(level.level) === previous)
      ? previous
      : "0";
    updateCropLevelMpp();
  }

  function setCropRegion(region, updateInputs = true) {
    const level = selectedCropLevel();
    if (!level) return;
    const width = Math.max(1, Math.min(Math.round(region.width), level.width));
    const height = Math.max(1, Math.min(Math.round(region.height), level.height));
    cropRegion = {
      x: Math.max(0, Math.min(Math.round(region.x), level.width - width)),
      y: Math.max(0, Math.min(Math.round(region.y), level.height - height)),
      width,
      height,
    };
    if (updateInputs) {
      cropX.value = String(cropRegion.x);
      cropY.value = String(cropRegion.y);
      cropWidth.value = String(cropRegion.width);
      cropHeight.value = String(cropRegion.height);
      cropX.max = String(level.width - cropRegion.width);
      cropY.max = String(level.height - cropRegion.height);
      cropWidth.max = String(level.width);
      cropHeight.max = String(level.height);
    }
    updateCropOverlay();
    notifyCropChange();
  }

  function centerCropAt(imagePoint) {
    const level = selectedCropLevel();
    if (!level) return;
    setCropRegion({
      ...cropRegion,
      x: imagePoint.x / level.downsample[0] - cropRegion.width / 2,
      y: imagePoint.y / level.downsample[1] - cropRegion.height / 2,
    });
  }

  function initializeCropRegion() {
    const item = currentItem();
    const level = selectedCropLevel();
    if (!item || !level) return;
    const center = item.viewportToImageCoordinates(viewer.viewport.getCenter(true));
    const width = Math.min(preferredCropSize.width, level.width);
    const height = Math.min(preferredCropSize.height, level.height);
    setCropRegion({
      x: center.x / level.downsample[0] - width / 2,
      y: center.y / level.downsample[1] - height / 2,
      width,
      height,
    });
  }

  function setCropActive(active) {
    cropActive = Boolean(active && currentItem() && currentSlide);
    if (cropActive) annotationEditor?.close();
    cropTool.setAttribute("aria-pressed", String(cropActive));
    cropPanel.hidden = !cropActive;
    if (cropActive) {
      initializeCropRegion();
      setCropStatus("");
    } else {
      if (cropOverlayAdded) viewer.removeOverlay(cropOverlay);
      cropOverlayAdded = false;
      cropOverlay.hidden = true;
    }
    notifyCropChange();
  }

  function syncCropInputs() {
    const values = [cropX, cropY, cropWidth, cropHeight].map((input) =>
      Number(input.value),
    );
    if (!values.every(Number.isFinite)) return;
    setCropRegion({
      x: values[0],
      y: values[1],
      width: values[2],
      height: values[3],
    });
    preferredCropSize = {
      width: cropRegion.width,
      height: cropRegion.height,
    };
    saveCropSize(preferredCropSize);
    setCropStatus("");
  }

  function cropMaskSelection() {
    if (document.querySelector("#crop-masks")?.checked === false) return {overlay_ids: []};
    if (document.querySelector("#crop-mask-mode")?.value !== "visible") return {};
    const selected = [];
    for (const [id, controls] of overlayControls) {
      if (controls.record.encoding !== "indexed" || !controls.checkbox.checked || Number(controls.opacity.value) <= 0) continue;
      const ids = controls.classSettings.filter(setting => setting.visible && setting.alpha > 0).map(setting => setting.item.id);
      if (ids.length) selected.push([id, ids]);
    }
    return {overlay_ids: selected.map(([id]) => id), overlay_class_ids: Object.fromEntries(selected)};
  }

  async function saveCrop() {
    if (!currentSlide || !cropActive) return;
    if (window.patchkitCrop?.incomplete) { setCropStatus("请先完成选区", "error"); return; }
    setCropStatus(`正在提交 Level ${cropLevel.value || 0} 裁剪任务…`);
    try {
      const slideId = currentSlide.id;
      const response = await fetch(
        `/api/slides/${encodeURIComponent(slideId)}/crops`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ...cropRegion,
            level: Number(cropLevel.value),
            format: cropFormat.value,
            ...cropMaskSelection(),
            target_mpp: Number(document.querySelector("#crop-target-mpp")?.value || 0),
            filename: cropFilename.value.trim() || null,
          }),
        },
      );
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || `HTTP ${response.status}`);
      cropFilename.value = "";
      pendingCropJobs.set(result.job_id, {
        filename: result.filename,
        status: result.status,
      });
      updateCropQueueStatus();
      pollCropJob(slideId, result.job_id);
    } catch (error) {
      latestCropResult = {
        message: `任务提交失败：${error.message}`,
        type: "error",
      };
      updateCropQueueStatus();
    }
  }

  async function openSlide(record) {
    const slideId = record.id;
    selectedSlideId = slideId;
    pendingLinkedSlide = null;
    const sequence = ++openSequence;
    annotationEditor?.close();
    clearDetections();
    overlayControls = new Map();
    slideRequestController?.abort();
    const controller = new AbortController();
    slideRequestController = controller;
    if (viewer) {
      if (cropOverlayAdded) viewer.removeOverlay(cropOverlay);
      cropOverlayAdded = false;
      cropOverlay.hidden = true;
      viewer.close();
      overlayItems = new Map();
    }
    currentSlide = null;
    populateOverlayControls();
    notifyCropChange();
    currentSlideLabel.textContent = record.path || slideId;
    for (const item of slideList.querySelectorAll("button[data-slide-id]")) {
      const selected = item.dataset.slideId === slideId;
      item.classList.toggle("selected", selected);
      item.setAttribute("aria-current", selected ? "true" : "false");
    }
    closeSlideMenu();
    showStatus(`正在打开 ${slideId}…`, true);
    coordinateLabel.textContent = "x — · y —";
    zoomLabel.textContent = "缩放 —";
    scale.hidden = true;
    try {
      const id = encodeURIComponent(slideId);
      const options = { signal: controller.signal, cache: "no-store" };
      // Fetch IIIF ourselves so old dimensions in the browser HTTP cache cannot
      // initialize the viewer independently of the crop/MPP metadata.
      const response = await fetch(`/api/slides/${id}`, options);
      if (!response.ok) throw new Error(`元数据 HTTP ${response.status}`);
      const slideMetadata = await response.json();
      // The first request warms the server metadata cache; fetching IIIF next
      // avoids opening a second cold reader just to obtain the same metadata.
      const infoResponse = await fetch(`/iiif/3/${id}/info.json?metadata=2`, options);
      if (!infoResponse.ok) throw new Error(`IIIF HTTP ${infoResponse.status}`);
      const info = await infoResponse.json();
      if (sequence !== openSequence) return;
      for (const dimensions of [slideMetadata, info]) {
        if (
          !Number.isSafeInteger(dimensions.width) || dimensions.width <= 0 ||
          !Number.isSafeInteger(dimensions.height) || dimensions.height <= 0
        ) {
          throw new Error("切片尺寸无效");
        }
      }
      if (info.width !== slideMetadata.width || info.height !== slideMetadata.height) {
        throw new Error("IIIF 尺寸与切片元数据不一致");
      }
      const metadata = { ...slideMetadata, path: record.path, has_predictions: record.has_predictions };
      currentSlide = metadata;
      populateCropLevels();
      populateOverlayControls();
      notifyCropChange();
      viewer.open(info);
      fetch(`/api/personal/slides/${id}/view`, { method: "POST" }).catch(() => {});
    } catch (error) {
      if (error.name !== "AbortError" && sequence === openSequence) {
        showStatus(`切片加载失败：${error.message}`);
      }
    } finally {
      if (slideRequestController === controller) slideRequestController = null;
    }
  }

  function closeSlideMenu() {
    menu.hidden = true;
    menuButton.setAttribute("aria-expanded", "false");
  }

  function closeSlideMenuOnOutsideClick(event) {
    // The original click path survives a synchronous rerender of the list.
    if (!event.composedPath().some((node) => node.matches?.(".slide-picker"))) {
      closeSlideMenu();
    }
  }

  function setSlideMenuOpen(open) {
    menu.hidden = !open;
    menuButton.setAttribute("aria-expanded", String(open));
    if (open) {
      slideFilter.focus();
      if (!updateSlideSearch()) refreshSlideCatalog();
    }
  }

  function slideEntry(record, showPath) {
    const row = document.createElement("li");
    row.className = "slide-entry";
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.slideId = record.id;
    const path = record.path || record.id;
    button.textContent = showPath ? path : path.split("/").at(-1);
    button.classList.toggle("has-predictions", Boolean(record.has_predictions));
    button.classList.toggle("selected", record.id === selectedSlideId);
    button.setAttribute("aria-current", String(record.id === selectedSlideId));
    button.title = record.has_predictions ? `${path} · 已有预测结果` : path;
    if (record.has_predictions) {
      button.setAttribute("aria-label", `${button.textContent}，已有预测结果`);
    }
    button.addEventListener("click", () => openSlide(record));
    row.append(button);
    return row;
  }

  function uploadSlide(file, position, total) {
    const label = `${position}/${total} ${file.name}`;
    slideUploadStatus.textContent = `${position}/${total} 上传中 0%`;
    slideUploadStatus.title = label;
    return new Promise((resolve, reject) => {
      const request = new XMLHttpRequest();
      request.open("POST", `/api/slides/upload?filename=${encodeURIComponent(file.name)}`);
      request.responseType = "json";
      request.setRequestHeader("Content-Type", "application/octet-stream");
      request.upload.addEventListener("progress", (event) => {
        if (event.lengthComputable && event.total > 0) {
          slideUploadStatus.textContent = event.loaded === event.total
            ? `${position}/${total} 正在验证…`
            : `${position}/${total} 上传中 ${Math.round(event.loaded / event.total * 100)}%`;
        }
      });
      request.addEventListener("load", () => {
        if (request.status === 201) resolve(request.response);
        else reject(new Error(request.response?.detail || `HTTP ${request.status}`));
      });
      request.addEventListener("error", () => reject(new Error("网络连接失败")));
      request.addEventListener("abort", () => reject(new Error("上传已取消")));
      request.send(file);
    });
  }

  async function uploadSlides(files) {
    if (!files.length || slideUploadButton.disabled) return;
    slideUploadButton.disabled = true;
    const failures = [];
    let lastUploaded = null;
    try {
      for (const [index, file] of files.entries()) {
        let record;
        try {
          record = await uploadSlide(file, index + 1, files.length);
        } catch (error) {
          failures.push({ name: file.name, message: error.message });
          continue;
        }
        lastUploaded = record;
      }
      const succeeded = files.length - failures.length;
      if (files.length === 1 && failures.length) {
        slideUploadStatus.textContent = `上传失败：${failures[0].message}`;
      } else if (failures.length) {
        slideUploadStatus.textContent =
          `成功 ${succeeded} 张，失败 ${failures.length} 张：${failures[0].name}`;
      } else {
        slideUploadStatus.textContent = `已上传 ${succeeded} 张`;
      }
      slideUploadStatus.title = failures
        .map(({ name, message }) => `${name}：${message}`)
        .join("\n");
      if (lastUploaded) {
        openSlide(lastUploaded);
        if (failures.length) setSlideMenuOpen(true);
      }
    } finally {
      slideUploadInput.value = "";
      slideUploadButton.disabled = false;
    }
  }

  const slidePageSize = 50;
  const slideFolders = new Map();
  let slideSearch = null;
  let slideSearchTimer = null;
  let browseScrollTop = 0;
  let catalogRevision = 0;
  let slideEventSource = null;
  let selectionRefresh = null;
  let selectionRefreshRequested = false;

  function createSlideBranch(folder, query = "") {
    return {
      folder, query, folders: [], records: new Map(), offset: 0,
      hasMore: false, revision: -1, loading: false, error: false,
    };
  }

  function slideFolder(path) {
    if (!slideFolders.has(path)) slideFolders.set(path, createSlideBranch(path));
    return slideFolders.get(path);
  }

  function visibleSlideBranches(branch = slideSearch || slideFolder("")) {
    return [
      branch,
      ...branch.folders.flatMap((name) => {
        const path = branch.folder ? `${branch.folder}/${name}` : name;
        return expandedFolders.has(path) ? visibleSlideBranches(slideFolder(path)) : [];
      }),
    ];
  }

  function renderSlideCatalog() {
    const root = slideSearch || slideFolder("");
    const scrollTop = slideList.scrollTop;
    const focused = document.activeElement;
    let replacementFocus = null;

    function restoreFocus(node, key) {
      node.dataset.catalogKey = key;
      if (focused?.dataset.catalogKey === key) replacementFocus = node;
    }

    function renderBranch(branch, list) {
      for (const name of branch.folders) {
        const path = branch.folder ? `${branch.folder}/${name}` : name;
        const row = document.createElement("li");
        row.className = "slide-folder";
        const details = document.createElement("details");
        details.dataset.folderPath = path;
        details.open = expandedFolders.has(path);
        const summary = document.createElement("summary");
        summary.textContent = name;
        restoreFocus(summary, `folder:${path}`);
        summary.addEventListener("click", (event) => {
          event.preventDefault();
          if (expandedFolders.delete(path)) renderSlideCatalog();
          else {
            expandedFolders.add(path);
            refreshSlideCatalog();
          }
        });
        details.append(summary);
        if (details.open) {
          const children = document.createElement("ul");
          renderBranch(slideFolder(path), children);
          details.append(children);
        }
        row.append(details);
        list.append(row);
      }
      for (const record of branch.records.values()) {
        const row = slideEntry(record, branch.folder === null);
        restoreFocus(row.firstElementChild, `slide:${record.id}`);
        list.append(row);
      }
      if (branch.hasMore || branch.loading || branch.error) {
        const row = document.createElement("li");
        row.className = "slide-load-row";
        const button = document.createElement("button");
        button.type = "button";
        button.setAttribute("aria-disabled", String(branch.loading));
        button.textContent = branch.loading ? "正在加载…" : branch.error ? "重试" : "加载更多";
        restoreFocus(button, `more:${branch.folder ?? "search"}`);
        button.addEventListener("click", () => loadSlideBranch(branch, branch.revision < catalogRevision));
        row.append(button);
        list.append(row);
        branch.moreButton = button;
      } else {
        branch.moreButton = null;
      }
    }

    slideList.replaceChildren();
    renderBranch(root, slideList);
    replacementFocus?.focus({ preventScroll: true });
    slideList.scrollTop = scrollTop;
    slideEmpty.hidden = root.revision < 0 || root.loading || root.error ||
      root.records.size > 0 || root.folders.length > 0;
    slideCount.textContent = root.query && root.records.size
      ? `已加载 ${root.records.size} 张匹配切片` : "";
  }

  async function loadSlideBranch(branch, refresh = false) {
    if (branch.loading || (!refresh && !branch.hasMore)) return;
    branch.loading = true;
    branch.error = false;
    const revision = catalogRevision;
    renderSlideCatalog();
    const records = refresh ? new Map() : new Map(branch.records);
    let folders = branch.folders;
    let offset = refresh ? 0 : branch.offset;
    let hasMore;
    try {
      do {
        const params = new URLSearchParams({ offset, limit: slidePageSize });
        if (branch.folder === null) params.set("q", branch.query);
        else params.set("folder", branch.folder);
        const response = await fetch(`/api/slide-catalog?${params}`, { cache: "no-store" });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const page = await response.json();
        if (branch.folder === null && slideSearch !== branch) return;
        if (!offset) folders = page.folders || [];
        for (const record of page.records) records.set(record.id, record);
        offset += page.records.length;
        hasMore = page.has_more;
      } while (refresh && hasMore && offset < branch.offset);
      Object.assign(branch, { records, folders, offset, hasMore, revision });
    } catch (error) {
      branch.error = true;
      console.warn("无法读取切片列表", error);
    } finally {
      branch.loading = false;
      if (!menu.hidden && visibleSlideBranches().includes(branch)) {
        renderSlideCatalog();
        if (!branch.error && revision !== catalogRevision) refreshSlideCatalog();
      }
    }
  }

  function refreshSlideCatalog() {
    renderSlideCatalog();
    for (const branch of visibleSlideBranches()) {
      if (branch.revision < catalogRevision) loadSlideBranch(branch, true);
    }
  }

  function loadMoreSlidesNearBottom() {
    const { top, bottom } = slideList.getBoundingClientRect();
    for (const branch of visibleSlideBranches()) {
      if (!branch.hasMore || branch.loading || branch.error || !branch.moreButton) continue;
      const boundary = branch.moreButton.getBoundingClientRect().top;
      if (boundary >= top && boundary <= bottom + 120) loadSlideBranch(branch);
    }
  }

  function updateSlideSearch() {
    const query = slideFilter.value.trim();
    if (menu.hidden || query === (slideSearch?.query || "")) return false;
    if (!slideSearch) browseScrollTop = slideList.scrollTop;
    slideSearch = query ? createSlideBranch(null, query) : null;
    refreshSlideCatalog();
    slideList.scrollTop = query ? 0 : browseScrollTop;
    return true;
  }

  async function fetchSlideSelection(value = "", idOnly = false) {
    const params = new URLSearchParams({ slide: value, id_only: idOnly });
    const response = await fetch(`/api/slide-selection?${params}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  async function reconcileSlideSelection() {
    const sequence = openSequence;
    const activeId = selectedSlideId;
    const requested = pendingLinkedSlide;
    const record = await fetchSlideSelection(activeId || requested || "", Boolean(activeId));
    if (sequence !== openSequence) return;
    if (activeId && record) {
      await Promise.all([refreshOverlays(), refreshAnalyses()]);
      return;
    }
    if (activeId) {
      ++openSequence;
      slideRequestController?.abort();
      slideRequestController = null;
      clearDetections();
      viewer.close();
      currentSlide = null;
      overlayItems.clear();
      populateOverlayControls();
      selectedSlideId = null;
      currentSlideLabel.textContent = "选择切片";
      notifyCropChange();
      await reconcileSlideSelection();
      return;
    }
    if (record) {
      if (requested) linkedSlideId = record.id;
      openSlide(record);
    } else {
      showStatus(requested
        ? "目标切片不存在、文件名不唯一或没有访问权限，请选择其他切片"
        : "切片列表为空");
    }
  }

  async function refreshSlideSelection() {
    selectionRefreshRequested = true;
    if (selectionRefresh) return selectionRefresh;
    selectionRefresh = (async () => {
      while (selectionRefreshRequested) {
        selectionRefreshRequested = false;
        try {
          await reconcileSlideSelection();
        } catch (error) {
          if (!selectedSlideId) showStatus(`无法读取切片：${error.message}`);
        }
      }
    })();
    try {
      await selectionRefresh;
    } finally {
      selectionRefresh = null;
    }
  }

  function connectSlideEvents() {
    if (slideEventSource) return;
    slideEventSource = new window.EventSource("/api/slide-events");
    slideEventSource.addEventListener("slides-changed", () => {
      ++catalogRevision;
      if (!menu.hidden) refreshSlideCatalog();
      refreshSlideSelection();
    });
  }

  async function initialize() {
    if (!window.OpenSeadragon) {
      showStatus("OpenSeadragon 加载失败，请检查网络连接");
      return;
    }

    viewer = OpenSeadragon({
      id: "viewer",
      prefixUrl:
        "https://cdn.jsdelivr.net/npm/openseadragon@5.0.1/build/openseadragon/images/",
      showNavigator: true,
      navigatorPosition: "TOP_RIGHT",
      navigatorSizeRatio: 0.16,
      showNavigationControl: false,
      // Keep the decode queue short. AJAX tile jobs can be aborted when the
      // image is closed; the server then discards disconnected queued work.
      imageLoaderLimit: 4,
      loadTilesWithAjax: true,
      maxImageCacheCount: 128,
      preserveViewport: false,
      preserveImageSizeOnResize: true,
      animationTime: 0.45,
      springStiffness: 8,
      zoomPerScroll: 1.25,
      minZoomImageRatio: 0.8,
      maxZoomPixelRatio: 2,
      visibilityRatio: 0.5,
      constrainDuringPan: true,
      gestureSettingsMouse: {
        scrollToZoom: true,
        dragToPan: true,
        clickToZoom: false,
        dblClickToZoom: true,
      },
      gestureSettingsTouch: {
        pinchToZoom: true,
        dragToPan: true,
        flickEnabled: true,
        dblClickToZoom: true,
      },
    });

    annotationEditor = window.patchkitAnnotations.createEditor({
      viewer, currentItem, currentSlide: () => currentSlide,
      onReplace: replaceMaskPreview,
      onActive(active) {
        if (active && cropActive) setCropActive(false);
        updateAnnotationAvailability(active);
      },
      onSaved: displaySavedMask,
    });

    window.patchkitCrop = {
      viewer, drawing: false, incomplete: false,
      selection() { return {slide: currentSlide, active: cropActive, level: Number(cropLevel.value), ...cropRegion}; },
      subscribe(listener) { cropListeners.add(listener); return () => cropListeners.delete(listener); },
      status: setCropStatus,
      select(region, fit = false) {
        const level = currentSlide?.levels.find(l => l.level === region.level);
        if (!level) throw new Error("所选层级不存在");
        cropLevel.value = String(region.level); updateCropLevelMpp();
        if (!cropActive) setCropActive(true);
        setCropRegion(region);
        if (fit && currentItem()) viewer.viewport.fitBounds(currentItem().imageToViewportRectangle(new OpenSeadragon.Rect(
          cropRegion.x*level.downsample[0], cropRegion.y*level.downsample[1],
          cropRegion.width*level.downsample[0], cropRegion.height*level.downsample[1],
        )), true);
      },
      imagePoint(position) {
        const item = currentItem();
        return item ? item.viewportToImageCoordinates(viewer.viewport.pointFromPixel(position)) : null;
      },
      screenPoint(x, y, levelIndex) {
        const level = currentSlide?.levels.find(l => l.level === levelIndex), item = currentItem();
        return item && level ? item.imageToViewerElementCoordinates(new OpenSeadragon.Point(x*level.downsample[0], y*level.downsample[1])) : null;
      },
    };

    viewer.addHandler("open", () => {
      const item = currentItem();
      if (!item || !currentSlide) return;
      const size = item.getContentSize();
      if (size.x !== currentSlide.width || size.y !== currentSlide.height) {
        viewer.close();
        showStatus("切片加载失败：查看器尺寸与元数据不一致");
        return;
      }
      viewer.viewport.goHome(true);
      viewer.viewport.applyConstraints(true);
      hideStatus();
      updateViewportStatus();
      displayOverlays();
      updateAnnotationAvailability();
      // Reconcile changes that arrived while the base image was opening.
      refreshSlideSelection();
      if (cropActive) initializeCropRegion();
      applyLinkedRegion();
    });
    viewer.addHandler("open-failed", (event) => {
      showStatus(`切片加载失败：${event.message || "未知错误"}`);
    });
    viewer.addHandler("viewport-change", updateViewportStatus);
    viewer.addHandler("viewport-change", updateDetections);
    viewer.addHandler("resize", updateDetections);
    const updatePointerCoordinates = (event) => {
      const item = currentItem();
      if (!item || !currentSlide) return;
      const imagePoint = item.windowToImageCoordinates(
        new OpenSeadragon.Point(event.clientX, event.clientY),
      );
      const inBounds =
        Number.isFinite(imagePoint.x) &&
        Number.isFinite(imagePoint.y) &&
        imagePoint.x >= 0 &&
        imagePoint.y >= 0 &&
        imagePoint.x < currentSlide.width &&
        imagePoint.y < currentSlide.height;
      coordinateLabel.textContent = inBounds
        ? `x ${Math.floor(imagePoint.x).toLocaleString()} · y ${Math.floor(imagePoint.y).toLocaleString()}`
        : "x — · y —";
    };
    let pointerFrame = 0;
    let pointerPosition = null;
    viewer.element.addEventListener("pointermove", (event) => {
      pointerPosition = { clientX: event.clientX, clientY: event.clientY };
      if (pointerFrame) return;
      pointerFrame = requestAnimationFrame(() => {
        pointerFrame = 0;
        updatePointerCoordinates(pointerPosition);
      });
    });
    viewer.element.addEventListener("pointerdown", updatePointerCoordinates);
    viewer.element.addEventListener("pointerleave", () => {
      if (pointerFrame) cancelAnimationFrame(pointerFrame);
      pointerFrame = 0;
      pointerPosition = null;
      coordinateLabel.textContent = "x — · y —";
    });
    viewer.addHandler("canvas-click", (event) => {
      if (!cropActive || window.patchkitCrop?.drawing || !event.quick || !event.position) return;
      const item = currentItem();
      if (!item) return;
      const viewportPoint = viewer.viewport.pointFromPixel(event.position);
      const imagePoint = item.viewportToImageCoordinates(viewportPoint);
      centerCropAt(imagePoint);
      event.preventDefaultAction = true;
    });

    new OpenSeadragon.MouseTracker({
      element: cropOverlay,
      clickHandler: (event) => {
        event.preventDefaultAction = true;
      },
      dragHandler: (event) => {
        const item = currentItem();
        if (!item || !cropActive) return;
        const viewportDelta = viewer.viewport.deltaPointsFromPixels(event.delta);
        const imageOrigin = item.viewportToImageCoordinates(
          new OpenSeadragon.Point(0, 0),
        );
        const imageDeltaPoint = item.viewportToImageCoordinates(viewportDelta);
        const level = selectedCropLevel();
        if (!level) return;
        setCropRegion({
          ...cropRegion,
          x:
            cropRegion.x +
            (imageDeltaPoint.x - imageOrigin.x) / level.downsample[0],
          y:
            cropRegion.y +
            (imageDeltaPoint.y - imageOrigin.y) / level.downsample[1],
        });
        event.preventDefaultAction = true;
      },
    }).setTracking(true);

    document.querySelector("#zoom-in").addEventListener("click", () => {
      viewer.viewport.zoomBy(1.5);
      viewer.viewport.applyConstraints();
    });
    document.querySelector("#zoom-out").addEventListener("click", () => {
      viewer.viewport.zoomBy(1 / 1.5);
      viewer.viewport.applyConstraints();
    });
    document.querySelector("#home-view").addEventListener("click", () => {
      viewer.viewport.goHome();
    });
    cropTool.addEventListener("click", () => setCropActive(!cropActive));
    annotationToggle.addEventListener("click", () => {
      if (annotationEditor.active()) annotationEditor.close();
      else {
        const candidates = editableLayers();
        const target = candidates.find(({checkbox}) => checkbox.checked) ?? candidates[0];
        if (target) annotationEditor.open(target);
      }
    });
    overlayDockToggle.addEventListener("click", () => {
      setLayerDockExpanded(overlayDockBody.hidden);
    });
    cropClose.addEventListener("click", () => setCropActive(false));
    for (const input of [cropX, cropY, cropWidth, cropHeight]) {
      input.addEventListener("change", syncCropInputs);
    }
    cropLevel.addEventListener("change", () => {
      updateCropLevelMpp();
      initializeCropRegion();
      setCropStatus("");
    });
    cropSave.addEventListener("click", saveCrop);
    slideUploadButton.addEventListener("click", () => slideUploadInput.click());
    slideUploadInput.addEventListener("change", () => {
      const files = [...(slideUploadInput.files || [])];
      if (files.length) uploadSlides(files);
    });
    slider.addEventListener("input", () => setImageZoom(2 ** Number(slider.value)));
    menuButton.addEventListener("click", () => setSlideMenuOpen(menu.hidden));
    slideFilter.addEventListener("input", () => {
      window.clearTimeout(slideSearchTimer);
      slideSearchTimer = window.setTimeout(updateSlideSearch, 200);
    });
    slideList.addEventListener("scroll", loadMoreSlidesNearBottom, { passive: true });
    document.addEventListener("click", closeSlideMenuOnOutsideClick);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !menu.hidden) {
        closeSlideMenu();
        menuButton.focus();
      } else if (event.key === "Escape" && cropActive) {
        setCropActive(false);
        cropTool.focus();
      }
    });

    pendingLinkedSlide = new URLSearchParams(location.search).get("slide");
    await refreshSlideSelection();
    connectSlideEvents();
    window.addEventListener("pagehide", () => {
      slideEventSource?.close();
      slideEventSource = null;
      window.clearTimeout(slideSearchTimer);
    });
    window.addEventListener("pageshow", connectSlideEvents);
  }

  window.addEventListener("DOMContentLoaded", initialize);
})();
