import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag, document) {
    this.tagName = tag;
    this.ownerDocument = document;
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.events = {};
    this.className = "";
    this.value = "";
    this.hidden = false;
    this._text = "";
    this.classList = {
      add: (name) => this.toggleClass(name, true),
      toggle: (name, value) => this.toggleClass(name, value),
    };
  }
  setAttribute(name, val) { this.attributes[name] = String(val); }
  getAttribute(name) { return this.attributes[name]; }
  toggleClass(name, value) {
    const s = new Set(this.className.split(/\s+/).filter(Boolean));
    if (value ?? !s.has(name)) s.add(name);
    else s.delete(name);
    this.className = [...s].join(" ");
  }
  append(...nodes) {
    for (let n of nodes) {
      if (typeof n === "string") n = this.ownerDocument.createTextNode(n);
      this.children.push(n);
    }
  }
  createTHead() { const n = this.ownerDocument.createElement("thead"); this.append(n); return n; }
  createTBody() { const n = this.ownerDocument.createElement("tbody"); this.append(n); return n; }
  insertRow() { const n = this.ownerDocument.createElement("tr"); this.append(n); return n; }
  insertCell() { const n = this.ownerDocument.createElement("td"); this.append(n); return n; }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  set textContent(val) { this.replaceChildren(); this._text = String(val); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  addEventListener(name, fn) { (this.events[name] ??= []).push(fn); }
}

function loadPage() {
  const document = {
    createElement(tag) { return new Element(tag, this); },
    createElementNS(_ns, tag) { return new Element(tag, this); },
    createTextNode(text) { const n = new Element("#text", this); n.textContent = text; return n; },
  };
  const screen = document.createElement("main");
  const context = vm.createContext({window: {}, document, Node: Element, URLSearchParams, console});
  vm.runInContext(readFileSync(new URL("../web/stock-penetration.js", import.meta.url), "utf8"), context);
  return {screen, context};
}

test("renders NOT_ENABLED cleanly without showing zero returns", async () => {
  const {screen, context} = loadPage();
  const calls = [];
  await context.window.renderStockResearch({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async (path) => {
      calls.push(path);
      return {status: "NOT_ENABLED"};
    },
  });
  assert.equal(calls.length, 3);
  assert.ok(screen.textContent.includes("NOT_ENABLED"));
  assert.ok(!screen.textContent.includes("0.00%"));
});

test("renders diagnostic status-source gate banner and four-track table", async () => {
  const {screen, context} = loadPage();
  await context.window.renderStockResearch({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async (path) => {
      if (path.includes("/coverage")) {
        return {
          status: "OK",
          direct_supplier_requests: 0,
          status_source_gate: {daily_st_complete: true, daily_suspend_complete: false, intraday_halt_complete: false, intraday_halt_ignored: true, gate_passed: false},
          funnel: {reports_total: 1, reports_locked: 1, signals_total: 2, signals_ready: 2, runs_primary: 1, runs_ranked: 0, runs_diagnostic_only: 1},
          r2: {triggered: 0, settled: 0},
        };
      }
      if (path.includes("/runs")) {
        return {status: "OK", items: [{id: 1, trade_date: "2026-12-25", slot: "10:35", etf: "512800.SH", mode: "FORWARD", account_revision: "v225-20261225", status: "DIAGNOSTIC_ONLY", eligible_count: 0, expected_count: 15, picks: {}}]};
      }
      return {
        status: "OK",
        fixed_status: "NOT_ENABLED",
        exit_replay: {status: "NOT_ENABLED"},
        tracks: {ETF: {selected: 0, fillable: 0, net_close: {status: "NOT_ENABLED"}}},
        by_account_revision: [],
      };
    },
  });
  assert.ok(screen.textContent.includes("未通过（诊断模式）"));
  assert.ok(screen.textContent.includes("已忽略"));
  assert.ok(screen.textContent.includes("直接供应商请求数：0"));
  assert.ok(screen.textContent.includes("未启用"));
});

test("renders gate passed when daily ST and suspend_d are complete and intraday halt is ignored", async () => {
  const {screen, context} = loadPage();
  await context.window.renderStockResearch({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async (path) => {
      if (path.includes("/coverage")) {
        return {
          status: "OK",
          direct_supplier_requests: 0,
          status_source_gate: {daily_st_complete: true, daily_suspend_complete: true, intraday_halt_complete: false, intraday_halt_ignored: true, gate_passed: true},
          funnel: {reports_total: 1, reports_locked: 1, signals_total: 2, signals_ready: 2, runs_primary: 1, runs_ranked: 1, runs_diagnostic_only: 0},
          r2: {triggered: 0, settled: 0},
        };
      }
      if (path.includes("/runs")) {
        return {status: "OK", items: [{id: 2, trade_date: "2026-12-25", slot: "13:05", etf: "512800.SH", mode: "FORWARD", account_revision: "v225-20261225", status: "RANKED", eligible_count: 15, expected_count: 15, picks: {}}]};
      }
      return {
        status: "OK",
        fixed_status: "OK",
        exit_replay: {status: "OK"},
        tracks: {ETF: {selected: 1, fillable: 1, net_close: {status: "OK", count: 1, mean: 0.012}}},
        by_account_revision: [],
      };
    },
  });
  assert.ok(screen.textContent.includes("状态源放行门：已通过"));
  assert.ok(screen.textContent.includes("已忽略（仅核验日级 ST/停复牌）"));
});

