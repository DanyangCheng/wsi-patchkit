"use strict";
(() => {
  const $ = (s) => document.querySelector(s);
  const names = { overview: "工作台", slides: "切片库", uploads: "上传管理", jobs: "任务记录", crops: "裁剪管理", trash: "回收站", account: "账号设置" };
  const states = { queued: "等待中", running: "裁剪中", completed: "已完成", failed: "失败", cancelled: "已取消" };
  let slides = [], jobs = [], crops = [], uploads = [], selected = new Set();
  let detail = null;
  let jobCursor = null, jobNext = null, jobPrevious = [], jobSequence = 0;
  const panelScrollPositions = new Map();
  let currentPanel = null;
  let detailSequence = 0, busyRefresh = false, downloadingCrops = false;
  const activeUploads = new Map();
  const uploadMessages = new Map();
  function node(tag, content, className) {
    const n = document.createElement(tag);
    if (content !== undefined) n.textContent = content;
    if (className) n.className = className;
    return n;
  }
  function action(label, callback, className = "secondary") {
    const b = node("button", label, className); b.type = "button";
    b.addEventListener("click", () => run(callback)); return b;
  }
  function link(label, href, className = "secondary") {
    const n = node("a", label, className); n.href = href; return n;
  }
  function status(message, error = false, target = "#status") {
    $(target).textContent = message; $(target).classList.toggle("error", error);
  }
  async function run(callback, target = "#status") {
    try { return await callback(); } catch (e) { status(e.message, true, target); }
  }
  async function api(path, method = "GET", payload) {
    const response = await fetch(path, {
      method, cache: "no-store", headers: payload === undefined ? {} : { "Content-Type": "application/json" },
      ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === "string" ? result.detail : `请求失败（${response.status}）`);
    return result;
  }
  function bytes(n) {
    if (!n) return "0 B";
    const i = Math.min(4, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / 1024 ** i).toLocaleString("zh-CN", { maximumFractionDigits: 1 })} ${["B", "KB", "MB", "GB", "TB"][i]}`;
  }
  function date(n) { return n ? new Date(typeof n === "number" ? n * 1000 : n).toLocaleString("zh-CN") : "时间未知"; }
  function title(s) { return s.path || s.id; }
  function thumb(id) { return `/iiif/3/${encodeURIComponent(id)}/full/384,/0/default.jpg`; }
  function viewerLink(id, job) {
    const params = new URLSearchParams({ slide: id, crop: "1" });
    if (job) {
      params.set("level", job.level);
      for (const k of ["x", "y", "width", "height"]) params.set(k, job.region[k]);
    }
    return `/?${params}`;
  }
  function empty(container, message) { container.replaceChildren(node("p", message, "empty")); }
  function row(label, description, actions = []) {
    const r = node("div", undefined, "row"), body = node("div", undefined, "grow");
    body.append(node("strong", label), node("p", description)); r.append(body, ...actions); return r;
  }
  function info(target, items) {
    $(target).replaceChildren(...items.flatMap(([k, v]) => [node("dt", k), node("dd", String(v))]));
  }
  function activeTab() { return location.hash.slice(1) in names ? location.hash.slice(1) : "overview"; }
  function route() {
    const tab = activeTab(); $("#page-title").textContent = names[tab];
    if (currentPanel) panelScrollPositions.set(currentPanel.dataset.panel, currentPanel.scrollTop);
    document.querySelectorAll("[data-panel]").forEach(n => {
      n.hidden = n.dataset.panel !== tab;
      n.tabIndex = 0;
      n.setAttribute("aria-label", names[n.dataset.panel]);
      if (!n.hidden) currentPanel = n;
    });
    currentPanel.scrollTop = panelScrollPositions.get(tab) || 0;
    document.querySelectorAll("[data-tab]").forEach(n => { n.classList.toggle("active", n.dataset.tab === tab); n.setAttribute("aria-current", n.dataset.tab === tab ? "page" : "false"); });
  }
  function renderOverview(data) {
    const stats = [["可访问切片", data.slides, `个人上传 ${data.uploads} 张`], ["裁剪结果", data.crops, `占用 ${bytes(data.crop_bytes)}`], ["进行中的任务", data.jobs.queued + data.jobs.running, `失败 ${data.jobs.failed} 个`], ["个人文件占用", bytes(data.upload_bytes + data.crop_bytes + data.pending_bytes), "含回收站和未完成上传"]];
    $("#stats").replaceChildren(...stats.map(([label, value, sub]) => {
      const n = node("article", undefined, "stat"); n.append(node("span", label), node("strong", value), node("small", sub)); return n;
    }));
    $("#upload-limit").textContent = `单张最大 ${bytes(data.max_upload_bytes)}；每个分块最多 8 MB。`;
    $("#recent-views").replaceChildren(...data.recent_views.map(v => {
      const s = slides.find(s => s.id === v.id);
      return row(title(s), date(v.viewed_at), [action("继续查看", () => openDetail(s))]);
    }));
    if (!data.recent_views.length) empty($("#recent-views"), "打开切片后，最近查看的记录会出现在这里。");
    $("#recent-slides").replaceChildren(...slides.filter(s => s.uploaded).slice(0, 5).map(s => row(title(s), `${bytes(s.size_bytes)} · ${date(s.modified_at)}`, [action("打开", () => openDetail(s))])));
    if (!$("#recent-slides").children.length) empty($("#recent-slides"), "上传第一张切片，开始整理你的工作空间。");
    const recent = data.recent_jobs || [];
    $("#recent-jobs").replaceChildren(...recent.map(j => row(j.filename, `${states[j.status]} · ${date(j.created_at)}`, [link("查看任务", "#jobs")])));
    if (!recent.length) empty($("#recent-jobs"), "还没有裁剪任务。可从切片库选择区域。");
  }
  function filteredSlides() {
    const query = $("#slide-search").value.toLowerCase(), project = $("#project-filter").value;
    return slides.filter(s => (!project || s.project === project) && [title(s), s.project, s.notes, ...s.tags].join(" ").toLowerCase().includes(query)).sort((a, b) => $("#slide-sort").value === "name" ? title(a).localeCompare(title(b)) : $("#slide-sort").value === "size" ? b.size_bytes-a.size_bytes : b.modified_at-a.modified_at);
  }
  function renderSlides() {
    const cards = filteredSlides().map(s => {
      const c = node("article", undefined, "card"), image = node("img", undefined, "thumbnail");
      image.src = thumb(s.id); image.loading = "lazy"; image.alt = title(s);
      const body = node("div", undefined, "card-body");
      body.append(node("h2", title(s)), node("p", `${bytes(s.size_bytes)} · ${s.uploaded ? "个人上传" : "共享切片"}`));
      for (const t of [s.project, ...s.tags].filter(Boolean)) body.append(node("span", t, "badge"));
      const actions = node("div", undefined, "actions"); actions.append(action("切片详情", () => openDetail(s)), link("查看与裁剪", viewerLink(s.id)));
      body.append(actions); c.append(image, body); return c;
    });
    $("#slide-grid").replaceChildren(...cards);
    if (!cards.length) empty($("#slide-grid"), "没有匹配的切片。可以调整搜索或上传切片。");
  }
  function renderJobs() {
    const filtered = jobs;
    $("#job-list").replaceChildren(...filtered.map(j => {
      const actions = [link("定位区域", viewerLink(j.slide_id, j))];
      if (j.status === "queued") actions.push(action("取消", async () => { await api(`/api/personal/jobs/${j.job_id}/cancel`, "POST"); await refresh(); }));
      if (["failed", "cancelled"].includes(j.status)) actions.push(action("重试", async () => { await api(`/api/personal/jobs/${j.job_id}/retry`, "POST"); await refresh(); }));
      if (j.status === "completed" && crops.some(r => r.filename === j.filename)) actions.push(link("下载", `/api/crops/${encodeURIComponent(j.filename)}/download`));
      const r = node("article", undefined, "job-record");
      const body = node("div", undefined, "job-main");
      const filename = node("h2", j.filename, "job-filename");
      const metadata = node("div", undefined, "job-meta");
      metadata.append(
        node("span", states[j.status], `job-state job-state--${j.status}`),
        node("span", `Level ${j.level}`),
        node("span", `${j.region.width} × ${j.region.height}`),
        node("span", date(j.created_at)),
      );
      body.append(filename, metadata);
      if (j.error) body.append(node("p", j.error, "job-error"));
      const controls = node("div", undefined, "actions job-actions");
      controls.append(...actions);
      r.append(body, controls);
      return r;
    }));
    if (!filtered.length) empty($("#job-list"), "当前没有此状态的任务。");
  }
  async function loadJobsPage(cursor = jobCursor, previous = jobPrevious) {
    const sequence = ++jobSequence;
    const params = new URLSearchParams({limit: "50"});
    if (cursor) params.set("cursor", cursor);
    if ($("#job-filter").value) params.set("status", $("#job-filter").value);
    if ($("#job-slide-filter").value) params.set("slide_id", $("#job-slide-filter").value);
    if ($("#job-since").value) params.set("since", new Date($("#job-since").value + "T00:00:00").getTime() / 1000);
    if ($("#job-until").value) {
      const end = new Date($("#job-until").value + "T00:00:00"); end.setDate(end.getDate() + 1);
      params.set("until", (end.getTime() - 1) / 1000);
    }
    $("#jobs-previous").disabled = $("#jobs-next").disabled = true;
    try {
      const result = await api(`/api/personal/jobs?${params}`);
      if (sequence !== jobSequence) return;
      jobs = result.items; jobCursor = cursor; jobPrevious = previous; jobNext = result.next_cursor;
      const total = $("#job-filter").value ? result.counts[$("#job-filter").value] || 0 : Object.values(result.counts).reduce((a, b) => a + b, 0);
      $("#jobs-page-status").textContent = `第 ${previous.length + 1} 页 · 共 ${total} 条 · 每页 50 条`;
      const panel = $("#jobs-panel"), scrollTop = panel.scrollTop;
      renderJobs(); panel.scrollTop = scrollTop;
    } finally {
      if (sequence === jobSequence) {
        $("#jobs-previous").disabled = !jobPrevious.length;
        $("#jobs-next").disabled = !jobNext;
      }
    }
  }
  function visibleCrops() { return crops.filter(r => r.filename.toLowerCase().includes($("#crops-search").value.toLowerCase())); }
  function renderCrops() {
    const available = new Set(crops.map(r => r.filename));
    selected = new Set([...selected].filter(s => available.has(s)));
    const filtered = visibleCrops();
    $("#crops-grid").replaceChildren(...filtered.map(r => {
      const c = node("article", undefined, "card"), image = node("img", undefined, "thumbnail");
      image.src = r.thumbnail_url; image.alt = r.filename; image.loading = "lazy"; image.decoding = "async";
      const body = node("div", undefined, "card-body"), label = node("label"), checkbox = node("input"); checkbox.type = "checkbox"; checkbox.checked = selected.has(r.filename); checkbox.setAttribute("aria-label", `选择 ${r.filename}`);
      checkbox.addEventListener("change", () => { checkbox.checked ? selected.add(r.filename) : selected.delete(r.filename); selectionInfo(); }); label.append(checkbox, document.createTextNode(" 选择"));
      body.append(label, node("h2", r.filename), node("p", `${bytes(r.size_bytes)} · ${date(r.modified_at)}`));
      const j = r.source?.slide_id ? r.source : null;
      if (j) { body.append(node("p", `Level ${j.level} · (${j.region.x}, ${j.region.y}) · ${j.region.width} × ${j.region.height}`)); }
      else body.append(node("p", "历史图像：来源坐标未记录"));
      const preview = node("button", undefined, "crop-preview-button");
      preview.type = "button";
      preview.setAttribute("aria-label", `查看 ${r.filename} 的详情`);
      preview.setAttribute("aria-haspopup", "dialog");
      preview.setAttribute("aria-controls", "crop-detail-dialog");
      preview.addEventListener("click", () => openCropDetail(r));
      preview.append(image); c.append(preview, body); return c;
    }));
    if (!filtered.length) empty($("#crops-grid"), "还没有匹配的裁剪结果。");
    selectionInfo();
  }
  function openCropDetail(crop) {
    const dialog = $("#crop-detail-dialog");
    $("#crop-detail-title").textContent = crop.filename;
    const preview = $("#crop-detail-preview");
    preview.src = crop.image_url; preview.alt = crop.filename;
    const source = crop.source;
    const slide = slides.find(s => s.id === source?.slide_id);
    const items = [["文件大小", bytes(crop.size_bytes)], ["保存时间", date(crop.modified_at)]];
    if (source?.slide_id) {
      items.push(["来源切片", slide ? title(slide) : source.slide_id], ["层级", `Level ${source.level}`]);
      if (source.region) items.push(["裁剪坐标", `(${source.region.x}, ${source.region.y})`], ["裁剪尺寸", `${source.region.width} × ${source.region.height}`]);
    }
    info("#crop-detail-info", items);
    const locate = $("#crop-locate-source");
    locate.hidden = !slide || !source?.region;
    locate.removeAttribute("href");
    if (!locate.hidden) locate.href = viewerLink(source.slide_id, source);
    $("#crop-source-status").textContent = !source?.slide_id || !source.region
      ? "未记录来源坐标，无法定位来源。"
      : !slide ? "来源切片当前不可访问，可能已移入回收站、删除或无访问权限。"
      : "在新标签页中打开来源切片并定位裁剪区域。";
    dialog.showModal();
  }
  function selectionInfo() {
    const visible = visibleCrops(), count = visible.filter(r => selected.has(r.filename)).length;
    $("#selection-count").textContent = `共 ${crops.length} 张 · 已选 ${selected.size} 张`;
    $("#select-all").checked = visible.length > 0 && count === visible.length;
    $("#select-all").indeterminate = count > 0 && count < visible.length;
    $("#download-crop-labels").disabled = $("#download-crops").disabled = selected.size === 0 || downloadingCrops;
    $("#delete-crops").disabled = selected.size === 0 || downloadingCrops;
  }
  async function downloadResponse(response, filename) {
    if (!response.ok) { const result = await response.json(); throw new Error(result.detail || "下载失败"); }
    const url = URL.createObjectURL(await response.blob()); const a = link("", url); a.download = filename; document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 30000);
  }
  async function refresh() {
    if (busyRefresh) return;
    busyRefresh = true; $("#refresh").disabled = true;
    try {
      const data = await Promise.all([api("/api/personal/slides"), loadJobsPage(), api("/api/crops"), api("/api/personal/overview"), api("/api/personal/trash"), api("/api/personal/uploads")]);
      slides = data[0]; crops = data[2]; uploads = data[5].map(r => activeUploads.has(r.id) ? (uploads.find(u => u.id === r.id) || r) : r);
      const selectedSlide = $("#job-slide-filter").value;
      $("#job-slide-filter").replaceChildren(new Option("所有切片", ""), ...slides.map(s => new Option(title(s), s.id)));
      if (selectedSlide && !slides.some(s => s.id === selectedSlide)) $("#job-slide-filter").append(new Option(`历史切片 ${selectedSlide}`, selectedSlide));
      $("#job-slide-filter").value = selectedSlide;
      const current = $("#project-filter").value;
      $("#project-filter").replaceChildren(new Option("所有项目", ""), ...[...new Set(slides.map(s => s.project).filter(Boolean))].sort().map(p => new Option(p, p)));
      $("#project-filter").value = [...$("#project-filter").options].some(o => o.value === current) ? current : "";
      renderSlides(); renderCrops(); renderOverview(data[3]); renderUploads();
      $("#trash-list").replaceChildren(...data[4].map(r => row(r.name, `移入时间 ${date(r.deleted_at)} · 关联任务 ${r.related_jobs}`, [action("恢复", async () => { await api(`/api/personal/slides/${encodeURIComponent(r.id)}/restore`, "POST"); status("切片已恢复"); await refresh(); })])));
      if (!data[4].length) empty($("#trash-list"), "回收站为空。");
    } finally { busyRefresh = false; $("#refresh").disabled = false; }
  }
  async function loadAccount() {
    const result = await api("/api/personal/account");
    $("#account-disabled").hidden = result.enabled; $("#account-content").hidden = !result.enabled;
    if (!result.enabled) return;
    const user = result.user;
    info("#account-info", [["用户名", user.username], ["账号角色", user.is_admin ? "管理员" : "普通用户"], ["账号状态", user.is_active ? "正常" : "已停用"], ["创建时间", date(user.created_at)]]);
    $("#profile-form").elements.display_name.value = result.profile.display_name || "";
    $("#profile-form").elements.notes.value = result.profile.notes || "";
    $("#greeting").textContent = `${result.profile.display_name || user.username}，开始今天的探索。`;
    $("#admin-link").hidden = !user.is_admin;
  }
  async function openDetail(s) {
    const sequence = ++detailSequence; detail = s;
    $("#detail-title").textContent = title(s); $("#slide-preview").src = thumb(s.id);
    $("#open-viewer").href = viewerLink(s.id); $("#trash-slide").hidden = !s.uploaded;
    for (const k of ["project", "notes"]) $("#slide-form").elements[k].value = s[k] || "";
    $("#slide-form").elements.tags.value = s.tags.join(", ");
    status("正在读取切片信息…", false, "#detail-status");
    $("#slide-info").replaceChildren();
    if (!$("#slide-dialog").open) $("#slide-dialog").showModal();
    try {
      const data = await api(`/api/slides/${encodeURIComponent(s.id)}`);
      if (sequence !== detailSequence) return;
      info("#slide-info", [["尺寸", `${data.width} × ${data.height} px`], ["MPP", data.mpp ? data.mpp.join(" × ") + " μm/px" : "未知"], ["文件大小", bytes(s.size_bytes)], ["格式", title(s).split(".").pop().toUpperCase()], ["来源", s.uploaded ? "个人上传" : "共享切片"]]);
      await api(`/api/personal/slides/${encodeURIComponent(s.id)}/view`, "POST");
      if (sequence === detailSequence) status("", false, "#detail-status");
    } catch (e) { if (sequence === detailSequence) status(e.message, true, "#detail-status"); }
  }
  function renderUploads() {
    $("#upload-list").replaceChildren(...uploads.map(u => {
      const running = activeUploads.has(u.id), message = uploadMessages.get(u.id);
      const actions = running ? [action("暂停", () => { activeUploads.get(u.id).abort(); })] : [action("选择原文件继续", () => $("#upload-files").click()), action("移除", async () => {
        if (!confirm(`移除“${u.filename}”的未完成上传？`)) return;
        await api(`/api/personal/uploads/${u.id}`, "DELETE"); uploadMessages.delete(u.id); uploads = uploads.filter(x => x.id !== u.id); renderUploads();
      }, "danger")];
      const r = row(u.filename, message || `${bytes(u.offset)} / ${bytes(u.size)} · ${running ? "传输中" : "待继续"}`, actions);
      const progress = node("progress"); progress.max = u.size; progress.value = u.offset; progress.setAttribute("aria-label", `${u.filename} 上传进度`); r.querySelector(".grow").append(progress); return r;
    }));
    if (!uploads.length) empty($("#upload-list"), "暂无未完成上传。");
  }
  async function upload(file) {
    let u = uploads.find(u => u.filename === file.name && u.size === file.size);
    if (u && !confirm(`发现“${file.name}”的未完成上传。确认选择的是同一个原文件并继续？`)) return;
    if (!u && slides.some(s => s.uploaded && title(s).split("/").pop() === file.name && s.size_bytes === file.size) && !confirm(`切片库中已有同名同大小文件“${file.name}”。是否仍然上传一份副本？`)) return;
    if (!u) { u = await api("/api/personal/uploads", "POST", { filename: file.name, size: file.size }); uploads.push(u); }
    if (activeUploads.has(u.id)) return;
    const controller = new AbortController(); activeUploads.set(u.id, controller); uploadMessages.delete(u.id); renderUploads();
    try {
      while (u.offset < file.size) {
        const chunk = file.slice(u.offset, Math.min(u.offset+8*1024*1024, file.size));
        const response = await fetch(`/api/personal/uploads/${u.id}?offset=${u.offset}`, { method: "PUT", body: chunk, signal: controller.signal });
        const result = await response.json(); if (!response.ok) throw new Error(result.detail || "上传失败");
        u.offset = result.offset; renderUploads();
      }
      if (controller.signal.aborted) throw new DOMException("暂停", "AbortError");
      uploadMessages.set(u.id, "传输完成，正在校验切片…"); renderUploads();
      await api(`/api/personal/uploads/${u.id}/complete`, "POST");
      uploads = uploads.filter(x => x.id !== u.id); status(`“${file.name}”上传成功`);
    } catch (e) {
      uploadMessages.set(u.id, e.name === "AbortError" ? "已暂停，重新选择原文件可继续" : `上传失败：${e.message}`);
      // A lost response may follow a successful append; always refresh server offset.
      try { const pending = await api("/api/personal/uploads"); const fresh = pending.find(x => x.id === u.id); if (fresh) u.offset = fresh.offset; } catch (_) { /* Resync again on refresh. */ }
    } finally { activeUploads.delete(u.id); renderUploads(); }
  }
  let uploadingBatch = false;
  async function uploadFiles(files) {
    if (uploadingBatch) { status("请等待当前批次完成后再选择文件", true); return; }
    uploadingBatch = true; $("#upload-files").disabled = true;
    try { for (const file of files) await run(() => upload(file)); }
    finally { uploadingBatch = false; $("#upload-files").disabled = false; $("#upload-files").value = ""; await run(refresh); }
  }
  window.addEventListener("hashchange", route);
  $("#refresh").addEventListener("click", () => run(refresh));
  for (const selector of ["#slide-search", "#project-filter", "#slide-sort"]) $(selector).addEventListener("input", renderSlides);
  for (const selector of ["#job-filter", "#job-slide-filter", "#job-since", "#job-until"]) $(selector).addEventListener("change", () => {
    jobCursor = null; jobPrevious = []; jobNext = null;
    run(() => loadJobsPage(null, []));
  });
  $("#jobs-next").addEventListener("click", () => run(() => loadJobsPage(jobNext, [...jobPrevious, jobCursor])));
  $("#jobs-previous").addEventListener("click", () => run(() => loadJobsPage(jobPrevious[jobPrevious.length - 1], jobPrevious.slice(0, -1))));
  $("#crops-search").addEventListener("input", renderCrops);
  $("#select-all").addEventListener("change", e => { for (const r of visibleCrops()) e.target.checked ? selected.add(r.filename) : selected.delete(r.filename); renderCrops(); });
  async function downloadCropPackage(labels) {
    if (downloadingCrops || !selected.size) return;
    const filenames = [...selected];
    const labelFormat = labels ? window.patchkitExports.format() : "none";
    downloadingCrops = true; selectionInfo();
    status("正在核对裁剪文件…", false, "#crop-download-status");
    try {
      crops = await api("/api/crops");
      const available = new Set(crops.map(crop => crop.filename));
      const missing = filenames.filter(filename => !available.has(filename));
      renderCrops();
      if (missing.length) throw new Error(`以下裁剪已不存在或无法访问，已清除失效选择：${missing.join("、")}。请重新选择后下载。`);
      status("正在打包，请稍候…", false, "#crop-download-status");
      const response = await fetch("/api/crops/batch-download", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filenames, include_images: !labels, label_format: labelFormat }),
      });
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        const detail = result.detail;
        if (response.status === 404 && detail === "unknown crop") throw new Error("所选裁剪文件不存在或当前账号无法访问，请刷新列表后重新选择。");
        if (response.status === 404 && detail === "Not Found") throw new Error("下载接口不存在，请更新并重启服务后刷新页面。");
        throw new Error(typeof detail === "string" ? detail : `下载失败（HTTP ${response.status}）`);
      }
      await downloadResponse(response, labels ? "wsi-patchkit-annotations.zip" : "wsi-patchkit-images.zip");
      status("已开始下载。", false, "#crop-download-status");
    } catch (error) {
      status(`下载失败：${error.message}`, true, "#crop-download-status");
    } finally { downloadingCrops = false; selectionInfo(); }
  }
  $("#download-crops").addEventListener("click", () => downloadCropPackage(false));
  $("#download-crop-labels").addEventListener("click", () => downloadCropPackage(true));
  $("#download-manifest").addEventListener("click", () => run(async () => {
    const manifest = await api("/api/personal/manifest");
    if (selected.size) manifest.crops = manifest.crops.filter(j => selected.has(j.filename));
    await downloadResponse(new Response(JSON.stringify(manifest, null, 2), { headers: { "Content-Type": "application/json" } }), "crop-manifest.json");
  }));
  $("#delete-crops").addEventListener("click", () => run(async () => {
    if (!selected.size || !confirm(`永久删除所选 ${selected.size} 张裁剪图？`)) return;
    await api("/api/crops/batch-delete", "POST", { filenames: [...selected] }); selected.clear(); await refresh();
  }));
  $("#close-crop-detail").addEventListener("click", () => $("#crop-detail-dialog").close());
  $("#crop-detail-dialog").addEventListener("click", event => {
    const dialog = event.currentTarget;
    if (event.target !== dialog) return;
    const bounds = dialog.getBoundingClientRect();
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close();
  });
  $("#close-detail").addEventListener("click", () => { ++detailSequence; $("#slide-dialog").close(); });
  $("#slide-form").addEventListener("submit", e => { e.preventDefault(); run(async () => {
    const data = Object.fromEntries(new FormData(e.target)); data.tags = data.tags.split(/[,，]/).map(t => t.trim()).filter(Boolean);
    await api(`/api/personal/slides/${encodeURIComponent(detail.id)}`, "PUT", data); status("切片资料已保存", false, "#detail-status"); await refresh();
  }, "#detail-status"); });
  $("#trash-slide").addEventListener("click", () => run(async () => {
    const result = await api(`/api/personal/jobs?${new URLSearchParams({slide_id: detail.id, limit: "1"})}`);
    const count = Object.values(result.counts).reduce((a, b) => a + b, 0);
    if (!confirm(`将“${title(detail)}”移入回收站？关联 ${count} 个裁剪任务；裁剪结果保留。`)) return;
    await api(`/api/personal/slides/${encodeURIComponent(detail.id)}/trash`, "POST"); $("#slide-dialog").close(); status("已移入回收站，可随时恢复"); await refresh();
  }, "#detail-status"));
  $("#upload-files").addEventListener("change", e => uploadFiles([...e.target.files]));
  const drop = $("#dropzone");
  for (const event of ["dragenter", "dragover"]) drop.addEventListener(event, e => { e.preventDefault(); drop.classList.add("dragover"); });
  for (const event of ["dragleave", "drop"]) drop.addEventListener(event, e => { e.preventDefault(); drop.classList.remove("dragover"); });
  drop.addEventListener("drop", e => { location.hash = "uploads"; uploadFiles([...e.dataTransfer.files]); });
  $("#profile-form").addEventListener("submit", e => { e.preventDefault(); run(async () => {
    const button = e.submitter; button.disabled = true;
    try { await api("/api/personal/account", "PUT", Object.fromEntries(new FormData(e.target))); status("资料已保存", false, "#profile-status"); await loadAccount(); } finally { button.disabled = false; }
  }, "#profile-status"); });
  $("#password-form").addEventListener("submit", e => { e.preventDefault(); run(async () => {
    const p = Object.fromEntries(new FormData(e.target));
    if (p.new_password !== p.confirm_password) throw new Error("两次输入的新密码不一致");
    if (p.new_password === p.current_password) throw new Error("新密码应与当前密码不同");
    const button = e.submitter; button.disabled = true;
    status("正在更新密码…", false, "#password-status");
    try { await api("/api/auth/password", "POST", { current_password: p.current_password, new_password: p.new_password }); e.target.reset(); status("密码已更新，请重新登录", false, "#password-status"); location.replace("/login"); }
    catch (error) { const messages = { "incorrect current password": "当前密码不正确", "too many password attempts": "尝试过于频繁，请稍后再试", "account changed; log in again": "账号已发生变化，请重新登录" }; throw new Error(messages[error.message] || error.message); }
    finally { button.disabled = false; }
  }, "#password-status"); });
  $("#logout-all").addEventListener("click", () => run(async () => { if (!confirm("退出所有设备上的登录会话？")) return; await api("/api/auth/logout-all", "POST"); location.replace("/login"); }));
  route(); run(async () => { await Promise.all([refresh(), loadAccount(), window.patchkitExports.load(renderCrops)]); });
  setInterval(() => { if (!document.hidden && !activeUploads.size && !$("#slide-dialog").open && ["overview", "jobs"].includes(activeTab())) run(refresh); }, 5000);
})();
