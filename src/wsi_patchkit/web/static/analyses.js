(() => {
  "use strict";

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function formatAnalysisText(record) {
    const lines = [record.display_name || record.id || ""];
    if (record.summary) lines.push(`摘要：${record.summary}`);
    for (const block of record.blocks || []) {
      lines.push("");
      if (block.title) lines.push(block.title);
      if (block.type === "text") {
        lines.push(block.text || "");
      } else if (block.type === "kv") {
        for (const item of block.items || []) {
          const note = item.note ? ` (${item.note})` : "";
          lines.push(`${item.label}: ${item.value}${note}`);
        }
      } else if (block.type === "table") {
        lines.push((block.columns || []).join("\t"));
        for (const row of block.rows || []) {
          lines.push(row.join("\t"));
        }
      } else if (block.type === "list") {
        for (const item of block.items || []) {
          lines.push(`- ${item}`);
        }
      }
    }
    if (record.provenance) {
      lines.push("", "来源信息");
      if (typeof record.provenance === "string") {
        lines.push(record.provenance);
      } else {
        for (const [key, value] of Object.entries(record.provenance)) {
          lines.push(`${key}: ${value}`);
        }
      }
    }
    return lines.join("\n");
  }

  function renderBlock(block) {
    const wrapper = element("section", "analysis-block");
    if (block.title) {
      wrapper.append(element("h4", "analysis-block-title", block.title));
    }
    if (block.type === "text") {
      const toneClass = block.tone && block.tone !== "default"
        ? ` analysis-tone-${block.tone}`
        : "";
      wrapper.append(element("p", `analysis-text${toneClass}`, block.text));
      return wrapper;
    }
    if (block.type === "kv") {
      const list = element("dl", "analysis-kv");
      for (const item of block.items || []) {
        const row = element("div", "analysis-kv-row");
        const term = element("dt", "analysis-kv-label", item.label);
        const detail = element("dd", "analysis-kv-value");
        detail.append(element("span", "analysis-kv-number", item.value));
        if (item.note) {
          detail.append(element("small", "analysis-kv-note", item.note));
        }
        row.append(term, detail);
        list.append(row);
      }
      wrapper.append(list);
      return wrapper;
    }
    if (block.type === "table") {
      const scroll = element("div", "analysis-table-wrap");
      const table = element("table", "analysis-table");
      const thead = element("thead");
      const headRow = element("tr");
      for (const column of block.columns || []) {
        headRow.append(element("th", "", column));
      }
      thead.append(headRow);
      const tbody = element("tbody");
      for (const rowValues of block.rows || []) {
        const row = element("tr");
        for (const cell of rowValues) {
          row.append(element("td", "", cell));
        }
        tbody.append(row);
      }
      table.append(thead, tbody);
      scroll.append(table);
      wrapper.append(scroll);
      return wrapper;
    }
    const items = element("ul", "analysis-list-items");
    for (const item of block.items || []) {
      items.append(element("li", "", item));
    }
    wrapper.append(items);
    return wrapper;
  }

  function renderProvenance(provenance) {
    const details = element("details", "analysis-provenance");
    details.append(element("summary", "", "来源信息"));
    if (typeof provenance === "string") {
      details.append(element("p", "analysis-provenance-text", provenance));
      return details;
    }
    const list = element("dl", "analysis-kv analysis-provenance-kv");
    for (const [key, value] of Object.entries(provenance)) {
      const row = element("div", "analysis-kv-row");
      row.append(
        element("dt", "analysis-kv-label", key),
        element("dd", "analysis-kv-value", String(value)),
      );
      list.append(row);
    }
    details.append(list);
    return details;
  }

  function buildCard(record, open, maskEdited) {
    const details = element("details", "analysis-card");
    details.open = open;

    const summary = element("summary", "analysis-card-summary");
    const heading = element("span", "analysis-card-heading");
    heading.append(element("span", "analysis-card-title", record.display_name || record.id));
    if (record.summary) {
      heading.append(element("span", "analysis-card-preview", record.summary));
    }

    const copyButton = element("button", "analysis-copy-button", "复制");
    copyButton.type = "button";
    copyButton.setAttribute("aria-label", `复制 ${record.display_name || record.id} 分析文本`);
    let copyTimer = 0;
    const setCopyFeedback = (label) => {
      copyButton.textContent = label;
      window.clearTimeout(copyTimer);
      copyTimer = window.setTimeout(() => {
        copyButton.textContent = "复制";
      }, 1500);
    };
    copyButton.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      const clipboard = window.navigator?.clipboard ?? globalThis.navigator?.clipboard;
      const writer = clipboard?.writeText;
      if (typeof writer !== "function") {
        setCopyFeedback("复制失败");
        return;
      }
      Promise.resolve(writer.call(clipboard, formatAnalysisText(record)))
        .then(() => setCopyFeedback("已复制"), () => setCopyFeedback("复制失败"));
    });
    summary.append(heading, copyButton);

    const body = element("div", "analysis-card-body");
    const notice = element(
      "p",
      "analysis-edit-notice",
      "关联图层含手动掩码修改，以下量化结果对应上游原始预测",
    );
    notice.hidden = !maskEdited;
    body.append(notice);
    for (const block of record.blocks || []) {
      body.append(renderBlock(block));
    }
    if (record.provenance) {
      body.append(renderProvenance(record.provenance));
    }
    details.append(summary, body);
    return { details, notice };
  }

  function createRenderer({ section, count, list }) {
    let cards = new Map();

    function render(analyses = [], editedOverlayIds = new Set()) {
      const records = Array.isArray(analyses) ? analyses : [];
      if (!records.length) {
        cards.clear();
        list.replaceChildren();
        count.textContent = "";
        section.hidden = true;
        return;
      }
      section.hidden = false;
      count.textContent = `(${records.length})`;
      const nextCards = new Map();
      const children = [];
      for (const record of records) {
        const token = record.cache_token ?? JSON.stringify(record);
        const maskEdited = Boolean(record.overlay_id && editedOverlayIds.has(record.overlay_id));
        const previous = cards.get(record.id);
        if (previous && previous.token === token) {
          previous.notice.hidden = !maskEdited;
          nextCards.set(record.id, previous);
          children.push(previous.details);
          continue;
        }
        const open = previous ? Boolean(previous.details.open) : record.initially_expanded !== false;
        const { details, notice } = buildCard(record, open, maskEdited);
        nextCards.set(record.id, { token, record, details, notice });
        children.push(details);
      }
      cards = nextCards;
      list.replaceChildren(...children);
    }

    return {
      render,
      clear() {
        render([]);
      },
    };
  }

  window.patchkitAnalyses = { createRenderer, formatAnalysisText };
})();