test("index.html groups sidebar into 3 categories with renamed labels and stock-rule-tracking tab", () => {
  const html = readFileSync(new URL("../web/index.html", import.meta.url), "utf8");
  const g1 = html.indexOf("市场与板块");
  const g2 = html.indexOf("基础信息");
  const g3 = html.indexOf("大盘-板块-ETF穿透-个股穿透");
  assert.ok(g1 > 0 && g2 > g1 && g3 > g2);
  assert.ok(html.includes("ETF交易规则追踪"));
  assert.ok(html.includes("ETF穿透实盘记账"));
  assert.ok(html.includes('data-page="stock-rule-tracking"'));
  assert.ok(html.includes("个股交易规则追踪"));
  assert.ok(!html.includes(">研判对比<"));
  assert.ok(!html.includes(">实盘记账<"));
});

test("renderStockRuleTracking handles NOT_ENABLED cleanly", async () => {
  const {screen, context} = loadPage();
  await context.window.renderStockRuleTracking({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async () => ({status: "NOT_ENABLED"}),
  });
  assert.ok(screen.textContent.includes("个股交易规则追踪"));
  assert.ok(screen.textContent.includes("NOT_ENABLED"));
});

function findAll(node, pred, out = []) {
  if (pred(node)) out.push(node);
  for (const child of node.children || []) findAll(child, pred, out);
  return out;
}

test("renderStockRuleTracking renders 4-track table, causal thresholds, 18-rule card, and category filtering", async () => {
  const {screen, context} = loadPage();
  await context.window.renderStockRuleTracking({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async () => ({
      status: "OK",
      range: {start: "2026-12-01", end: "2026-12-25"},
      mode: "ALL",
      thresholds: {
        active_version: 1,
        strategy_revision_id: "v225-20261225",
        versions_used: [1],
        regimes: {
          BEAR_DEFENSE: {stop: ["1.0", "0.025", "0.05"], arm: ["0.5", "0.01", "0.02"], target: ["1.0", "0.02", "0.05"], drawdown: ["0.7", "0.01", "0.03"], stagnant_days: 3, stagnant_return: "0.005", max_days: 5},
        },
      },
      agreement: {primary_runs: 3, ranked_runs: 2, pure_fused_pairs: 2, pure_fused_same: 1, top_weight_fused_same: 0},
      tracks: {
        ETF: {all: {samples: 2, decided: 2, target_first: "0.5000", stop_first: "0.5000", t1_up: "0.5000", mean_t1_close: "0.0050", mean_eval_return: "0.0040", mean_3d_max: "0.0200", mean_3d_min: "-0.0100"}, fillable: {samples: 1}, daily: [{trade_date: "2026-12-24", all_mean: "0.0020", eval_mean: "0.0010", fillable_mean: "0.0020"}, {trade_date: "2026-12-25", all_mean: "0.0080", eval_mean: "0.0070", fillable_mean: "0.0080"}]},
        TOP_WEIGHT: {all: {samples: 2, decided: 2, target_first: "0.5000", stop_first: "0.0000", t1_up: "0.5000", mean_t1_close: "0.0060", mean_eval_return: "0.0050", mean_3d_max: "0.0250", mean_3d_min: "-0.0100"}, fillable: {samples: 1}, daily: []},
        PURE: {all: {samples: 2, decided: 2, target_first: "1.0000", stop_first: "0.0000", t1_up: "1.0000", mean_t1_close: "0.0150", mean_eval_return: "0.0120", mean_3d_max: "0.0350", mean_3d_min: "-0.0050"}, fillable: {samples: 2}, daily: []},
        FUSED: {all: {samples: 2, decided: 2, target_first: "1.0000", stop_first: "0.0000", t1_up: "1.0000", mean_t1_close: "0.0180", mean_eval_return: "0.0150", mean_3d_max: "0.0400", mean_3d_min: "-0.0040"}, fillable: {samples: 2}, daily: []},
      },
      by_bucket: {
        MID: {samples: 4, decided: 4, target_first: "0.7500", stop_first: "0.2500", mean_t1_close: "0.0110", mean_eval_return: "0.0090"},
      },
      impacts: {
        categories: [
          {id: "CHASE_QUOTE_SCORING", label: "盘中禁追高与报价时效", catalog_rules: 4, active_rules: 1, triggers: 1, decided: 1, positive_count: 1, negative_count: 0, net_impact_cny: "120.50", verdict: "AVOIDED_RISK"},
          {id: "BOOK_SAMPLING_R2", label: "五档盘口与 R2 回退", catalog_rules: 5, active_rules: 0, triggers: 0, decided: 0, positive_count: 0, negative_count: 0, net_impact_cny: "0.00", verdict: null},
        ],
        mechanisms: [],
        totals: {catalog_rules: 18, active_rules: 1, triggers: 1, unique_triggers: 1, decided: 1, positive_count: 1, negative_count: 0, neutral_count: 0, pending_count: 0, entry_net_impact_cny: "120.50", r2_net_impact_cny: "0.00", dynamic_exit_net_impact_cny: "0.00", exit_hold_net_impact_cny: "0.00", total_net_impact_cny: "120.50"},
        rules: [
          {rule_id: "STK_CHASE_GAIN_HARD", category: "CHASE_QUOTE_SCORING", category_label: "盘中禁追高与报价时效", name: "锁榜前盘中涨幅超限硬剔除", condition: "主板涨幅 >7%", mechanism: "ENTRY_BLOCK", diagnostic: false, live_status_label: "尚未接入", triggers: 1, unique_targets: 1, decided: 1, positive_count: 1, negative_count: 0, mean_t1_return: "-0.0120", mean_eval_return: "-0.0150", net_impact_cny: "120.50", verdict: "AVOIDED_RISK"},
          {rule_id: "STK_P2_CHASE_GUARD", category: "BOOK_SAMPLING_R2", category_label: "五档盘口与 R2 回退", name: "锁榜后卖一价突破禁追高线撤单", condition: "卖一价超线", mechanism: "ENTRY_BLOCK", diagnostic: false, live_status_label: "尚未接入", triggers: 0, unique_targets: 0, decided: 0, positive_count: 0, negative_count: 0, mean_t1_return: null, mean_eval_return: null, net_impact_cny: "0.00", verdict: null},
        ],
        events: [
          {trade_date: "2026-12-25", slot: "10:35", rule_id: "STK_CHASE_GAIN_HARD", category: "CHASE_QUOTE_SCORING", etf: "512800.SH", symbol: "600036.SH", regime: "BEAR_DEFENSE", stage: "锁榜前禁追高", detail: "盘中涨幅超禁追高上限", ref_price: "38.500", t1_return: "-0.0120", eval_return: "-0.0150", touch_first: "STOP", rule_impact_cny: "120.50", dedup_primary: true, verdict: "AVOIDED_RISK"},
        ],
      },
    }),
  });
  const text = screen.textContent;
  assert.ok(text.includes("ETF 日线诊断门限 · 门限 v1 · 策略 v225-20261225"));
  assert.ok(text.includes("融合右侧榜"));
  assert.ok(text.includes("锁榜前盘中涨幅超限硬剔除"));
  assert.ok(text.includes("+120.50"));
  assert.ok(text.includes("按当日涨幅分桶"));

  // Click category card with 0 triggers and verify non-matching rule is filtered out.
  const r2Card = findAll(screen, (n) => n.className && n.className.includes("sp-cat-card") && n.textContent.includes("五档盘口与 R2 回退"))[0];
  assert.ok(r2Card);
  r2Card.events.click[0]();
  assert.ok(!screen.textContent.includes("600036.SH"));
  // Click again to clear filter.
  const r2Card2 = findAll(screen, (n) => n.className && n.className.includes("sp-cat-card") && n.textContent.includes("五档盘口与 R2 回退"))[0];
  r2Card2.events.click[0]();
  assert.ok(screen.textContent.includes("600036.SH"));
});

