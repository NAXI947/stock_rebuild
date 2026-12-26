"use strict";

// Admin page: what the sector-to-ETF path has collected, the scheduled maintenance runs and the history backfill.
(function () {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const PAGE_SIZE = 25;
  const POLL_MS = 5000;
  const POLL_LIMIT = 60;
  const STATUS = { OK: ["ok", "正常"], WARN: ["warning", "需关注"], BAD: ["danger", "需处理"], UNKNOWN: ["unknown", "无数据"] };
  const STATES = {
    READY: ["ok", "20 日齐全"], NEW_LISTING: ["unknown", "新上市不足 20 日"], SHORT: ["unknown", "来源少于窗口"],
    SOURCE_EMPTY: ["unknown", "来源无数据"], GAP: ["danger", "入库落后"], NO_DATA: ["danger", "从未入库"],
  };
  const FAULTS = ["GAP", "NO_DATA"];
  const LIMITS = ["NEW_LISTING", "SHORT", "SOURCE_EMPTY"];
  const POOL = ["HELD", "PENDING", "ENTRY"];
  const SCOPES = { HELD: "持仓", PENDING: "待买", ENTRY: "可开仓池", ADMITTED: "策略准入", CATALOG: "目录" };
  const SCOPE_FILTERS = [["POOL", "持仓、待买与可开仓池"], ["ADMITTED", "策略准入范围"], ["ALL", "全部目录产品"]];
  const STATE_FILTERS = [["ALL", "全部状态"], ["FAULT", "采集缺口（入库落后、从未入库）"],
    ["LIMIT", "来源受限（新上市、停牌、无数据）"], ["NO_ATR", "没有实测 ATR20"], ["READY", "20 日齐全"]];
  const TRENDS = {
    READY: ["ok", "20 日收盘齐全"], PRE_CLOSE: ["warning", "缺 T-1，盘中用昨收回补"], UNKNOWN: ["unknown", "不足，按未知放行"],
  };
  const RECEIPTS = {
    READY: "已齐全", ALREADY_STORED: "已齐全，未重复请求", STORED: "已入库，少于窗口", EMPTY: "来源无数据",
    FAILED: "数据被拒", UNAVAILABLE: "请求失败", OUTSIDE_WINDOW: "不在维护窗口", CONFIG_UNAVAILABLE: "配置不可用",
    INSUFFICIENT_CALENDAR: "交易日历不足",
  };
  const RUNS = {
    SUCCEEDED: ["ok", "完成"], PARTIAL: ["warning", "部分完成"], FAILED: ["danger", "失败"], CANCELLED: ["danger", "已取消"],
    RUNNING: ["unknown", "执行中"], QUEUED: ["unknown", "排队中"], UPCOMING: ["unknown", "未到时间"],
    DUE: ["unknown", "窗口进行中"], MISSED: ["danger", "没有执行"],
  };
  const REFUSALS = {
    RELEASE_PAUSED: "发布暂停中，恢复后再提交",
    INSUFFICIENT_CALENDAR: "交易日历不足 20 个已收盘交易日",
    MAINTENANCE_ACTIVE: "已有维护任务在排队或执行，完成后再提交",
    MAINTENANCE_WINDOW: "正处于定时维护窗口，本窗口的任务会采集同一批产品",
    BACKFILL_DAILY_LIMIT: "今日手动补采次数已用完",
    NO_TARGETS: "所有产品的日线窗口都已齐全，没有需要补采的产品",
    BACKFILL_QUEUE_FULL: "后台队列已满（最多 3 组未完成任务），稍后再试",
    BACKFILL_REQUEST_CONFLICT: "请求编号冲突，请刷新后重试",
  };
  // The API leaves empty fields out of a product row.
  const ETF_DEFAULTS = {
    name: null, missing: [], missing_count: 0, pending_last: false, latest: null, collected_at: null, list_date: null,
    atr20: null, atr_as_of: null, atr_lag: null, atr_days: null, receipt: null, receipt_at: null, receipt_error: null,
  };
  const CSV_COLUMNS = ["代码", "名称", "范围", "日线状态", "窗口内已存天数", "应有天数", "缺失日期", "最新日线", "入库时间",
    "ATR20", "ATR 截至", "日线过滤", "最近采集回执", "回执时间"];

  function toCsvCell(val) {
    const text = val === null || val === undefined ? "" : String(val);
    return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  function buildCsvText(columns, rows) {
    return "\ufeff" + [columns, ...rows].map(row => row.map(toCsvCell).join(",")).join("\r\n");
  }

  window.renderEtfCollection = async function ({ screen, api, apiRoot, newRequestId, isCurrent }) {
    const el = (tag, text, cls) => {
      const node = document.createElement(tag);
      if (text !== undefined && text !== null) node.textContent = String(text);
      if (cls) node.className = cls;
      return node;
    };
    const svgEl = (tag, attrs) => {
      const node = document.createElementNS(SVG_NS, tag);
      for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, String(v));
      return node;
    };
    const integer = v => Number(v || 0).toLocaleString("zh-CN");
    const fmtTime = v => {
      if (!v) return "—";
      const d = new Date(v);
      if (Number.isNaN(d.getTime())) return String(v);
      return new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Shanghai",
      }).format(d);
    };
    const badge = (tone, text) => {
      const node = el("span", undefined, "admin-badge admin-badge--" + tone);
      const dot = el("span", undefined, "admin-badge__dot");
      dot.setAttribute("aria-hidden", "true");
      node.append(dot, document.createTextNode(text));
      return node;
    };
    const named = (map, key) => map[key] || ["unknown", key || "—"];
    const fixed = text => el("span", text, "ec-nowrap");
    const pair = (primary, secondary, cls = "") => {
      const box = el("div", undefined, cls);
      box.append(el("span", primary, "admin-table__primary"));
      if (secondary) box.append(el("span", secondary, "admin-table__secondary"));
      return box;
    };
    const stack = (head, texts) => {
      const box = el("div", undefined, "ec-lines");
      if (head) box.append(head);
      for (const text of texts) box.append(el("p", text));
      return box;
    };
    const techFold = (summaryText, testid) => {
      const fold = el("details", undefined, "tech-fold");
      if (testid) fold.dataset.testid = testid;
      const body = el("div", undefined, "fold-body");
      fold.append(el("summary", summaryText), body);
      return { fold, body };
    };
    // 长标识截断展示，完整值留在 title，可一键复制；复制不可用时就地展开。
    const idChip = value => {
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
    };
    const metric = (label, testid) => {
      const box = el("section", undefined, "admin-metric");
      box.dataset.testid = testid;
      const value = el("strong", "—", "admin-metric__value tabular"), hint = el("p", "", "admin-metric__hint");
      box.append(el("p", label, "admin-metric__label"), value, hint);
      return { box, value, hint };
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
    // Share of a total as a small bar; widths are SVG attributes, the page has no inline styles.
    const share = (value, total, tone, text) => {
      const box = el("span", undefined, "em-mini-bar");
      const svg = svgEl("svg", { viewBox: "0 0 64 8", class: "em-mini-svg", role: "img", "aria-label": text });
      const width = total > 0 ? Math.max(0, Math.min(64, Math.round((value / total) * 64))) : 0;
      svg.append(svgEl("rect", { x: 0, y: 0, width: 64, height: 8, rx: 4, class: "em-svg-track" }),
        svgEl("rect", { x: 0, y: 0, width, height: 8, rx: 4, class: "em-tone-" + tone }));
      box.append(svg, el("span", text, "tabular"));
      return box;
    };

    const root = el("div", undefined, "admin-page data-updates-page etf-mapping-page etf-collection-page");
    const stateBox = el("div");
    const contentBox = el("div", undefined, "etf-mapping-page");
    const statusMsg = el("p", undefined, "shell-note");
    statusMsg.hidden = true;
    statusMsg.setAttribute("role", "status");

    const ui = { scope: "POOL", state: "ALL", q: "", page: 1, confirm: false };
    let data = null;
    let loading = false;
    let submitting = false;
    let requestSeq = 0;
    let polls = 0;
    let timer = null;
    const live = () => isCurrent();

    function showNotice(text, isError = false) {
      statusMsg.textContent = text || "";
      statusMsg.hidden = !text;
      statusMsg.classList.toggle("update-error", isError);
    }

    function filteredRows() {
      const needle = ui.q.trim().toLowerCase();
      return data.etfs.filter(row => {
        if (ui.scope === "POOL" && !POOL.includes(row.scope)) return false;
        if (ui.scope === "ADMITTED" && row.scope === "CATALOG") return false;
        if (ui.state === "FAULT" && !FAULTS.includes(row.state)) return false;
        if (ui.state === "LIMIT" && !LIMITS.includes(row.state)) return false;
        if (ui.state === "NO_ATR" && (row.atr20 !== null || !POOL.includes(row.scope))) return false;
        if (ui.state === "READY" && row.state !== "READY") return false;
        return !needle || [row.code, row.name].some(v => String(v || "").toLowerCase().includes(needle));
      });
    }

    function atrText(row) {
      return row.atr20 === null ? "" : (Number(row.atr20) * 100).toFixed(2) + "%";
    }

    function downloadCsv() {
      const rows = filteredRows().map(row => [row.code, row.name, SCOPES[row.scope] || row.scope, named(STATES, row.state)[1],
        row.days, row.expected, row.missing.join(" ") + (row.missing_count > row.missing.length ? " 等" + row.missing_count + "日" : ""),
        row.latest, row.collected_at, atrText(row), row.atr_as_of, named(TRENDS, row.trend)[1],
        row.receipt ? RECEIPTS[row.receipt] || row.receipt : "", row.receipt_at]);
      const url = URL.createObjectURL(new Blob([buildCsvText(CSV_COLUMNS, rows)], { type: "text/csv;charset=utf-8" }));
      const link = el("a");
      link.href = url;
      link.download = "ETF日线采集明细_" + String(data.meta.generated_at || "").slice(0, 10) + ".csv";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showNotice("已导出 " + integer(rows.length) + " 行");
    }

    function etfCells(row) {
      const state = named(STATES, row.state);
      const missing = row.missing_count
        ? "缺 " + row.missing[0] + (row.missing_count > 1 ? " 等 " + row.missing_count + " 日" : "") : "";
      const listed = row.state === "NEW_LISTING" && row.list_date ? "上市 " + row.list_date : "";
      const tone = FAULTS.includes(row.state) ? "danger" : row.days >= 20 ? "ok" : "warning";
      // ATR20 is measured for the products an entry can pick: positions, pending buys and the entry pool.
      const atr = row.atr20 !== null
        ? pair(atrText(row), "实测，截至 " + row.atr_as_of + (row.atr_lag ? "（滞后 " + row.atr_lag + " 日）" : ""))
        : POOL.includes(row.scope) ? stack(badge("warning", "档位默认值"), ["可用 " + (row.atr_days || 0) + "/20 日"])
          : pair("—", "不在可开仓池");
      const trend = named(TRENDS, row.trend);
      let receipt = "—";
      if (row.receipt) {
        receipt = pair(RECEIPTS[row.receipt] || row.receipt, fmtTime(row.receipt_at));
        if (row.receipt_error) receipt.append(idChip(row.receipt_error));
      }
      // 状态与 20 日覆盖合并为一列，明细表控制在 7 列以内。
      const stateCell = el("div", undefined, "ec-lines");
      stateCell.append(badge(state[0], state[1]));
      if (missing) stateCell.append(el("p", missing));
      stateCell.append(share(row.days, 20, tone, row.days + "/20"));
      if (row.pending_last) stateCell.append(el("p", "最新一日待 05:00 采集"));
      return [
        pair(row.code, row.name || "—"),
        pair(SCOPES[row.scope] || row.scope, listed),
        stateCell,
        pair(row.latest || "—", row.collected_at ? "入库 " + fmtTime(row.collected_at) : "", "ec-nowrap"),
        atr, badge(trend[0], trend[1]), receipt,
      ];
    }

    function renderEtfTable(tableWrap, pagerInfo, prevBtn, nextBtn) {
      const rows = filteredRows();
      const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
      ui.page = Math.min(Math.max(1, ui.page), pages);
      const shown = rows.slice((ui.page - 1) * PAGE_SIZE, ui.page * PAGE_SIZE);
      const wrap = table(
        ["ETF / 名称", "范围", "日线状态 / 覆盖", "最新日线", "ATR20", "日线过滤", "最近采集回执"],
        shown.map(etfCells), shown.map(row => FAULTS.includes(row.state) ? "em-row--manual-high" : ""));
      wrap.dataset.testid = "ec-etf-table";
      tableWrap.replaceChildren(wrap);
      pagerInfo.textContent = "共 " + integer(rows.length) + " 只 · 第 " + ui.page + "/" + pages + " 页";
      prevBtn.disabled = ui.page <= 1;
      nextBtn.disabled = ui.page >= pages;
    }

    // 结论已上移到页头；这里只保留缺口与关注项明细（无问题时整块不渲染）。
    function verdictSection() {
      const verdict = data.verdict;
      if (!verdict.issues.length) return null;
      const tone = verdict.state === "BAD" ? "bad" : verdict.state === "WARN" ? "warn" : "ok";
      const section = el("section", undefined, "ec-verdict ec-verdict--" + tone);
      section.dataset.testid = "ec-issues";
      const head = el("div", undefined, "ec-verdict__head");
      head.append(el("h2", "缺口与关注项明细", "ec-verdict__title"),
        badge(named(STATUS, verdict.state)[0], named(STATUS, verdict.state)[1]));
      section.append(head);
      for (const issue of verdict.issues) {
        const item = el("div", undefined, "ec-issue");
        const level = named(STATUS, issue.level);
        const title = el("div", undefined, "ec-issue__head");
        title.append(badge(level[0], level[1]), el("strong", issue.label));
        const jump = { etf_daily: ["ALL", "FAULT", "查看缺口产品"], readings: ["POOL", "NO_ATR", "查看没有实测 ATR 的产品"] }[issue.key];
        if (jump) {
          const button = el("button", jump[2], "em-callout__chip");
          button.type = "button";
          button.addEventListener("click", () => {
            Object.assign(ui, { scope: jump[0], state: jump[1], q: "", page: 1 });
            renderPage();
          });
          title.append(button);
        }
        item.append(title, el("p", issue.text));
        for (const detail of issue.details) item.append(el("p", detail, "ec-issue__detail"));
        section.append(item);
      }
      return section;
    }

    function datasetCard() {
      const box = card("数据集概览");
      box.section.dataset.testid = "ec-datasets";
      const rows = data.datasets.map(item => {
        const status = named(STATUS, item.status);
        const tone = item.status === "BAD" ? "danger" : item.status === "WARN" ? "warning" : "ok";
        return [
          pair(item.label, item.source + " · " + item.cadence),
          badge(status[0], status[1]),
          item.total === null || item.total === undefined ? "—"
            : share(item.complete, item.total, tone, integer(item.complete) + "/" + integer(item.total)),
          fixed(item.latest || "—"),
          fixed(fmtTime(item.collected_at)),
          stack(el("span", item.summary, "admin-table__primary"), item.details),
        ];
      });
      box.body.append(table(["数据", "状态", "齐全 / 总数", "最新业务日", "最近采集", "说明"], rows,
        data.datasets.map(item => item.status === "BAD" ? "em-row--manual-high" : item.status === "WARN" ? "em-row--manual-medium" : "")));
      return box.section;
    }

    function runBadge(state, attention) {
      const run = named(RUNS, state);
      if (state === "PARTIAL" && !attention) return badge("ok", "完成，资料轮换中");
      return badge(run[0], run[1]);
    }

    function scheduleCard() {
      const box = card("定时维护执行情况");
      box.section.dataset.testid = "ec-schedule";
      const labels = data.schedule.length ? data.schedule[0].cells.map(cell => cell.label) : [];
      const rows = data.schedule.map(day => [
        pair(day.day, day.day === data.meta.today ? "今天" : "", "ec-nowrap"),
        ...day.cells.map(cell => stack(runBadge(cell.state, cell.attention), cell.text ? [cell.text] : [])),
        day.operator_runs ? day.operator_runs + " 次" : "—",
      ]);
      box.body.append(table(["交易日", ...labels, "手动补采"], rows, [], "交易日历里没有已开始的交易日"));
      return box.section;
    }

    function backfillPanel() {
      const info = data.backfill;
      const panel = el("div", undefined, "ec-backfill");
      const copy = el("div", undefined, "ec-backfill__copy");
      copy.append(el("strong", "手动补采 ETF 日线"));
      copy.append(el("p", "有 " + integer(info.targets) + " 只产品的 25 日窗口不完整，其中包含新上市、停牌和来源无数据的产品。"
        + "提交后由 worker 向 TickFlow 分 " + info.batches + " 批采集，约 " + info.requests + " 次请求；今日已手动补采 "
        + info.used_today + "/" + info.daily_limit + " 次。"));
      if (info.active) {
        const run = named(RUNS, info.active.status);
        copy.append(el("p", "维护任务" + run[1] + (polls < POLL_LIMIT ? "，页面每 5 秒刷新一次进度。" : "，自动刷新已停止，请手动刷新。"),
          "ec-backfill__state"));
      } else if (!info.allowed) {
        copy.append(el("p", REFUSALS[info.reason] || info.reason, "ec-backfill__state"));
      }
      const actions = el("div", undefined, "ec-backfill__actions");
      if (ui.confirm && info.allowed) {
        const confirm = el("button", submitting ? "提交中…" : "确认提交", "ui-button ui-button--primary admin-button");
        const cancel = el("button", "取消", "ui-button admin-button admin-button--quiet");
        confirm.type = cancel.type = "button";
        confirm.disabled = cancel.disabled = submitting;
        confirm.addEventListener("click", submit);
        cancel.addEventListener("click", () => { ui.confirm = false; renderPage(); });
        actions.append(confirm, cancel);
      } else {
        const start = el("button", "补采缺口日线", "ui-button ui-button--primary admin-button");
        start.type = "button";
        start.disabled = !info.allowed || submitting;
        start.addEventListener("click", () => { ui.confirm = true; renderPage(); });
        actions.append(start);
      }
      panel.append(copy, actions);
      return panel;
    }

    function etfCard() {
      const span = data.meta.window;
      const box = card("ETF 日线明细", "窗口 " + (span.first || "—") + " 至 " + (span.last || "—") + " · 20 个交易日");
      box.section.dataset.testid = "ec-etf-card";
      const exportBtn = el("button", "⬇ 导出当前筛选 CSV", "ui-button admin-button admin-button--quiet");
      exportBtn.type = "button";
      exportBtn.addEventListener("click", downloadCsv);
      box.head.append(exportBtn);

      const toolbar = el("div", undefined, "admin-toolbar");
      const select = (label, options, key) => {
        const wrap = el("label", label, "admin-field");
        const node = el("select");
        for (const [value, text] of options) {
          const option = el("option", text);
          option.value = value;
          node.append(option);
        }
        node.value = ui[key];
        wrap.append(node);
        node.addEventListener("change", () => { ui[key] = node.value; ui.page = 1; redraw(); });
        return wrap;
      };
      const searchWrap = el("label", "搜索代码 / 名称", "admin-field");
      const search = el("input");
      search.type = "search";
      search.placeholder = "例如 512480、半导体";
      search.value = ui.q;
      searchWrap.append(search);
      toolbar.append(select("范围", SCOPE_FILTERS, "scope"), select("状态", STATE_FILTERS, "state"), searchWrap);

      const tableWrap = el("div");
      const pager = el("div", undefined, "em-pager");
      const pagerInfo = el("span", "", "tabular");
      const pagerActions = el("div", undefined, "em-pager__actions");
      const prevBtn = el("button", "上一页", "ui-button admin-button admin-button--quiet");
      const nextBtn = el("button", "下一页", "ui-button admin-button admin-button--quiet");
      prevBtn.type = nextBtn.type = "button";
      pagerActions.append(prevBtn, nextBtn);
      pager.append(pagerInfo, pagerActions);
      const redraw = () => renderEtfTable(tableWrap, pagerInfo, prevBtn, nextBtn);
      search.addEventListener("input", () => { ui.q = search.value; ui.page = 1; redraw(); });
      prevBtn.addEventListener("click", () => { ui.page--; redraw(); });
      nextBtn.addEventListener("click", () => { ui.page++; redraw(); });
      redraw();
      box.body.append(backfillPanel());
      box.section.append(toolbar, tableWrap, pager);
      return box.section;
    }

    function jobsCard() {
      const box = card("维护任务记录", "最近 " + data.jobs.length + " 个任务 · 定时窗口与手动补采");
      box.section.dataset.testid = "ec-jobs";
      // 任务记录默认折叠；内容保留在 DOM 中，展开即见。
      const toggle = el("button", "展开记录", "ui-button admin-button admin-button--quiet ec-jobs-toggle");
      toggle.type = "button";
      toggle.setAttribute("aria-expanded", "false");
      toggle.addEventListener("click", () => {
        box.body.classList.toggle("ec-folded");
        const folded = box.body.className.split(/\s+/).includes("ec-folded");
        toggle.textContent = folded ? "展开记录" : "收起记录";
        toggle.setAttribute("aria-expanded", String(!folded));
      });
      box.head.append(toggle);
      box.body.classList.toggle("ec-folded", true);
      const rows = data.jobs.map(job => [
        pair(fmtTime(job.created_at), job.finished_at ? "完成 " + fmtTime(job.finished_at) : "", "ec-nowrap"),
        pair(job.operator ? job.mode_label : job.mode_label + " " + ({ eod_history: "日线补采", market: "主维护", retry: "缺项复核" }[job.mode] || ""),
          "资料日 " + (job.business_date || "—"), "ec-nowrap"),
        runBadge(job.status, job.attention),
        fixed(job.requests_used + " / " + job.request_budget),
        fixed(job.elapsed_seconds + " 秒"),
        stack(null, [...job.issues, ...job.notes].slice(0, 5)),
      ]);
      box.body.append(table(["提交时间", "类型", "状态", "请求用量", "耗时", "结果"], rows,
        data.jobs.map(job => job.attention ? "em-row--manual-medium" : ""), "还没有维护任务记录"));
      return box.section;
    }

    // 第四层：口径与技术字段（窗口、状态判定、ATR 口径与版本标识统一下沉）。
    function caliberFold() {
      const meta = data.meta, span = meta.window;
      const { fold, body } = techFold("口径与技术字段", "ec-caliber");
      body.append(
        el("p", "明细窗口为下一轮研判读取的 20 个交易日（" + (span.first || "—") + " 至 " + (span.last || "—")
          + "）；ATR20 与日线过滤按当前时点的读数显示。页面只读已入库的数据，不触发供应商采集。"),
        el("p", "状态按对交易读数的影响判定：入库落后与从未入库为采集缺口；新上市、来源少于窗口与来源无数据为来源受限。"),
        el("p", "ATR20 为可开仓池（持仓、待买、可开仓池）产品的实测值，不足 20 日时使用档位默认值；日线过滤缺 T-1 时盘中用昨收回补。"),
        el("p", "定时维护覆盖近 5 个交易日的三个窗口；窗口已过而没有任务记录的显示为“没有执行”。"));
      const table = el("table", undefined, "admin-table"), tbody = el("tbody");
      const row = (label, value) => {
        const tr = el("tr"), key = el("td", label), cell = el("td");
        if (value instanceof Object && typeof value.tagName === "string") cell.append(value);
        else cell.textContent = value ?? "—";
        tr.append(key, cell);
        tbody.append(tr);
      };
      row("映射版本", idChip(meta.mapping_version));
      row("运行环境", meta.environment);
      row("命名空间", idChip(meta.namespace));
      row("统计生成", fmtTime(meta.generated_at));
      table.append(tbody);
      const wrap = el("div", undefined, "admin-table-wrap");
      wrap.append(table);
      body.append(wrap);
      return fold;
    }

    function renderPage() {
      if (!live() || !data) return;
      const meta = data.meta, verdict = data.verdict;
      const header = el("header", undefined, "admin-page__header");
      const intro = el("div");
      // 页头一行结论（≤30 字）+ 短徽标。
      const concl = el("p", undefined, "page-conclusion");
      const conclText = el("span", verdict.state === "OK" ? "板块穿透到 ETF 用到的数据都已就绪"
        : "需处理 " + integer(verdict.bad) + " 项 · 需关注 " + integer(verdict.warn) + " 项");
      conclText.dataset.testid = "ec-conclusion";
      const verdictBadge = el("span", named(STATUS, verdict.state)[1],
        "status-badge" + (verdict.state === "BAD" ? " badge-abnormal" : verdict.state === "WARN" ? " badge-pending" : ""));
      verdictBadge.dataset.testid = "ec-badge";
      concl.append(conclText, verdictBadge);
      intro.append(el("p", "系统管理 · 数据与采集", "admin-page__eyebrow"), el("h1", "ETF 数据采集"), concl);
      const strip = el("div", undefined, "em-meta-strip");
      strip.append(
        el("span", meta.trading_day ? "今天是交易日" : "今天休市", "admin-pill admin-pill--active"),
        el("span", meta.window.last ? (meta.window.due ? meta.window.last + " 的日线已到采集时间"
          : meta.window.last + " 的日线在下一交易日 05:00 采集") : "交易日历不足", "admin-pill"),
        el("span", "统计生成 " + fmtTime(meta.generated_at), "admin-pill"));
      intro.append(strip);
      const actions = el("div", undefined, "admin-page__actions");
      const refreshBtn = el("button", loading ? "读取中…" : "刷新数据", "ui-button admin-button admin-button--quiet");
      refreshBtn.type = "button";
      refreshBtn.disabled = loading;
      refreshBtn.addEventListener("click", () => load());
      actions.append(refreshBtn);
      header.append(intro, actions);
      // 概览指标收成 4 项 KPI 条。
      const poolRows = data.etfs.filter(row => POOL.includes(row.scope));
      const readyPool = poolRows.filter(row => row.state === "READY").length;
      const kBad = metric("需处理事项", "ec-kpi-bad"), kWarn = metric("需关注事项", "ec-kpi-warn"),
        kReady = metric("20 日齐全", "ec-kpi-ready"), kBackfill = metric("今日手动补采", "ec-kpi-backfill");
      kBad.value.textContent = integer(verdict.bad);
      kBad.value.classList.toggle("abnormal", verdict.bad > 0);
      kBad.hint.textContent = "采集缺口与失败";
      kWarn.value.textContent = integer(verdict.warn);
      kWarn.value.classList.toggle("pending", verdict.warn > 0);
      kWarn.hint.textContent = "来源受限或规模滞后";
      kReady.value.textContent = readyPool + "/" + poolRows.length;
      kReady.hint.textContent = "持仓、待买与可开仓池";
      kBackfill.value.textContent = data.backfill.used_today + "/" + data.backfill.daily_limit;
      kBackfill.hint.textContent = "待补窗口 " + integer(data.backfill.targets) + " 只";
      const kpis = el("div", undefined, "admin-metrics du-kpis");
      kpis.dataset.testid = "ec-kpis";
      kpis.append(kBad.box, kWarn.box, kReady.box, kBackfill.box);
      const issues = verdictSection();
      contentBox.replaceChildren(header, statusMsg, kpis, ...(issues ? [issues] : []),
        datasetCard(), scheduleCard(), etfCard(), jobsCard(), caliberFold());
    }

    async function submit() {
      if (submitting) return;
      submitting = true;
      renderPage();
      try {
        const job = await api(apiRoot + "/etf-collection/backfill", "POST", { request_id: newRequestId() });
        if (!live()) return;
        ui.confirm = false;
        polls = 0;
        showNotice("补采任务已提交，当前" + named(RUNS, job.state)[1] + "。");
        submitting = false;
        await load(true);
      } catch (err) {
        if (live()) showNotice("提交失败：" + (REFUSALS[err.message] || err.message || "请求异常"), true);
      } finally {
        submitting = false;
        if (live()) renderPage();
      }
    }

    // ``quiet`` keeps the current content on screen while a running job is polled.
    async function load(quiet = false) {
      if (!live()) return;
      clearTimeout(timer);
      const seq = ++requestSeq;
      loading = true;
      if (!quiet || !data) {
        stateBox.replaceChildren(el("div", "正在读取已入库的采集状态…", "admin-state"));
        stateBox.hidden = false;
        contentBox.hidden = true;
      }
      try {
        const res = await api(apiRoot + "/etf-collection");
        if (!live() || seq !== requestSeq) return;
        data = { ...res, etfs: res.etfs.map(row => ({ ...ETF_DEFAULTS, ...row })) };
        loading = false;
        stateBox.hidden = true;
        contentBox.hidden = false;
        renderPage();
        const active = data.backfill.active;
        if (active && polls < POLL_LIMIT) {
          polls++;
          timer = setTimeout(() => load(true), POLL_MS);
        } else if (!active) {
          polls = 0;
        }
      } catch (err) {
        if (!live() || seq !== requestSeq) return;
        loading = false;
        if (quiet && data) {
          showNotice("刷新失败：" + (err.message || "请求异常"), true);
          renderPage();
        } else {
          stateBox.replaceChildren(el("div", "采集状态读取失败：" + (err.message || "请求异常"), "admin-state admin-state--error"));
          stateBox.hidden = false;
        }
      }
    }

    root.replaceChildren(stateBox, contentBox);
    screen.replaceChildren(root);
    await load();
  };
})();
