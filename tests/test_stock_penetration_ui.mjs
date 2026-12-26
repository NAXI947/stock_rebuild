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
  await context.window.renderStockPenetration({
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
  await context.window.renderStockPenetration({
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
  await context.window.renderStockPenetration({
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
      agreement: {primary_runs: 2, ranked_runs: 2, pure_fused_same: 1, top_weight_fused_same: 0},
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
  assert.ok(text.includes("当前因果门限底座 · 门限 v1 · 策略 v225-20261225"));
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
  await context.window.renderStockPenetration({screen, apiRoot: "/api/v2/workspace", isCurrent: () => true, api});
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