test("srt dual-sided avoided risk, missed profit, and T+1 pending counts render within 7 columns", async () => {
  const {screen, context} = loadPage();
  await context.window.renderStockRuleTracking({
    screen,
    apiRoot: "/api/v2/workspace",
    isCurrent: () => true,
    api: async () => ({
      status: "OK",
      range: {start: "2026-12-01", end: "2026-12-29"},
      mode: "ALL",
      agreement: {},
      tracks: {},
      by_bucket: {},
      impacts: {
        categories: [{id: "CHASE_QUOTE_SCORING", label: "盘中禁追高与报价时效", catalog_rules: 4, active_rules: 1, triggers: 2, decided: 2, positive_count: 1, negative_count: 1, avoided_risk_cny: "300.00", missed_profit_cny: "-120.00", net_impact_cny: "180.00", verdict: "AVOIDED_RISK"}],
        totals: {catalog_rules: 18, active_rules: 2, triggers: 3, unique_triggers: 3, decided: 2, positive_count: 1, negative_count: 1, neutral_count: 0, pending_count: 1, avoided_risk_cny: "300.00", missed_profit_cny: "-120.00", entry_net_impact_cny: "180.00", r2_net_impact_cny: "0.00", dynamic_exit_net_impact_cny: "0.00", exit_hold_net_impact_cny: "0.00", total_net_impact_cny: "180.00"},
        rules: [
          {rule_id: "STK_CHASE_GAIN_HARD", category: "CHASE_QUOTE_SCORING", category_label: "盘中禁追高与报价时效", name: "锁榜前盘中涨幅超限硬剔除", condition: ">7%", mechanism: "ENTRY_BLOCK", diagnostic: false, triggers: 2, unique_targets: 2, decided: 0, positive_count: 0, negative_count: 0, t1_avoided_count: 1, t1_missed_count: 1, avoided_risk_cny: "0.00", missed_profit_cny: "0.00", net_impact_cny: "0.00", verdict: null},
        ],
        events: [],
      },
    }),
  });
  const text = screen.textContent;
  assert.ok(text.includes("+300.00") && text.includes("-120.00"));
  assert.ok(text.includes("T+1 避跌 1 / 踏空 1"));
  assert.ok(text.includes("锁榜前盘中涨幅超限硬剔除（T+1 避跌 1 / 踏空 1）"));
  const ruleTable = byTestId(screen, "srt-rule-table");
  assert.equal(ruleTable.children[0].children[0].children[0].children.length, 7);
});

const byTestId = (root, id) => findAll(root, (n) => n.dataset && n.dataset.testid === id)[0];

