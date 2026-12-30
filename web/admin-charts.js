"use strict";

// 公共图文组件：无业务副作用的 SVG 图表与折叠面板，挂载到 window.AdminCharts。
// 由 etf-mapping / etf-collection / market-collection 共用；新增页面文件须同步注册
// workspace_web.py 静态白名单、index.html 与 UI 测试加载器。
(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";

  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  };
  const svgEl = (tag, attrs, text) => {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v !== undefined && v !== null) node.setAttribute(k, String(v));
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };
  const badge = (tone, text) => {
    const node = el("span", undefined, "admin-badge admin-badge--" + tone);
    const dot = el("span", undefined, "admin-badge__dot");
    dot.setAttribute("aria-hidden", "true");
    node.append(dot, document.createTextNode(text));
    return node;
  };

  function donutGauge(title, pctValue, subText, hintText, tone, badgeText) {
    const box = el("div", undefined, "admin-gauge-card");
    const r = 33;
    const circ = 2 * Math.PI * r;
    const pct = Math.max(0, Math.min(100, Number(pctValue || 0)));
    const arcLen = (circ * pct) / 100;
    const svg = svgEl("svg", { viewBox: "0 0 84 84", class: "em-donut-svg", role: "img", "aria-label": title + " " + pct + "%" });
    svg.append(
      svgEl("circle", { cx: 42, cy: 42, r, class: "em-donut-track" }),
      svgEl("circle", {
        cx: 42, cy: 42, r,
        class: "em-donut-arc em-tone-" + tone,
        "stroke-dasharray": arcLen.toFixed(2) + " " + circ.toFixed(2),
      }),
      svgEl("text", { x: 42, y: 39, class: "em-donut-pct" }, pct.toFixed(1) + "%"),
      svgEl("text", { x: 42, y: 55, class: "em-donut-sub" }, subText)
    );
    const body = el("div", undefined, "admin-gauge-card__body");
    body.append(el("p", title, "admin-metric__label"), badge(tone === "brand" ? "ok" : tone, badgeText), el("p", hintText, "admin-metric__hint"));
    box.append(svg, body);
    return box;
  }

  function horizontalBarsSvg(items, maxVal, options = {}) {
    const width = 620;
    const rowH = 34;
    const padTop = 10;
    const labelW = 188;
    const barMaxW = 326;
    const height = padTop + Math.max(1, items.length) * rowH + 8;
    const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, class: "em-chart-svg", role: "img", "aria-label": options.ariaLabel || "统计柱状图" });
    if (!items.length) {
      svg.append(svgEl("text", { x: 10, y: 24, class: "em-svg-note" }, options.emptyText || "暂无数据"));
      return svg;
    }
    const denom = Math.max(1, maxVal);
    items.forEach((item, idx) => {
      const y = padTop + idx * rowH;
      const barW = item.count > 0 ? Math.max(4, Math.round((item.count / denom) * barMaxW)) : 0;
      const g = svgEl("g", options.onClick ? { class: "em-svg-clickable", tabindex: "0", role: "button", "aria-label": item.label + " " + item.valueText } : {});
      const label = item.needsManual ? "⚠️ " + item.label : item.label;
      g.append(
        svgEl("text", { x: 4, y: y + 15, class: "em-svg-label" }, label.slice(0, 18)),
        svgEl("rect", { x: labelW, y: y + 5, width: barMaxW, height: 14, rx: 7, class: "em-svg-track" }),
        svgEl("rect", { x: labelW, y: y + 5, width: barW, height: 14, rx: 7, class: "em-tone-" + (item.tone || "brand") }),
        svgEl("text", { x: width - 6, y: y + 15, class: "em-svg-value" }, item.valueText)
      );
      if (item.note) g.append(svgEl("title", {}, item.note));
      if (options.onClick) {
        g.addEventListener("click", () => options.onClick(item));
        g.addEventListener("keydown", ev => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); options.onClick(item); }
        });
      }
      svg.append(g);
    });
    return svg;
  }

  function stackedBarSvg(segments, total) {
    const width = 620;
    const svg = svgEl("svg", { viewBox: `0 0 ${width} 22`, class: "em-chart-svg", role: "img", "aria-label": "板块穿透状态比例条" });
    svg.append(svgEl("rect", { x: 0, y: 4, width, height: 14, rx: 7, class: "em-svg-track" }));
    if (!total) return svg;
    let cursor = 0;
    for (const seg of segments) {
      if (!seg.count) continue;
      const w = Math.max(3, (seg.count / total) * width);
      const rect = svgEl("rect", {
        x: cursor.toFixed(2),
        y: 4,
        width: Math.min(w, width - cursor).toFixed(2),
        height: 14,
        class: "em-tone-" + seg.tone,
      });
      rect.append(svgEl("title", {}, `${seg.label}：${seg.count}（${seg.pct}%）`));
      svg.append(rect);
      cursor += w;
    }
    return svg;
  }

  function miniExposureBar(pctVal, tone = "brand") {
    const wrap = el("div", undefined, "em-mini-bar");
    const pct = Math.max(0, Math.min(100, Number(pctVal || 0)));
    const svg = svgEl("svg", { viewBox: "0 0 64 8", class: "em-mini-svg", "aria-hidden": "true" });
    svg.append(
      svgEl("rect", { x: 0, y: 1, width: 64, height: 6, rx: 3, class: "em-svg-track" }),
      svgEl("rect", { x: 0, y: 1, width: Math.round((pct / 100) * 64), height: 6, rx: 3, class: "em-tone-" + tone })
    );
    wrap.append(svg, el("span", pctVal == null ? "—" : pct.toFixed(1) + "%", "tabular"));
    return wrap;
  }

  // Share of a total as a small bar; widths are SVG attributes, the page has no inline styles.
  function share(value, total, tone, text) {
    const box = el("span", undefined, "em-mini-bar");
    const svg = svgEl("svg", { viewBox: "0 0 64 8", class: "em-mini-svg", role: "img", "aria-label": text });
    const width = total > 0 ? Math.max(0, Math.min(64, Math.round((value / total) * 64))) : 0;
    svg.append(svgEl("rect", { x: 0, y: 0, width: 64, height: 8, rx: 4, class: "em-svg-track" }),
      svgEl("rect", { x: 0, y: 0, width, height: 8, rx: 4, class: "em-tone-" + tone }));
    box.append(svg, el("span", text, "tabular"));
    return box;
  }

  // 长标识截断展示，完整值留在 title，可一键复制；复制不可用时就地展开。
  function idChip(value) {
    const s = String(value ?? "");
    if (!s) return el("span", "—", "admin-table__secondary");
    const wrap = el("span", undefined, "id-chip");
    const label = el("span", s.length <= 14 ? s : s.slice(0, 8) + "…" + s.slice(-4), "id-text");
    label.title = s;
    wrap.append(label);
    if (s.length > 14) {
      const copy = el("button", "复制", "id-copy");
      copy.type = "button";
      copy.title = "复制完整标识";
      copy.addEventListener("click", async () => {
        try {
          if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) await navigator.clipboard.writeText(s);
          else label.textContent = s;
        } catch { label.textContent = s; }
      });
      wrap.append(copy);
    }
    return wrap;
  }

  function techFold(summaryText, testid) {
    const fold = el("details", undefined, "tech-fold");
    if (testid) fold.dataset.testid = testid;
    const body = el("div", undefined, "fold-body");
    fold.append(el("summary", summaryText), body);
    return { fold, body };
  }

  const SEG_NAMES = ["源→接收", "接收→可用", "可用→决策"];
  const SEG_TONES = ["brand", "warning", "unknown"];
  const fmtSec = v => (v == null ? "缺" : (v < 0 ? "−" : "") + Math.abs(v).toFixed(2) + "s");

  // 单样本四时钟三段横条：可配置阈值竖线；缺项断段、负值标异常且禁止归零；
  // 悬浮与键盘聚焦展示三段明细。单样本三段之和严格等于总耗时（由后端保证）。
  function latencySplitBar(sample, options = {}) {
    const threshold = options.threshold ?? 10;
    const width = options.width || 160;
    const height = 14;
    const wrap = el("span", undefined, "mc-latency" + (options.compact ? " mc-latency--compact" : ""));
    if (!sample || sample.total == null) {
      wrap.append(el("span", options.emptyText || "—", "mc-latency__empty"));
      return wrap;
    }
    const segs = sample.segments || [null, null, null];
    const total = Number(sample.total);
    const scale = Math.max(total, threshold, 0.001) * 1.12;
    const detail = SEG_NAMES.map((name, i) => name + " " + fmtSec(segs[i])).join(" · ")
      + " · 总 " + fmtSec(total) + "（阈值 " + threshold + "s）"
      + (sample.negative ? " · 含负耗时异常" : "")
      + ((sample.missing || []).length ? " · 含缺段" : "");
    const svg = svgEl("svg", {
      viewBox: `0 0 ${width} ${height}`, class: "mc-latency__svg", role: "img", tabindex: "0",
      "aria-label": detail,
    });
    svg.append(svgEl("rect", { x: 0, y: 3, width, height: 8, rx: 4, class: "em-svg-track" }));
    let cursor = 0;
    segs.forEach((v, i) => {
      if (v == null) {
        svg.append(svgEl("rect", { x: cursor.toFixed(2), y: 3, width: 6, height: 8, class: "mc-latency__missing" }));
        cursor += 6;
        return;
      }
      const w = Math.max(1, (Math.abs(v) / scale) * width);
      svg.append(svgEl("rect", {
        x: cursor.toFixed(2), y: 3, width: w.toFixed(2), height: 8,
        class: v < 0 ? "mc-latency__negative" : "em-tone-" + SEG_TONES[i],
      }));
      cursor += w;
    });
    const tx = Math.min(width - 1, (threshold / scale) * width);
    svg.append(svgEl("line", { x1: tx.toFixed(2), y1: 0, x2: tx.toFixed(2), y2: height, class: "mc-latency__threshold" }));
    svg.append(svgEl("title", {}, detail));
    wrap.append(svg, el("span", fmtSec(total), "tabular mc-latency__total"));
    return wrap;
  }

  window.AdminCharts = {
    el, svgEl, badge, donutGauge, horizontalBarsSvg, stackedBarSvg, miniExposureBar,
    share, idChip, techFold, latencySplitBar,
  };
})();
