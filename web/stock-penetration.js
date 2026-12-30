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

  // 两个页面只消费已落库的帧。翻页、切榜、展开和导出都在本地完成。
  const dualUI = [
    {track:"PURE", eventPage:1, eventSize:10, snapshot:null},
    {track:"ALL", eventPage:1, eventSize:10},
  ];
  const dualLabels = {
    BULL_OFFENSE:"牛市 · 进攻", RANGE_ROTATION:"震荡 · 轮动", BEAR_DEFENSE:"熊市 · 防御",
    off:"已关闭", observe:"只采集", paper:"模拟中", drain:"只平仓", unavailable:"等待迁移",
    WAIT_SECOND:"待第二帧", WAIT_DEPTH:"候补待补档", LOW_E:"未达 E 门槛", NOT_RISING:"个股未上涨",
    QUOTE_STALE:"报价缺失或过期", PAIR_SKEW:"母股时间差", BOOK_STALE:"盘口缺失或过期", BOOK_SKEW:"盘口时间差",
    NO_ASK:"无卖一", SPREAD:"价差异常", THIN_BOOK:"可见量不足", RULE_PARTIAL:"交易规则缺项",
    LIMIT_POLICY:"涨停限制", DRIFT:"偏离过大", CHASE:"追高限制", ETF_CHASE:"母 ETF 追高",
    WEAKER_THAN_ETF:"弱于母 ETF", DEFENSIVE_GATE:"防守条件未满足", LATE:"超时",
    STATUS_UNKNOWN:"状态缺失", ST:"风险警示", HALTED:"停牌或冲突", RED:"风控红灯", RISK_STALE:"风控快照过期",
    ALREADY_USED:"已持有或已尝试", SECTOR_BUSY:"同板块占位", NO_SEAT:"仓位已满", BUDGET:"额度不足",
    WAIT_CALENDAR:"待交易日历", OBSERVE:"只观察", FRAME_LIMIT:"本帧名额已满", WINDOW_END:"窗口结束",
    EXPIRED:"到期", DRAIN:"停止新买", SUBMIT:"报单", FILL:"成交", PARTIAL:"部分成交", CANCEL:"撤余",
    HARD_STOP:"硬止损", TIME_EXIT:"到时退出", LIMIT_UP_BREAK:"涨停开板", TRAILING_STOP_T1:"一档止盈",
    TRAILING_STOP_T2:"二档止盈", WAIT_SAMPLE:"继续积累样本", INCONCLUSIVE:"继续观察",
    STALE_NAV:"待复核估值", OPEN_POSITION:"等待退出闭环", PURE_REVIEW:"PURE 达到复核条件", FUSED_REVIEW:"FUSED 达到复核条件",
  };
  const dualLabel = x => dualLabels[x] || SRT_REGIMES[x] || x || "—";
  const dualMoney = x => fmtNum(x, 2);
  const dualTime = x => x ? x.slice(5,19).replace("T"," ") : "—";

  function dualSelect(label, options, value, change) {
    const sel = el("select");
    sel.setAttribute("aria-label",label);
    for (const [key,name] of options) {
      const opt = el("option",name);
      opt.value = key;
      sel.append(opt);
    }
    sel.value = value;
    sel.addEventListener("change", () => change(sel.value,sel));
    return sel;
  }

  function dualPanel(data, tracking, api, apiRoot) {
    const ui = dualUI[Number(tracking)];
    const panel = el("section",undefined,"card sp-section dual-panel");
    panel.dataset.testid = tracking ? "dual-tracking" : "dual-ranking";
    const head = el("div",undefined,"dual-bar");
    head.append(el("h2",tracking ? "双账户模拟 · 交易与对账" : "双账户模拟 · 动态优先级"),
      spBadge(data.mode==="paper" ? "ok" : "warn",dualLabel(data.mode)),
      el("span",data.experiment,"muted"));
    panel.append(head);
    const grid = el("div",undefined,"dual-books");
    const positions = [], openOrders=[];
    const c = data.comparison;
    for (const t of ["PURE","FUSED"]) {
      const a = data.accounts?.[t], stats = c?.tracks?.[t];
      const card = el("div",undefined,"dual-book dual-"+t);
      card.append(el("strong",t==="PURE" ? "PURE  纯分榜" : "FUSED  融合榜"));
      if (a) {
        const vals = el("div",undefined,"dual-values");
        vals.append(srtStack(dualMoney(a.nav),"最新净值（元）"),srtStack(dualMoney(a.free),"可用"),
          srtStack(dualMoney(a.locked),"预占"),srtStack(Object.keys(a.positions).length+" / "+Object.keys(a.orders).length,"持股 / 在途"));
        card.append(vals,el("span","更新于 "+dualTime(a.updated_at)+" · 已实现 "+srtSignedCny(a.realized)+" · 费用 "+dualMoney(a.fees),"muted"));
        if (stats && c.days) card.append(el("span","累计 "+srtSignedPct(stats.net)+"　最大回撤 "+fmtPct(stats.drawdown)+"　双倍费用 "+srtSignedPct(stats.doubled)+"　最差日 "+srtSignedPct(stats.worst)+"　日均仓位 "+fmtPct(stats.utilization)));
        for (const o of Object.values(a.orders)) openOrders.push([t,srtStack(o.code,o.side==="BUY"?"买入":"卖出"),
          srtStack(o.left,"限价 "+dualMoney(o.limit)),dualMoney(o.reserve),dualTime(o.sent),dualTime(o.expires),idChip(o.id)]);
        for (const p of Object.values(a.positions)) positions.push([t,srtStack(p.code,p.etf),p.qty,
          srtStack(fmtNum(p.cost), "现价 "+dualMoney(p.last)), srtStack(fmtNum(p.stop),"峰值 "+fmtNum(p.peak)),
          srtStack(p.exit ? dualLabel(p.exit) : p.tier+" 档",p.next_day+" 起可卖"),p.version]);
      } else card.append(el("span",t==="PURE" ? "以市场权重计算 E" : "70% E + 30% RIGHT","muted"));
      grid.append(card);
    }
    panel.append(grid);
    if (openOrders.length) {
      const live=techFold("当前在途委托 · "+openOrders.length+" 笔","dual-open-orders");
      live.body.append(makeTable(["账户","股票 / 方向","剩余股数","预占","报单","截止","订单"],openOrders));
      panel.append(live.fold);
    }
    if (positions.length) {
      const p = techFold("当前持仓与保护线 · "+positions.length+" 笔","dual-positions");
      p.body.append(makeTable(["账户","股票 / 母 ETF","股数","成本 / 现价","保护线 / 峰值","状态 / 可卖日","退出参数"],positions));
      panel.append(p.fold);
    }
    const details = techFold("三档权重、资金限制与撮合口径","dual-policy");
    details.body.append(makeTable(["市场","W / R / Q (%)","最低 E","席位","总仓 / 单股","风险基点","上偏上限"],
      Object.entries(data.policy||{}).map(([key,p])=>[dualLabel(key),p.slice(0,3).join(" / "),p[3],p[4],p[5]+"% / "+p[6]+"%",p[7],p[8]+"%"]),"等待策略配置"),
      el("p","每户初始 50,000 元，买卖各收 7.5 个基点，往返 15 个基点。W 为主 ETF 对应的成分权重分位，R 为扣除追高分后的相对强度，Q 为量价质量。RIGHT 缺失或低于 50 时取 50。两户均以 E 过门槛，按连续两帧较低分排序。","muted"),
      el("p","自系统首见报告起最多观察 30 秒，锁榜后按 5 秒节拍复核。距截点超过 300 秒加 2 分，超过 480 秒加 5 分且单笔减半。委托后用新盘口撮合，最多取可见量的一半，买单最长 10 秒。","muted"));
    panel.append(details.fold);
    const controls = el("div",undefined,"dual-bar"), area = el("div",undefined,"dual-area");
    panel.append(controls,area);
    let snapshot = data;
    if (!tracking && ui.snapshot?.experiment===data.experiment && data.frames.some(x=>x.key===ui.snapshot.selected)) snapshot=ui.snapshot;
    else ui.snapshot = null;
    function paint() {
      controls.replaceChildren();
      area.replaceChildren();
      const frames = data.frames;
      if (!tracking && !frames.length) {
        area.append(el("p","当前日期暂无前向重排帧。四轨研究记录见下方。","muted"));
        return;
      }
      const options = [["PURE","PURE 纯分榜"],["FUSED","FUSED 融合榜"]];
      if (tracking) options.unshift(["ALL","两户流水"]);
      controls.append(dualSelect("模拟账户",options,ui.track,v=>{ ui.track=v; ui.eventPage=1; paint(); }));
      const save = el("button",tracking ? "导出模拟流水" : "导出本帧双榜");
      save.type="button";
      let rows;
      if (!tracking) {
        const choices = [["latest","跟随最新帧"], ...frames.map(x=>[x.key,dualTime(x.at)+" · "+x.report.slot])];
        controls.append(dualSelect("重排时刻",choices,ui.snapshot?.selected||(data.selected!==frames[0].key?data.selected:"latest"),async (v,sel)=>{
          sel.disabled=true;
          try {
            const f = frames.find(x=>x.key===v);
            const qs = f && new URLSearchParams({trade_date:f.at.slice(0,10),frame:v});
            const next = f ? await api(apiRoot+"/stock-penetration/dual?"+qs) : null;
            if (panel.isConnected===false) return;
            ui.snapshot=next;
            snapshot=next||data;
            ui.eventPage=1;
            paint();
          } catch {
            sel.disabled=false;
            sel.value=ui.snapshot?.selected||"latest";
            area.append(el("p","该帧读取失败，请刷新后重试。","muted"));
          }
        }));
        const f = snapshot.frames.find(x=>x.key===snapshot.selected)||frames[0], t=ui.track;
        const delay = Math.round((Date.parse(f.at)-Date.parse(f.report.cutoff))/1000);
        rows = Object.values(snapshot.ranks||{}).sort((a,b)=>(a[t+"_rank"]??1e5)-(b[t+"_rank"]??1e5));
        const info = el("div",undefined,"dual-strip");
        info.append(srtStack(dualLabel(f.regime),f.fallback?"保守额度":"市场状态"),srtStack(dualTime(f.at),"决策时间"),
          srtStack(delay+" 秒","距行情截点"),srtStack(f.valid+" / "+f.count,"有效 / 去重"),
          srtStack(rows[0]?.floor??"—","本帧最低 E"),srtStack(f.leaders[t]||"—","本帧首笔报单"));
        area.append(info);
        if (f.risk) area.append(spBadge("danger",dualLabel(f.risk)));
        if (f.valid*2<f.count) area.append(spBadge("warn","有效报价覆盖低于一半"));
        if (f.reference?.PURE || f.reference?.FUSED) area.append(el("div","同资金首选　PURE "+(f.reference.PURE||"—")+"　/　FUSED "+(f.reference.FUSED||"—"),"muted"));
        const initial=[...frames].reverse().find(s=>s.report.id===f.report.id && s.at<=f.at && s.leaders[t]);
        if (initial && initial.key!==f.key) area.append(el("span","本轮 "+t+" 首笔报单　"+initial.leaders[t]+" · "+dualTime(initial.at),"muted"));
        const stat=f.data;
        const log=techFold("共享采集 · 报价 "+(stat.calls.QUOTE||0)+" 次 / 五档 "+(stat.calls.DEPTH||0)+" 次 / 资料 "+(stat.calls.INSTRUMENT||0)+" 次","dual-calls");
        log.body.append(makeTable(["数据","缓存命中","跨入口复用","请求次数"],[["QUOTE","报价"],["DEPTH","五档"],["INSTRUMENT","资料"]].map(([k,v])=>[v,stat.cached[k]||0,stat.shared[k]||0,stat.calls[k]||0])),
          makeTable(["接口 / 状态","返回 / 请求","请求 ID","批次","覆盖代码"],stat.requests.map(x=>[srtStack(x.dataset,x.status),x.count+" / "+x.codes.length,idChip(x.request_id),idChip(x.batch),el("span",x.codes.join(" · "),"dual-codes")]),"本帧未新增请求"),
          el("p","报告 "+f.report.id+" · 截点 "+dualTime(f.report.cutoff)+" · 发布 "+dualTime(f.report.published)+" · 更新 "+dualTime(f.report.updated)+" · 首见 "+dualTime(f.report.seen)+" · 锁榜 "+dualTime(f.report.ranked)+" · 初筛 "+f.initial+" · 入盘口 "+f.depth.length+" · 退出版本 "+f.version+" · 异常 "+(stat.errors.length?JSON.stringify(stat.errors):"无"),"muted"));
        const evidence=techFold("单股复核 · 原始排名、可报名次和数据时间","dual-evidence");
        const detail=el("div");
        function inspect(code) {
          const r=snapshot.ranks[code];
          if (!r) return;
          detail.replaceChildren(el("p","来源 "+r.sources.join(" / ")+" · 母 ETF 原榜 PURE / FUSED "+(r.original_pure??"—")+" / "+(r.original_fused??"—")+" · 单帧 E / F "+dualMoney(r.E)+" / "+dualMoney(r.F)+" · 可报名次 "+(r.PURE_eligible??"—")+" / "+(r.FUSED_eligible??"—"),"muted"),
            makeTable(["数据","源时间","接收","可用","质量","批次"],Object.entries(r.evidence||{}).map(([k,d])=>
              [({quote:"股票",parent:"母 ETF",depth:"五档",instrument:"资料"})[k],...["source","received","available"].map(field=>new Date(d[field]).toLocaleTimeString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false})),d.quality,idChip(d.batch)]),"暂无可用观测"));
        }
        if (rows.length) {
          const chosen=snapshot.ranks[ui.stock]?ui.stock:rows[0].code;
          evidence.body.append(dualSelect("复核股票",rows.map(r=>[r.code,r.code]),chosen,v=>{ui.stock=v;inspect(v);}),detail);
          inspect(chosen);
        }
        area.append(log.fold,evidence.fold);
        const filtered=rows.filter(r=>!ui.filter||ui.filter==="all"||
          (ui.filter==="sent" && r[t+"_reason"]==="SUBMIT")||
          (ui.filter==="ready" && r[t+"_eligible"]!=null)||
          (ui.filter==="books" && f.depth.includes(r.code)));
        controls.append(dualSelect("候选范围",[["all","全部候选"],["books","已选补档"],["ready","同资金可报"],["sent","本帧已报"]],
          ui.filter||"all",v=>{ui.filter=v;ui.eventPage=1;paint();}));
        const shown=window.ruleEventPage(filtered,ui,paint,controls);
        const score=(r,k)=>srtStack(dualMoney(r[k]),"第 "+(r[k+"_rank"]??"—")+" 名",t===k?"dual-chosen":"");
        area.append(makeTable(["个股 / 主 ETF","权重 / 来源","PURE","FUSED","W / R / Q","RIGHT / 有效 L","本户决策 / 现价"],
          shown.map(r=>[srtStack(r.code,r.etf),srtStack(fmtPct(r.weight),r.sources.length+" 只 ETF"),
            score(r,"PURE"),score(r,"FUSED"),srtStack([r.W,r.R,r.Q].map(x=>fmtNum(x,1)).join(" / "),"板块 "+r.sector),
            srtStack(r.right_status==="READY"?dualMoney(r.right):"缺失","L "+dualMoney(r.L)),
            srtStack(dualLabel(r[t+"_reason"]||r.reason),dualMoney(r.last)+" 元")]),"暂无候选股"));
        save.addEventListener("click",()=>srtCsvDownload("双榜-"+f.key.replaceAll(":","-")+".csv",
          [["决策时间",()=>f.at],["报告",()=>f.report.id],["市场",()=>f.regime],["距截点秒",()=>delay],
            ...["code","etf","sources","sector","weight","W","R","Q","V","D","J","right_status","right","L","E","F","floor","original_pure","original_fused","PURE_eligible","FUSED_eligible","PURE","PURE_rank","PURE_reason","FUSED","FUSED_rank","FUSED_reason","reason","last","ask","q_at","b_at","book_at","quote","book"].map(k=>[k,r=>r[k]])],rows));
      } else {
        if (c) area.append(el("p","截至 "+data.end+" · "+dualLabel(c.verdict)+"　配对 "+c.days+" / 60 日　同资金首选分歧 "+c.disagreements+" / 30 份报告"+
          (c.low==null?"":"　日差 95% 区间 "+srtSignedPct(c.low)+" 至 "+srtSignedPct(c.high)),"dual-note"));
        const daily=Object.entries(data.daily||{}).reverse();
        const fold=techFold("分日净值与分组统计 · "+daily.length+" 个交易日","dual-daily");
        fold.body.append(makeTable(["日期","市场","PURE 净值","FUSED 净值","差额","两户持仓数","估值"],
          daily.map(([day,d])=>[day,dualLabel(d.PURE?.regime),dualMoney(d.PURE?.nav),dualMoney(d.FUSED?.nav),
            d.PURE&&d.FUSED?srtSignedCny(d.FUSED.nav-d.PURE.nav):"—",(d.PURE?.positions??"—")+" / "+(d.FUSED?.positions??"—"),
            d.PURE?.stale?.length||d.FUSED?.stale?.length?"待复核":d.PURE?.closed&&d.FUSED?.closed?"收盘":"盘中"]),"暂无配对净值"),
          makeTable(["市场","延迟","账户","买入笔数","已平仓笔数","已实现净额","费用"],
            (data.groups||[]).map(g=>[dualLabel(g.regime),g.delay,g.track,g.buys,g.exits,srtSignedCny(g.pnl),dualMoney(g.fees)]),"暂无成交分组"));
        fold.body.append(makeTable(["账户","买单","有成交订单","部分成交次数","撤余次数","递补次数 / 净额","对限价差额（元）"],
          (data.execution||[]).map(x=>[x.track,x.submitted,x.filled,x.partial,x.cancels,srtStack(x.replacement,srtSignedCny(x.replacement_pnl)),dualMoney(x.slippage)]),"暂无执行记录"));
        fold.body.append(makeTable(["市场","共同收盘日","同资金分歧","分档样本"],
          (data.regimes||[]).map(x=>[dualLabel(x.regime),x.days+" / 20",x.diffs+" / 10",x.ready?"达到门槛":"积累中"]),"暂无分档数据"));
        const replay=techFold("首对行情与持续重排 · 单席对照","dual-probes");
        const comparisons=(data.replay||[]).filter(r=>ui.track==="ALL"||ui.track===r.track);
        const choice=x=>!x?"无首选":srtStack(x.code,x.value==null?"缺后续盘口":dualMoney(x.value)+" 元");
        const compare=(x,y)=>!x||!y?"缺首选":x.value==null||y.value==null?"盘口不足":
          srtStack(x.code===y.code?"同股":x.sector===y.sector?"同方向换股":"跨方向换股",srtSignedCny(y.value-x.value));
        replay.body.append(el("p","使用已保存盘口，对比同额空仓下首个有效股基报价与五档、连续两帧确认两种规则。金额为后续可见成交额，差额按重排减首对计算。每轮请求为两户共享，按报告统计一次。","muted"),
          makeTable(["日期 / 时段","账户","首对 / 金额","重排 / 金额","选择 / 金额差","轮次请求"],
            comparisons.slice(0,60).map(r=>[srtStack(r.day,r.slot),r.track,choice(r.single),choice(r.confirmed),
              compare(r.single,r.confirmed),r.calls]),"暂无可回放的前向帧"));
        const saveReplay=el("button","导出区间单席对照");
        saveReplay.type="button";
        saveReplay.disabled=!comparisons.length;
        saveReplay.addEventListener("click",()=>srtCsvDownload("单席对照-"+data.end+".csv",
          [...["day","slot","report","regime","track","mode","calls"].map(k=>[k,r=>r[k]]),
           ...["single","confirmed"].flatMap(k=>["code","sector","sent","qty","value"].map(f=>[k+"_"+f,r=>r[k]?.[f]]))],comparisons));
        replay.body.append(saveReplay);
        area.append(fold.fold,replay.fold);
        const counts=techFold("规则触发与轮次时效","dual-reasons");
        if(data.latency_p95!=null) counts.body.append(el("p","最近 "+data.timings.length+" 份前向报告 · 首见延迟 P95 为 "+dualMoney(data.latency_p95)+" 秒，目标 5 秒以内。","muted"));
        counts.body.append(el("p","按每帧每股的首个处理结果计数。同一股票在多帧出现时分别计入，分歧统计按报告去重。","muted"),
          makeTable(["规则与结果","PURE 股次","FUSED 股次"],Object.entries(data.reasons||{}).map(([r,v])=>[dualLabel(r),v.PURE||0,v.FUSED||0]),"暂无动态决策"),
          makeTable(["报告 / 轮次","锁榜状态","首见延迟（秒）","锁榜","首帧","首次报单"],(data.timings||[]).map(t=>
            [srtStack(t.slot,t.id),t.late?"报告已过窗":stageLabel(t.status),dualMoney(t.latency),dualTime(t.ranked),dualTime(t.first),dualTime(t.sent)]),"暂无前向报告"));
        area.append(counts.fold);
        rows=data.events.filter(e=>ui.track==="ALL"||ui.track===e.track);
        const shown=window.ruleEventPage(rows,ui,paint,controls);
        area.append(makeTable(["时间 / 账户","股票 / 方向","事件 / 依据","股数 / 价格","费用 / 已实现","保护线 / 版本","订单"],
          shown.map(e=>[srtStack(dualTime(e.at),e.track),srtStack(e.code,e.side==="BUY"?"买入":"卖出"),
            srtStack(dualLabel(e.kind),dualLabel(e.reason)),srtStack(e.quantity??e.left,dualMoney(e.price??e.limit)),
            srtStack(dualMoney(e.fee),srtSignedCny(e.pnl)),srtStack(fmtNum(e.stop),e.version),idChip(e.order)]),"所选区间暂无模拟流水"),
          el("span",data.start+" 至 "+data.end+" · 最近 2,000 条以内，完整流水见月度对账本。","muted"));
        const ledger=techFold("本页资金变动与递补记录","dual-ledger");
        ledger.body.append(makeTable(["时间 / 账户","股票 / 事件","现金","总预占","可用","撤余释放","递补原单"],
          shown.map(e=>[srtStack(dualTime(e.at),e.track),srtStack(e.code,dualLabel(e.kind)),dualMoney(e.cash),
            dualMoney(e.locked),dualMoney(e.free),dualMoney(e.released),e.replacement?idChip(e.replacement):"—"]),"本页无流水"));
        area.append(ledger.fold);
        save.addEventListener("click",()=>srtCsvDownload("模拟流水-"+data.end+".csv",
          ["at","track","kind","side","code","order","entry_order","report","regime","delay","rank","score","limit","left","quantity","price","cost","replacement","remaining","fee","pnl","reserve","released","reason","stop","version","book","source","cash","locked","free"].map(k=>[k,r=>r[k]]),rows));
      }
      save.disabled=!rows.length;
      controls.append(save);
      ui.folds ??= new Set();
      for (const fold of panel.querySelectorAll?.("details[data-testid]")||[]) {
        const key=fold.dataset.testid;
        if (ui.folds.has(key)) fold.open=true;
        if (fold.dataset.retained) continue;
        fold.dataset.retained="true";
        fold.addEventListener("toggle",()=>{ if(fold.open) ui.folds.add(key); else ui.folds.delete(key); });
      }
    }
    paint();
    return panel;
  }

    function boardButton(label, click, cls = "") {
    const b = el("button",label,cls);
    b.type = "button";
    b.addEventListener("click",click);
    return b;
  }

  function boardLine(...nodes) {
    const box = el("div",null,"wb-line");
    box.append(...nodes);
    return box;
  }

  function boardField(label, value, change, type="date") {
    const input = el("input");
    input.type=type;
    input.value=value;
    input.placeholder=label;
    input.setAttribute("aria-label",label);
    input.addEventListener("change",()=>change(input.value));
    return input;
  }

  function security(i) {
    return srtStack(i.name || i.code, [i.code,({MAINBOARD:"主板",STAR:"科创板",CHINEXT:"创业板",GROWTH:"创业板"})[i.board] || i.board,
      i.name ? null : "名称待补"].filter(Boolean).join(" · "));
  }

  function trendChart(series, pick, inspect, comparison) {
    const box=el("div",null,"wb-plot");
    const width=Math.max(960,series.length*22+100), step=(width-86)/Math.max(1,series.length);
    const svg=srtSvg("svg",{viewBox:"0 0 "+width+" 162",role:"group","aria-label":comparison?"两户净值":"每日盈亏、累计盈亏与机会数"});
    svg.style.minWidth=width>960 ? width+"px":"640px";
    const vals=comparison ? Object.values(comparison).flatMap(a=>a.timeline.map(d=>d.nav)) : series.flatMap(d=>[d.pnl,d.cumulative]);
    const nums=vals.filter(v=>v!=null).map(Number);
    const high=Math.max(1,...nums.map(Math.abs)), max=comparison?Math.max(...nums,0):high;
    const min=comparison&&nums.length?Math.min(...nums):-high;
    const y=v=>max===min?61:11+100*(max-Number(v))/(max-min);
    const x=i=>66+(i+.5)*step;
    const label=(v,px,py,anchor="middle")=>{
      const t=srtSvg("text",{x:px,y:py,"text-anchor":anchor,fill:"var(--muted)","font-size":11});
      t.textContent=v;svg.append(t);
    };
    const action=(node,title,fn)=>{
      const tip=srtSvg("title");tip.textContent=title;node.append(tip);
      node.setAttribute("aria-label",title);node.setAttribute("tabindex","0");node.setAttribute("role","button");
      node.addEventListener("click",fn);
      node.addEventListener("keydown",e=>{if(e.key==="Enter"||e.key===" ")fn();});
      svg.append(node);
    };
    if(nums.length) for(const v of new Set([max,(max+min)/2,min])){
      svg.append(srtSvg("line",{x1:66,x2:width-20,y1:y(v),y2:y(v),stroke:"var(--line)","stroke-dasharray":v?"3 4":"0"}));
      label(fmtNum(v,2),60,y(v)+4,"end");
    }
    if(!nums.length) label(comparison?"暂无有效净值":"暂无有效盈亏快照",width/2,60);
    series.forEach((d,i)=>{
      if(i%Math.ceil(series.length/12)===0 || series.length<=7) label(d.day.slice(5),x(i),157);
      if(comparison)return;
      if(d.pnl!=null){
        const h=Math.abs(y(d.pnl)-y(0));
        const rect=srtSvg("rect",{x:x(i)-step*.28,y:Math.min(y(0),y(d.pnl)),width:step*.56,height:Math.max(2,h),
          fill:Number(d.pnl)>0?"var(--up)":Number(d.pnl)<0?"var(--down)":"var(--muted)",opacity:.76});
        action(rect,d.day+" 净盈亏 "+srtSignedCny(d.pnl),()=>inspect(d));
      }
      if(d.opportunities!=null){
        const dot=srtSvg("circle",{cx:x(i),cy:131,r:10,fill:d.opportunities?"var(--brand-dark)":"var(--paper)",stroke:"var(--line)"});
        action(dot,d.day+" 入选 "+d.opportunities+" 只",()=>pick(d.day));
        label(d.opportunities,x(i),135);
        const text=svg.children[svg.children.length-1];
        text.setAttribute("pointer-events","none");
        if(d.opportunities)text.setAttribute("fill","var(--paper)");
      }
    });
    function curve(points,field,color,dash){
      let prev;
      points.forEach((p,i)=>{
        if(p[field]==null){prev=null;return;}
        const pt=[x(i),y(p[field])];
        if(prev)svg.append(srtSvg("line",{x1:prev[0],y1:prev[1],x2:pt[0],y2:pt[1],stroke:color,"stroke-width":2,
          "stroke-dasharray":dash,"pointer-events":"none"}));
        svg.append(srtSvg("circle",{cx:pt[0],cy:pt[1],r:2.6,fill:color,"pointer-events":"none"}));
        prev=pt;
      });
    }
    if(comparison){
      curve(comparison.PURE.timeline,"nav","var(--ink)","0");
      curve(comparison.FUSED.timeline,"nav","var(--accent)","5 4");
    }else curve(series,"cumulative","var(--ink)","0");
    box.append(svg);
    return box;
  }

  function rateBar(item) {
    const b=item.benchmark, rate=item.rate, value=b.rate;
    const box=srtStack(srtSignedPct(rate),b.label+(value!=null?" "+fmtPct(value)+" · 超额 "+fmtNum(b.excess_pp,2)+"pp":
      b.daily_rate!=null?" "+fmtPct(b.daily_rate):""),srtTone(rate));
    if(rate==null)return box;
    const svg=srtSvg("svg",{viewBox:"0 0 132 13",width:132,height:13});
    const scale=60/Math.max(.03,Math.abs(Number(rate)),Math.abs(Number(value||0)));
    const len=Number(rate)*scale;
    svg.append(srtSvg("rect",{x:66+Math.min(0,len),y:3,width:Math.abs(len),height:7,fill:len>=0?"var(--up)":"var(--down)"}));
    for(const v of [0,value]) if(v!=null)svg.append(srtSvg("line",{x1:66+v*scale,x2:66+v*scale,y1:0,y2:13,
      stroke:v===0?"var(--line)":"var(--ink)","stroke-width":2}));
    box.append(svg);
    return box;
  }

  function orderLabel(o) {
    const text=o.filled?"已成 "+o.filled+" / 委托 "+(o.submitted??"待核"):"已委托 "+(o.submitted??"待核");
    return text+(o.cancelled?"，余量已撤 "+o.cancelled:"");
  }

  function hitDetails(i) {
    const details=el("details",null,"wb-detail");
    details.append(el("summary",i.hits.length+" 次命中 · 评分与五档"));
    for(const h of i.hits){
      const book=h.book;
      details.append(el("p",[h.slot, h.frame || h.track,dualLabel(h.reason),"排名 "+(h.rank??"—"),
        "E "+fmtNum(h.E,2),"F "+fmtNum(h.F,2),"RIGHT "+fmtNum(h.right,2),
        h.sample?.status?stageLabel(h.sample.status):"",h.sample?.rate!=null?"验证 "+srtSignedPct(h.sample.rate):"",h.reason].filter(Boolean).join(" · ")));
      if(book){
        for(const [key,name] of [["ask","卖"],["bid","买"]]){
          details.append(el("p",name+" "+book[key+"_prices"].map((v,n)=>v+" × "+book[key+"_quantities"][n]).join("　"),"muted"));
        }
      }
    }
    for(const o of i.orders){
      details.append(el("p",o.order+" · "+orderLabel(o)));
      for(const e of o.events||[])details.append(el("p",[dualTime(e.at),dualLabel(e.kind),e.quantity??e.left,e.price].filter(Boolean).join(" · "),"muted"));
    }
    if(i.sources.length){
      const related=boardLine(el("span","关联母基 · 不重复计账"));
      for(const source of i.sources){
        related.append(boardButton(source,()=>{
          const heading=document.getElementById("wb-parent-"+source);
          if(heading)heading.scrollIntoView({block:"center"});
          else{
            const h=i.hits.find(h=>h.sources?.includes(source));
            info.textContent="关联来源 "+source+" · 见 "+(h?.frame||h?.slot||"冻结排名");
          }
        }));
      }
      const info=el("p",null,"muted");
      details.append(related,info);
    }
    return details;
  }

  function opportunityList(data,change) {
    const f=data.effective_filters,o=data.opportunities;
    const area=el("section"), past=f.focus_date!==data.today;
    const line=boardLine(el("h3",past?"机会 · "+f.focus_date:"今日机会"),
      boardField("机会日期",f.focus_date,v=>change({focus_date:v||data.today})));
    if(past)line.append(boardButton("回到今日",()=>change({focus_date:data.today})));
    if(f.mode==="REPLAY")line.append(dualSelect("研究轨道",[["ALL","全部轨道"],["ETF","母 ETF"],["TOP_WEIGHT","第一权重股"],
      ["PURE","纯分榜"],["FUSED","融合榜"]],f.track,v=>change({track:v})));
    if(f.mode==="FORWARD")line.append(dualSelect("共识筛选",[["0","全部机会"],["1","仅双榜共识"]],f.consensus_only,v=>change({consensus_only:v})));
    area.append(line,el("p",f.mode==="REPLAY"?"回放来源 · 已保存四轨样本，收益截至次交易日收盘":
      "首选 "+o.count+" 只　候选 "+o.candidates+"　拦截 "+o.blocked+"　成交 "+o.filled+
      "　｜　区间 "+o.stock_days+" 股日 / "+o.distinct+" 只","muted"));
    const grouped=new Map(),hidden=[];
    for(const i of o.items){
      if(!i.selected&&!i.orders.length&&!i.research&&!["STATUS_UNKNOWN","HALTED","RISK_STALE","QUOTE_STALE","BOOK_STALE"].includes(i.reason)){
        hidden.push(i);continue;
      }
      const key=i.etf||"来源待核";
      if(!grouped.has(key))grouped.set(key,[]);
      grouped.get(key).push(i);
    }
    const rows=items=>makeTable(["股票","策略评价","账户资格","委托执行","净收益 / 母基价格","入选依据"],items.map(i=>{
      const note=i.sample?.blocked?"卖出受限":i.sample?.status==="FILLABLE"?
        (i.sample.rate==null?"五档可买 · 待成熟":"五档可买 · 已成熟"):i.sample?.status==="FAULT"?"报价缺失":stageLabel(i.sample?.status);
      return [security(i),srtStack(i.evaluation||"来源待核",note),i.research?"研究样本":
        srtStack(i.reason?dualLabel(i.reason):"资格待核",i.eligible?"资格序号 "+i.eligible:i.reason),
        i.orders.length?i.orders.map(orderLabel).join("；"):i.research?"—":"未委托",rateBar(i),hitDetails(i)];
    }),o.empty);
    if(!o.count&&f.mode==="FORWARD"&&f.consensus_only!=="1")area.append(el("p",o.empty,"wb-empty"));
    if(!o.items.length&&f.consensus_only==="1")area.append(el("p","没有同帧双榜共识","wb-empty"));
    for(const [code,items] of grouped){
      const i=items[0];
      const heading=el("h3",i.etf_name||code);
      heading.id="wb-parent-"+code;
      area.append(boardLine(heading,el("span",[code,i.etf_name?"":"名称待补",i.sector_name,items.length+" 只"].filter(Boolean).join(" · "),"muted")),rows(items));
    }
    if(hidden.length){
      const fold=el("details");
      fold.append(el("summary","普通拦截 · "+hidden.length+" 只"),rows(hidden));area.append(fold);
    }
    if(!o.items.length&&f.mode==="REPLAY")area.append(el("p","该日没有回放样本","wb-empty"));
    return area;
  }

  function positionsPanel(data) {
    const box=el("section");
    box.append(makeTable(["股票 / 入场","主母基","持有 / 可卖","均价 / 现价","浮盈 / 比例","距保护线","状态"],data.positions.map(p=>{
      const detail=el("details",null,"wb-detail"), title=el("summary");
      title.append(security(p));detail.append(title);
      const cy=p.cycle;
      detail.append(el("p","周期净盈亏 "+srtSignedCny(cy?.pnl)+" · 已实现 "+srtSignedCny(cy?.realized)+" · 最高 "+p.peak+
        " · 门限 "+p.version+" · "+dualLabel(p.regime)),el("p","入场 "+(cy?.entry_frame||"来源待核")+" · "+p.report+
        " · "+(cy?.sources.join("、")||"来源待核")));
      if(cy){
        detail.append(rateBar(cy));
        for(const leg of cy.endpoints)detail.append(el("p",[leg.side,leg.price,leg.source,leg.at,leg.gap].filter(Boolean).join(" · ")));
      }
      const risk=srtStack(fmtPct(p.distance),"保护价 "+fmtNum(p.stop,3));
      const meter=el("meter");meter.min=0;meter.max=.1;meter.value=Number(p.distance);risk.append(meter);
      return [detail,srtStack(p.etf_name||p.etf,p.etf),srtStack(p.qty,p.sellable),srtStack(fmtNum(p.cost,3),fmtNum(p.last,3)),
        srtStack(srtSignedCny(p.floating),fmtPct(p.floating_rate),srtTone(p.floating)),risk,
        srtStack(p.stale?"估值待复核":p.exit?dualLabel(p.exit):p.pending?"委托中":"持有",dualTime(p.last_at))];
    }),data.accounts[data.effective_filters.account_id]?.state+" · 暂无持仓"));
    if(data.pending.length)box.append(el("h3","在途委托"),makeTable(["股票","方向","订单","余量","预占","发出时间"],
      data.pending.map(o=>[security(o),o.side==="BUY"?"买入":"卖出",o.id,o.left,dualMoney(o.reserve),dualTime(o.sent)])));
    return box;
  }

  function tradePanel(data,change) {
    const box=el("section"),t=data.trades,f=data.effective_filters,s=t.stats;
    if(!s){box.append(el("p","尚无账户流水","wb-empty"));return box;}
    const select=(name,key,opts)=>dualSelect(name,opts,f[key],v=>change({[key]:v}));
    box.append(boardLine(boardField("代码或简称",f.search,v=>change({search:v}),"search"),
      select("流水状态","status",[["ALL","全部流水"],["BUY","买入"],["SELL","卖出"],["SUBMIT","委托"],["PARTIAL","部分成交"],["FILL","全部成交"],["CANCEL","撤余"]]),
      select("时间排序","sort",[["desc","最新在前"],["asc","最早在前"]]),
      select("闭合范围","closed_scope",[["range","闭合 · 所选区间"],["20","闭合 · 近20日"],["all","闭合 · 全部"]])),
      el("h3","已闭合周期 · "+(f.closed_scope==="all"?"全部":t.scope.join(" 至 "))),
      el("p","盈利 "+s.wins+" / "+s.total+"　胜率 "+fmtPct(s.win_rate)+"　盈亏比 "+fmtNum(s.payoff,2)+
        "　跑赢母基 "+s.outperform+" / "+s.paired+"　排除 "+s.excluded,"muted"),
      makeTable(["股票","建仓","清仓","含费买入","累计费用","净盈亏","同期基准"],t.closed.map(c=>[
        security(c),dualTime(c.opened),dualTime(c.closed),dualMoney(c.bought),dualMoney(c.fees),srtSignedCny(c.pnl),rateBar(c)]),"暂无闭合周期"),
      el("h3","逐笔流水 · "+t.events.length+" 条"),
      makeTable(["时间","股票","方向 / 状态","数量 / 余量","价格 / 费用","已实现","关联订单"],t.events.map(e=>{
        const detail=el("details",null,"wb-detail");
        detail.append(el("summary",dualLabel(e.reason)),el("p","委托 "+e.order+" · 入场 "+(e.entry_order||"—")+
          " · 递补原单 "+(e.replacement||"—")+" · "+e.frame+" · "+(e.etf||"来源待核")),
          el("p","周期 "+(e.cycle_id||"—")+" · 母基 "+(e.etf_price||e.etf_missing||"—")+" "+(e.etf_quote_at||"")));
        return [dualTime(e.at),security(e),srtStack(e.side==="BUY"?"买入":"卖出",dualLabel(e.kind)),
          srtStack(e.quantity??e.left,e.remaining),srtStack(e.price||e.limit||"—",dualMoney(e.fee)),srtSignedCny(e.pnl),detail];
      }),"筛选范围内没有委托或成交"));
    for(const gap of data.gaps)box.append(el("p",gap));
    return box;
  }

  function validationPanel(data,config) {
    const box=el("section");
    if(data.accounts.PURE){
      const missing=data.daily_timeline.filter(d=>d.pnl==null&&d.day>=(data.account_kpis.period?.start||"9999"));
      if(missing.length)box.append(el("p","缺少有效估值或期初 · "+missing.map(d=>d.day).join("、"),"wb-warn"));
      box.append(el("h3","双账户净值 · PURE 实线 / FUSED 虚线"),
        boardLine(...["PURE","FUSED"].map(t=>{
          const a=data.accounts[t];
          return srtStack(t+"　"+dualMoney(a.kpis.nav),a.state+" · "+dualTime(a.ledger_time));
        })),trendChart(data.daily_timeline,null,null,data.accounts));
    }
    for(const g of data.validation){
      box.append(el("h3",[g.mode==="REPLAY"?"回放":"前向",g.strategy_version,g.account_revision].join(" · ")),
        makeTable(["轨道","五档可买","成熟 / 缺失","共同可比","胜率","平均净收益","往返费率 bp"],g.tracks.map(t=>[
          ({ETF:"母 ETF",TOP_WEIGHT:"第一权重股"})[t.track]||t.track,t.fillable,t.mature+" / "+t.missing,t.common,
          fmtPct(t.win_rate),srtSignedPct(t.mean),t.fees.join(" / ")||"—"])));
    }
    if(!data.validation.length)box.append(el("p","区间内暂无研究样本","wb-empty"));
    box.append(boardLine(boardButton("个股交易规则追踪",()=>config.openTracking?.(),"primary"),
      boardButton("四轨研究明细",async()=>{
        const back=boardButton("返回交易工作台",()=>window.renderStockPenetration(config));
        const panel=el("div");
        config.screen.replaceChildren(back,panel);
        await window.renderStockResearch({...config,screen:panel});
      })));
    return box;
  }

  window.renderStockPenetration = async function(config){
    const {screen,api,apiRoot,isCurrent}=config,root=apiRoot+"/stock-penetration/";
    let generation=0, data=null, current=null, tab="opportunities", folded=false, params={}, busy=false;
    const key=(ns,exp)=>"penetration.account."+ns+"."+exp;
    const message=el("p",null,"wb-message");
    message.setAttribute("role","status");
    function remembered(ns,exp){
      try {return window.localStorage.getItem(key(ns,exp))==="PURE"?"PURE":"FUSED";}
      catch{return "FUSED";}
    }
    async function load(patch={},background=false){
      if(background&&(busy||document.activeElement?.closest?.(".wb-board input, .wb-board select")))return;
      const id=++generation;
      const first=!data;
      current=null;
      busy=true;
      message.textContent="正在读取账本…";
      params={...params,...patch};
      if(patch.span&&patch.span!=="custom"){delete params.start;delete params.end;}
      if(patch.experiment&&data)params.account_id=remembered(data.namespace,patch.experiment);
      if(patch.mode){params.track="ALL";params.account_revision="ALL";params.strategy_version="ALL";params.consensus_only="0";}
      try{
        const response=await api(root+"board?"+new URLSearchParams(params));
        if(!isCurrent()||generation!==id||spUI.reload!==reload)return;
        const f=response.effective_filters;
        data=response;
        if(first&&!params.account_id&&remembered(data.namespace,f.experiment)!==f.account_id)
          return load({account_id:remembered(data.namespace,f.experiment)});
        params={...f};
        if(f.span!=="custom"){delete params.start;delete params.end;}
        if(f.focus_date===response.today)delete params.focus_date;
        if(f.mode==="FORWARD"){
          try {window.localStorage.setItem(key(data.namespace,f.experiment),f.account_id);} catch {}
        }
        if(f.mode==="ALL")tab="validation";
        else if(f.mode==="REPLAY"&&tab!=="validation")tab="opportunities";
        busy=false;current=response;
        message.textContent="";
        paint();
      }catch(e){
        if(id!==generation||!isCurrent())return;
        busy=false;
        message.textContent=e.message;
        if(!data)screen.replaceChildren(message,boardButton("重试",()=>load()));
      }
    }
    const reload=()=>load({},true);
    spUI.reload=reload;
    async function download(value,sel){
      sel.value="";
      if(!value||!current)return;
      const id=generation, [kind,format]=value.split(".");
      const qs=new URLSearchParams({...current.effective_filters,kind,format,version:current.watermark.versions[kind]});
      try {
        busy=true;
        const blob=await api(root+"export?"+qs,"GET",undefined,"blob");
        if(id!==generation||!isCurrent()||!current)return;
        const a=el("a");a.href=URL.createObjectURL(blob);
        a.download="个股穿透-"+current.effective_filters.account_id+"-"+value;
        a.click();URL.revokeObjectURL(a.href);
      }catch(e){
        if(id!==generation||!isCurrent())return;
        message.textContent=e.message;
        current=null;
      }finally{
        if(id===generation)busy=false;
      }
    }
    function paint(){
      const f=data.effective_filters, forward=f.mode==="FORWARD",a=data.accounts[f.account_id],k=data.account_kpis;
      const w=data.watermark, state=a?.state||(f.mode==="REPLAY"?"回放模式":"分组验证");
      const page=el("div",null,"wb-board");
      const eyebrow=el("p","个股穿透 · 交易工作台","eyebrow");
      const title=el("h1","个股穿透验证"),badge=srtPill(state,forward?"ok":"info");
      badge.dataset.testid="sp-badge";
      const top=boardLine(title,badge);
      const select=(label,key,opts)=>dualSelect(label,opts,f[key],v=>load({[key]:v}));
      if(forward)top.append(select("模拟账户","account_id",[["FUSED","融合榜 FUSED"],["PURE","纯分榜 PURE"]]));
      top.append(select("数据模式","mode",[["FORWARD","前向验证"],["REPLAY","回放研究"],["ALL","全部模式 · 验证"]]));
      const period=dualSelect("统计区间",[["5","近 5 日"],["20","近 20 日"],["custom","自定义"]],f.span,v=>
        load(v==="custom"?{span:v,start:f.start,end:f.end}:{span:v}));
      top.append(period);
      if(f.span==="custom"){
        let start=f.start,end=f.end;
        top.append(boardField("起始日",start,v=>{start=v;}),boardField("截止日",end,v=>{end=v;}),
          boardButton("应用",()=>load({start,end})));
      }
      const exports=[["","导出 ↓"]];
      for(const [id,label] of [["summary","机会与决策"],["ledger","账户流水"],["candidates","前15成分"]]){
        if(!w.versions[id])continue;
        for(const fmt of id==="candidates"?["csv"]:["xlsx","csv"])exports.push([id+"."+fmt,label+" · "+fmt.toUpperCase()]);
      }
      if(exports.length>1)top.append(dualSelect("导出",exports,"",download));
      top.append(boardButton("刷新",()=>load(),"primary"));
      const subtitle=el("span",forward?"行情 "+dualTime(w.quote_time)+"　账本 "+dualTime(w.ledger_time):"仅展示成熟研究收益率","muted");
      subtitle.dataset.testid="sp-conclusion";
      const controls=boardLine(subtitle);
      if(forward)controls.append(select("实验","experiment",data.experiments.map(x=>[x,x])),el("span",k.setup||"","muted"));
      const versions=data.versions.filter(v=>f.mode==="ALL"||v.mode===f.mode);
      for(const [key,label] of [["strategy_version","研究版本"],["account_revision","账户策略版本"]]){
        const opts=[...new Set(versions.map(v=>v[key]))];
        if(opts.length>1)controls.append(dualSelect(label,[["ALL",label],...opts.map(v=>[v,v])],f[key],v=>
          load({account_revision:"ALL",strategy_version:"ALL",[key]:v})));
        else if(opts.length)controls.append(el("span",opts[0],"muted"));
      }
      page.append(eyebrow,top,controls,message);
      const tiles=el("div",null,"wb-tiles");tiles.dataset.testid="sp-kpis";
      if(k.nav!=null){
        for(const [label,value,note,tone] of [
          [k.historical?"历史权益 · "+k.day:k.stale.length?"账户权益 · 待复核":"账户总权益",dualMoney(k.nav),"可用 "+dualMoney(k.free)+"　冻结 "+dualMoney(k.locked)],
          ["今日净盈亏",srtSignedCny(k.today.pnl),k.today.pnl==null?"等待有效估值":fmtPct(k.today.rate),k.today.pnl],
          ["区间净盈亏",srtSignedCny(k.period.pnl),fmtPct(k.period.rate)+"　"+(k.period.start||f.start)+" 起",k.period.pnl],
          ["当前仓位",fmtPct(k.exposure),"持仓 "+k.positions+" 只　在途"+k.orders+" 笔"]]){
          const tile=el("div");
          tile.append(el("small",label),el("strong",value,srtTone(tone)),el("small",note));tiles.append(tile);
        }
      }else tiles.append(el("p",state+(forward?" · 最后决策 "+dualTime(w.decision_time):" · 研究样本不计账户金额"),"muted"));
      page.append(tiles);
      const alerts=boardLine();alerts.dataset.testid="sp-alerts";alerts.hidden=!data.alerts.length;
      for(const item of data.alerts)alerts.append(boardButton(item.label+" "+item.count,()=>{
        tab=item.tab;
        if(tab==="opportunities"&&f.focus_date!==data.today)return load({focus_date:data.today});
        paint();
        screen.querySelector?.(".wb-tabs")?.scrollIntoView({block:"start"});
      },"wb-warn"));
      page.append(alerts);

      if(forward){
        const plot=el("section",null,"wb-trend");
        const note=el("span","柱 · 日净盈亏　线 · 累计净盈亏　圆点 · 入选数","muted");
        plot.append(boardLine(note,boardButton(folded?"展开走势":"收起走势",()=>{folded=!folded;paint();})));
        if(!folded)plot.append(trendChart(data.daily_timeline,day=>{
          tab="opportunities";return load({focus_date:day,consensus_only:"0"});
        },d=>{note.textContent=d.day+"　期初 "+dualMoney(d.opening)+" → 权益 "+dualMoney(d.nav)+
          "　当日 "+srtSignedCny(d.pnl)+"　累计 "+srtSignedCny(d.cumulative);}));
        page.append(plot);
      }
      const tabs=boardLine();tabs.classList.add("wb-tabs");
      const panels={positions:()=>positionsPanel(data),opportunities:()=>opportunityList(data,load),
        trades:()=>tradePanel(data,load),validation:()=>validationPanel(data,config)};
      for(const [id,title] of [["positions","当前持仓"],["opportunities",f.focus_date===data.today?"今日机会":"机会 · "+f.focus_date],
        ["trades","成交记录"],["validation","策略验证"]]){
        if(!forward&&id!=="validation"&&!(id==="opportunities"&&f.mode==="REPLAY"))continue;
        const button=boardButton(title,()=>{tab=id;paint();},tab===id?"wb-selected":"");
        button.setAttribute("aria-pressed",String(tab===id));tabs.append(button);
      }
      const caliber=el("details");caliber.dataset.testid="sp-caliber";
      caliber.append(el("summary","统计口径与数据时间"),el("p","账户金额单位为元。浮盈扣除买费，持仓均价不含费。双户单边 7.5bp。四轨取样本记录的往返费率和次日收盘净收益。母基为价格基准，日线参考不计同期跑赢。"),
        el("p","区间 "+f.start+" 至 "+f.end+" · 读取 "+w.as_of+" · 账户修订 "+(w.revision??"—")));
      page.append(tabs,panels[tab](),caliber);
      screen.replaceChildren(page);
    }
    await load();
  };


  window.renderStockResearch = async function ({ screen, api, apiRoot, isCurrent }) {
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

      if (cov.dual && spUI.mode !== "REPLAY") nodes.push(dualPanel(cov.dual,false,api,apiRoot));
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
      ["正向生效（避险/保利）", t.avoided_risk_cny != null ? `${t.positive_count ?? 0} 次 · ${srtSignedCny(t.avoided_risk_cny)} 元` : `${t.positive_count ?? 0} 次`, `占已判定 ${posRate}`, t.avoided_risk_cny != null ? srtTone(t.avoided_risk_cny) : ""],
      ["负向代价（少赚/回撤）", t.missed_profit_cny != null ? `${t.negative_count ?? 0} 次 · ${srtSignedCny(t.missed_profit_cny)} 元` : `${t.negative_count ?? 0} 次`, `中性/不可成交 ${t.neutral_count ?? 0} · 待行情 ${t.pending_count ?? 0}`, (t.negative_count ?? 0) > 0 ? "abnormal" : ""],
      ["去重估算净贡献（元）", srtSignedCny(t.total_net_impact_cny), `${t.avoided_risk_cny != null ? `规避 ${srtSignedCny(t.avoided_risk_cny)} / 丢失 ${srtSignedCny(t.missed_profit_cny)} · ` : ""}入场 ${srtSignedCny(t.entry_net_impact_cny)} · R2 ${srtSignedCny(t.r2_net_impact_cny)} · 动态退出 ${srtSignedCny(t.dynamic_exit_net_impact_cny)} · 跌停受阻 ${srtSignedCny(t.exit_hold_net_impact_cny)}`, srtTone(t.total_net_impact_cny)],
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
        const hasAttr = cat.attributed_net_impact_cny != null;
        const mainNet = hasAttr ? cat.attributed_net_impact_cny : cat.net_impact_cny;
        const mainAv = cat.attributed_avoided_risk_cny ?? cat.avoided_risk_cny;
        const mainMs = cat.attributed_missed_profit_cny ?? cat.missed_profit_cny;
        const verdict = (hasAttr && cat.attributed_net_impact_cny !== cat.net_impact_cny)
          ? (cat.decided ? (Number(mainNet) > 0 ? "AVOIDED_RISK" : Number(mainNet) < 0 ? "MISSED_PROFIT" : "NEUTRAL") : null)
          : cat.verdict;
        const catRules = rules.filter((r) => r.category === cat.id && r.triggers > 0);
        const fmtSrtBrief = (r) => {
          if (r.decided > 0 && r.avoided_risk_cny != null && r.missed_profit_cny != null) {
            return `${r.name} ${srtSignedCny(r.net_impact_cny)}（避 ${srtSignedCny(r.avoided_risk_cny)} / 失 ${srtSignedCny(r.missed_profit_cny)}）`;
          }
          if (r.decided === 0 && ((r.t1_avoided_count || 0) + (r.t1_missed_count || 0) > 0)) {
            return `${r.name}（T+1 避跌 ${r.t1_avoided_count} / 踏空 ${r.t1_missed_count}）`;
          }
          return `${r.name}（${r.triggers} 次）`;
        };
        const head = el("div", undefined, "sp-cat-head");
        head.append(el("strong", cat.label), srtVerdictPill({mechanism: "ENTRY_BLOCK"}, cat.triggers, cat.decided, verdict));
        cardEl.append(
          head,
          el("strong", `${srtSignedCny(mainNet)} 元`, "sp-cat-val " + srtTone(mainNet)),
          el("small", `${cat.active_rules}/${cat.catalog_rules} 项触发 · 正 ${cat.positive_count} / 负 ${cat.negative_count}` + (mainAv != null ? ` · 规避 ${srtSignedCny(mainAv)} / 丢失 ${srtSignedCny(mainMs)}` : ""), "muted"),
          el("small", catRules.length ? catRules.map(fmtSrtBrief).join(" · ") : "研究模式（尚未接入实盘发单）", "muted")
        );
        if (hasAttr && cat.attributed_net_impact_cny !== cat.net_impact_cny) {
          const subDual = cat.avoided_risk_cny != null ? `（避 ${srtSignedCny(cat.avoided_risk_cny)} / 失 ${srtSignedCny(cat.missed_profit_cny)}）` : "";
          cardEl.append(el("small", `单类独立（未跨类去重）${srtSignedCny(cat.net_impact_cny)}${subDual}`, "muted"));
        }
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
        if(window.RuleConfiguration)nameBox.append(window.RuleConfiguration.link("stock",r,undefined,data.range));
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
        const splitSub = r.avoided_risk_cny != null && r.missed_profit_cny != null
          ? `避险 ${srtSignedCny(r.avoided_risk_cny)} / 少赚 ${srtSignedCny(r.missed_profit_cny)}${r.diagnostic ? " · 诊断" : ""}`
          : (r.diagnostic ? "诊断·不入合计" : "");
        const netNode = splitSub
          ? srtStack(srtSignedCny(r.net_impact_cny), splitSub, srtTone(r.net_impact_cny))
          : el("span", srtSignedCny(r.net_impact_cny) + (r.diagnostic ? "（诊断）" : ""), srtTone(r.net_impact_cny));
        const posNegSub = r.decided === 0 && ((r.t1_avoided_count || 0) + (r.t1_missed_count || 0) > 0)
          ? `待门限结算 · T+1 避跌 ${r.t1_avoided_count} / 踏空 ${r.t1_missed_count}`
          : `已判定 ${r.decided}`;
        // 7 列：分类并入规则名格，T+1 与评估期均值同格，正负与已判定同格。
        return [
          nameBox,
          r.triggers ? `${r.triggers} 次（${r.unique_targets}）` : "0 次",
          srtStack(`正 ${r.positive_count} / 负 ${r.negative_count}`, posNegSub),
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

  window.renderStockRuleTracking = async function ({screen, api, apiRoot, isCurrent, onRender}) {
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
        el("p", "原四轨的累计值为每日平均收益率之和，个股成本按双边 30bp 计。独立双账户按实际模拟成交额计算费用和每日净值。"),
        el("p", `查询区间 ${(data.range && data.range.start) || "—"} ~ ${(data.range && data.range.end) || "—"} · 模式 ${srtUI.mode}。`, "muted")
      );

      const dual = data.dual && srtUI.mode !== "REPLAY" ? [dualPanel(data.dual,true,api,apiRoot)] : [];
      screen.replaceChildren(head, ...dual, kpiGrid, diffCard, srtChartSection(data, load), trackCard, srtImpactsCard(data), caliber.fold);
      onRender?.();
      if(window.RuleConfiguration)screen.prepend(window.RuleConfiguration.strategies("stock"));
      if (window.StrategyPolicy) screen.append(window.StrategyPolicy.dimensions(imp,(from,to)=>{
        srtUI.start=from;srtUI.end=to;srtUI.eventPage=1;return load();
      },data.dual));
    };

    srtUI.reload = load;
    await load();
  };

  window.stockRuleTrackingReload = () => srtUI.reload && srtUI.reload();
})();