const penRuns = {status: "OK", items: [{id: 1, trade_date: "2026-12-25", slot: "10:35", etf: "512800.SH", mode: "FORWARD", account_revision: "v225-20261225", status: "RANKED", eligible_count: 15, expected_count: 15, picks: {TOP_WEIGHT: {symbol: "600036.SH"}, PURE: {symbol: "300750.SZ"}, FUSED: {symbol: "600036.SH"}}}]};
const penMetrics = {status: "OK", fixed_status: "OK", exit_replay: {status: "OK"}, tracks: {ETF: {selected: 1, fillable: 1, net_close: {status: "OK", count: 1, mean: 0.012}}}, by_account_revision: []};
const penDetail = {
  id: 1, etf: "512800.SH", trade_date: "2026-12-25", slot: "10:35", status: "RANKED",
  account_revision: "v225-20261225", index_code: "H30184.CSI", weight_as_of: "2026-12-24",
  clocks: {cutoff: "2026-12-25T09:25:00+08:00", first_seen_at: "2026-12-25T10:35:05+08:00", ranked_at: "2026-12-25T10:36:00+08:00", deadline_at: "2026-12-25T10:40:00+08:00"},
  picks: [
    {track: "ETF", symbol: "512800.SH", r2_symbol: null, entry_id: 11, empty_reason: null},
    {track: "TOP_WEIGHT", symbol: "600036.SH", r2_symbol: "601318.SH", entry_id: 12, empty_reason: null},
    {track: "PURE", symbol: "300750.SZ", r2_symbol: null, entry_id: 13, empty_reason: null},
    {track: "FUSED", symbol: "600036.SH", r2_symbol: null, entry_id: 14, empty_reason: null},
  ],
  candidates: [{weight_rank: 1, stock_code: "600036.SH", board_type: "主板", weight: "0.12", eligible: true, primary_filter_reason: null, pure_rank: 2, fused_rank: 1, e_score: "0.8", f_score: "0.6", memberships: {"半导体": "成分"}}],
  entries: [{window_id: "w1", symbol: "600036.SH", asset_type: "股票", status: "FILLABLE", reason: "OK", ask1: "38.5", ask_qty: 1000, entry_price: "38.5", slippage_bps: "2", sampling_ms: 120}],
  gates: [{layer: "L1", scope_key: "scope:512800.SH", account_revision: "v225-20261225", stage_status: "OK", reason_group: "PASS", raw_code: "STK_PASS_NORMAL", regime: "RANGE_ROTATION", sys_risk: "NONE"}],
};

async function openPen() {
  const {screen, context} = loadPage();
  const api = async (path) => {
    if (path.includes("/coverage")) {
      return {
        status: "OK", direct_supplier_requests: 0,
        status_source_gate: {daily_st_complete: true, daily_suspend_complete: true, intraday_halt_complete: false, intraday_halt_ignored: true, gate_passed: true},
        funnel: {reports_total: 1, reports_locked: 1, signals_total: 2, signals_ready: 2, runs_primary: 1, runs_ranked: 1, runs_diagnostic_only: 0, runs_isolated: 0, runs_not_ready: 0},
        r2: {triggered: 0, settled: 0},
      };
    }
    if (path.includes("/runs/")) return penDetail;
    if (path.includes("/runs")) return penRuns;
    return penMetrics;
  };
  await context.window.renderStockResearch({screen, apiRoot: "/api/v2/workspace", isCurrent: () => true, api});
  return {screen, context};
}

test("paper header: ≤30-char conclusion, badge, four KPIs; gate tech fields sink into caliber; runs table 7 columns", async () => {
  const {screen} = await openPen();
  const concl = byTestId(screen, "sp-conclusion");
  assert.ok(concl.textContent.length <= 30, concl.textContent);
  assert.equal(concl.textContent, "已锁榜 1 / 主样本 1");
  assert.ok(!byTestId(screen, "sp-badge").className.includes("badge-abnormal"));
  assert.equal(byTestId(screen, "sp-kpis").children.length, 4);
  const caliber = byTestId(screen, "sp-caliber");
  assert.equal(caliber.tagName, "details");
  assert.ok(caliber.textContent.includes("直接供应商请求数：0"));
  assert.ok(caliber.textContent.includes("已忽略（仅核验日级 ST/停复牌）"));
  assert.ok(byTestId(screen, "sp-gate").textContent.includes("状态源放行门：已通过"));
  const runsTable = byTestId(screen, "sp-runs-table");
  assert.equal(runsTable.children[0].children[0].children[0].children.length, 7);
});

test("detail keeps 四轨锁榜 expanded, folds the other 3 tables, clocks become short chips with tooltip", async () => {
  const {screen, context} = await openPen();
  const btn = findAll(screen, (n) => n.tagName === "button" && n.textContent === "查看详情")[0];
  assert.ok(btn);
  btn.events.click[0]();
  await context.window.stockPenetrationReload();
  await new Promise((r) => setTimeout(r, 0));
  assert.ok(byTestId(screen, "sp-detail"));
  assert.ok(byTestId(screen, "sp-picks-table"));
  for (const id of ["sp-cand-fold", "sp-entry-fold", "sp-gate-fold"]) {
    const fold = byTestId(screen, id);
    assert.equal(fold.tagName, "details");
    assert.ok(!fold.open, id + " should default closed");
  }
  const clocks = byTestId(screen, "sp-clocks");
  assert.equal(clocks.children.length, 4);
  assert.ok(clocks.children[0].title.includes("2026-12-25T09:25:00"));
  assert.ok(clocks.children[0].textContent.includes("截点"));
  assert.ok(clocks.children[0].textContent.includes("12-25 09:25"));
  const gateFold = byTestId(screen, "sp-gate-fold");
  const chip = findAll(gateFold, (n) => n.className && n.className.includes("id-chip")).find((n) => n.children[0].title === "STK_PASS_NORMAL");
  assert.ok(chip);
});

