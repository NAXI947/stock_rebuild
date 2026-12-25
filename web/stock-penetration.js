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

  function gateBanner(cov) {
    const box = el("section", undefined, "card sp-gate-card");
    const gate = cov.status_source_gate || {};
    const ok = Boolean(gate.gate_passed);
    box.classList.add(ok ? "sp-gate-ok" : "sp-gate-warn");
    box.append(
      el("h2", ok ? "状态源放行门：已通过" : "状态源放行门：未通过（诊断模式）"),
      el(
        "p",
        `日级 ST（stock_st）：${gate.daily_st_complete ? "完整" : "缺失"} · ` +
        `日级停复牌（suspend_d）：${gate.daily_suspend_complete ? "完整" : "缺失"} · ` +
        `盘中临停共享源：${gate.intraday_halt_complete ? "完整" : (gate.intraday_halt_ignored ? "已忽略（仅核验日级 ST/停复牌）" : "缺失（STATUS_UNKNOWN，不产生正式 FILLABLE）")}`,
        "muted"
      ),
      el("p", `研究模块直接供应商请求数：${cov.direct_supplier_requests ?? 0}`, "muted sp-small")
    );
    return box;
  }

  function funnelSection(cov) {
    const f = cov.funnel || {};
    const grid = el("div", undefined, "grid sp-kpi-grid");
    const items = [
      ["已登记报告 / 锁榜", `${f.reports_total ?? 0} / ${f.reports_locked ?? 0}`],
      ["明选信号 / 就绪", `${f.signals_total ?? 0} / ${f.signals_ready ?? 0}`],
      ["去重主样本（run）", String(f.runs_primary ?? 0)],
      ["已锁榜 / 诊断", `${f.runs_ranked ?? 0} / ${f.runs_diagnostic_only ?? 0}`],
      ["隔离 / 未就绪", `${f.runs_isolated ?? 0} / ${f.runs_not_ready ?? 0}`],
      ["R2 触发 / 终态", `${(cov.r2 || {}).triggered ?? 0} / ${(cov.r2 || {}).settled ?? 0}`],
    ];
    for (const [label, value] of items) {
      const c = el("section", undefined, "card");
      c.append(el("span", label, "muted"), el("strong", value, "metric"));
      grid.append(c);
    }
    return grid;
  }

  function metricsSection(met) {
    const wrap = el("section", undefined, "card sp-section");
    wrap.append(el("h2", "四轨统计与分版本对比"));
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
        : net.count > 0 ? fmtPct(net.mean) : "暂无样本";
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

    const revs = met.by_account_revision || [];
    if (revs.length) {
      wrap.append(el("h3", "按账户修订分区的红灯归因（禁止跨版本混算）"));
      const revRows = [];
      for (const item of revs) {
        const g = item.groups || {};
        for (const grp of Object.keys(g)) {
          const info = g[grp];
          revRows.push([
            item.account_revision,
            grp,
            info.run_count ?? 0,
            info.net_close_summary && info.net_close_summary.count > 0 ? fmtPct(info.net_close_summary.mean) : "—",
            info.ref_close_summary && info.ref_close_summary.count > 0 ? fmtPct(info.ref_close_summary.mean) : "—",
          ]);
        }
      }
      wrap.append(makeTable(["账户修订", "门限分组", "Run 数", "净收盘均值", "参考收盘均值"], revRows, "暂无门限记录"));
    }
    return wrap;
  }

  function renderRunDetailPanel(detail) {
    const box = el("section", undefined, "card sp-detail-card");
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
    box.append(
      el(
        "p",
        `状态：${stageLabel(detail.status)} · 账户修订：${detail.account_revision} · 指数：${detail.index_code || "—"}（权重日 ${detail.weight_as_of || "—"}）`,
        "muted"
      ),
      el(
        "p",
        `截点：${cl.cutoff || "—"} · 首见：${cl.first_seen_at || "—"} · 锁榜：${cl.ranked_at || "—"} · 截止：${cl.deadline_at || "—"}`,
        "muted sp-small"
      )
    );

    const pickRows = (detail.picks || []).map((p) => [
      p.track, p.symbol || "—", p.r2_symbol || "—", p.entry_id ?? "—", p.empty_reason || "—",
    ]);
    box.append(el("h3", "四轨锁榜"), makeTable(["轨道", "首选代码", "R2 备选", "Entry ID", "空位原因"], pickRows, "无锁榜结果"));

    const candRows = (detail.candidates || []).map((c) => [
      c.weight_rank,
      c.stock_code,
      c.board_type || "—",
      fmtPct(c.weight),
      c.eligible ? "合格" : (c.primary_filter_reason || "过滤"),
      c.pure_rank ?? "—",
      c.fused_rank ?? "—",
      fmtNum(c.e_score, 2),
      fmtNum(c.f_score, 2),
      Object.entries(c.memberships || {}).map(([s, m]) => `${s}:${m}`).join(" "),
    ]);
    box.append(
      el("h3", "原始前 15 成分与评分明细"),
      makeTable(["权重名次", "代码", "板别", "权重", "资格/主因", "纯榜", "融合", "E 分", "F 分", "板块标签"], candRows, "无候选记录")
    );

    const entryRows = (detail.entries || []).map((e) => [
      e.window_id, e.symbol, e.asset_type, stageLabel(e.status), e.reason,
      e.ask1 ?? "—", e.ask_qty ?? "—", e.entry_price ?? "—",
      e.slippage_bps == null ? "—" : fmtNum(e.slippage_bps, 2) + " bp",
      e.sampling_ms == null ? "—" : e.sampling_ms + " ms",
    ]);
    box.append(
      el("h3", "锁榜后真实五档与可买性判定"),
      makeTable(["窗口", "标的", "类型", "状态", "主码", "卖一", "卖一量(股/份)", "入场价", "滑点", "采样耗时"], entryRows, "暂无采样记录（REPLAY 或未采样）")
    );

    const gateRows = (detail.gates || []).map((g) => [
      g.layer, g.scope_key, g.account_revision, g.stage_status, g.reason_group, g.raw_code || "—", g.regime || "—", g.sys_risk || "—",
    ]);
    box.append(el("h3", "四层门限归因"), makeTable(["层级", "作用域", "账户修订", "状态", "分组", "原始码", "档位", "系统风控"], gateRows, "无门限证据"));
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

      const head = el("div", undefined, "head");
      const copy = el("div");
      copy.append(
        el("h1", "个股穿透验证（v1.4）"),
        el("p", "独立只读研究模块：四轨锁榜、真实五档盘口、可买性判定与 T+1 配对统计（不参与实盘交易）")
      );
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

      nodes.push(gateBanner(cov), funnelSection(cov), metricsSection(met));

      const runsCard = el("section", undefined, "card sp-section");
      runsCard.append(el("h2", "主榜运行列表（按报告 × 母 ETF 去重）"));
      const runRows = (runs.items || []).map((r) => {
        const btn = el("button", "查看详情");
        btn.type = "button";
        btn.addEventListener("click", () => {
          spUI.selectedRunId = r.id;
          load();
        });
        const p = r.picks || {};
        return [
          r.id,
          `${r.trade_date} ${r.slot}`,
          r.etf,
          r.mode,
          r.account_revision,
          stageLabel(r.status),
          `${r.eligible_count}/${r.expected_count}`,
          (p.TOP_WEIGHT && p.TOP_WEIGHT.symbol) || "—",
          (p.PURE && p.PURE.symbol) || "—",
          (p.FUSED && p.FUSED.symbol) || "—",
          btn,
        ];
      });
      runsCard.append(
        makeTable(
          ["Run", "日期/轮次", "母 ETF", "模式", "账户修订", "状态", "合格/前15", "TOP_WEIGHT", "PURE", "FUSED", "操作"],
          runRows,
          "当前筛选条件下暂无穿透研究记录"
        )
      );
      nodes.push(runsCard);

      if (detail) {
        nodes.push(renderRunDetailPanel(detail));
      }
      screen.replaceChildren(...nodes);
    };

    spUI.reload = load;
    await load();
  };

  window.stockPenetrationReload = () => spUI.reload && spUI.reload();
})();
