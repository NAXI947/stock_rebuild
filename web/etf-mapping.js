"use strict";

// Admin page: ETF mapping, whitelists, sector penetration, manual review highlights & CSV exports.
(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const TABS = [
    { key: "manual", label: "需人工核验清单", dataset: "manual_actions" },
    { key: "sectors", label: "板块穿透明细", dataset: "sectors" },
    { key: "whitelist", label: "ETF 交易白名单", dataset: "whitelist" },
    { key: "qmt", label: "QMT 实盘白名单对照", dataset: "qmt_whitelist" },
  ];
  const SECTOR_LABELS = {
    ENTRY_READY: "已完成穿透（可开仓）",
    STATIC_LOW_TURNOVER: "静态达标（成交额受限）",
    BROAD_UNATTRIBUTED: "大板块待人工登记归属",
    NO_QUALIFIED_ETF: "尚无达标 ETF",
    MEMBERS_UNAVAILABLE: "成员待补或不可用",
  };
  const TIER_LABELS = {
    ENTRY_READY: "可开仓白名单",
    STATIC_LOW_TURNOVER: "静态达标(成交额受限)",
    ADMITTED_WITH_WEIGHTS: "已准入(有权重未穿透)",
    ADMITTED_NO_WEIGHTS: "已准入(缺权重)",
    REJECTED: "未准入",
  };
  const QMT_LABELS = {
    ALIGNED: "白名单一致",
    ACTIVE_NOT_IN_QMT: "模拟活跃但不在 QMT 白名单",
    NON_STRATEGY_OVERLAP: "QMT 划为非策略但属可开仓池",
    QMT_NOT_ADMITTED: "在 QMT 白名单但策略未准入",
    QMT_NOT_ENTRY_READY: "在 QMT 白名单但未达可开仓",
  };
  const EXPORT_NAMES = {
    manual_actions: "人工核验待办清单",
    sectors: "板块穿透完成度明细",
    whitelist: "ETF交易白名单明细",
    qmt_whitelist: "QMT实盘白名单对照",
  };

  function toCsvCell(val) {
    const text = val === null || val === undefined ? "" : String(val);
    return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  function buildCsvText(columns, rows) {
    const lines = [columns.map(toCsvCell).join(",")];
    for (const row of rows) {
      lines.push(row.map(toCsvCell).join(","));
    }
    return "\ufeff" + lines.join("\r\n");
  }

  window.renderEtfMapping = async function ({ screen, api, apiRoot, isCurrent }) {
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
    const integer = v => Number(v || 0).toLocaleString("zh-CN");
    const fmtTime = v => {
      if (!v) return "未记录";
      const d = new Date(v);
      if (Number.isNaN(d.getTime())) return String(v);
      return new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
        hour12: false, timeZone: "Asia/Shanghai",
      }).format(d);
    };
    const badge = (tone, text) => {
      const node = el("span", undefined, "admin-badge admin-badge--" + tone);
      const dot = el("span", undefined, "admin-badge__dot");
      dot.setAttribute("aria-hidden", "true");
      node.append(dot, document.createTextNode(text));
      return node;
    };
    const card = (heading, note) => {
      const section = el("section", undefined, "admin-card");
      const head = el("div", undefined, "admin-card__header");
      const copy = el("div");
      copy.append(el("h2", heading));
      if (note) copy.append(el("p", note));
      head.append(copy);
      const body = el("div", undefined, "admin-card__body");
      section.append(head, body);
      return { section, head, body };
    };
    const table = (columns, rows, rowClasses = [], emptyText = "当前筛选条件下无记录") => {
      if (!rows.length) return el("p", emptyText, "admin-empty");
      const wrap = el("div", undefined, "admin-table-wrap");
      const tbl = el("table", undefined, "admin-table");
      const thead = el("thead");
      const hr = el("tr");
      for (const col of columns) hr.append(el("th", col));
      thead.append(hr);
      const tbody = el("tbody");
      rows.forEach((cells, idx) => {
        const tr = el("tr", undefined, rowClasses[idx] || "");
        for (const item of cells) {
          const td = el("td");
          if (item instanceof Object && typeof item.tagName === "string") td.append(item);
          else td.textContent = item ?? "—";
          tr.append(td);
        }
        tbody.append(tr);
      });
      tbl.append(thead, tbody);
      wrap.append(tbl);
      return wrap;
    };

    const root = el("div", undefined, "admin-page data-updates-page etf-mapping-page");
    const stateBox = el("div");
    const contentBox = el("div", undefined, "etf-mapping-page");
    const statusMsg = el("p", undefined, "shell-note");
    statusMsg.hidden = true;
    statusMsg.setAttribute("role", "status");

    const ui = {
      tab: "manual",
      q: "",
      subFilter: "ALL",
      onlyManual: false,
      page: 1,
      pageSize: 25,
    };
    let data = null;
    let loading = false;
    let exporting = false;
    let requestSeq = 0;

    const live = () => isCurrent();

    function showNotice(text, isError = false) {
      statusMsg.textContent = text || "";
      statusMsg.hidden = !text;
      statusMsg.classList.toggle("update-error", isError);
    }

    async function downloadCsv(dataset) {
      if (exporting) return;
      exporting = true;
      showNotice("正在生成 CSV 明细…");
      try {
        const res = await api(apiRoot + "/etf-mapping/export?dataset=" + encodeURIComponent(dataset));
        if (!live()) return;
        const csv = buildCsvText(res.columns || [], res.rows || []);
        const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = el("a");
        const day = String(res.generated_at || "").slice(0, 10) || "export";
        link.href = url;
        link.download = (EXPORT_NAMES[dataset] || dataset) + "_" + day + ".csv";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showNotice("已导出 " + (EXPORT_NAMES[dataset] || dataset) + "（" + integer((res.rows || []).length) + " 行）");
      } catch (err) {
        if (live()) showNotice("导出失败：" + (err.message || "请求异常"), true);
      } finally {
        exporting = false;
      }
    }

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
      const labelW = 190;
      const barMaxW = 290;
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
        const g = svgEl("g", options.onClick ? { class: "em-svg-clickable" } : {});
        const label = item.needsManual ? "⚠️ " + item.label : item.label;
        g.append(
          svgEl("text", { x: 4, y: y + 15, class: "em-svg-label" }, label.slice(0, 18)),
          svgEl("rect", { x: labelW, y: y + 5, width: barMaxW, height: 14, rx: 7, class: "em-svg-track" }),
          svgEl("rect", { x: labelW, y: y + 5, width: barW, height: 14, rx: 7, class: "em-tone-" + (item.tone || "brand") }),
          svgEl("text", { x: width - 6, y: y + 15, class: "em-svg-value" }, item.valueText)
        );
        if (item.note) g.append(svgEl("title", {}, item.note));
        if (options.onClick) g.addEventListener("click", () => options.onClick(item));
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

    function filterAndRenderTable(tableWrap, pagerInfo, prevBtn, nextBtn) {
      const needle = ui.q.trim().toLowerCase();
      let rows = [];
      let columns = [];
      let rowClasses = [];

      if (ui.tab === "manual") {
        rows = data.tables.manual_actions.filter(item => {
          if (ui.onlyManual && item.severity !== "HIGH") return false;
          if (ui.subFilter !== "ALL" && item.category !== ui.subFilter) return false;
          if (!needle) return true;
          return [item.target_code, item.target_name, item.category_label, item.metric_text, item.detail_text]
            .some(v => String(v || "").toLowerCase().includes(needle));
        });
        columns = ["优先级", "人工核验类别", "目标代码 / 名称", "关键指标", "说明与建议操作"];
      } else if (ui.tab === "sectors") {
        rows = data.tables.sectors.filter(item => {
          if (ui.onlyManual && !item.needs_manual) return false;
          if (ui.subFilter !== "ALL" && item.status !== ui.subFilter) return false;
          if (!needle) return true;
          return [item.sector_id, item.name, ...(item.top_etfs || [])].some(v => String(v || "").toLowerCase().includes(needle));
        });
        columns = ["板块名称 / ID", "穿透状态", "成员数 / 归属", "可开仓 / 静态 ETF", "最高已知暴露", "重点核验说明"];
      } else if (ui.tab === "whitelist") {
        rows = data.tables.whitelist.filter(item => {
          if (ui.onlyManual && !item.needs_manual) return false;
          if (ui.subFilter !== "ALL" && item.tier !== ui.subFilter) return false;
          if (!needle) return true;
          return [item.code, item.name, item.index_code, item.index_name, item.top_sector, item.reject_reason]
            .some(v => String(v || "").toLowerCase().includes(needle));
        });
        columns = ["ETF / 名称", "白名单层级", "跟踪指数", "权重 / 板块暴露", "近5日均额", "QMT / 模拟状态"];
      } else {
        rows = data.tables.qmt_comparison.filter(item => {
          if (ui.onlyManual && !item.needs_manual) return false;
          if (ui.subFilter !== "ALL" && item.status !== ui.subFilter) return false;
          if (!needle) return true;
          return [item.code, item.name, item.note, item.sim_state].some(v => String(v || "").toLowerCase().includes(needle));
        });
        columns = ["ETF / 名称", "QMT allowed_etfs", "策略白名单", "模拟盘状态", "QMT 账户持仓", "核对结论"];
      }

      const total = rows.length;
      const pages = Math.max(1, Math.ceil(total / ui.pageSize));
      if (ui.page > pages) ui.page = pages;
      const slice = rows.slice((ui.page - 1) * ui.pageSize, ui.page * ui.pageSize);

      const displayRows = slice.map(r => {
        if (ui.tab === "manual") {
          const isHigh = r.severity === "HIGH";
          rowClasses.push(isHigh ? "em-row--manual-high" : "em-row--manual-medium");
          const targetCell = el("div");
          targetCell.append(el("span", r.target_name, "admin-table__primary"), el("span", r.target_code, "admin-table__secondary tabular"));
          const detailCell = el("div");
          detailCell.append(el("span", r.detail_text, "admin-table__primary"), el("span", "建议：" + r.action_hint, "admin-table__secondary"));
          return [
            badge(isHigh ? "danger" : "warning", isHigh ? "⚠️ 重点人工核验" : "待关注"),
            r.category_label,
            targetCell,
            r.metric_text,
            detailCell,
          ];
        }
        if (ui.tab === "sectors") {
          rowClasses.push(r.status === "BROAD_UNATTRIBUTED" ? "em-row--manual-high" : r.needs_manual ? "em-row--manual-medium" : "");
          const secCell = el("div");
          secCell.append(el("span", r.name, "admin-table__primary"), el("span", r.sector_id, "admin-table__secondary tabular"));
          const tone = r.status === "ENTRY_READY" ? "ok" : r.status === "STATIC_LOW_TURNOVER" ? "warning" : r.status === "BROAD_UNATTRIBUTED" ? "danger" : "unknown";
          const memberCell = el("div");
          memberCell.append(
            el("span", integer(r.member_count) + " 只" + (r.is_broad ? "（大板块 ≥300）" : ""), "admin-table__primary"),
            el("span", r.taxonomy_registered ? "已登记产业归属" : r.governance_note ? "按规则不登记产业归属" : r.is_broad ? "⚠️ 未登记产业归属" : "普通板块免登记", "admin-table__secondary")
          );
          const etfCell = el("div");
          etfCell.append(el("span", `${r.ready_etf_count} 可开仓 / ${r.static_etf_count} 静态`, "admin-table__primary"));
          if (r.top_etfs?.length) {
            const tags = el("div", undefined, "em-tag-list");
            for (const c of r.top_etfs.slice(0, 3)) tags.append(el("span", c, "em-code-pill"));
            etfCell.append(tags);
          }
          const manualNote = r.blocked_candidates?.length
            ? "⚠️ 拦截：" + r.blocked_candidates.map(b => `${b.index_code}(${(Number(b.known_exposure) * 100).toFixed(1)}%)`).join("、")
            : r.governance_note ? r.governance_note : r.needs_manual ? "⚠️ 板块成员待补采或重验" : "无需人工干预";
          return [
            secCell,
            badge(tone, (r.needs_manual ? "⚠️ " : "") + (SECTOR_LABELS[r.status] || r.status)),
            memberCell,
            etfCell,
            miniExposureBar(r.max_exposure_pct, r.status === "BROAD_UNATTRIBUTED" ? "danger" : "brand"),
            manualNote,
          ];
        }
        if (ui.tab === "whitelist") {
          rowClasses.push(r.needs_manual ? "em-row--manual-high" : "");
          const etfCell = el("div");
          etfCell.append(el("span", r.name, "admin-table__primary"), el("span", `${r.code} · ${r.etf_type || "未分类"}`, "admin-table__secondary tabular"));
          const tierTone = r.tier === "ENTRY_READY" ? "ok" : r.tier === "STATIC_LOW_TURNOVER" ? "warning" : r.tier === "REJECTED" ? "unknown" : "warning";
          const tierCell = el("div");
          tierCell.append(badge(r.needs_manual ? "danger" : tierTone, (r.needs_manual ? "⚠️ " : "") + (TIER_LABELS[r.tier] || r.tier)));
          if (r.reject_reason) tierCell.append(el("span", r.reject_reason, "admin-table__secondary"));
          const idxCell = el("div");
          idxCell.append(el("span", r.index_name || "—", "admin-table__primary"), el("span", r.index_code || "无跟踪指数", "admin-table__secondary tabular"));
          const expCell = el("div");
          expCell.append(el("span", `权重:${r.weight_state}${r.weight_as_of ? " (" + r.weight_as_of + ")" : ""}`, "admin-table__primary"));
          if (r.top_sector) expCell.append(el("span", `${r.top_sector} (${r.top_exposure_pct}%)`, "admin-table__secondary"));
          const turnText = r.mean_amount_cny ? `${(Number(r.mean_amount_cny) / 1e4).toFixed(0)} 万（${r.turnover_days}日）` : r.turnover_status === "NOT_CHECKED" ? "未进入静态池" : "无有效成交额";
          const syncCell = el("div");
          syncCell.append(
            el("span", r.in_qmt_allowed ? "QMT 白名单内" : "不在 QMT 白名单", "admin-table__primary"),
            el("span", r.in_sim_active ? "模拟盘活跃" : "模拟盘未持仓", "admin-table__secondary")
          );
          return [etfCell, tierCell, idxCell, expCell, turnText, syncCell];
        }
        rowClasses.push(r.needs_manual ? "em-row--manual-high" : "");
        const nameCell = el("div");
        nameCell.append(el("span", r.name, "admin-table__primary"), el("span", r.code, "admin-table__secondary tabular"));
        const stratCell = el("div");
        stratCell.append(
          el("span", r.in_entry_ready ? "可开仓池" : r.in_strategy_admitted ? "已准入(未达开仓)" : "未准入", "admin-table__primary")
        );
        const posText = r.qmt_shares ? `${r.qmt_position_bucket}（${integer(r.qmt_shares)} 股）` : r.qmt_position_bucket;
        return [
          nameCell,
          badge(r.in_qmt_allowed ? "ok" : "danger", r.in_qmt_allowed ? "在白名单" : "不在白名单"),
          stratCell,
          r.sim_state,
          posText,
          badge(r.needs_manual ? "danger" : "ok", (r.needs_manual ? "⚠️ " : "") + (QMT_LABELS[r.status] || r.note)),
        ];
      });

      tableWrap.replaceChildren(table(columns, displayRows, rowClasses));
      pagerInfo.textContent = `共 ${integer(total)} 条 · 第 ${ui.page} / ${pages} 页`;
      prevBtn.disabled = ui.page <= 1;
      nextBtn.disabled = ui.page >= pages;
    }

    function renderPage() {
      if (!live() || !data) return;
      const meta = data.meta;
      const kpis = data.kpis;
      const charts = data.charts;

      const header = el("header", undefined, "admin-page__header");
      const intro = el("div");
      intro.append(
        el("p", "ETF MAPPING & WHITELISTS", "admin-page__eyebrow"),
        el("h1", "ETF 映射与白名单"),
        el("p", "核查全市场 ETF 交易白名单、板块穿透完成度、QMT 实盘同步白名单差异，以及需人工干预处理的资料项。")
      );
      const metaStrip = el("div", undefined, "em-meta-strip");
      metaStrip.append(
        el("span", "映射版本 " + (meta.mapping_version || "—"), "admin-pill admin-pill--active"),
        el("span", "产业归属 " + (meta.taxonomy_version || "未登记") + "（" + meta.taxonomy_sector_count + " 板块 / " + meta.taxonomy_pair_count + " 配对）", "admin-pill"),
        el("span", "开仓暴露门槛 ≥ " + (Number(meta.entry_exposure_floor || 0.15) * 100).toFixed(0) + "%", "admin-pill"),
        el("span", "统计生成 " + fmtTime(meta.generated_at), "admin-pill")
      );
      intro.append(metaStrip);

      const actions = el("div", undefined, "admin-page__actions");
      const dlManualBtn = el("button", "下载需人工核验明细 CSV", "ui-button ui-button--primary admin-button");
      dlManualBtn.type = "button";
      dlManualBtn.addEventListener("click", () => downloadCsv("manual_actions"));
      const refreshBtn = el("button", loading ? "读取中…" : "刷新数据", "ui-button admin-button admin-button--quiet");
      refreshBtn.type = "button";
      refreshBtn.disabled = loading;
      refreshBtn.addEventListener("click", load);
      actions.append(dlManualBtn, refreshBtn);
      header.append(intro, actions);

      const blocks = [header, statusMsg];

      // Manual review highlight callout
      if (kpis.manual.high_count > 0 || kpis.manual.medium_count > 0) {
        const callout = el("section", undefined, "em-callout");
        const cHead = el("div", undefined, "em-callout__head");
        cHead.append(
          el("h2", `⚠️ 需人工核验重点提醒：重点核验 ${integer(kpis.manual.high_count)} 项 · 待关注 ${integer(kpis.manual.medium_count)} 项`, "em-callout__title"),
          badge("danger", "优先人工核对")
        );
        const chips = el("div", undefined, "em-callout__items");
        for (const cat of charts.manual_breakdown) {
          const chip = el("button", `${cat.severity === "HIGH" ? "⚠️ " : ""}${cat.label}：${integer(cat.count)} 项`, "em-callout__chip");
          chip.type = "button";
          chip.addEventListener("click", () => {
            ui.tab = "manual";
            ui.subFilter = cat.category;
            ui.onlyManual = cat.severity === "HIGH";
            ui.page = 1;
            renderPage();
          });
          chips.append(chip);
        }
        callout.append(cHead, chips);
        blocks.push(callout);
      }

      // 4 SVG Donut Gauges
      const gaugeGrid = el("div", undefined, "em-gauge-grid");
      const pPct = kpis.products.total ? (kpis.products.admitted * 100) / kpis.products.total : 0;
      const sPct = kpis.sectors.total ? (kpis.sectors.entry_ready * 100) / kpis.sectors.total : 0;
      const wPct = kpis.weights.total ? (kpis.weights.complete * 100) / kpis.weights.total : 0;
      const mTotal = Math.max(1, kpis.manual.total_count);
      const mPct = kpis.manual.total_count ? (kpis.manual.high_count * 100) / mTotal : 0;
      gaugeGrid.append(
        donutGauge("策略准入白名单", pPct, `${kpis.products.admitted}/${kpis.products.total}`,
          `动态可开仓 ${integer(kpis.products.entry_ready)} 只 · 实盘白名单 ${integer(kpis.qmt_whitelist.allowed_count)} 只`,
          "brand", `准入 ${integer(kpis.products.admitted)} 只`),
        donutGauge("板块穿透完成率", sPct, `${kpis.sectors.entry_ready}/${kpis.sectors.total}`,
          `大板块待登记阻塞 ${integer(kpis.sectors.broad_blocked_ge15)} 个 · 静态待成交额 ${integer(kpis.sectors.static_only_low_turnover)} 个`,
          sPct >= 40 ? "ok" : "warning", `已打通 ${integer(kpis.sectors.entry_ready)} 板块`),
        donutGauge("指数权重完整率", wPct, `${kpis.weights.complete}/${kpis.weights.total}`,
          `准入 ETF 缺权重 ${integer(kpis.products.missing_strategy_weights)} 只 · 待核验 ${integer(kpis.weights.pending_new_evidence)} 个`,
          "info", `完整 ${integer(kpis.weights.complete)} 指数`),
        donutGauge("重点人工核验占比", mPct, `${kpis.manual.high_count}/${kpis.manual.total_count}`,
          `重点核验 ${integer(kpis.manual.high_count)} 项 · 自动重试/待补 ${integer(kpis.manual.medium_count)} 项`,
          kpis.manual.high_count > 0 ? "danger" : "ok", kpis.manual.high_count > 0 ? `⚠️ ${integer(kpis.manual.high_count)} 项待核` : "无重点积压")
      );
      blocks.push(gaugeGrid);

      // Chart Row 1: Whitelist Funnel + Rejection Breakdown
      const row1 = el("div", undefined, "admin-split admin-split--balanced");
      const funnelCard = card("ETF 交易白名单六级转化漏斗", "展示从 Tushare 全目录到策略可开仓池及 QMT 实盘白名单的逐层筛选数量。");
      const funnelMax = Math.max(1, ...(charts.whitelist_funnel || []).map(x => x.count));
      funnelCard.body.append(horizontalBarsSvg(
        (charts.whitelist_funnel || []).map(x => ({
          label: x.label,
          count: x.count,
          tone: x.tone,
          valueText: `${integer(x.count)} (${x.pct_of_total}%)`,
          note: x.note,
        })),
        funnelMax,
        { ariaLabel: "ETF 白名单转化漏斗图" }
      ));

      const rejectCard = card("未准入与准入后受限原因分布", "规则剔除与近5日成交额受限统计，可切换下方「ETF 交易白名单」核对明细。");
      const rejectMax = Math.max(1, ...(charts.rejection_breakdown || []).map(x => x.count));
      rejectCard.body.append(horizontalBarsSvg(
        (charts.rejection_breakdown || []).map(x => ({
          label: x.label,
          count: x.count,
          tone: x.tone,
          needsManual: x.key === "RULE_REVIEW_REQUIRED" || x.key === "SETTLEMENT_RULE_CONFLICT",
          valueText: integer(x.count) + " 只",
        })),
        rejectMax,
        { ariaLabel: "未准入及受限原因柱状图" }
      ));
      row1.append(funnelCard.section, rejectCard.section);
      blocks.push(row1);

      // Chart Row 2: Sector Penetration Status + Manual Review & Maintenance Status
      const row2 = el("div", undefined, "admin-split admin-split--balanced");
      const sectorChartCard = card("板块穿透完成度分布（点击分类可联动过滤下表）", "区分已完成可开仓、仅缺成交额、大板块待登记归属与无达标 ETF 板块。");
      const sectorSegs = charts.sector_status_breakdown || [];
      sectorChartCard.body.append(
        stackedBarSvg(sectorSegs, kpis.sectors.total),
        horizontalBarsSvg(
          sectorSegs.map(x => ({
            key: x.key,
            label: x.label,
            count: x.count,
            tone: x.tone,
            needsManual: x.needs_manual,
            valueText: `${integer(x.count)} (${x.pct}%)`,
          })),
          Math.max(1, kpis.sectors.total),
          {
            ariaLabel: "板块穿透状态分布图",
            onClick: item => {
              ui.tab = "sectors";
              ui.subFilter = item.key;
              ui.onlyManual = false;
              ui.page = 1;
              renderPage();
            },
          }
        )
      );

      const maintChartCard = card("人工核验待办分布与最近维护任务", "重点高亮自动流程无法消解、需要人工审阅或介入的队列状态。");
      const maintItems = charts.manual_breakdown || [];
      maintChartCard.body.append(horizontalBarsSvg(
        maintItems.map(x => ({
          key: x.category,
          label: x.label,
          count: x.count,
          tone: x.severity === "HIGH" ? "danger" : "warning",
          needsManual: x.severity === "HIGH",
          valueText: integer(x.count) + " 项",
        })),
        Math.max(1, ...maintItems.map(x => x.count)),
        {
          ariaLabel: "人工核验待办分类柱状图",
          emptyText: "暂无人工核验待办",
          onClick: item => {
            ui.tab = "manual";
            ui.subFilter = item.key;
            ui.onlyManual = false;
            ui.page = 1;
            renderPage();
          },
        }
      ));
      const lm = meta.latest_maintenance;
      const maintBox = el("div", undefined, "em-maint-box");
      const maintGrid = el("div", undefined, "em-maint-grid");
      maintGrid.append(
        (() => { const d = el("div", undefined, "em-maint-kv"); d.append(el("span", "最近维护状态"), el("strong", lm ? `${lm.status}（${lm.mode || "—"}）` : "暂无记录")); return d; })(),
        (() => { const d = el("div", undefined, "em-maint-kv"); d.append(el("span", "业务日 / 完成时间"), el("strong", lm ? `${lm.business_date || "—"} · ${fmtTime(lm.finished_at)}` : "—")); return d; })(),
        (() => { const d = el("div", undefined, "em-maint-kv"); d.append(el("span", "物理请求配额"), el("strong", lm ? `${lm.requests_used ?? 0} / ${lm.request_budget ?? 0}` : "—")); return d; })(),
        (() => { const d = el("div", undefined, "em-maint-kv"); d.append(el("span", "QMT 持仓同步状态"), el("strong", `${kpis.qmt_whitelist.sync_state || "—"} · ${fmtTime(kpis.qmt_whitelist.snapshot_at)}`)); return d; })()
      );
      maintBox.append(maintGrid);
      maintChartCard.body.append(maintBox);
      row2.append(sectorChartCard.section, maintChartCard.section);
      blocks.push(row2);

      // Detail Table & Export Card
      const detailCard = card("明细核对与 CSV 导出", "默认按需人工核验项置顶排列，支持按关键字检索并导出全量明细 CSV 供离线核对。");
      const dlGroup = el("div", undefined, "em-downloads-bar");
      for (const tab of TABS) {
        const dlBtn = el("button", "⬇ 导出" + tab.label, "ui-button admin-button admin-button--quiet");
        dlBtn.type = "button";
        dlBtn.addEventListener("click", () => downloadCsv(tab.dataset));
        dlGroup.append(dlBtn);
      }
      detailCard.head.append(dlGroup);

      const toolbar = el("div", undefined, "admin-toolbar");
      const tabBar = el("div", undefined, "admin-tabs");
      const countsMap = {
        manual: data.tables.manual_actions.length,
        sectors: data.tables.sectors.length,
        whitelist: data.tables.whitelist.length,
        qmt: data.tables.qmt_comparison.length,
      };
      for (const tab of TABS) {
        const btn = el("button", `${tab.key === "manual" && kpis.manual.high_count > 0 ? "⚠️ " : ""}${tab.label} (${integer(countsMap[tab.key])})`, ui.tab === tab.key ? "active" : "");
        btn.type = "button";
        btn.addEventListener("click", () => {
          ui.tab = tab.key;
          ui.subFilter = "ALL";
          ui.onlyManual = false;
          ui.page = 1;
          renderPage();
        });
        tabBar.append(btn);
      }

      const searchWrap = el("label", "搜索代码 / 名称 / 指数", "admin-field");
      const searchInput = el("input");
      searchInput.type = "search";
      searchInput.placeholder = "例如 512480、半导体、399975";
      searchInput.value = ui.q;
      searchWrap.append(searchInput);

      const subWrap = el("label", "分类筛选", "admin-field");
      const subSelect = el("select");
      const subOptions = ui.tab === "manual"
        ? [["ALL", "全部待办"], ...charts.manual_breakdown.map(c => [c.category, c.label])]
        : ui.tab === "sectors"
          ? [["ALL", "全部板块状态"], ...Object.entries(SECTOR_LABELS)]
          : ui.tab === "whitelist"
            ? [["ALL", "全部白名单层级"], ...Object.entries(TIER_LABELS)]
            : [["ALL", "全部对照状态"], ...Object.entries(QMT_LABELS)];
      for (const [val, label] of subOptions) {
        const opt = el("option", label);
        opt.value = val;
        subSelect.append(opt);
      }
      subSelect.value = ui.subFilter;
      subWrap.append(subSelect);

      const manualToggle = el("label", undefined, "em-filter-check");
      const manualCheckbox = el("input");
      manualCheckbox.type = "checkbox";
      manualCheckbox.checked = ui.onlyManual;
      manualToggle.append(manualCheckbox, document.createTextNode("仅看需重点人工核验项"));

      toolbar.append(tabBar, searchWrap, subWrap, manualToggle);

      const tableWrap = el("div");
      const pager = el("div", undefined, "em-pager");
      const pagerInfo = el("span", "", "tabular");
      const pagerActions = el("div", undefined, "em-pager__actions");
      const prevBtn = el("button", "上一页", "ui-button admin-button admin-button--quiet");
      const nextBtn = el("button", "下一页", "ui-button admin-button admin-button--quiet");
      prevBtn.type = nextBtn.type = "button";
      pagerActions.append(prevBtn, nextBtn);
      pager.append(pagerInfo, pagerActions);

      const redrawTable = () => filterAndRenderTable(tableWrap, pagerInfo, prevBtn, nextBtn);
      searchInput.addEventListener("input", () => {
        ui.q = searchInput.value;
        ui.page = 1;
        redrawTable();
      });
      subSelect.addEventListener("change", () => {
        ui.subFilter = subSelect.value;
        ui.page = 1;
        redrawTable();
      });
      manualCheckbox.addEventListener("change", () => {
        ui.onlyManual = manualCheckbox.checked;
        ui.page = 1;
        redrawTable();
      });
      prevBtn.addEventListener("click", () => {
        if (ui.page > 1) { ui.page--; redrawTable(); }
      });
      nextBtn.addEventListener("click", () => {
        ui.page++;
        redrawTable();
      });

      redrawTable();
      detailCard.section.append(toolbar, tableWrap, pager);
      blocks.push(detailCard.section);
      contentBox.replaceChildren(...blocks);
    }

    async function load() {
      if (!live()) return;
      const seq = ++requestSeq;
      loading = true;
      stateBox.replaceChildren(el("div", "正在读取已落库 ETF 映射与白名单统计…", "admin-state"));
      stateBox.hidden = false;
      contentBox.hidden = true;
      try {
        const res = await api(apiRoot + "/etf-mapping");
        if (!live() || seq !== requestSeq) return;
        data = res;
        stateBox.hidden = true;
        contentBox.hidden = false;
        renderPage();
      } catch (err) {
        if (!live() || seq !== requestSeq) return;
        stateBox.replaceChildren(el("div", "映射统计读取失败：" + (err.message || "请求异常"), "admin-state admin-state--error"));
        stateBox.hidden = false;
      } finally {
        if (live() && seq === requestSeq) loading = false;
      }
    }

    root.replaceChildren(stateBox, contentBox);
    screen.replaceChildren(root);
    await load();
  };
})();