// === 个股交易规则追踪：纸感四层结构（结论 + 徽标 + ≤4 KPI；口径下沉；表格 ≤7 列；风控独立成色） ===
const srtTrack = (extra = {}) => ({
  all: {samples: 2, decided: 2, target_first: "0.5000", stop_first: "0.2500", t1_up: "0.5000", mean_t1_close: "0.0050", mean_eval_return: "0.0040", mean_3d_max: "0.0200", mean_3d_min: "-0.0100", ...extra},
  fillable: {samples: 1}, daily: [],
});
const srtFixture = () => ({
  status: "OK",
  range: {start: "2026-12-01", end: "2026-12-25"},
  thresholds: {
    active_version: 1, strategy_revision_id: "v225-20261225", versions_used: [1],
    regimes: {BEAR_DEFENSE: {stop: ["1.0", "0.025", "0.05"], arm: ["0.5", "0.01", "0.02"], target: ["1.0", "0.02", "0.05"], drawdown: ["0.7", "0.01", "0.03"], stagnant_days: 3, stagnant_return: "0.005", max_days: 5}},
  },
  agreement: {primary_runs: 3, ranked_runs: 2, pure_fused_pairs: 2, pure_fused_same: 1, top_weight_fused_same: 0},
  tracks: {
    ETF: {...srtTrack(), daily: [{trade_date: "2026-12-24", all_mean: "0.0020", eval_mean: "0.0010", fillable_mean: "0.0020"}, {trade_date: "2026-12-25", all_mean: "0.0080", eval_mean: "0.0070", fillable_mean: "0.0080"}]},
    TOP_WEIGHT: srtTrack(), PURE: srtTrack({target_first: "1.0000"}), FUSED: srtTrack({target_first: "1.0000"}),
  },
  by_bucket: {MID: {samples: 4, decided: 4, target_first: "0.7500", stop_first: "0.2500", mean_t1_close: "0.0110", mean_eval_return: "0.0090"}},
  impacts: {
    categories: [
      {id: "CHASE_QUOTE_SCORING", label: "盘中禁追高与报价时效", catalog_rules: 4, active_rules: 1, triggers: 1, decided: 1, positive_count: 1, negative_count: 0, net_impact_cny: "150.50", verdict: "AVOIDED_RISK"},
      {id: "EXIT_HOLD", label: "动态退出与跌停受阻", catalog_rules: 5, active_rules: 1, triggers: 1, decided: 1, positive_count: 0, negative_count: 1, net_impact_cny: "-30.00", verdict: "MISSED_PROFIT"},
    ],
    totals: {catalog_rules: 18, active_rules: 2, triggers: 2, unique_triggers: 2, decided: 2, positive_count: 1, negative_count: 1, neutral_count: 0, pending_count: 0, entry_net_impact_cny: "150.50", r2_net_impact_cny: "0.00", dynamic_exit_net_impact_cny: "0.00", exit_hold_net_impact_cny: "-30.00", total_net_impact_cny: "120.50"},
    rules: [
      {rule_id: "STK_CHASE_GAIN_HARD", category: "CHASE_QUOTE_SCORING", category_label: "盘中禁追高与报价时效", name: "锁榜前盘中涨幅超限硬剔除", condition: "主板涨幅 >7%", mechanism: "ENTRY_BLOCK", diagnostic: false, live_status_label: "尚未接入", triggers: 1, unique_targets: 1, decided: 1, positive_count: 1, negative_count: 0, mean_t1_return: "-0.0120", mean_eval_return: "-0.0150", net_impact_cny: "150.50", verdict: "AVOIDED_RISK"},
      {rule_id: "STK_EXIT_HOLD_LIMIT", category: "EXIT_HOLD", category_label: "动态退出与跌停受阻", name: "跌停待出延迟卖出", condition: "跌停无卖盘", mechanism: "EXIT_HOLD", diagnostic: false, live_status_label: "尚未接入", triggers: 1, unique_targets: 1, decided: 1, positive_count: 0, negative_count: 1, mean_t1_return: "-0.0200", mean_eval_return: "-0.0300", net_impact_cny: "-30.00", verdict: "MISSED_PROFIT"},
    ],
    events: [
      {trade_date: "2026-12-25", slot: "10:35", rule_id: "STK_CHASE_GAIN_HARD", category: "CHASE_QUOTE_SCORING", etf: "512800.SH", symbol: "600036.SH", regime: "BEAR_DEFENSE", stage: "锁榜前禁追高", detail: "盘中涨幅超禁追高上限", ref_price: "38.500", t1_return: "-0.0120", eval_return: "-0.0150", touch_first: "STOP", rule_impact_cny: "150.50", dedup_primary: true, verdict: "AVOIDED_RISK"},
      {trade_date: "2026-12-25", slot: "13:05", rule_id: "STK_EXIT_HOLD_LIMIT", category: "EXIT_HOLD", etf: "512800.SH", symbol: "000001.SZ", regime: "BEAR_DEFENSE", stage: "跌停待出", detail: "跌停无卖盘延迟卖出", ref_price: "10.000", t1_return: "-0.0200", eval_return: "-0.0300", touch_first: "EXIT_PENDING_LIMIT_DOWN", rule_impact_cny: "-30.00", dedup_primary: false, verdict: "MISSED_PROFIT"},
    ],
  },
});
test("个股逐笔按筛选结果分页，翻页不重复请求", async () => {
  const {screen, context} = loadPage();
  const data = srtFixture();
  data.impacts.events = Array.from({length:51}, (_,i) => ({...data.impacts.events[0],symbol:"标的-"+i+"号"}));
  let calls = 0;
  await context.window.renderStockRuleTracking({screen,apiRoot:"/api/v2/workspace",isCurrent:()=>true,
    api:async()=>{calls++;return data;}});
  const pager = () => findAll(screen,n=>n.className.includes("rule-event-pager"))[0];
  const table = () => byTestId(screen,"srt-event-table").textContent;
  const click = label => findAll(pager(),n=>n.textContent===label)[0].events.click[0]();
  assert.ok(table().includes("标的-19号") && !table().includes("标的-20号"));
  click("末页");
  assert.ok(table().includes("标的-50号") && !table().includes("标的-39号"));
  const size = pager().children[0];
  size.value = "50";
  size.events.change[0]();
  assert.ok(table().includes("标的-49号") && !table().includes("标的-50号"));
  click("下一页");
  assert.ok(table().includes("标的-50号") && !table().includes("标的-49号"));
  assert.equal(calls,1);
});
async function openSrt() {
  const {screen, context} = loadPage();
  await context.window.renderStockRuleTracking({screen, apiRoot: "/api/v2/workspace", isCurrent: () => true, api: async () => srtFixture()});
  return {screen, context};
}
const srtCols = (screen, id) => byTestId(screen, id).children[0].children[0].children[0].children.length;

