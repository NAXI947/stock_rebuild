"use strict";

// 行情与数据采集：单页三屏（页头四卡 → 准入阶梯与卡点归因 → 异常优先明细）。
// 兼容旧 etf-collection 路由：ETF 视图完整保留原有日线采集能力（嵌入 renderEtfCollection）。
(function () {
  const C = () => window.AdminCharts;
  const PAGE_SIZE = 25;
  const LEVELS = { OK: ["ok", "正常"], WARN: ["warning", "需关注"], BAD: ["danger", "需处理"], IDLE: ["unknown", "无需求"], UNKNOWN: ["unknown", "待核"] };
  const ASSETS = [["all", "全部"], ["etf", "ETF"], ["stock", "个股"]];
  const EMPTY_TEXT = {
    NO_SAMPLES: "所选日期暂无采集或报告样本",
    HOLIDAY: "今日休市，保留历史观测时间点供查阅",
    NO_DEMAND: "当前无采集需求",
    NOT_ENABLED: "双账户模块未启用，暂无采集监控数据",
  };

  function toCsvCell(val) {
    const text = val === null || val === undefined ? "" : String(val);
    return /[",\r\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
  }

  window.renderMarketCollection = async function ({ screen, api, apiRoot, newRequestId, navigate, isCurrent, initial }) {
    const el = (tag, text, cls) => C().el(tag, text, cls);
    const badge = (tone, text) => C().badge(tone, text);
    const integer = v => Number(v || 0).toLocaleString("zh-CN");
    const fmtTime = v => {
      if (!v) return "—";
      const d = new Date(v);
      if (Number.isNaN(d.getTime())) return String(v);
      return new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
        hour12: false, timeZone: "Asia/Shanghai",
      }).format(d);
    };
    const pair = (primary, secondary, cls = "") => {
      const box = el("div", undefined, cls);
      box.append(el("span", primary, "admin-table__primary"));
      if (secondary) box.append(el("span", secondary, "admin-table__secondary"));
      return box;
    };
    const named = (map, key) => map[key] || ["unknown", key || "—"];

    const ui = {
      asset_type: initial?.asset_type || "all", trade_date: initial?.trade_date || "",
      report_id: "", frame_key: "", only_issues: true, q: "", issue_code: "", cursor: 0,
      focusCode: null, expanded: new Set(), logCursor: 0,
    };
    let data = null;
    let legacy = null;
    let legacyBox = null;
    let loading = false;
    let requestSeq = 0;
    const cache = new Map();
    const live = () => isCurrent();
    const cacheKey = () => [data?.meta?.environment, data?.meta?.ns, ui.trade_date, ui.asset_type,
      ui.report_id, ui.frame_key].join("|");

    const root = el("div", undefined, "admin-page data-updates-page etf-mapping-page etf-collection-page market-collection-page");
    const stateBox = el("div");
    const contentBox = el("div", undefined, "mc-content");
    const statusMsg = el("p", undefined, "shell-note");
    statusMsg.hidden = true;
    statusMsg.setAttribute("role", "status");
    root.append(stateBox, statusMsg, contentBox);
    screen.replaceChildren(root);

    function showNotice(text, isError = false) {
      statusMsg.textContent = text || "";
      statusMsg.hidden = !text;
      statusMsg.classList.toggle("update-error", isError);
    }

    function globalQuery() {
      const p = new URLSearchParams();
      if (ui.trade_date) p.set("trade_date", ui.trade_date);
      p.set("asset_type", ui.asset_type);
      if (ui.report_id) p.set("report_id", ui.report_id);
      if (ui.frame_key) p.set("frame_key", ui.frame_key);
      return p.toString();
    }

    function itemQuery(extra = {}) {
      const p = new URLSearchParams(globalQuery());
      p.set("only_issues", String(ui.only_issues));
      if (ui.q) p.set("q", ui.q);
      if (ui.issue_code) p.set("issue_code", ui.issue_code);
      p.set("cursor", String(ui.cursor));
      p.set("page_size", String(PAGE_SIZE));
      if (data?.meta?.snapshot_version) p.set("snapshot_version", data.meta.snapshot_version);
      for (const [k, v] of Object.entries(extra)) p.set(k, String(v));
      return p.toString();
    }

    // ---------- 第一屏：页头 + 四张状态卡 ----------
    function header() {
      const meta = data.meta, verdict = data.verdict;
      const head = el("header", undefined, "admin-page__header mc-header");

      const topRow = el("div", undefined, "mc-header-top");
      const intro = el("div", undefined, "mc-header-intro");
      const concl = el("p", undefined, "page-conclusion");
      const conclText = el("span", verdict.summary, undefined);
      conclText.dataset.testid = "mc-conclusion";
      const level = named(LEVELS, verdict.level);
      const verdictBadge = badge(level[0], level[1]);
      verdictBadge.dataset.testid = "mc-badge";
      concl.append(conclText, verdictBadge);
      intro.append(el("p", "系统管理 · 数据与采集", "admin-page__eyebrow"), el("h1", "行情与数据采集"), concl);

      const navRow = el("div", undefined, "mc-header-nav");
      const capsules = el("div", undefined, "mc-capsules");
      capsules.setAttribute("role", "group");
      capsules.setAttribute("aria-label", "品种视图");
      for (const [key, label] of ASSETS) {
        const btn = el("button", label, "mc-capsule" + (ui.asset_type === key ? " mc-capsule--active" : ""));
        btn.type = "button";
        btn.setAttribute("aria-pressed", String(ui.asset_type === key));
        btn.addEventListener("click", () => {
          if (ui.asset_type === key) return;
          ui.asset_type = key; ui.cursor = 0; ui.issue_code = ""; ui.expanded.clear();
          load();
        });
        capsules.append(btn);
      }
      const jumpBtn = el("button", "查看异常 ↓", "ui-button admin-button admin-button--quiet mc-btn-compact");
      jumpBtn.type = "button";
      jumpBtn.addEventListener("click", () => {
        contentBox.querySelector("[data-testid=mc-items]")?.scrollIntoView({ behavior: "smooth", block: "start" });
      });
      const refreshBtn = el("button", loading ? "读取中…" : "刷新数据", "ui-button admin-button admin-button--quiet mc-btn-compact");
      refreshBtn.type = "button";
      refreshBtn.disabled = loading;
      refreshBtn.addEventListener("click", () => load());
      navRow.append(capsules, jumpBtn, refreshBtn);
      topRow.append(intro, navRow);

      const bar = el("div", undefined, "mc-header-bar");
      const filters = el("div", undefined, "mc-header-filters");
      const dateField = el("label", "交易日", "admin-field mc-field-inline");
      const dateInput = el("input");
      dateInput.type = "date";
      dateInput.value = ui.trade_date || meta.trade_date;
      dateInput.addEventListener("change", () => {
        ui.trade_date = dateInput.value; ui.report_id = ""; ui.frame_key = ""; ui.cursor = 0; ui.expanded.clear();
        load();
      });
      dateField.append(dateInput);
      const reportField = el("label", "轮次报告", "admin-field mc-field-inline");
      const reportSelect = el("select");
      reportSelect.append(el("option", "最新已锁榜"));
      reportSelect.children[0].value = "";
      for (const r of meta.reports || []) {
        const opt = el("option", r.slot + " · " + r.status + (r.id === meta.selected_report?.id ? "（默认）" : ""));
        opt.value = r.id;
        reportSelect.append(opt);
      }
      reportSelect.value = ui.report_id;
      reportSelect.addEventListener("change", () => {
        ui.report_id = reportSelect.value; ui.frame_key = ""; ui.cursor = 0; ui.expanded.clear();
        load();
      });
      reportField.append(reportSelect);
      const frameField = el("label", "决策帧", "admin-field mc-field-inline");
      const frameSelect = el("select");
      frameSelect.append(el("option", "最新已保存"));
      frameSelect.children[0].value = "";
      const fmtFrameTime = v => {
        if (!v) return "—";
        const d = new Date(v);
        if (Number.isNaN(d.getTime())) return String(v);
        const day = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit" }).format(d);
        const hms = new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZone: "Asia/Shanghai" }).format(d);
        return day === (ui.trade_date || meta.trade_date) ? hms : fmtTime(v);
      };
      for (const f of meta.frames || []) {
        const opt = el("option", f.key + " · " + fmtFrameTime(f.at));
        opt.value = f.key;
        frameSelect.append(opt);
      }
      frameSelect.value = ui.frame_key;
      frameSelect.addEventListener("change", () => {
        ui.frame_key = frameSelect.value; ui.cursor = 0; ui.expanded.clear();
        load();
      });
      frameField.append(frameSelect);
      filters.append(dateField, reportField, frameField);

      const strip = el("div", undefined, "em-meta-strip mc-meta-strip");
      strip.append(
        el("span", meta.trading_day ? (meta.market_phase === "HOLIDAY" ? "所选日期休市" : "交易日") : "非交易日", "admin-pill"),
        el("span", "统计截至 " + fmtTime(meta.as_of), "admin-pill"),
        el("span", meta.selected_frame ? "帧 " + meta.selected_frame.key : "无决策帧", "admin-pill"));
      bar.append(filters, strip);

      head.append(topRow, bar);
      return head;
    }

    function assetRows(node) {
      if (ui.asset_type !== "all" || !node.by_asset) return null;
      const box = el("div", undefined, "mc-card__assets");
      for (const [key, label] of [["etf", "ETF"], ["stock", "个股"]]) {
        const part = node.by_asset[key];
        if (!part) continue;
        const text = part.denominator > 0 ? integer(part.numerator) + "/" + integer(part.denominator) : "无需求";
        box.append(el("span", label + " " + text, "mc-card__asset"));
      }
      return box;
    }

    function cardShell(node, testid) {
      const section = el("section", undefined, "admin-card mc-card mc-card--" + node.state.toLowerCase());
      section.dataset.testid = testid;
      section.tabIndex = 0;
      section.setAttribute("role", "button");
      const activate = () => cardActivate(node);
      section.addEventListener("click", activate);
      section.addEventListener("keydown", ev => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); activate(); }
      });
      const head = el("div", undefined, "admin-card__header");
      const copy = el("div");
      copy.append(el("h2", node.title));
      head.append(copy, badge(named(LEVELS, node.state === "OK" ? "OK" : node.state === "BAD" ? "BAD" : node.state === "IDLE" ? "IDLE" : "WARN")[0],
        named(LEVELS, node.state === "OK" ? "OK" : node.state === "BAD" ? "BAD" : node.state === "IDLE" ? "IDLE" : "WARN")[1]));
      const body = el("div", undefined, "admin-card__body");
      section.append(head, body);
      section.setAttribute("aria-label", node.title + " " + (node.denominator > 0
        ? integer(node.numerator) + "/" + integer(node.denominator) + " " + node.unit : "当前无采集需求") + "，点击联动明细");
      return { section, body };
    }

    function cardActivate(node) {
      if (node.filter_key === "REQUEST_FAILED") {
        const fold = contentBox.querySelector("[data-testid=mc-logs]");
        if (fold) { fold.open = true; fold.scrollIntoView({ behavior: "smooth", block: "start" }); }
        return;
      }
      ui.issue_code = node.filter_key;
      ui.cursor = 0;
      ui.expanded.clear();
      loadItems();
      contentBox.querySelector("[data-testid=mc-items]")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function cards() {
      const wrap = el("div", undefined, "mc-cards");
      wrap.dataset.testid = "mc-cards";
      const [channel, daily, intraday, ready] = data.nodes;
      {
        const { section, body } = cardShell(channel, "mc-card-channel");
        if (channel.denominator > 0) {
          const pct = (channel.numerator / channel.denominator) * 100;
          body.append(C().donutGauge("成功率", pct, integer(channel.numerator) + "/" + integer(channel.denominator),
            "失败 " + integer(channel.denominator - channel.numerator) + " 次", channel.state === "BAD" ? "danger" : "brand",
            channel.state === "BAD" ? "需处理" : "正常"));
        } else {
          body.append(el("p", "暂无请求", "admin-empty"));
        }
        const flags = channel.sub_flags;
        body.append(el("p", "STARTED " + integer(flags.started) + " · 未知 " + integer(flags.unknown)
          + " · 共享批次 " + integer(flags.shared), "admin-metric__hint"));
        body.append(el("p", "审计已覆盖 " + flags.audit_coverage.covered.length + " · 未覆盖 "
          + flags.audit_coverage.uncovered.length + " 个通道", "admin-metric__hint"));
        const rows = assetRows(channel);
        if (rows) body.append(rows);
        wrap.append(section);
      }
      {
        const { section, body } = cardShell(daily, "mc-card-daily");
        if (daily.denominator > 0) {
          body.append(C().share(daily.numerator, daily.denominator, daily.state === "BAD" ? "danger" : "ok",
            integer(daily.numerator) + "/" + integer(daily.denominator)));
        } else {
          body.append(el("p", "当前无采集需求", "admin-empty"));
        }
        const flags = daily.sub_flags;
        const lights = el("div", undefined, "mc-lights");
        lights.append(badge(flags.st === "COMPLETE" ? "ok" : "danger", "ST " + (flags.st === "COMPLETE" ? "完整" : "缺失")),
          badge(flags.suspend === "COMPLETE" ? "ok" : "danger", "停复牌 " + (flags.suspend === "COMPLETE" ? "完整" : "缺失")),
          badge(flags.catalog.complete >= flags.catalog.total && flags.catalog.total > 0 ? "ok" : "warning",
            "目录 " + integer(flags.catalog.complete) + "/" + integer(flags.catalog.total)));
        body.append(lights, el("p", flags.suspend_note, "admin-metric__hint"));
        const rows = assetRows(daily);
        if (rows) body.append(rows);
        wrap.append(section);
      }
      {
        const { section, body } = cardShell(intraday, "mc-card-intraday");
        if (intraday.denominator > 0) {
          body.append(C().share(intraday.numerator, intraday.denominator,
            intraday.state === "BAD" ? "danger" : intraday.state === "WARN" ? "warning" : "ok",
            "报价 " + integer(intraday.numerator) + "/" + integer(intraday.denominator)));
        } else {
          body.append(el("p", "当前无采集需求", "admin-empty"));
        }
        const flags = intraday.sub_flags;
        const lights = el("div", undefined, "mc-lights");
        lights.append(badge(flags.parent.ok >= flags.parent.total && flags.parent.total > 0 ? "ok" : flags.parent.total ? "warning" : "unknown",
          "母基 " + integer(flags.parent.ok) + "/" + integer(flags.parent.total)),
          badge(flags.depth.usable >= flags.depth.required && flags.depth.required > 0 ? "ok" : flags.depth.required ? "warning" : "unknown",
            "五档 " + integer(flags.depth.usable) + "/" + integer(flags.depth.required)),
          badge(flags.intraday_status === "COVERED" ? "ok" : "unknown",
            "盘中状态 " + (flags.intraday_status === "COVERED" ? "已覆盖" : "未观测")));
        body.append(lights);
        const cached = flags.shared_hits.cached || {}, shared = flags.shared_hits.shared || {};
        const sum = o => Object.values(o).reduce((a, b) => a + Number(b || 0), 0);
        body.append(el("p", "缓存命中 " + integer(sum(cached)) + " · 共享命中 " + integer(sum(shared)), "admin-metric__hint"));
        const rows = assetRows(intraday);
        if (rows) body.append(rows);
        wrap.append(section);
      }
      {
        const { section, body } = cardShell(ready, "mc-card-ready");
        if (ready.denominator > 0) {
          body.append(C().share(ready.numerator, ready.denominator, ready.state === "OK" ? "ok" : "warning",
            integer(ready.numerator) + "/" + integer(ready.denominator) + " 已评估"));
        } else {
          body.append(el("p", "当前无采集需求", "admin-empty"));
        }
        const flags = ready.sub_flags;
        body.append(el("p", "待评估 " + integer(flags.pending_evaluation) + " · 待核 " + integer(flags.pending_review), "admin-metric__hint"));
        body.append(el("p", "日级资料就绪 " + integer(flags.daily_ready) + " · 实时报价就绪 " + integer(flags.quote_ready), "admin-metric__hint"));
        const rows = assetRows(ready);
        if (rows) body.append(rows);
        wrap.append(section);
      }
      return wrap;
    }

    // ---------- 第二屏：左准入阶梯 / 右卡点排行与四时钟 ----------
    function funnelPanel() {
      const box = el("section", undefined, "admin-card");
      box.dataset.testid = "mc-funnel";
      const head = el("div", undefined, "admin-card__header");
      head.append(el("h2", "个股四层数据准入"));
      box.append(head);
      const body = el("div", undefined, "admin-card__body");
      const funnel = data.funnel;
      if (!funnel) {
        body.append(el("p", "所选范围暂无报告或决策帧", "admin-empty"));
        box.append(body);
        return box;
      }
      const layerFilters = ["", "DAILY_REF_MISSING", "NOT_READY", "NOT_READY"];
      const items = funnel.layers.map((layer, idx) => ({
        label: (idx + 1) + ". " + layer.label, count: layer.count,
        valueText: integer(layer.count), tone: idx === 3 ? "ok" : "brand",
        note: "点击筛选明细", filter: layerFilters[idx],
      }));
      body.append(C().horizontalBarsSvg(items, Math.max(1, funnel.layers[0]?.count || 0), {
        ariaLabel: "四层数据准入漏斗",
        onClick: item => {
          ui.issue_code = item.filter;
          ui.only_issues = item.filter ? true : false;
          ui.cursor = 0;
          loadItems();
        },
      }));
      const notes = el("div", undefined, "mc-funnel__notes");
      if (funnel.unevaluated) notes.append(el("p", "未评估 " + integer(funnel.unevaluated) + " 只（不计入通过或拒绝）", "admin-metric__hint"));
      if (funnel.source_status !== "FULL") notes.append(el("p", "历史层级未记录：上游仅存部分候选行", "admin-metric__hint"));
      if (funnel.unexpanded_runs) notes.append(el("p", "未展开 run " + integer(funnel.unexpanded_runs) + " 个", "admin-metric__hint"));
      body.append(notes);

      const demand = el("div", undefined, "mc-ondemand");
      demand.dataset.testid = "mc-ondemand";
      demand.append(el("p", "按需分支：交易准备数据（不扣主漏斗）", "admin-metric__label"));
      for (const [key, label] of [["depth", "五档"], ["instrument", "撮合资料"]]) {
        const part = funnel.on_demand[key];
        const line = el("div", undefined, "mc-ondemand__line");
        line.append(el("span", label, "mc-ondemand__label"),
          C().share(part.usable.length, part.required.length, part.usable.length >= part.required.length ? "ok" : "warning",
            integer(part.usable.length) + "/" + integer(part.required.length)),
          el("span", "未要求 " + integer(part.not_required.length), "admin-table__secondary mc-ondemand__rest"));
        demand.append(line);
      }
      body.append(demand);

      const exit = el("div", undefined, "mc-exit");
      const exitRow = el("div", undefined, "mc-exit__row");
      exitRow.append(el("span", "业务出口 · 策略评判（非数据故障）", "mc-exit__label"));
      const go = el("button", "去个股穿透验证 ↗", "ui-button admin-button admin-button--quiet mc-btn-compact");
      go.type = "button";
      go.addEventListener("click", () => navigate?.("stock-penetration"));
      exitRow.append(go);
      exit.append(exitRow);
      body.append(exit);
      box.append(body);
      return box;
    }

    function etfSummaryPanel() {
      const box = el("section", undefined, "admin-card mc-etf-summary mc-span-full");
      box.dataset.testid = "mc-etf-summary";
      const head = el("div", undefined, "admin-card__header");
      head.append(el("h2", "ETF 日线与实时摘要"));
      const go = el("button", "打开完整 ETF 采集视图 →", "ui-button admin-button admin-button--quiet mc-btn-compact");
      go.type = "button";
      go.addEventListener("click", () => { ui.asset_type = "etf"; ui.cursor = 0; load(); });
      head.append(go);
      box.append(head);
      const body = el("div", undefined, "admin-card__body");
      if (!legacy) {
        body.append(el("p", "正在读取 ETF 采集摘要…", "admin-empty"));
      } else {
        const grid = el("div", undefined, "mc-etf-summary__grid");
        const daily = (legacy.datasets || []).find(d => d.key === "etf_daily");
        const readings = (legacy.datasets || []).find(d => d.key === "readings");
        for (const item of [daily, readings].filter(Boolean)) {
          const tile = el("div", undefined, "mc-etf-summary__item");
          const top = el("div", undefined, "mc-etf-summary__top");
          top.append(el("strong", item.label, "mc-etf-summary__title"),
            badge(item.status === "BAD" ? "danger" : item.status === "WARN" ? "warning" : "ok",
              item.status === "BAD" ? "需处理" : item.status === "WARN" ? "需关注" : "正常"));
          tile.append(top);
          if (item.total != null) {
            tile.append(C().share(item.complete, item.total, item.status === "BAD" ? "danger" : "ok",
              integer(item.complete) + "/" + integer(item.total)));
          }
          tile.append(el("p", item.summary, "admin-metric__hint"));
          grid.append(tile);
        }
        body.append(grid);
      }
      box.append(body);
      return box;
    }

    function pickLatencyFocus() {
      const rows = data.items.rows || [];
      const hasClocks = r => r && r.clocks && r.clocks.total != null;
      return rows.find(i => i.code === ui.focusCode && hasClocks(i))
        || rows.find(i => (i.state === "ISSUE" || i.state === "PENDING") && hasClocks(i))
        || rows.find(hasClocks)
        || rows.find(i => i.code === ui.focusCode)
        || rows[0];
    }

    function buildLatencyPanel() {
      const focus = pickLatencyFocus();
      const latencyBox = el("div", undefined, "mc-latency-panel");
      latencyBox.dataset.testid = "mc-latency-panel";
      latencyBox.append(el("p", "单证券四时钟耗时条" + (focus ? " · " + focus.code : ""), "admin-metric__label"));
      latencyBox.append(C().latencySplitBar(focus?.clocks, {
        threshold: data.latency_breakdown?.thresholds?.quote ?? 10,
        width: 260,
        emptyText: "当前证券无可用报价四时钟记录",
      }));
      const legend = el("div", undefined, "mc-latency-legend");
      for (const [cls, text] of [
        ["brand", "源→接收"], ["warning", "接收→可用"], ["unknown", "可用→决策"], ["threshold", "10s 警戒线"],
      ]) {
        const chip = el("span", undefined, "mc-latency-legend__item");
        chip.append(el("i", undefined, "mc-latency-legend__dot mc-latency-legend__dot--" + cls), document.createTextNode(text));
        legend.append(chip);
      }
      latencyBox.append(legend);
      latencyBox.append(el("p", "悬浮或聚焦查看三段明细；竖线为双账户报价 10s 警戒，股基同步另按 5s 判定", "admin-metric__hint"));
      return latencyBox;
    }

    function refreshLatencyPanel(code) {
      const target = (data.items.rows || []).find(i => i.code === code);
      if (!target || !target.clocks || target.clocks.total == null) return;
      ui.focusCode = code;
      const old = contentBox.querySelector("[data-testid=mc-latency-panel]");
      if (old && old.replaceWith) old.replaceWith(buildLatencyPanel());
    }

    function attributionPanel(spanFull = false) {
      const box = el("section", undefined, "admin-card mc-attribution" + (spanFull ? " mc-span-full" : ""));
      box.dataset.testid = "mc-attribution";
      const head = el("div", undefined, "admin-card__header");
      head.append(el("h2", "卡点排行（互斥主因）"));
      box.append(head);
      const body = el("div", undefined, "admin-card__body mc-attribution__body");
      const ranking = data.attribution.primary_counts;
      if (!ranking.length) {
        body.append(el("p", "该范围暂无已确认卡点", "admin-empty"));
      } else {
        const items = ranking.map(entry => ({
          label: entry.label, count: entry.count, tone: entry.tone, code: entry.code,
          valueText: entry.affected_stocks != null
            ? integer(entry.affected_stocks) + "股 / " + integer((entry.parent_etfs || []).length) + "ETF"
            : integer(entry.count),
          note: entry.parent_etfs?.length ? "涉及母 ETF：" + entry.parent_etfs.join("、") : "点击筛选明细",
        }));
        body.append(C().horizontalBarsSvg(items, Math.max(1, ...ranking.map(e => e.count)), {
          ariaLabel: "互斥主因排行",
          onClick: item => { ui.issue_code = item.code; ui.cursor = 0; loadItems(); },
        }));
      }
      if (data.attribution.secondary_counts.length) {
        const { fold, body: foldBody } = C().techFold("次要原因（单证券详情内展开）", "mc-secondary");
        for (const entry of data.attribution.secondary_counts) {
          foldBody.append(el("p", entry.label + " " + integer(entry.count), "admin-metric__hint"));
        }
        body.append(fold);
      }

      body.append(buildLatencyPanel());

      const lb = data.latency_breakdown;
      if (lb) {
        const { fold, body: foldBody } = C().techFold("分段统计 P50 · P95 · Max（同一样本集）", "mc-latency-stats");
        const tbl = el("table", undefined, "admin-table");
        const thead = el("thead"), hr = el("tr");
        for (const col of ["环节", "P50", "P95", "Max", "样本"]) hr.append(el("th", col));
        thead.append(hr);
        const tbody = el("tbody");
        const rows = [["总耗时", lb.total], ["源→接收", lb.segments.source_to_received],
          ["接收→可用", lb.segments.received_to_available], ["可用→决策", lb.segments.available_to_decision]];
        for (const [label, stats] of rows) {
          const tr = el("tr");
          tr.append(el("td", label));
          for (const key of ["p50", "p95", "max"]) {
            tr.append(el("td", stats[key] == null ? "—" : Number(stats[key]).toFixed(2) + "s", "tabular"));
          }
          tr.append(el("td", integer(stats.count), "tabular"));
          tbody.append(tr);
        }
        tbl.append(thead, tbody);
        const wrap = el("div", undefined, "admin-table-wrap");
        wrap.append(tbl);
        foldBody.append(wrap,
          el("p", "样本 " + integer(lb.sample_count) + " · 负耗时 " + integer(lb.negative_count)
            + " · 缺段 " + integer(lb.missing_count) + "。总耗时 P95 从逐样本总耗时直接计算，分段 P95 严禁相加。", "admin-metric__hint"));
        body.append(fold);
      }
      box.append(body);
      return box;
    }

    function screen2() {
      const wrap = el("div", undefined, "mc-screen2");
      if (ui.asset_type === "etf") {
        // ETF 视图完整保留原有能力：全宽嵌入既有采集页（含补采与导出），同一容器复用避免重复加载。
        if (!legacyBox) {
          legacyBox = el("div", undefined, "mc-legacy mc-span-full");
          legacyBox.dataset.testid = "mc-legacy";
          window.renderEtfCollection({
            screen: legacyBox, api, apiRoot, newRequestId,
            isCurrent: () => live() && ui.asset_type === "etf",
          });
        }
        wrap.append(legacyBox, attributionPanel(true));
      } else if (ui.asset_type === "all") {
        wrap.append(funnelPanel(), attributionPanel(), etfSummaryPanel());
      } else {
        wrap.append(funnelPanel(), attributionPanel());
      }
      return wrap;
    }

    // ---------- 第三屏：异常优先明细（6 列）+ 折叠区 ----------
    function detailRow(item) {
      const tr = el("tr", undefined, "mc-detail-row");
      const td = el("td");
      td.colSpan = 6;
      const box = el("div", undefined, "mc-detail");
      const clocks = item.clocks || {};
      box.append(el("p", "原始时钟：源 " + (clocks.source || "—") + " · 接收 " + (clocks.received || "—")
        + " · 可用 " + (clocks.available || "—") + " · 决策 " + (clocks.decision || "—"), "mc-detail__line"));
      if (clocks.segments) {
        box.append(el("p", "三段耗时：" + clocks.segments.map((s, i) => ["源→接收", "接收→可用", "可用→决策"][i]
          + " " + (s == null ? "缺" : s.toFixed(3) + "s")).join(" · ") + " · 总 " + (clocks.total ?? "—") + "s", "mc-detail__line"));
      }
      box.append(el("p", "诊断码：" + (item.diag_codes.join("、") || "无") + " · 证据状态 " + item.evidence_status
        + " · 复用说明 " + (item.reuse_note || "—"), "mc-detail__line"));
      box.append(el("p", "日级资料 " + item.daily_status + " · 盘中状态 " + item.intraday_status
        + " · 门禁结果 " + item.gate_result, "mc-detail__line"));
      const ids = el("p", undefined, "mc-detail__line");
      ids.append(document.createTextNode("批次 "), C().idChip(item.batch_id),
        document.createTextNode(" 请求 "), C().idChip(item.request_id),
        document.createTextNode(" 帧 "), C().idChip(item.frame_key),
        document.createTextNode(" 规则版本 "), C().idChip(item.rule_version));
      box.append(ids);
      const detail = item.detail || {};
      if (detail.reasons?.length) box.append(el("p", "过滤码：" + detail.reasons.join("、"), "mc-detail__line"));
      if (detail.diag) box.append(el("p", "帧诊断：" + JSON.stringify(detail.diag), "mc-detail__line"));
      if (detail.parent_diag) box.append(el("p", "母基诊断：" + JSON.stringify(detail.parent_diag), "mc-detail__line"));
      if (detail.evidence && Object.keys(detail.evidence).length) {
        box.append(el("p", "证据：" + JSON.stringify(detail.evidence), "mc-detail__line"));
      }
      if (item.report_id) {
        const go = el("button", "关联报告 " + item.report_id + " ↗", "ui-button admin-button admin-button--quiet");
        go.type = "button";
        go.addEventListener("click", () => navigate?.("stock-penetration"));
        box.append(go);
      }
      td.append(box);
      tr.append(td);
      return tr;
    }

    function itemsTable() {
      const rows = data.items.rows || [];
      const wrap = el("div", undefined, "admin-table-wrap");
      const tbl = el("table", undefined, "admin-table mc-table");
      const thead = el("thead"), hr = el("tr");
      for (const col of ["证券 / 角色 / 母基", "卡点状态 / 诊断标签", "四时钟耗时条", "股基同步差", "供应商 / 复用", "详情"]) {
        hr.append(el("th", col));
      }
      thead.append(hr);
      const tbody = el("tbody");
      for (const item of rows) {
        const tr = el("tr", undefined, item.state === "ISSUE" ? "em-row--manual-high" : item.state === "PENDING" ? "em-row--manual-medium" : "");
        const c1 = pair(item.code, item.name || "");
        c1.append(el("span", item.role + (item.parents.length ? " · 母基 " + item.parents.join("、") : ""), "admin-table__secondary"));
        const c2 = el("div", undefined, "ec-lines");
        c2.append(badge(item.tone, item.label));
        c2.append(el("p", "原因 " + (item.reason || "—") + (item.diag_codes.filter(c => c !== item.primary_diag).length
          ? " · 次因 " + item.diag_codes.filter(c => c !== item.primary_diag).join("、") : ""), "admin-table__secondary"));
        const c3 = C().latencySplitBar(item.clocks, { threshold: 10, compact: true, width: 120 });
        const c4 = item.skew == null ? el("span", "—", undefined)
          : el("span", item.skew.toFixed(2) + "s / 5s" + (item.skew > 5 ? " ⚠" : ""),
            "tabular" + (item.skew > 5 ? " mc-skew--over" : ""));
        const c5 = pair(item.provider, item.reuse + (item.reuse_note ? " · " + item.reuse_note : ""));
        const expand = el("button", ui.expanded.has(item.code) ? "收起" : "展开", "ui-button admin-button admin-button--quiet mc-btn-table");
        expand.type = "button";
        expand.setAttribute("aria-expanded", String(ui.expanded.has(item.code)));
        expand.addEventListener("click", () => {
          if (ui.expanded.has(item.code)) ui.expanded.delete(item.code);
          else ui.expanded.add(item.code);
          ui.focusCode = item.code;
          render();
        });
        tr.append(...[c1, c2, c3, c4, c5, expand].map(cell => {
          const td = el("td");
          td.append(cell);
          return td;
        }));
        tr.addEventListener("mouseenter", () => refreshLatencyPanel(item.code));
        tbody.append(tr);
        if (ui.expanded.has(item.code)) tbody.append(detailRow(item));
      }
      tbl.append(thead, tbody);
      wrap.append(tbl);
      wrap.dataset.testid = "mc-items-table";
      return wrap;
    }

    function itemsSection() {
      const section = el("section", undefined, "admin-card");
      section.dataset.testid = "mc-items";
      const head = el("div", undefined, "admin-card__header");
      head.append(el("h2", "异常优先明细"));
      section.append(head);
      const body = el("div", undefined, "admin-card__body");

      const toolbar = el("div", undefined, "admin-toolbar mc-toolbar");
      const onlyLabel = el("label", undefined, "mc-only");
      const onlyCheck = el("input");
      onlyCheck.type = "checkbox";
      onlyCheck.checked = ui.only_issues;
      onlyCheck.addEventListener("change", () => { ui.only_issues = onlyCheck.checked; ui.cursor = 0; loadItems(); });
      onlyLabel.append(onlyCheck, document.createTextNode("仅看异常"));
      const searchWrap = el("label", "代码 / 名称", "admin-field mc-field-inline mc-search-field");
      const search = el("input");
      search.type = "search";
      search.placeholder = "例如 000026、半导体";
      search.value = ui.q;
      search.addEventListener("input", () => { ui.q = search.value; ui.cursor = 0; loadItems(); });
      searchWrap.append(search);
      const exportBtn = el("button", "⬇ 导出 CSV", "ui-button admin-button admin-button--quiet mc-btn-compact mc-export-btn");
      exportBtn.type = "button";
      exportBtn.addEventListener("click", exportCsv);
      toolbar.append(onlyLabel, searchWrap);
      if (ui.issue_code) {
        const chip = el("button", "筛选：" + ui.issue_code + " ✕", "em-callout__chip");
        chip.type = "button";
        chip.addEventListener("click", () => { ui.issue_code = ""; ui.cursor = 0; loadItems(); });
        toolbar.append(chip);
      }
      toolbar.append(exportBtn);
      body.append(toolbar);

      const verdict = data.verdict;
      const empty = data.meta.empty;
      if (empty && EMPTY_TEXT[empty]) {
        body.append(el("p", EMPTY_TEXT[empty], "admin-empty mc-empty"));
      } else if (verdict.issue_count === 0 && verdict.pending_review_count === 0 && ui.only_issues) {
        const green = el("div", undefined, "mc-greenbar");
        green.dataset.testid = "mc-greenbar";
        green.append(el("span", "该范围暂无已确认异常，展开查看全部", undefined));
        const expandAll = el("button", "展开全部", "ui-button admin-button admin-button--quiet");
        expandAll.type = "button";
        expandAll.addEventListener("click", () => { ui.only_issues = false; ui.cursor = 0; loadItems(); });
        green.append(expandAll);
        body.append(green);
      } else if (verdict.issue_count === 0 && verdict.pending_review_count > 0) {
        body.append(el("p", "暂无已确认异常，以下为待核项（历史证据不足，不伪装全绿）", "mc-pending-note"));
      }

      if ((data.items.rows || []).length) {
        body.append(itemsTable());
        const pages = Math.max(1, Math.ceil(data.items.total / PAGE_SIZE));
        const page = Math.floor(ui.cursor / PAGE_SIZE) + 1;
        const pager = el("div", undefined, "em-pager");
        const info = el("span", "共 " + integer(data.items.total) + " 条 · 第 " + page + "/" + pages + " 页", "tabular");
        const actions = el("div", undefined, "em-pager__actions");
        const prev = el("button", "上一页", "ui-button admin-button admin-button--quiet");
        const next = el("button", "下一页", "ui-button admin-button admin-button--quiet");
        prev.type = next.type = "button";
        prev.disabled = ui.cursor <= 0;
        next.disabled = data.items.next_cursor == null;
        prev.addEventListener("click", () => { ui.cursor = Math.max(0, ui.cursor - PAGE_SIZE); loadItems(); });
        next.addEventListener("click", () => { ui.cursor = data.items.next_cursor ?? ui.cursor; loadItems(); });
        actions.append(prev, next);
        pager.append(info, actions);
        body.append(pager);
      } else if (!empty) {
        body.append(el("p", ui.only_issues ? "当前筛选无异常记录，可取消「仅看异常」查看全部" : "当前筛选条件下无记录", "admin-empty"));
      }
      section.append(body);
      return section;
    }

    function logsFold() {
      const { fold, body } = C().techFold("请求回执日志（选中交易日及此前两日，按需分页加载）", "mc-logs");
      const logs = data.request_logs;
      if (!logs) {
        body.append(el("p", "暂无回执数据", "admin-empty"));
        return fold;
      }
      body.append(el("p", "窗口 " + logs.days.join(" ~ ") + " · 成功 " + integer(logs.saved) + " · 失败 " + integer(logs.failed)
        + " · STARTED " + integer(logs.started) + " · 未知 " + integer(logs.unknown)
        + " · 共享 " + integer(logs.shared) + " · 环境级未归属 " + integer(logs.unattributed_ns), "admin-metric__hint"));
      if (logs.failures.length) {
        const tbl = el("table", undefined, "admin-table");
        const thead = el("thead"), hr = el("tr");
        for (const col of ["时间", "来源", "错误类型", "耗时", "归属"]) hr.append(el("th", col));
        thead.append(hr);
        const tbody = el("tbody");
        for (const f of logs.failures) {
          const tr = el("tr");
          tr.append(el("td", fmtTime(f.started_at), "ec-nowrap"), el("td", f.source),
            el("td", f.error || "—"), el("td", f.elapsed == null ? "—" : f.elapsed + "s", "tabular"),
            el("td", f.attribution === "ns" ? "运行空间" : f.attribution === "frame" ? "帧关联" : f.attribution === "job" ? "维护任务" : "环境级"));
          tbody.append(tr);
        }
        tbl.append(thead, tbody);
        const wrap = el("div", undefined, "admin-table-wrap");
        wrap.append(tbl);
        body.append(wrap);
        if (logs.failure_next_cursor != null || ui.logCursor > 0) {
          const more = el("button", "加载更多失败回执", "ui-button admin-button admin-button--quiet");
          more.type = "button";
          more.addEventListener("click", async () => {
            const seq = ++requestSeq;
            try {
              const res = await api(apiRoot + "/market-collection/items?" + itemQuery({ log_cursor: ui.logCursor + PAGE_SIZE }));
              if (!live() || seq !== requestSeq) return;
              ui.logCursor += PAGE_SIZE;
              data.request_logs.failures = data.request_logs.failures.concat(res.request_logs.failures);
              data.request_logs.failure_next_cursor = res.request_logs.next_cursor;
              render();
            } catch (err) {
              if (live()) showNotice("加载失败：" + (err.message || "请求异常"), true);
            }
          });
          body.append(more);
        }
      } else {
        body.append(el("p", "窗口内无失败回执", "admin-empty"));
      }
      return fold;
    }

    function caliberFold() {
      const { fold, body } = C().techFold("统计口径与运行技术字段", "mc-caliber");
      const meta = data.meta;
      const tbl = el("table", undefined, "admin-table"), tbody = el("tbody");
      const row = (label, value) => {
        const tr = el("tr"), key = el("td", label), cell = el("td");
        if (value instanceof Object && typeof value.tagName === "string") cell.append(value);
        else cell.textContent = value ?? "—";
        tr.append(key, cell);
        tbody.append(tr);
      };
      row("运行环境", meta.environment);
      row("运行空间 ns", C().idChip(meta.ns));
      row("当前模式", meta.current_mode + (meta.scheduled_mode ? " · 预约生效 " + meta.scheduled_mode : ""));
      row("实验批次", meta.experiment);
      row("选中帧", C().idChip(meta.selected_frame?.key));
      row("规则版本", meta.rule_version);
      row("帧诊断 diag_v1", meta.diag_available ? "已写入" : "历史帧未记录（细分结论标待核）");
      row("快照版本", C().idChip(meta.snapshot_version));
      tbl.append(tbody);
      const wrap = el("div", undefined, "admin-table-wrap");
      wrap.append(tbl);
      body.append(wrap);
      const cov = meta.audit_coverage;
      body.append(el("p", "审计已覆盖通道：" + (cov.covered.join("、") || "无"), "admin-metric__hint"));
      body.append(el("p", "未记账通道（第二期物理审计覆盖）：" + (cov.uncovered.join("、") || "无"), "admin-metric__hint"));
      body.append(el("p", "时间窗：顶部候选统计取选中帧；采集通道卡取选中交易日；回执日志取选中日及此前两个交易日；持仓按 "
        + (meta.windows.holdings_source === "current_accounts" ? "当前账本" : "历史事件与监控快照")
        + (meta.windows.holdings ? "（" + fmtTime(meta.windows.holdings) + "）" : "") + "。", "admin-metric__hint"));
      body.append(el("p", "页面只读已入库数据，刷新、重连与导出不新增供应商请求。", "admin-metric__hint"));
      return fold;
    }

    function render() {
      if (!live() || !data) return;
      const empty = data.meta.empty;
      if (empty === "NOT_ENABLED") {
        contentBox.replaceChildren(el("p", EMPTY_TEXT.NOT_ENABLED, "admin-empty"));
        return;
      }
      contentBox.replaceChildren(header(), cards(), screen2(), itemsSection(), logsFold(), caliberFold());
    }

    async function exportCsv() {
      showNotice("正在生成 CSV…");
      try {
        const blob = await api(apiRoot + "/market-collection/export?" + itemQuery(), "GET", undefined, "blob");
        if (!live()) return;
        const url = URL.createObjectURL(blob);
        const link = el("a");
        link.href = url;
        link.download = "行情与数据采集_" + (data.meta.trade_date || "") + ".csv";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showNotice("已导出当前筛选明细（与页面筛选一致）");
      } catch (err) {
        if (!live()) return;
        if (/数据已更新|SNAPSHOT_CHANGED/.test(err.message || "")) {
          showNotice("数据已更新，请刷新后重新导出", true);
        } else {
          showNotice("导出失败：" + (err.message || "请求异常"), true);
        }
      }
    }

    async function loadItems() {
      if (!live() || !data) return;
      const seq = ++requestSeq;
      try {
        const res = await api(apiRoot + "/market-collection/items?" + itemQuery());
        if (!live() || seq !== requestSeq) return;
        if (res.items) {
          data.items = res.items;
          data.meta.snapshot_version = res.snapshot_version;
        }
        render();
      } catch (err) {
        if (!live() || seq !== requestSeq) return;
        if (/数据已更新|SNAPSHOT_CHANGED/.test(err.message || "")) {
          showNotice("数据已更新，请刷新页面后重试", true);
        } else {
          showNotice("明细读取失败：" + (err.message || "请求异常"), true);
        }
      }
    }

    async function load() {
      if (!live()) return;
      const seq = ++requestSeq;
      loading = true;
      const key = cacheKey();
      if (cache.has(key)) {
        data = cache.get(key);
        loading = false;
        stateBox.hidden = true;
        contentBox.hidden = false;
        showNotice("");
        render();
      } else {
        stateBox.replaceChildren(el("div", "正在读取已入库的采集监控数据…", "admin-state"));
        stateBox.hidden = false;
        contentBox.hidden = true;
      }
      try {
        const res = await api(apiRoot + "/market-collection?" + globalQuery());
        if (!live() || seq !== requestSeq) return;
        data = res;
        cache.set(cacheKey(), res);
        if (!ui.trade_date) ui.trade_date = res.meta.trade_date;
        loading = false;
        stateBox.hidden = true;
        contentBox.hidden = false;
        showNotice("");
        render();
        if (ui.asset_type !== "stock" && !legacy) {
          try {
            legacy = await api(apiRoot + "/etf-collection");
            if (live() && seq === requestSeq) render();
          } catch { /* 摘要读取失败不阻塞主页面 */ }
        }
      } catch (err) {
        if (!live() || seq !== requestSeq) return;
        loading = false;
        stateBox.replaceChildren(el("div", undefined, "admin-state admin-state--error"));
        const box = stateBox.children[0];
        box.append(el("p", "采集监控读取失败：" + (err.message || "请求异常"), undefined));
        const retry = el("button", "重试", "ui-button admin-button");
        retry.type = "button";
        retry.addEventListener("click", () => load());
        box.append(retry);
        stateBox.hidden = false;
        contentBox.hidden = true;
      }
    }

    await load();
  };
})();
