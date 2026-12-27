"use strict";

(function () {
  const spUI = {
    mode: "FORWARD",
    tradeDate: "",
    reload: null,
    selectedRunId: null,
  };

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function fmtNum(val, digits = 4) {
    if (val === null || val === undefined || val === "") return "—";
    const n = Number(val);
    return Number.isFinite(n) ? n.toFixed(digits) : String(val);
  }

  function fmtPct(val) {
    if (val === null || val === undefined || val === "") return "—";
    const n = Number(val);
    return Number.isFinite(n) ? (n * 100).toFixed(2) + "%" : String(val);
  }

  function stageLabel(status) {
    return {
      NOT_ENABLED: "未启用",
      PENDING: "待回填",
      OK: "就绪",
      DIAGNOSTIC_ONLY: "诊断模式（缺状态源）",
      RANKED: "已锁榜",
      NOT_READY: "未就绪",
      ISOLATED: "已隔离",
      FILLABLE: "可买",
      REJECTED: "市场拒绝",
      RESTRICTED: "交易限制",
      FAULT: "数据故障",
    }[status] || status || "—";
  }

  function makeTable(headers, rows, emptyText) {
    if (!rows.length) return el("p", emptyText, "empty");
    const scroll = el("div", undefined, "table-scroll");
    const t = el("table");
    const thead = t.createTHead().insertRow();
    for (const h of headers) {
      const th = el("th", h);
      th.scope = "col";
      thead.append(th);
    }
    const tbody = t.createTBody();
    for (const cells of rows) {
      const tr = tbody.insertRow();
      for (const cell of cells) {
        const td = tr.insertCell();
        if (cell instanceof Node) td.append(cell);
        else td.textContent = cell ?? "—";
      }
    }
    scroll.append(t);
    return scroll;
  }

  function techFold(summaryText, testid) {
    const fold = el("details", undefined, "tech-fold");
    if (testid) fold.dataset.testid = testid;
    const body = el("div", undefined, "fold-body");
    fold.append(el("summary", summaryText), body);
    return { fold, body };
  }
  // 长标识截断展示，完整值留在 title，可一键复制；复制不可用时就地展开。
  function idChip(value) {
    const s = String(value ?? "");
    if (!s || s === "—") return el("span", "—", "muted");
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
  function spBadge(tone, text) {
    return el("span", text, "sp-pill sp-pill-" + tone);
  }
  // 截点/首见/锁榜/截止：短词 + tooltip，完整时间留在 title。
  function clockChip(label, value) {
    const wrap = el("span", undefined, "sp-clock");
    const short = value ? String(value).replace("T", " ").slice(5, 16) : "—";
    wrap.title = label + "：" + (value || "未记录");
    wrap.append(el("b", label), el("span", short, "sp-clock-val"));
    return wrap;
  }
  function statusTone(status) {
    return status === "RANKED" || status === "OK" || status === "FILLABLE" ? "ok"
      : status === "ISOLATED" || status === "FAULT" || status === "REJECTED" ? "danger" : "warn";
  }

  // 门禁横幅：状态短词成色；完整度与请求数等技术字段下沉到「口径与技术字段」。
  function gateBanner(cov) {
    const gate = cov.status_source_gate || {};
    const ok = Boolean(gate.gate_passed);
    const box = el("section", undefined, "card sp-gate-card " + (ok ? "sp-gate-ok" : "sp-gate-warn"));
    box.dataset.testid = "sp-gate";
    const head = el("div", undefined, "sp-gate-head");
    head.append(
      el("h2", ok ? "状态源放行门：已通过" : "状态源放行门：未通过（诊断模式）"),
      spBadge(ok ? "ok" : "danger", ok ? "已放行" : "风控拦截")
    );
    const pills = el("div", undefined, "sp-gate-pills");
    pills.append(
      spBadge(gate.daily_st_complete ? "ok" : "danger", "日级ST " + (gate.daily_st_complete ? "完整" : "缺失")),
      spBadge(gate.daily_suspend_complete ? "ok" : "danger", "停复牌 " + (gate.daily_suspend_complete ? "完整" : "缺失")),
      spBadge(gate.intraday_halt_complete ? "ok" : gate.intraday_halt_ignored ? "warn" : "danger",
        "盘中临停 " + (gate.intraday_halt_complete ? "完整" : gate.intraday_halt_ignored ? "已忽略" : "缺失"))
    );
    box.append(head, pills);
    return box;
  }

  // 漏斗收成 4 项 KPI 条；报告/信号/R2 明细下沉到口径折叠。
  function kpiStrip(cov) {
    const f = cov.funnel || {};
    const r2 = cov.r2 || {};
    const strip = el("div", undefined, "kpi-strip sp-kpi-strip");
    strip.dataset.testid = "sp-kpis";
    const items = [
      ["去重主样本", String(f.runs_primary ?? 0), `报告 ${f.reports_total ?? 0} · 锁榜 ${f.reports_locked ?? 0}`, ""],
      ["已锁榜", String(f.runs_ranked ?? 0), `诊断 ${f.runs_diagnostic_only ?? 0} · 未就绪 ${f.runs_not_ready ?? 0}`, (f.runs_diagnostic_only ?? 0) > 0 ? "pending" : ""],
      ["明选信号就绪", `${f.signals_ready ?? 0}/${f.signals_total ?? 0}`, "就绪 / 总数", ""],
      ["隔离", String(f.runs_isolated ?? 0), `R2 触发 ${r2.triggered ?? 0} · 终态 ${r2.settled ?? 0}`, (f.runs_isolated ?? 0) > 0 ? "abnormal" : ""],
    ];
    for (const [label, value, hint, tone] of items) {
      const c = el("section", undefined, "card");
      c.append(el("span", label, "muted"), el("strong", value, "metric" + (tone ? " " + tone : "")), el("small", hint, "muted"));
      strip.append(c);
    }
    return strip;
  }

  function metricsSection(met) {
    const wrap = el("section", undefined, "card sp-section");
    wrap.dataset.testid = "sp-metrics";
    const metricsHead = el("div", undefined, "sp-detail-head");
    metricsHead.append(el("h2", "四轨统计与分版本对比"));
    const metricsMethod = techFold("说明", "sp-metrics-method");
    metricsMethod.body.append(el("p", "四轨共同交集用于固定标尺对比；红灯归因按账户修订分区，禁止跨版本混算。"));
    metricsHead.append(metricsMethod.fold);
    wrap.append(metricsHead);
    if (met.status === "NOT_ENABLED") {
      wrap.append(el("p", "当前环境未启用研究模块（NOT_ENABLED）。", "empty"));
      return wrap;
    }
    const tracks = met.tracks || {};
    const rows = ["ETF", "TOP_WEIGHT", "PURE", "FUSED"].map((t) => {
      const row = tracks[t] || {};
      const net = row.net_close || {};
      const netText = net.status === "NOT_ENABLED"
        ? "未启用"
        : net.count > 0 ? el("span", fmtPct(net.mean), srtTone(net.mean)) : "暂无样本";
      const slipText = row.slippage_bps && row.slippage_bps.count > 0
        ? fmtNum(row.slippage_bps.mean, 2) + " bp"
        : "—";
      return [
        t,
        row.selected ?? 0,
        row.fillable ?? 0,
        row.fill_rate_vs_primary == null ? "—" : fmtPct(row.fill_rate_vs_primary),
        slipText,
        netText,
      ];
    });
    wrap.append(makeTable(["轨道", "已选", "FILLABLE", "可买率/主样本", "平均滑点", "T+1 净收盘均值"], rows, "暂无四轨数据"));

    const fixedInfo = met.fixed_status === "NOT_ENABLED"
      ? "P3-A 固定标尺：未启用（NOT_ENABLED）"
      : `P3-A 固定标尺：已启用（四轨共同交集 ${(met.paired || {}).four_way_common_count ?? 0}）`;
    const exitInfo = (met.exit_replay || {}).status === "NOT_ENABLED"
      ? "P3-B 动态退出回放：未启用（NOT_ENABLED）"
      : `P3-B 动态退出回放：${stageLabel((met.exit_replay || {}).status)}`;
    wrap.append(el("p", `${fixedInfo} · ${exitInfo}`, "muted sp-note"));

    const returns=met.exit_replay?.exit_ret_net;
    if (returns) wrap.append(el("p",returns.count
      ? `个股分钟退出 · 已退出 ${returns.count} 笔 · 平均净收益 ${fmtPct(returns.mean)} · 胜率 ${fmtPct(returns.positive_rate)}`
      : "个股分钟退出待验证，旧记录与待退出记录不计收益。","muted"));
    const revs = met.by_account_revision || [];
    if (revs.length) {
      wrap.append(el("h3", "按账户修订分区的红灯归因"));
      const revRows = [];
      for (const item of revs) {
        const g = item.groups || {};
        for (const grp of Object.keys(g)) {
          const info = g[grp];
          revRows.push([
            item.account_revision,
            grp,
            info.run_count ?? 0,
            info.net_close_summary && info.net_close_summary.count > 0 ? el("span", fmtPct(info.net_close_summary.mean), srtTone(info.net_close_summary.mean)) : "—",
            info.ref_close_summary && info.ref_close_summary.count > 0 ? el("span", fmtPct(info.ref_close_summary.mean), srtTone(info.ref_close_summary.mean)) : "—",
          ]);
        }
      }
      wrap.append(makeTable(["账户修订", "门限分组", "Run 数", "净收盘均值", "参考收盘均值"], revRows, "暂无门限记录"));
    }
    return wrap;
  }

  function renderRunDetailPanel(detail) {
    const box = el("section", undefined, "card sp-detail-card");
    box.dataset.testid = "sp-detail";
    const head = el("div", undefined, "sp-detail-head");
    head.append(el("h2", `Run #${detail.id} · ${detail.etf}（${detail.trade_date} ${detail.slot}）`));
    const closeBtn = el("button", "收起详情");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", () => {
      spUI.selectedRunId = null;
      if (spUI.reload) spUI.reload();
    });
    head.append(closeBtn);
    box.append(head);

    const cl = detail.clocks || {};
    const statusLine = el("div", undefined, "sp-detail-status");
    statusLine.append(
      spBadge(statusTone(detail.status), stageLabel(detail.status)),
      el("span", "账户修订 ", "muted"), idChip(detail.account_revision),
      el("span", `指数 ${detail.index_code || "—"}（权重日 ${detail.weight_as_of || "—"}）`, "muted")
    );
    // 截点/首见/锁榜/截止：短词 + tooltip，不再排长句。
    const clocks = el("div", undefined, "sp-clocks");
    clocks.dataset.testid = "sp-clocks";
    clocks.append(clockChip("截点", cl.cutoff), clockChip("首见", cl.first_seen_at), clockChip("锁榜", cl.ranked_at), clockChip("截止", cl.deadline_at));
    box.append(statusLine, clocks);

    // 四轨锁榜：默认展开。
    const pickRows = (detail.picks || []).map((p) => [
      p.track, p.symbol || "—", p.r2_symbol || "—", p.entry_id ?? "—", p.empty_reason || "—",
    ]);
    const picksTable = makeTable(["轨道", "首选代码", "R2 备选", "Entry ID", "空位原因"], pickRows, "无锁榜结果");
    picksTable.dataset.testid = "sp-picks-table";
    box.append(el("h3", "四轨锁榜"), picksTable);

    // 另 3 张表默认折叠，长 ID 截断可复制。
    const candFold = techFold("原始前 15 成分与评分明细", "sp-cand-fold");
    const candRows = (detail.candidates || []).map((c) => {
      const codeCell = el("div");
      codeCell.append(el("span", c.stock_code, "sp-primary"), el("span", c.board_type || "—", "muted sp-sub"));
      return [
        c.weight_rank, codeCell, fmtPct(c.weight),
        c.eligible ? "合格" : (c.primary_filter_reason || "过滤"),
        `${c.pure_rank ?? "—"} / ${c.fused_rank ?? "—"}`,
        `${fmtNum(c.e_score, 2)} / ${fmtNum(c.f_score, 2)}`,
        Object.entries(c.memberships || {}).map(([s, m]) => `${s}:${m}`).join(" "),
      ];
    });
    candFold.body.append(makeTable(["权重名次", "代码 / 板别", "权重", "资格 / 主因", "纯榜 / 融合", "E分 / F分", "板块标签"], candRows, "无候选记录"));
    box.append(candFold.fold);

    const entryFold = techFold("锁榜后真实五档与可买性判定", "sp-entry-fold");
    const entryRows = (detail.entries || []).map((e) => {
      const winCell = el("div");
      winCell.append(el("span", e.window_id, "sp-primary"), el("span", e.symbol, "muted sp-sub"));
      return [
        winCell, `${e.asset_type} · ${stageLabel(e.status)}`, e.reason,
        `${e.ask1 ?? "—"} / ${e.ask_qty ?? "—"}`, e.entry_price ?? "—",
        e.slippage_bps == null ? "—" : fmtNum(e.slippage_bps, 2) + " bp",
        e.sampling_ms == null ? "—" : e.sampling_ms + " ms",
      ];
    });
    entryFold.body.append(makeTable(["窗口 / 标的", "类型 / 状态", "主码", "卖一 / 量", "入场价", "滑点", "采样耗时"], entryRows, "暂无采样记录（REPLAY 或未采样）"));
    box.append(entryFold.fold);

    const gateFold = techFold("四层门限归因", "sp-gate-fold");
    const gateRows = (detail.gates || []).map((g) => [
      g.layer, idChip(g.scope_key), idChip(g.account_revision),
      `${g.stage_status} · ${g.reason_group}`, idChip(g.raw_code || "—"), g.regime || "—", g.sys_risk || "—",
    ]);
    gateFold.body.append(makeTable(["层级", "作用域", "账户修订", "状态 / 分组", "原始码", "档位", "系统风控"], gateRows, "无门限证据"));
    box.append(gateFold.fold);
    return box;
  }

  window.renderStockPenetration = async function ({ screen, api, apiRoot, isCurrent }) {
    const load = async () => {
      const qs = new URLSearchParams();
      if (spUI.mode) qs.set("mode", spUI.mode);
      if (spUI.tradeDate) qs.set("trade_date", spUI.tradeDate);
      const suffix = qs.toString() ? "?" + qs.toString() : "";

      const [cov, runs, met] = await Promise.all([
        api(apiRoot + "/stock-penetration/coverage" + suffix),
        api(apiRoot + "/stock-penetration/runs" + suffix),
        api(apiRoot + "/stock-penetration/metrics" + suffix),
      ]);
      if (!isCurrent()) return;

      let detail = null;
      if (spUI.selectedRunId != null) {
        detail = await api(apiRoot + "/stock-penetration/runs/" + spUI.selectedRunId).catch(() => null);
        if (!isCurrent()) return;
      }

      const controls = el("div", undefined, "actions sp-controls");
      const modeSel = el("select");
      modeSel.name = "sp_mode";
      for (const [val, lbl] of [["FORWARD", "前向 FORWARD"], ["REPLAY", "回放 REPLAY"], ["", "全部模式"]]) {
        const opt = el("option", lbl);
        opt.value = val;
        if (val === spUI.mode) opt.selected = true;
        modeSel.append(opt);
      }
      const dateInput = el("input");
      dateInput.type = "date";
      dateInput.name = "sp_date";
      dateInput.value = spUI.tradeDate;
      const queryBtn = el("button", "查询", "primary");
      queryBtn.type = "button";
      queryBtn.addEventListener("click", () => {
        spUI.mode = modeSel.value;
        spUI.tradeDate = dateInput.value;
        load();
      });
      controls.append(modeSel, dateInput, queryBtn);

      const f = cov.funnel || {};
      const gate = cov.status_source_gate || {};
      const gateOk = Boolean(gate.gate_passed);
      const head = el("div", undefined, "head sp-head");
      const copy = el("div");
      // 页头一行结论（≤30 字）+ 短徽标；方法学下沉到「口径与技术字段」。
      const concl = el("p", undefined, "page-conclusion");
      const conclText = el("span", cov.status === "NOT_ENABLED" ? "研究模块未启用"
        : gateOk ? `已锁榜 ${f.runs_ranked ?? 0} / 主样本 ${f.runs_primary ?? 0}`
          : `诊断模式 · 主样本 ${f.runs_primary ?? 0} 个`);
      conclText.dataset.testid = "sp-conclusion";
      const verdictBadge = el("span", cov.status === "NOT_ENABLED" ? "未启用" : gateOk ? "已放行" : "诊断模式",
        "status-badge" + (cov.status === "NOT_ENABLED" ? " badge-pending" : gateOk ? "" : " badge-abnormal"));
      verdictBadge.dataset.testid = "sp-badge";
      concl.append(conclText, verdictBadge);
      copy.append(el("p", "个人研究 · 个股穿透", "eyebrow"), el("h1", "个股穿透验证"), concl);
      head.append(copy, controls);

      const nodes = [head];
      if (cov.status === "NOT_ENABLED") {
        const notice = el("section", undefined, "card");
        notice.append(
          el("h2", "模块未启用（NOT_ENABLED）"),
          el("p", "数据库迁移 0031 尚未应用或研究开关 STK_PEN_ENABLED 未开启。所有读取均为只读，无外部请求。", "muted")
        );
        nodes.push(notice);
        screen.replaceChildren(...nodes);
        return;
      }

      nodes.push(gateBanner(cov), kpiStrip(cov), metricsSection(met));

      // 主榜运行列表：11 列收到 7 列，长 ID 截断可复制。
      const runsCard = el("section", undefined, "card sp-section");
      runsCard.dataset.testid = "sp-runs";
      const runsHead = el("div", undefined, "sp-detail-head");
      runsHead.append(el("h2", "主榜运行列表"));
      const runsMethod = techFold("说明", "sp-runs-method");
      runsMethod.body.append(el("p", "按报告 × 母 ETF 去重；四轨首选分别为第一权重股（TW）、纯穿透评分榜（PURE）与融合右侧榜（FUSED）的首选标的。"));
      runsHead.append(runsMethod.fold);
      runsCard.append(runsHead);
      const runRows = (runs.items || []).map((r) => {
        const btn = el("button", "查看详情");
        btn.type = "button";
        btn.addEventListener("click", () => {
          spUI.selectedRunId = r.id;
          load();
        });
        const p = r.picks || {};
        const runCell = el("div");
        runCell.append(el("span", "Run #" + r.id, "sp-primary"), el("span", `${r.trade_date} ${r.slot}`, "muted sp-sub"));
        const etfCell = el("div");
        etfCell.append(el("span", r.etf, "sp-primary"), idChip(r.account_revision));
        const picksCell = el("div", undefined, "sp-picks-cell");
        picksCell.append(
          el("span", "TW " + ((p.TOP_WEIGHT && p.TOP_WEIGHT.symbol) || "—"), "sp-sub"),
          el("span", "PURE " + ((p.PURE && p.PURE.symbol) || "—"), "sp-sub"),
          el("span", "FUSED " + ((p.FUSED && p.FUSED.symbol) || "—"), "sp-sub")
        );
        return [
          runCell,
          etfCell,
          spBadge(r.mode === "FORWARD" ? "info" : "warn", r.mode),
          spBadge(statusTone(r.status), stageLabel(r.status)),
          `${r.eligible_count}/${r.expected_count}`,
          picksCell,
          btn,
        ];
      });
      const runsTable = makeTable(
        ["Run / 轮次", "母 ETF / 账户修订", "模式", "状态", "合格 / 前15", "四轨首选", "操作"],
        runRows,
        "当前筛选条件下暂无穿透研究记录"
      );
      runsTable.dataset.testid = "sp-runs-table";
      runsCard.append(runsTable);
      nodes.push(runsCard);

      if (detail) {
        nodes.push(renderRunDetailPanel(detail));
      }

      // 第四层：口径与技术字段（门禁完整度、请求数、报告/信号/R2 与版本统一下沉）。
      const caliber = techFold("口径与技术字段", "sp-caliber");
      const r2 = cov.r2 || {};
      caliber.body.append(
        el("p", "独立只读研究模块：四轨锁榜、真实五档盘口、可买性判定与 T+1 配对统计（不参与实盘交易，版本 v1.4）。"),
        el("p", `日级 ST（stock_st）：${gate.daily_st_complete ? "完整" : "缺失"} · 日级停复牌（suspend_d）：${gate.daily_suspend_complete ? "完整" : "缺失"} · 盘中临停共享源：${gate.intraday_halt_complete ? "完整" : (gate.intraday_halt_ignored ? "已忽略（仅核验日级 ST/停复牌）" : "缺失（STATUS_UNKNOWN，不产生正式 FILLABLE）")}`),
        el("p", `研究模块直接供应商请求数：${cov.direct_supplier_requests ?? 0}`),
        el("p", `已登记报告 ${f.reports_total ?? 0} / 锁榜 ${f.reports_locked ?? 0} · 明选信号 ${f.signals_total ?? 0} / 就绪 ${f.signals_ready ?? 0} · R2 触发 ${r2.triggered ?? 0} / 终态 ${r2.settled ?? 0}。`)
      );
      nodes.push(caliber.fold);
      screen.replaceChildren(...nodes);
    };

    spUI.reload = load;
    await load();
  };

  window.stockPenetrationReload = () => spUI.reload && spUI.reload();

  // === 个股交易规则追踪（参照 ETF交易规则追踪，母 ETF 使用 ETF 门限，个股只计可买且有独立门限版本的分钟退出） ===
  // 两个交易规则追踪页共用。先筛选再分页，保留完整数据供汇总和导出。
  window.ruleEventPage = function (events, ui, paint, head) {
    const pages = Math.max(1, Math.ceil(events.length / ui.eventSize));
    ui.eventPage = Math.min(ui.eventPage, pages);
    const page = ui.eventPage;
    const start = (page - 1) * ui.eventSize;
    const controls = el("div", undefined, "inline-pager-controls rule-event-pager");
    const size = el("select");
    size.setAttribute("aria-label", "逐笔明细每页条数");
    for (const count of [10, 20, 50]) {
      const option = el("option", count + " 条/页");
      option.value = String(count);
      size.append(option);
    }
    size.value = String(ui.eventSize);
    size.addEventListener("change", () => {
      ui.eventSize = Number(size.value);
      ui.eventPage = 1;
      paint();
    });
    function go(label, target) {
      const btn = el("button", label);
      btn.type = "button";
      btn.disabled = target < 1 || target > pages || target === page;
      btn.addEventListener("click", () => {
        ui.eventPage = target;
        paint();
      });
      return btn;
    }
    controls.append(size, go("首页", 1), go("上一页", page - 1),
      el("span", "第 " + page + " / " + pages + " 页"),
      go("下一页", page + 1), go("末页", pages));
    head.append(controls);
    return events.slice(start, start + ui.eventSize);
  };

  const srtUI = {
    start: "",
    end: "",
    mode: "ALL",
    series: "all_mean",
    cat: "ALL",
    rule: "",
    showZeroRules: true,
    eventPage: 1, eventSize: 20,
    reload: null,
  };
  const SRT_REGIMES = {
    BEAR_DEFENSE: "弱势防御",
    RANGE_ROTATION: "震荡轮动",
    BULL_OFFENSE: "强势进攻",
  };
  const SRT_TRACKS = [
    ["ETF", "母 ETF", "sp-line-etf", "sp-svg-etf"],
    ["TOP_WEIGHT", "第一权重股", "sp-line-tw", "sp-svg-tw"],
    ["PURE", "纯穿透评分榜", "sp-line-pure", "sp-svg-pure"],
    ["FUSED", "融合右侧榜", "sp-line-fused", "sp-svg-fused"],
  ];
  const SRT_BUCKETS = {
    LOW: "低涨幅 (<1%)",
    MID: "中涨幅 [1%,3%]",
    HIGH: "高涨幅 (>3%)",
    UNKNOWN: "涨跌未知",
  };
  const SRT_TOUCH = {
    TARGET: "先触达止盈",
    STOP: "先触达止损",
    BOTH: "同日双触",
    TIMEOUT: "持仓期满未触及",
    BREAKEVEN: "触保本平仓",
    STAGNANT: "滞涨退出",
    UNFILLABLE: "不可成交",
    R2_SWITCH: "R2 切换对照",
    EXITED_SIM: "模拟已退出",
    CENSORED_T3: "T+3 跌停截断",
    EXIT_PENDING_LIMIT_DOWN: "跌停待出",
    RELEASE_PRICE_UNKNOWN: "开板价未知",
    STOP_LOSS: "止损触发",
    TRAILING_STOP_T1: "一档移动止盈",
    TRAILING_STOP_T2: "二档移动止盈",
    LIMIT_UP_BREAK: "涨停炸板",
  };

  function srtSignedPct(x) {
    if (x === null || x === undefined || x === "") return "—";
    const n = Number(x);
    if (!Number.isFinite(n)) return "—";
    return (n > 0 ? "+" : "") + (n * 100).toFixed(2) + "%";
  }

  function srtSignedCny(x) {
    if (x === null || x === undefined || x === "") return "—";
    const n = Number(x);
    if (!Number.isFinite(n)) return "—";
    return (n > 0 ? "+" : "") + n.toFixed(2);
  }

  function srtTone(x) {
    const n = Number(x);
    if (!Number.isFinite(n) || n === 0) return "";
    return n > 0 ? "sp-up" : "sp-down";
  }

  function srtPill(text, kind = "") {
    return el("span", text, "sp-pill" + (kind ? " sp-pill-" + kind : ""));
  }
  // 主次同格：宽表收列后，主值 + 灰色短注（或涨跌色短注）堆叠，避免横向超 7 列。
  function srtStack(main, sub, mainTone = "", subTone = "") {
    const wrap = el("div", undefined, "sp-cell");
    wrap.append(el("span", main, "sp-primary" + (mainTone ? " " + mainTone : "")));
    if (sub !== null && sub !== undefined && sub !== "") wrap.append(el("span", sub, "sp-sub" + (subTone ? " " + subTone : "")));
    return wrap;
  }

  function srtSvg(tag, attrs = {}) {
    const node = document.createElementNS
      ? document.createElementNS("http://www.w3.org/2000/svg", tag)
      : document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (node.setAttribute) node.setAttribute(k, String(v));
    }
    return node;
  }

  function srtCsvDownload(name, columns, rows) {
    const cell = (v) => {
      const text = v === null || v === undefined ? "" : String(v);
      return /[",\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
    };
    const body = "\ufeff" + [columns.map((c) => cell(c[0])).join(","), ...rows.map((r) => columns.map((c) => cell(c[1](r))).join(","))].join("\n");
    if (typeof URL === "undefined" || !URL.createObjectURL) return;
    const url = URL.createObjectURL(new Blob([body], {type: "text/csv;charset=utf-8"}));
    const link = el("a");
    link.href = url;
    link.download = name;
    if (link.click) link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function srtThresholdBasis(thresholds) {
    if (!thresholds || !thresholds.regimes) return null;
    const wrap = el("div");
    const ver = "门限 v" + (thresholds.active_version ?? 0);
    const rev = thresholds.strategy_revision_id ? " · 策略 " + thresholds.strategy_revision_id : "";
    const used = thresholds.versions_used || [];
    const multi = used.length > 1 ? "（区间涉及门限 " + used.map((v) => "v" + v).join(" / ") + "，各笔按当时生效版本计算）" : "";
    wrap.append(el("p", "ETF 日线诊断门限 · " + ver + rev + multi, "muted sp-note"));
    const fmt = (arr, sign = "") => arr ? (sign + (Number(arr[1]) * 100).toFixed(2) + "%–" + (Number(arr[2]) * 100).toFixed(2) + "%（" + arr[0] + "×ATR）") : "—";
    const rows = ["BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE"]
      .filter((k) => thresholds.regimes[k])
      .map((k) => {
        const r = thresholds.regimes[k];
        return [
          SRT_REGIMES[k] || k,
          fmt(r.stop, "−"),
          fmt(r.arm, "+"),
          fmt(r.target, "+"),
          fmt(r.drawdown, "−"),
          `${r.stagnant_days} 日 <+${(Number(r.stagnant_return) * 100).toFixed(1)}%`,
          `${r.max_days} 日`,
        ];
      });
    wrap.append(makeTable(["大盘档位", "硬止损", "保本触发", "目标减半", "峰值回撤", "滞涨退出", "最大持有"], rows, "暂无门限配置"));
    return wrap;
  }

  function srtChartSection(data, reloadFn) {
    const box = el("section", undefined, "card sp-section");
    const head = el("div", undefined, "sp-detail-head");
    head.append(el("h2", "四轨日均收益累加（非账户净值）"));
    const tabs = el("div", undefined, "sp-controls");
    for (const [k, lbl] of [["all_mean", "全部主样本 T+1"], ["eval_mean", "门限模拟净收益"], ["fillable_mean", "仅 FILLABLE"]]) {
      const b = el("button", lbl, srtUI.series === k ? "primary" : "");
      b.type = "button";
      b.setAttribute("aria-pressed", String(srtUI.series === k));
      b.addEventListener("click", () => {
        srtUI.series = k;
        reloadFn();
      });
      tabs.append(b);
    }
    head.append(tabs);
    box.append(head);

    const tracks = data.tracks || {};
    const days = [...new Set(SRT_TRACKS.flatMap(([k]) => ((tracks[k] || {}).daily || []).map((d) => d.trade_date)))].sort();
    if (!days.length) {
      box.append(el("p", "所选区间暂无带 T+1 日线的个股穿透主样本。", "empty"));
      return box;
    }

    const field = srtUI.series;
    const series = SRT_TRACKS.map(([key, label, swatchCls, lineCls]) => {
      const byDay = Object.fromEntries((((tracks[key] || {}).daily) || []).map((d) => [d.trade_date, d]));
      let total = 0;
      const points = days.map((day) => {
        const val = byDay[day] ? byDay[day][field] : null;
        if (val !== null && val !== undefined) {
          total += Number(val);
          return {day, total, daily: val};
        }
        return null;
      });
      return {key, label, swatchCls, lineCls, points};
    });

    const width = 720, height = 220, pad = {l: 54, r: 16, t: 14, b: 28};
    const vals = series.flatMap((s) => s.points.filter(Boolean).map((p) => p.total)).concat([0]);
    let lo = Math.min(...vals), hi = Math.max(...vals);
    if (hi - lo < 0.01) { hi += 0.005; lo -= 0.005; }
    const x = (i) => pad.l + (days.length === 1 ? (width - pad.l - pad.r) / 2 : i * (width - pad.l - pad.r) / (days.length - 1));
    const y = (v) => pad.t + (hi - v) / (hi - lo) * (height - pad.t - pad.b);

    const legend = el("div", undefined, "sp-chart-legend");
    for (const s of series) {
      const last = s.points.filter(Boolean).at(-1);
      const item = el("span", undefined, "sp-chart-legend-item");
      item.append(
        el("i", undefined, "sp-swatch " + s.swatchCls),
        el("span", s.label),
        el("b", last ? srtSignedPct(last.total) : "—", srtTone(last && last.total))
      );
      legend.append(item);
    }

    const svg = srtSvg("svg", {viewBox: `0 0 ${width} ${height}`, role: "img", class: "validation-chart", "aria-label": "个股穿透四轨日均收益累加"});
    for (const tick of (lo < 0 && hi > 0 ? [lo, 0, hi] : [lo, (lo + hi) / 2, hi])) {
      svg.append(srtSvg("line", {x1: pad.l, x2: width - pad.r, y1: y(tick), y2: y(tick), stroke: tick === 0 ? "#94a3b8" : "#e2e8f0", "stroke-width": tick === 0 ? 1.2 : 1}));
      const tNode = srtSvg("text", {x: pad.l - 6, y: y(tick) + 4, "text-anchor": "end", fill: "#64748b", "font-size": 10});
      tNode.textContent = srtSignedPct(tick);
      svg.append(tNode);
    }
    const step = Math.max(1, Math.ceil(days.length / 8));
    days.forEach((day, i) => {
      if (i % step === 0 || i === days.length - 1) {
        const tNode = srtSvg("text", {x: x(i), y: height - 8, "text-anchor": "middle", fill: "#64748b", "font-size": 10});
        tNode.textContent = day.slice(5);
        svg.append(tNode);
      }
    });
    for (const s of series) {
      let segment = [];
      [...s.points,null].forEach((p,i)=>{
        if (p) segment.push(`${x(i)},${y(p.total)}`);
        else {
          if (segment.length>1) svg.append(srtSvg("polyline",{points:segment.join(" "),fill:"none","stroke-width":2,class:s.lineCls}));
          if (segment.length===1) svg.append(srtSvg("circle",{cx:x(i-1),cy:y(s.points[i-1].total),r:2,class:s.lineCls}));
          segment=[];
        }
      });
    }
    const wrap = el("div", undefined, "sp-chart-wrap");
    wrap.append(legend, svg);
    box.append(wrap);
    return box;
  }

  function srtVerdictPill(rule, triggers, decided, verdict) {
    if (!triggers) return srtPill("区间未触发");
    if (!decided) return srtPill("待行情验证");
    if (verdict === "AVOIDED_RISK") return srtPill(rule.mechanism === "EXIT_HOLD" || rule.mechanism === "DYNAMIC_EXIT" ? "净保住利润" : "净规避风险", "ok");
    if (verdict === "MISSED_PROFIT") return srtPill(rule.mechanism === "EXIT_HOLD" || rule.mechanism === "DYNAMIC_EXIT" ? "净扩大回撤" : "净丢失利润", "danger");
    return srtPill("影响持平", "info");
  }

  function srtImpactsCard(data) {
    const imp = data.impacts || {};
    const t = imp.totals || {};
    // 整块默认收起；summary 带净贡献短签，展开后才是口径折叠 / 4 指标 / 分类卡 / 规则表 / 逐笔表。
    const fold = el("details", undefined, "tech-fold sp-restriction-fold");
    fold.dataset.testid = "srt-restriction-fold";
    const summary = el("summary", "交易限制规则影响：规避风险 vs 丢失利润");
    summary.append(el("b", srtSignedCny(t.total_net_impact_cny) + " 元", srtTone(t.total_net_impact_cny)));
    const box = el("div", undefined, "fold-body sp-restriction-body");
    fold.append(summary, box);

    // 长说明、门限版本与底座表统一下沉到嵌套口径折叠。
    const caliber = techFold("口径与技术字段", "srt-impacts-caliber");
    caliber.body.append(
      el("p", "覆盖母基信号与上游门禁、范围/状态/流动性、盘中禁追高与报价时效、五档盘口与 R2 回退、动态退出与跌停受阻五大类 18 项规则。母 ETF 日线估算仅作对照。个股门限按入场版本结算，未成交、未退出和旧版缺少证据的样本留空。正值表示少亏或保利，负值表示少赚或扩大回撤。", "muted")
    );
    const basis = srtThresholdBasis(data.thresholds);
    if (basis) caliber.body.append(basis);
    box.append(caliber.fold);

    const kpiGrid = el("div", undefined, "kpi-strip sp-kpi-strip");
    kpiGrid.dataset.testid = "srt-impacts-kpis";
    const posRate = t.decided ? fmtPct(t.positive_count / t.decided) : "—";
    for (const [label, value, sub, cls] of [
      ["启用限制规则", `${t.active_rules ?? 0} / ${t.catalog_rules ?? 18} 项触发`, `共触发 ${t.triggers ?? 0} 次 · 去重 ${t.unique_triggers ?? 0} 次（已判定 ${t.decided ?? 0} 次）`, ""],
      ["正向生效（避险/保利）", `${t.positive_count ?? 0} 次`, `占已判定 ${posRate}`, ""],
      ["负向代价（少赚/回撤）", `${t.negative_count ?? 0} 次`, `中性/不可成交 ${t.neutral_count ?? 0} · 待行情 ${t.pending_count ?? 0}`, (t.negative_count ?? 0) > 0 ? "abnormal" : ""],
      ["去重估算净贡献（元）", srtSignedCny(t.total_net_impact_cny), `入场 ${srtSignedCny(t.entry_net_impact_cny)} · R2 ${srtSignedCny(t.r2_net_impact_cny)} · 动态退出 ${srtSignedCny(t.dynamic_exit_net_impact_cny)} · 跌停受阻 ${srtSignedCny(t.exit_hold_net_impact_cny)}`, srtTone(t.total_net_impact_cny)],
    ]) {
      const c = el("section", undefined, "card");
      c.append(el("span", label, "muted"), el("strong", value, "metric" + (cls ? " " + cls : "")), el("small", sub, "muted"));
      kpiGrid.append(c);
    }
    box.append(kpiGrid);

    const bodyWrap = el("div");
    const rules = imp.rules || [];
    const ruleMap = Object.fromEntries(rules.map((r) => [r.rule_id, r]));

    const paint = () => {
      const catGrid = el("div", undefined, "sp-cat-grid");
      for (const cat of imp.categories || []) {
        const cardEl = el("div", undefined, "sp-cat-card" + (srtUI.cat === cat.id ? " sp-cat-active" : ""));
        cardEl.setAttribute("role", "button");
        cardEl.setAttribute("tabindex", "0");
        cardEl.setAttribute("aria-pressed", String(srtUI.cat === cat.id));
        const toggle = () => {
          srtUI.cat = srtUI.cat === cat.id ? "ALL" : cat.id;
          srtUI.rule = "";
          srtUI.eventPage = 1;
          paint();
        };
        cardEl.addEventListener("click", toggle);
        const head = el("div", undefined, "sp-cat-head");
        head.append(el("strong", cat.label), srtVerdictPill({mechanism: "ENTRY_BLOCK"}, cat.triggers, cat.decided, cat.verdict));
        cardEl.append(
          head,
          el("strong", `${srtSignedCny(cat.net_impact_cny)} 元`, "sp-cat-val " + srtTone(cat.net_impact_cny)),
          el("small", `${cat.active_rules}/${cat.catalog_rules} 项触发 · 正 ${cat.positive_count} / 负 ${cat.negative_count}`, "muted"),
          el("small", "研究模式（尚未接入实盘发单）", "muted")
        );
        catGrid.append(cardEl);
      }

      const bar = el("div", undefined, "sp-controls sp-section");
      for (const [id, label] of [["ALL", "全部"], ...(imp.categories || []).map((c) => [c.id, c.label])]) {
        const btn = el("button", label, srtUI.cat === id ? "primary" : "");
        btn.type = "button";
        btn.addEventListener("click", () => {
          srtUI.cat = id;
          srtUI.rule = "";
          srtUI.eventPage = 1;
          paint();
        });
        bar.append(btn);
      }
      const zeroBtn = el("button", srtUI.showZeroRules ? "隐藏未触发规则" : `显示全部 ${t.catalog_rules ?? 18} 项规则`);
      zeroBtn.type = "button";
      zeroBtn.addEventListener("click", () => {
        srtUI.showZeroRules = !srtUI.showZeroRules;
        paint();
      });
      bar.append(zeroBtn);
      if (srtUI.rule) {
        const clearBtn = el("button", "查看全部明细");
        clearBtn.type = "button";
        clearBtn.addEventListener("click", () => {
          srtUI.rule = "";
          srtUI.eventPage = 1;
          paint();
        });
        bar.append(clearBtn);
      }

      const visibleRules = rules.filter((r) => (srtUI.cat === "ALL" || r.category === srtUI.cat) && (srtUI.showZeroRules || r.triggers > 0));
      const ruleRows = visibleRules.map((r) => {
        const sel = srtUI.rule === r.rule_id;
        const nameBox = el("div", undefined, "sp-cell");
        const top = el("div", undefined, "sp-controls");
        top.append(el("strong", r.name), srtPill(r.live_status_label || "尚未接入", "warn"));
        nameBox.append(top, el("span", `${r.category_label} · ${r.condition}`, "sp-sub"));
        const btn = r.triggers > 0 ? (() => {
          const b = el("button", sel ? "收起" : `查看 (${r.triggers})`);
          b.type = "button";
          b.addEventListener("click", () => {
            srtUI.rule = sel ? "" : r.rule_id;
            srtUI.eventPage = 1;
            paint();
          });
          return b;
        })() : "—";
        const netNode = el("span", srtSignedCny(r.net_impact_cny) + (r.diagnostic ? "（诊断）" : ""), srtTone(r.net_impact_cny));
        // 7 列：分类并入规则名格，T+1 与评估期均值同格，正负与已判定同格。
        return [
          nameBox,
          r.triggers ? `${r.triggers} 次（${r.unique_targets}）` : "0 次",
          srtStack(`正 ${r.positive_count} / 负 ${r.negative_count}`, `已判定 ${r.decided}`),
          srtStack(srtSignedPct(r.mean_t1_return), `评估 ${srtSignedPct(r.mean_eval_return)}`, srtTone(r.mean_t1_return), srtTone(r.mean_eval_return)),
          netNode,
          srtVerdictPill(r, r.triggers, r.decided, r.verdict),
          btn,
        ];
      });

      const activeRule = srtUI.rule ? ruleMap[srtUI.rule] : null;
      const filteredEvents = (imp.events || []).filter((e) =>
        activeRule ? e.rule_id === activeRule.rule_id : (srtUI.cat === "ALL" || e.category === srtUI.cat)
      );
      const detailHead = el("div", undefined, "sp-detail-head sp-section");
      detailHead.append(el("h3", activeRule ? `逐笔明细 · ${activeRule.name}（${filteredEvents.length} 条）` : `逐笔限制触发与事后表现明细（${filteredEvents.length} 条）`));
      const shownEvents = window.ruleEventPage(filteredEvents, srtUI, paint, detailHead);
      const eventRows = shownEvents.map((e) => {
        const rule = ruleMap[e.rule_id];
        // 单笔影响与结论同格：数值 + 去重短注 + 结论印章；风控负向独立梅紫。
        const impactCell = el("div", undefined, "sp-cell");
        impactCell.append(el("span", srtSignedCny(e.rule_impact_cny), "sp-primary " + srtTone(e.rule_impact_cny)));
        if (!e.dedup_primary) impactCell.append(el("span", "同日重复·未累加", "sp-sub"));
        impactCell.append(e.verdict === "AVOIDED_RISK" ? srtPill("避险/保利", "ok")
          : e.verdict === "MISSED_PROFIT" ? srtPill("少赚/回撤", "danger")
          : e.verdict === "NEUTRAL" ? srtPill("持平/不可成交", "info")
          : srtPill("待行情"));
        // 7 列：档位/环节并入触发详情，参考价并入 T+1，影响与结论同格。
        return [
          srtStack(e.trade_date, e.slot || ""),
          srtStack((rule && rule.name) || e.rule_id, rule ? rule.category_label : ""),
          srtStack(e.symbol, `母基 ${e.etf}`),
          srtStack(e.detail, `${SRT_REGIMES[e.regime] || e.regime || "—"} · ${e.stage}`),
          srtStack(srtSignedPct(e.t1_return), `参考 ${fmtNum(e.ref_price, 3)}`, srtTone(e.t1_return)),
          srtStack(srtSignedPct(e.eval_return), SRT_TOUCH[e.touch_first] || e.touch_first || "", srtTone(e.eval_return)),
          impactCell,
        ];
      });

      const ruleTable = makeTable(["限制规则与触发条件", "触发（去重）", "正向 vs 负向", "T+1 / 评估期均值", "去重估算净贡献（元）", "评估结论", "明细"], ruleRows, "当前筛选条件下没有限制规则");
      ruleTable.dataset.testid = "srt-rule-table";
      const eventTable = makeTable(["日期 / 轮次", "限制规则", "标的 / 母基", "触发详情 / 档位", "T+1 / 参考价", "评估涨跌 / 触线", "单笔影响 / 结论"], eventRows, "当前筛选条件下暂无触发记录");
      eventTable.dataset.testid = "srt-event-table";
      bodyWrap.replaceChildren(
        el("h3", "各风控机制独立收益（点击卡片筛选，再次点击恢复全部）"),
        catGrid,
        bar,
        ruleTable,
        detailHead,
        eventTable
      );
    };
    paint();
    box.append(bodyWrap);
    return fold;
  }

  window.renderStockRuleTracking = async function ({screen, api, apiRoot, isCurrent}) {
    const load = async () => {
      const qs = new URLSearchParams();
      if (srtUI.start) qs.set("start", srtUI.start);
      if (srtUI.end) qs.set("end", srtUI.end);
      if (srtUI.mode) qs.set("mode", srtUI.mode);
      const suffix = qs.toString() ? "?" + qs.toString() : "";
      const data = await api(apiRoot + "/stock-penetration/rule-tracking" + suffix);
      if (!isCurrent()) return;

      const doExport = async (kind) => {
        const exp = await api(apiRoot + "/stock-penetration/rule-tracking/export" + suffix);
        const tag = `${exp.range.start}_${exp.range.end}.csv`;
        if (kind === "rounds") {
          return srtCsvDownload("个股穿透轮次对照_" + tag, [
            ["交易日", (r) => r.trade_date], ["轮次", (r) => r.slot], ["报告编号", (r) => r.report_id],
            ["母ETF", (r) => r.etf], ["模式", (r) => r.mode], ["状态", (r) => r.status],
            ["第一权重股", (r) => r.top_weight], ["纯穿透首选", (r) => r.pure], ["融合榜首选", (r) => r.fused],
          ], exp.rounds || []);
        }
        srtCsvDownload("个股穿透四轨明细_" + tag, [
          ["交易日", (r) => r.trade_date], ["轮次", (r) => r.slot], ["母ETF", (r) => r.etf],
          ["轨道", (r) => r.track], ["标的", (r) => r.symbol], ["板别", (r) => r.board_type],
          ["参考价", (r) => r.ref_price], ["可买FILLABLE", (r) => r.fillable ? "是" : "否"],
          ["T+1涨跌", (r) => r.t1_return], ["门限模拟净收益", (r) => r.eval_return],
          ["触线结果", (r) => r.touch_first], ["门限版本", (r) => r.parameters_version],
        ], exp.picks || []);
      };

      const startIn = el("input");
      startIn.type = "date";
      startIn.name = "srt_start";
      startIn.value = (data.range && data.range.start) || srtUI.start;
      const endIn = el("input");
      endIn.type = "date";
      endIn.name = "srt_end";
      endIn.value = (data.range && data.range.end) || srtUI.end;
      const modeSel = el("select");
      modeSel.name = "srt_mode";
      for (const [val, lbl] of [["ALL", "全部（前向优先）"], ["FORWARD", "仅前向 FORWARD"], ["REPLAY", "仅回放 REPLAY"]]) {
        const opt = el("option", lbl);
        opt.value = val;
        if (val === srtUI.mode) opt.selected = true;
        modeSel.append(opt);
      }
      const queryBtn = el("button", "查询", "primary");
      queryBtn.type = "button";
      queryBtn.addEventListener("click", () => {
        srtUI.start = startIn.value;
        srtUI.end = endIn.value;
        srtUI.mode = modeSel.value;
        srtUI.eventPage = 1;
        load();
      });
      const expPicksBtn = el("button", "导出四轨明细");
      expPicksBtn.type = "button";
      expPicksBtn.addEventListener("click", () => doExport("picks"));
      const expRoundsBtn = el("button", "导出轮次对照");
      expRoundsBtn.type = "button";
      expRoundsBtn.addEventListener("click", () => doExport("rounds"));
      const expImpBtn = el("button", "导出限制影响");
      expImpBtn.type = "button";
      expImpBtn.addEventListener("click", () => {
        const tag = `${data.range.start}_${data.range.end}.csv`;
        srtCsvDownload("个股穿透限制影响_" + tag, [
          ["交易日", (r) => r.trade_date], ["轮次", (r) => r.slot], ["规则ID", (r) => r.rule_id],
          ["母ETF", (r) => r.etf], ["标的", (r) => r.symbol], ["档位", (r) => r.regime],
          ["环节", (r) => r.stage], ["原因", (r) => r.reason], ["详情", (r) => r.detail],
          ["参考价", (r) => r.ref_price], ["T+1涨跌", (r) => r.t1_return],
          ["门限模拟涨跌", (r) => r.eval_return], ["单笔影响(元)", (r) => r.rule_impact_cny],
          ["同日去重主项", (r) => r.dedup_primary ? "是" : "否"],
        ], (data.impacts && data.impacts.events) || []);
      });

      const controls = el("div", undefined, "actions sp-controls");
      controls.append(startIn, endIn, modeSel, queryBtn, expPicksBtn, expRoundsBtn, expImpBtn);

      const ag = data.agreement || {};
      const imp = data.impacts || {};
      const t = imp.totals || {};
      const tr = data.tracks || {};
      const pureAll = (tr.PURE || {}).all || {};
      const fusedAll = (tr.FUSED || {}).all || {};

      // 第一层：页头一行结论（≤30 字）+ 短状态徽标；长说明下沉到「口径与技术字段」。
      const head = el("div", undefined, "head sp-head");
      const copy = el("div");
      const concl = el("p", undefined, "page-conclusion");
      const conclText = el("span", data.status === "NOT_ENABLED" ? "研究模块未启用"
        : `两榜同股 ${ag.pure_fused_same ?? 0}/${ag.pure_fused_pairs ?? 0} · 净贡献 ${srtSignedCny(t.total_net_impact_cny)}`);
      conclText.dataset.testid = "srt-conclusion";
      const badge = el("span", data.status === "NOT_ENABLED" ? "未启用" : "就绪",
        "status-badge" + (data.status === "NOT_ENABLED" ? " badge-pending" : ""));
      badge.dataset.testid = "srt-badge";
      concl.append(conclText, badge);
      copy.append(el("p", "规则追踪 · 个股四轨", "eyebrow"), el("h1", "个股交易规则追踪"), concl);
      head.append(copy, controls);

      if (data.status === "NOT_ENABLED") {
        const notice = el("section", undefined, "card");
        notice.append(el("h2", "模块未启用（NOT_ENABLED）"), el("p", "数据库迁移 0031 尚未应用。", "muted"));
        screen.replaceChildren(head, notice);
        return;
      }

      // 第二层：≤4 个 KPI 细线分栏；风控净贡献置顶，负向代价独立成色。
      const kpiGrid = el("div", undefined, "kpi-strip sp-kpi-strip");
      kpiGrid.dataset.testid = "srt-kpis";
      for (const [label, value, sub, tone] of [
        ["融合右侧榜先止盈率", fusedAll.target_first == null ? "—" : fmtPct(fusedAll.target_first), `主样本 ${fusedAll.samples ?? 0} · 已判定 ${fusedAll.decided ?? 0} · T+1 均值 ${srtSignedPct(fusedAll.mean_t1_close)}`, ""],
        ["纯穿透评分榜先止盈率", pureAll.target_first == null ? "—" : fmtPct(pureAll.target_first), `主样本 ${pureAll.samples ?? 0} · 已判定 ${pureAll.decided ?? 0} · T+1 均值 ${srtSignedPct(pureAll.mean_t1_close)}`, ""],
        ["纯榜与融合榜同股率", `${ag.pure_fused_same ?? 0} / ${ag.pure_fused_pairs ?? 0}`, `纯榜=融合 ${ag.pure_fused_same ?? 0} · 权重=融合 ${ag.top_weight_fused_same ?? 0} · 已锁榜 ${ag.ranked_runs ?? 0}`, ""],
        ["去重估算净贡献（元）", srtSignedCny(t.total_net_impact_cny), `入场 ${srtSignedCny(t.entry_net_impact_cny)} · R2 ${srtSignedCny(t.r2_net_impact_cny)} · 动态退出 ${srtSignedCny(t.dynamic_exit_net_impact_cny)} · 跌停受阻 ${srtSignedCny(t.exit_hold_net_impact_cny)}`, srtTone(t.total_net_impact_cny)],
      ]) {
        const c = el("section", undefined, "card");
        c.append(el("span", label, "muted"), el("strong", value, "metric" + (tone ? " " + tone : "")), el("small", sub, "muted"));
        kpiGrid.append(c);
      }

      // 第三层：四轨区别表（3 列保留）、收益曲线、轨道对比（≤7 列）。
      const diffCard = el("section", undefined, "card sp-section");
      const diffTable = makeTable(["轨道", "选股规则", "数据与成本口径"], [
        ["母 ETF（ETF）", "父报告入选并准入的母 ETF 基准", "沿用模拟账户执行规则与 TickFlow 日线"],
        ["第一权重股（TOP_WEIGHT）", "跟踪指数前 15 成分股中权重最大且合格者", "个股板块规则与双边 30bp 成本"],
        ["纯穿透评分榜（PURE）", "不含 T-1 RIGHT 先验的盘中动量/成交额/弹性综合分第 1 名", "个股板块规则与双边 30bp 成本"],
        ["融合右侧榜（FUSED）", "融合 T-1 09:25 截点 RIGHT 先验的综合分第 1 名", "个股板块规则与双边 30bp 成本"],
      ], "—");
      diffTable.dataset.testid = "srt-diff-table";
      diffCard.append(el("h2", "四轨选股规则的区别"), diffTable);

      const trackRows = SRT_TRACKS.map(([key, label]) => {
        const a = (tr[key] || {}).all || {};
        const f = (tr[key] || {}).fillable || {};
        return [
          label,
          srtStack(`${a.samples ?? 0} / ${f.samples ?? 0}`, `已判定 ${a.decided ?? 0}`),
          a.target_first == null ? "—" : fmtPct(a.target_first),
          a.stop_first == null ? "—" : fmtPct(a.stop_first),
          srtStack(a.t1_up == null ? "—" : fmtPct(a.t1_up), srtSignedPct(a.mean_t1_close), "", srtTone(a.mean_t1_close)),
          srtStack(srtSignedPct(a.mean_eval_return), "有效 "+(a.eval_count??0)+" 笔", srtTone(a.mean_eval_return)),
          srtStack(srtSignedPct(a.mean_3d_max), srtSignedPct(a.mean_3d_min), srtTone(a.mean_3d_max), srtTone(a.mean_3d_min)),
        ];
      });
      const trackCard = el("section", undefined, "card sp-section");
      const trackTable = makeTable(["轨道", "样本 / FILLABLE", "三日先达 +2.2%", "三日先达 −2.0%", "T+1 收涨 / 均值", "门限模拟均值", "3日最高 / 最低"], trackRows, "暂无四轨数据");
      trackTable.dataset.testid = "srt-track-table";
      trackCard.append(el("h2", "按选股轨道对比（全部主样本 / FILLABLE）"), trackTable);

      const bktData = data.by_bucket || {};
      const bktRows = Object.keys(SRT_BUCKETS).filter((k) => bktData[k]).map((k) => {
        const b = bktData[k];
        return [
          SRT_BUCKETS[k], b.samples ?? 0, b.decided ?? 0,
          b.target_first == null ? "—" : fmtPct(b.target_first),
          b.stop_first == null ? "—" : fmtPct(b.stop_first),
          b.t1_up == null ? "—" : fmtPct(b.t1_up),
          el("span", srtSignedPct(b.mean_t1_close), srtTone(b.mean_t1_close)),
        ];
      });
      if (bktRows.length) {
        const bktTable = makeTable(["涨幅分桶", "样本", "已判定", "三日先达 +2.2%", "三日先达 −2.0%", "T+1 收涨率", "T+1 均值"], bktRows, "暂无分桶数据");
        bktTable.dataset.testid = "srt-bucket-table";
        trackCard.append(el("h3", "按当日涨幅分桶（合格前 15 候选）"), bktTable);
      }

      // 第四层：口径与技术字段（长说明、成本口径、查询区间统一下沉）。
      const caliber = techFold("口径与技术字段", "srt-caliber");
      caliber.body.append(
        el("p", "参照「ETF交易规则追踪」口径，母 ETF 使用 ETF 门限，个股只计可买且有独立门限版本的分钟退出，跟踪个股穿透四轨选股对比与 18 项交易限制规则盈亏影响（费率按入场记录）。"),
        el("p", "累计值为每日平均收益率之和，用于比较四条选股轨道的相对表现；个股口径计双边 30bp 交易成本。"),
        el("p", `查询区间 ${(data.range && data.range.start) || "—"} ~ ${(data.range && data.range.end) || "—"} · 模式 ${srtUI.mode}。`, "muted")
      );

      screen.replaceChildren(head, kpiGrid, diffCard, srtChartSection(data, load), trackCard, srtImpactsCard(data), caliber.fold);
    };

    srtUI.reload = load;
    await load();
  };

  window.stockRuleTrackingReload = () => srtUI.reload && srtUI.reload();
})();