test("srt paper header: ≤30-char conclusion + badge + four KPIs; long intro and threshold basis sink into folds", async () => {
  const {screen} = await openSrt();
  const concl = byTestId(screen, "srt-conclusion");
  assert.ok(concl.textContent.length <= 30, concl.textContent);
  assert.equal(concl.textContent, "两榜同股 1/2 · 净贡献 +120.50");
  const badge = byTestId(screen, "srt-badge");
  assert.equal(badge.textContent, "就绪");
  assert.ok(!badge.className.includes("badge-abnormal"));
  assert.equal(byTestId(screen, "srt-kpis").children.length, 4);
  assert.equal(byTestId(screen, "srt-impacts-kpis").children.length, 4);
  const caliber = byTestId(screen, "srt-caliber");
  assert.equal(caliber.tagName, "details");
  assert.ok(!caliber.open);
  assert.ok(caliber.textContent.includes("参照「ETF交易规则追踪」口径"));
  assert.ok(caliber.textContent.includes("双边 30bp"));
  const impactsCaliber = byTestId(screen, "srt-impacts-caliber");
  assert.equal(impactsCaliber.tagName, "details");
  assert.ok(impactsCaliber.textContent.includes("ETF 日线诊断门限 · 门限 v1 · 策略 v225-20261225"));
  const restriction = byTestId(screen, "srt-restriction-fold");
  assert.equal(restriction.tagName, "details");
  assert.ok(!restriction.open);
  assert.ok(restriction.textContent.includes("+120.50"));
});

test("srt keeps every table within seven columns (four-track diff stays three)", async () => {
  const {screen} = await openSrt();
  assert.equal(srtCols(screen, "srt-diff-table"), 3);
  assert.equal(srtCols(screen, "srt-track-table"), 7);
  assert.equal(srtCols(screen, "srt-bucket-table"), 7);
  assert.equal(srtCols(screen, "srt-rule-table"), 7);
  assert.equal(srtCols(screen, "srt-event-table"), 7);
});

test("srt colors: risk verdict independent plum, numbers red-up/green-down, dedup note folded into impact cell", async () => {
  const {screen} = await openSrt();
  const danger = findAll(screen, (n) => n.className && n.className.includes("sp-pill") && n.textContent === "净丢失利润")[0];
  assert.ok(danger, "MISSED_PROFIT verdict pill exists");
  assert.ok(danger.className.includes("sp-pill-danger"), "风控负向独立梅紫");
  const up = findAll(screen, (n) => n.className && n.className.includes("sp-up") && n.textContent === "+150.50")[0];
  assert.ok(up, "正值正红");
  const down = findAll(screen, (n) => n.className && n.className.includes("sp-down") && n.textContent === "-30.00")[0];
  assert.ok(down, "负值负绿");
  const kpiMetric = findAll(byTestId(screen, "srt-kpis"), (n) => n.tagName === "strong" && n.textContent === "+120.50")[0];
  assert.ok(kpiMetric.className.includes("sp-up"), "置顶净贡献用涨跌色");
  assert.ok(screen.textContent.includes("同日重复·未累加"));
  assert.ok(screen.textContent.includes("600036.SH"));
});

test("srt impacts show dual-sided avoided risk, missed profit, and pending T+1 counts within 7 columns", async () => {
  const {screen, context} = loadPage();
  const data = srtFixture();
  data.impacts.totals.avoided_risk_cny = "300.00";
  data.impacts.totals.missed_profit_cny = "-120.00";
  data.impacts.totals.total_net_impact_cny = "180.00";
  data.impacts.categories[0].avoided_risk_cny = "300.00";
  data.impacts.categories[0].missed_profit_cny = "-120.00";
  data.impacts.rules[0].decided = 0;
  data.impacts.rules[0].avoided_risk_cny = "0.00";
  data.impacts.rules[0].missed_profit_cny = "0.00";
  data.impacts.rules[0].t1_avoided_count = 1;
  data.impacts.rules[0].t1_missed_count = 1;
  await context.window.renderStockRuleTracking({screen, apiRoot: "/api/v2/workspace", isCurrent: () => true, api: async () => data});
  const text = screen.textContent;
  assert.ok(text.includes("+300.00") && text.includes("-120.00"));
  assert.ok(text.includes("T+1 避跌 1 / 踏空 1"));
  assert.ok(text.includes("锁榜前盘中涨幅超限硬剔除（T+1 避跌 1 / 踏空 1）"));
  const ruleTable = byTestId(screen, "srt-rule-table");
  assert.equal(ruleTable.children[0].children[0].children[0].children.length, 7);
});

test("srt and login share the paper research tokens scoped by body class", () => {
  const cssText = readFileSync(new URL("../web/style.css", import.meta.url), "utf8");
  const tokenBlock = cssText.split(":is(body.page-data-updates")[1].split("}")[0];
  assert.ok(tokenBlock.includes("body.page-stock-rule-tracking"), "个股交易规则追踪纳入纸感令牌");
  assert.ok(tokenBlock.includes("body.page-login"), "登录页纳入纸感令牌");
  assert.ok(/--paper:\s*#faf6ee/.test(tokenBlock), "暖纸底");
  assert.ok(/--up:\s*#b3341f/.test(tokenBlock), "正红");
  assert.ok(/--down:\s*#2f7d4f/.test(tokenBlock), "负绿");
  assert.ok(cssText.includes("body.page-login .login-panel"), "登录卡片按页作用域");
  assert.ok(cssText.includes("body.page-login #login-status:not(:empty)"), "登录错误独立成色");
  const spCss = readFileSync(new URL("../web/stock-penetration.css", import.meta.url), "utf8");
  assert.ok(spCss.includes(":is(body.page-stock-penetration, body.page-stock-rule-tracking)"), "两页共用 sp-* 纸感规则");
  assert.ok(spCss.includes("body.page-stock-rule-tracking .sp-restriction-fold"), "限制折叠按页作用域");
});

function dualFixture() {
  const at="2026-12-25T09:41:11+08:00";
  const frame={at,key:"report:1:1",report:{slot:"09:35",id:"r",cutoff:"2026-12-25T09:35:11+08:00"},
    data:{calls:{QUOTE:1},shared:{},cached:{},requests:[],errors:[]},depth:[],regime:"RANGE_ROTATION",
    valid:1,count:1,initial:1,leaders:{PURE:"601398.SH"}};
  return {mode:"paper",experiment:"x",accounts:{},frames:[frame],selected:frame.key,
    ranks:{"601398.SH":{code:"601398.SH",etf:"510230.SH",sources:["510230.SH"],floor:67,
      PURE_rank:1,FUSED_rank:1,PURE_reason:"SUBMIT",FUSED_reason:"WAIT_DEPTH",E:86,F:79}},
    comparison:{verdict:"WAIT_SAMPLE",days:1,disagreements:0,tracks:{}},
    events:[{at,track:"PURE",kind:"FILL",side:"BUY",quantity:600,price:"8.94",code:"601398.SH",order:"o"}]};
}
test("动态榜显示共用补采和单户原因，切榜无额外请求",async()=>{
  const {screen,context}=loadPage();
  let count=0;
  const api=async path=>{
    count++;
    if(path.includes("/coverage"))return {status:"OK",dual:dualFixture(),status_source_gate:{},funnel:{},r2:{}};
    return path.includes("/runs")?{items:[]}:penMetrics;
  };
  await context.window.renderStockResearch({screen,apiRoot:"",isCurrent:()=>true,api});
  const panel=byTestId(screen,"dual-ranking");
  assert.match(panel.textContent,/报价 1 次/);
  assert.match(panel.textContent,/报单/);
  const sel=findAll(panel,n=>n.tagName==="select")[0];
  sel.value="FUSED";
  await sel.events.change[0]();
  assert.match(panel.textContent,/候补待补档/);
  assert.equal(count,3);
});
test("双户逐笔与原四轨区分显示，单次读库",async()=>{
  const {screen,context}=loadPage();
  let count=0;
  const api=async()=>{ count++;return {...srtFixture(),dual:dualFixture()}; };
  await context.window.renderStockRuleTracking({screen,apiRoot:"",isCurrent:()=>true,api});
  const panel=byTestId(screen,"dual-tracking");
  assert.match(panel.textContent,/继续积累样本/);
  assert.match(panel.textContent,/601398.SH/);
  assert.match(panel.textContent,/8.94/);
  assert.equal(count,1);
});

function boardFixture(account="FUSED", mode="FORWARD", date="2026-12-30"){
  const timeline=[{day:"2026-12-29",pnl:"0.00",nav:"50000",opening:"50000",cumulative:"0",opportunities:0},
    {day:"2026-12-30",pnl:null,nav:null,opening:"50000",cumulative:null,opportunities:1}];
  const a={kpis:{nav:account==="FUSED"?"49997.55":"50200",positions:1,orders:0,today:{},period:{},stale:["S"]},
    state:"模拟验证",timeline};
  return {namespace:"ns",today:"2026-12-30",experiments:["x"],versions:[],gaps:[],
    effective_filters:{mode,experiment:"x",focus_date:date,account_id:account,span:"20",consensus_only:"0"},
    watermark:{versions:{summary:"vs",ledger:"vl",candidates:"vc"}},daily_timeline:timeline,
    account_kpis:mode==="FORWARD"?a.kpis:{},accounts:mode==="FORWARD"?{PURE:a,FUSED:a}:{},
    alerts:mode==="FORWARD"?[{label:"估值待复核",count:1,tab:"positions"}]:[],pending:[],positions:[],
    trades:{},validation:[],opportunities:{items:[],empty:"数据未齐",count:0,stock_days:1,distinct:1,candidates:0,blocked:0,filled:0}};
}
const labeled=(screen,label)=>findAll(screen,n=>n.getAttribute?.("aria-label")===label)[0];
const clickText=(screen,label)=>findAll(screen,n=>n.tagName==="button"&&n.textContent===label)[0].events.click[0]();
async function changeBoard(screen,label,value){
  const sel=labeled(screen,label);
  sel.value=value;
  await sel.events.change[0]();
}

test("board 显示独立账户、告警、零值柱和历史日联动，回放隐藏资金",async()=>{
  const {screen,context}=loadPage();
  const api=async path=>{
    const q=new URLSearchParams(path.split("?")[1]);
    return boardFixture(q.get("account_id")||"FUSED",q.get("mode")||"FORWARD",q.get("focus_date")||undefined);
  };
  await context.window.renderStockPenetration({screen,api,apiRoot:"",isCurrent:()=>true});
  for(const key of ["sp-conclusion","sp-badge","sp-kpis","sp-alerts","sp-caliber"])assert.ok(byTestId(screen,key));
  assert.match(screen.textContent,/49997.55/);
  assert.match(screen.textContent,/数据未齐/);
  assert.match(screen.textContent,/估值待复核/);
  assert.equal(findAll(screen,n=>n.tagName==="rect").length,1);
  await labeled(screen,"2026-12-29 入选 0 只").events.click[0]();
  assert.match(screen.textContent,/机会 · 2026-12-29/);
  await clickText(screen,"回到今日");
  assert.match(screen.textContent,/今日机会/);
  await changeBoard(screen,"模拟账户","PURE");
  assert.match(screen.textContent,/50200/);
  await changeBoard(screen,"数据模式","REPLAY");
  assert.match(screen.textContent,/回放模式/);
  assert.doesNotMatch(screen.textContent,/50200|当前持仓|成交记录/);
  await changeBoard(screen,"数据模式","FORWARD");
  assert.equal(labeled(screen,"模拟账户").value,"PURE");
});

test("board 丢弃迟到的切户响应，409 后须刷新再导出",async()=>{
  const {screen,context}=loadPage();
  let finish, exports=0;
  const api=async path=>{
    if(path.includes("/export?")){
      exports++;
      assert.match(path,/version=vs/);
      throw new Error("数据已更新，请刷新后重新导出");
    }
    if(path.includes("account_id=PURE"))return new Promise(resolve=>{finish=()=>resolve(boardFixture("PURE"));});
    return boardFixture();
  };
  await context.window.renderStockPenetration({screen,api,apiRoot:"",isCurrent:()=>true});
  const slow=changeBoard(screen,"模拟账户","PURE");
  await changeBoard(screen,"导出","summary.csv");
  assert.equal(exports,0);
  await changeBoard(screen,"模拟账户","FUSED");
  finish();await slow;
  assert.match(screen.textContent,/49997.55/);
  assert.doesNotMatch(screen.textContent,/50200/);
  await changeBoard(screen,"导出","summary.csv");
  assert.match(screen.textContent,/数据已更新，请刷新后重新导出/);
  await changeBoard(screen,"导出","summary.csv");
  assert.equal(exports,1);
});

test("board 共识与资格、部分成交撤余、简称缺失分别呈现",async()=>{
  const {screen,context}=loadPage();
  const d=boardFixture();
  d.opportunities.items.push({code:"600392.SH",etf:"516150.SH",selected:true,evaluation:"双榜共识",reason:"SUBMIT",
    orders:[{order:"a",filled:300,submitted:500,cancelled:200}],benchmark:{label:"日线参考",daily_rate:"0.1"},
    hits:[],sources:[],rate:"0.02"});
  await context.window.renderStockPenetration({screen,api:async()=>d,apiRoot:"",isCurrent:()=>true});
  for(const s of ["名称待补","双榜共识","报单","已成 300 / 委托 500，余量已撤","日线参考"])assert.ok(screen.textContent.includes(s));
  assert.doesNotMatch(screen.textContent,/超额/);
});
