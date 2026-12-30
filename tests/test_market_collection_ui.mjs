import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { test } from "node:test";

class Node {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this._text = "";
    this.className = "";
    this.dataset = {};
    this.attributes = {};
    this.events = {};
    this.value = "";
    this.disabled = false;
    this.hidden = false;
    this.checked = false;
    this.open = false;
    this.colSpan = 1;
    this.tabIndex = -1;
    this.clicked = 0;
    this.classList = {
      toggle: (name, on) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean));
        if (on ?? !set.has(name)) set.add(name);
        else set.delete(name);
        this.className = [...set].join(" ");
      },
      contains: name => this.className.split(/\s+/).includes(name),
    };
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node) this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  set textContent(value) {
    this.children = [];
    this._text = String(value);
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join("");
  }
  setAttribute(name, value) {
    if (name === "style") throw new Error("Inline style attribute is forbidden by CSP");
    this.attributes[name] = String(value);
  }
  addEventListener(name, fn) {
    (this.events[name] ??= []).push(fn);
  }
  click() {
    this.clicked++;
  }
  scrollIntoView() {}
  querySelector(selector) {
    const match = /^\[data-testid=(.+)\]$/.exec(selector);
    if (!match) return null;
    return walk(this, n => n.dataset && n.dataset.testid === match[1])[0] ?? null;
  }
  async fire(name, ev = {}) {
    for (const fn of this.events[name] || []) await fn(ev);
  }
}

const walk = (root, ok) => [...(ok(root) ? [root] : []), ...root.children.flatMap(c => walk(c, ok))];
const byTestId = (root, id) => walk(root, n => n.dataset && n.dataset.testid === id)[0];
const button = (root, text) => walk(root, n => n.tagName === "button" && n.textContent.includes(text))[0];
const cls = n => n.className || n.attributes?.class || "";

function item(code, extra = {}) {
  return {
    code, name: "样本" + code, asset_type: "stock", role: "候选", parents: ["512480.SH"], parent: "512480.SH",
    state: "ISSUE", label: "个股报价超时", tone: "warning", reason: "QUOTE_STALE",
    diag_codes: ["STOCK_STALE"], primary_diag: "STOCK_STALE", evidence_status: "FULL",
    clocks: { source: "2026-12-28T10:42:10+08:00", received: "2026-12-28T10:42:11+08:00",
      available: "2026-12-28T10:42:12+08:00", decision: "2026-12-28T10:42:33+08:00",
      segments: [1, 1, 21], total: 23, negative: false, missing: [] },
    skew: 20, skew_threshold: 5, provider: "TickFlow", reuse: "直采", reuse_note: "本帧请求回执",
    daily_status: "COMPLETE", intraday_status: "UNOBSERVED", gate_result: "PASS",
    report_id: "octop-mc-sample", frame_key: "report:110:3", batch_id: "b2", request_id: "k1",
    rule_version: "SIM_TEMPLATE_V1", depth_required: false, depth_usable: false,
    instrument_required: false, instrument_usable: false,
    detail: { reasons: [], evidence: {}, diag: null, parent_diag: null, weight: "0.05", adv5: "50000000", E: null, floor: 67 },
    ...extra,
  };
}

function sample() {
  return {
    meta: {
      as_of: "2026-12-28T10:43:00+08:00", environment: "test", ns: "stock-v4:test:mc", trade_date: "2026-12-28",
      market_phase: "HISTORY", current_mode: "observe", scheduled_mode: null, experiment: "dual-v1.1:baseline",
      selected_report: { fk: 110, id: "octop-mc-sample", slot: "10:35", status: "LOCKED" },
      selected_frame: { key: "report:110:3", at: "2026-12-28T10:42:33+08:00", count: 37, valid: 11 },
      reports: [{ fk: 110, id: "octop-mc-sample", slot: "10:35", status: "LOCKED" }],
      frames: [{ key: "report:110:3", at: "2026-12-28T10:42:33+08:00", count: 37, valid: 11 }],
      windows: { cards: "2026-12-28", funnel: "report:110:3", logs: ["2026-12-25", "2026-12-26", "2026-12-28"],
        holdings: null, holdings_source: "historical_events" },
      audit_coverage: { covered: ["tickflow:dual:QUOTE"], uncovered: ["tickflow:quotes"], unattributed: 1 },
      rule_version: "SIM_TEMPLATE_V1", diag_available: false, snapshot_version: "mc-abc123", empty: null,
      today: "2026-12-30", trading_day: true,
    },
    verdict: { level: "WARN", summary: "1 项异常 · 1 项待核", issue_count: 1, pending_review_count: 1 },
    nodes: [
      { key: "channel", title: "已记账通道", numerator: 2, denominator: 3, unit: "请求回执数", state: "BAD",
        filter_key: "REQUEST_FAILED",
        sub_flags: { started: 0, unknown: 0, shared: 1, etf_only: 1, stock_only: 1, unknown_type: 0,
          audit_coverage: { covered: ["tickflow:dual:QUOTE"], uncovered: ["tickflow:quotes"], unattributed: 1 } },
        by_asset: { etf: { numerator: 1, denominator: 1 }, stock: { numerator: 1, denominator: 2 } } },
      { key: "daily_ref", title: "日级资料", numerator: 4, denominator: 4, unit: "证券", state: "OK",
        filter_key: "DAILY_REF_MISSING",
        sub_flags: { st: "COMPLETE", suspend: "COMPLETE", catalog: { complete: 4, total: 4 }, suspend_note: "Tushare suspend_d 为日级覆盖" },
        by_asset: { etf: { numerator: 1, denominator: 1 }, stock: { numerator: 3, denominator: 3 } } },
      { key: "intraday_feed", title: "盘中行情", numerator: 11, denominator: 37, unit: "有效报价", state: "WARN",
        filter_key: "QUOTE_GAP",
        sub_flags: { parent: { ok: 1, total: 2 }, depth: { required: 2, usable: 1, not_required: 30 },
          intraday_status: "UNOBSERVED", shared_hits: { cached: { QUOTE: 3 }, shared: { QUOTE: 2 } } },
        by_asset: { etf: { numerator: 1, denominator: 2 }, stock: { numerator: 10, denominator: 35 } } },
      { key: "ready_pool", title: "数据就绪", numerator: 11, denominator: 26, unit: "已评估证券", state: "WARN",
        filter_key: "NOT_READY",
        sub_flags: { pending_evaluation: 0, pending_review: 1, daily_ready: 4, quote_ready: 10 },
        by_asset: { stock: { numerator: 11, denominator: 26 }, etf: { numerator: 1, denominator: 2 } } },
    ],
    funnel: {
      layers: [
        { key: "raw_candidates", label: "原始候选", count: 37 },
        { key: "data_complete", label: "基础资料齐全", count: 35 },
        { key: "static_admitted", label: "静态准入通过", count: 26 },
        { key: "quote_ready", label: "报价数据就绪", count: 11 },
      ],
      unevaluated: 0, source_status: "FULL", unexpanded_runs: 0,
      on_demand: { depth: { required: ["000026.SZ"], usable: [], not_required: ["000651.SZ"] },
        instrument: { required: ["000026.SZ"], usable: [], not_required: ["000651.SZ"] } },
      business_exit: { target_page: "stock-penetration", params: { trade_date: "2026-12-28", report_id: "octop-mc-sample" } },
    },
    attribution: {
      primary_counts: [
        { code: "PARENT_ISSUE", label: "母基问题", count: 2, tone: "danger", affected_stocks: 2,
          parent_etfs: ["512480.SH"], merged_codes: ["NO_USABLE_PARENT", "PARENT_STALE"] },
        { code: "EVIDENCE_INCOMPLETE", label: "历史证据待核 · 母基证据缺失", count: 24, tone: "unknown",
          affected_stocks: 24, parent_etfs: ["512480.SH", "516150.SH"] },
        { code: "STOCK_STALE", label: "个股报价超时", count: 1, tone: "warning" },
      ],
      secondary_counts: [{ code: "PAIR_SKEW", label: "股基时间错位", count: 3 }],
    },
    latency_breakdown: {
      unit: "秒", thresholds: { quote: 10, skew: 5 }, sample_count: 35,
      total: { p50: 4, p95: 23, max: 40, count: 35 },
      segments: { source_to_received: { p50: 1, p95: 3, max: 8, count: 35 },
        received_to_available: { p50: 0.5, p95: 2, max: 5, count: 35 },
        available_to_decision: { p50: 2, p95: 18, max: 30, count: 35 } },
      negative_count: 1, missing_count: 2,
    },
    items: {
      rows: [
        item("000026.SZ", { state: "PENDING", label: "历史证据待核", tone: "unknown", primary_diag: "EVIDENCE_INCOMPLETE",
          diag_codes: ["EVIDENCE_INCOMPLETE", "STOCK_STALE"], evidence_status: "PARTIAL", reuse: "未记录", reuse_note: "" }),
        item("000651.SZ"),
      ],
      total: 2, next_cursor: null, page_size: 25, cursor: 0, only_issues: true, issue_code: null, q: "",
    },
    request_logs: {
      days: ["2026-12-25", "2026-12-26", "2026-12-28"], saved: 2, failed: 1, started: 0, unknown: 0,
      shared: 1, unattributed_ns: 1, failure_total: 1,
      failures: [{ run_key: "r3", source: "tickflow:dual:DEPTH", request_key: "k3", status: "FAILED",
        started_at: "2026-12-28T10:41:33+08:00", finished_at: "2026-12-28T10:41:35+08:00", elapsed: 2,
        error: "ProbeError", attribution: "ns", codes: ["000026.SZ"], asset_kinds: ["stock"], day: "2026-12-28" }],
      failure_next_cursor: null,
    },
    etf_legacy: { endpoint: "/api/v2/workspace/etf-collection", backfill_endpoint: "/api/v2/workspace/etf-collection/backfill", available: true },
  };
}

function legacySample() {
  return {
    meta: { environment: "test", namespace: "stock-v4:test:mc", generated_at: "2026-12-28T10:43:00+08:00",
      mapping_version: "maintained-x", today: "2026-12-30", trading_day: true, overview_available: true,
      window: { first: "2026-11-28", last: "2026-12-27", sessions: 20, due: true } },
    verdict: { state: "OK", bad: 0, warn: 0, issues: [] },
    datasets: [{ key: "etf_daily", label: "ETF 日线与除权因子", source: "TickFlow", cadence: "交易日 05:00", status: "OK",
      summary: "20 日齐全 3 只", complete: 3, total: 3, latest: "2026-12-27", collected_at: null, details: [] }],
    etfs: [], schedule: [], jobs: [],
    backfill: { allowed: false, reason: "NO_TARGETS", targets: 0, batches: 0, requests: 0, used_today: 0, daily_limit: 6, active: null },
  };
}

function open(respond, opts = {}) {
  const blobs = [];
  const timers = [];
  const document = {
    createElement: tag => new Node(tag),
    createElementNS: (_ns, tag) => new Node(tag),
    createTextNode: text => {
      const n = new Node("#text");
      n.textContent = text;
      return n;
    },
  };
  const window = {};
  class FakeBlob {
    constructor(parts) {
      blobs.push(parts.join(""));
    }
  }
  const context = vm.createContext({
    window, document, Blob: FakeBlob, URL: { createObjectURL: () => "blob:test", revokeObjectURL: () => {} },
    URLSearchParams, JSON, String, Number, Object, Array, Set, Map, Promise, Intl, Math, Date, encodeURIComponent,
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout: () => {},
  });
  for (const file of ["admin-charts.js", "etf-collection.js", "market-collection.js"]) {
    vm.runInContext(readFileSync(new URL("../web/" + file, import.meta.url), "utf8"), context);
  }
  const calls = [];
  const screen = new Node("div");
  const api = async (path, method = "GET", body, responseType) => {
    calls.push([method, path, body, responseType]);
    return respond(method, path, body, responseType);
  };
  const done = window.renderMarketCollection({
    screen, api, apiRoot: "/api/v2/workspace", newRequestId: () => "req-1",
    navigate: opts.navigate || (() => {}), isCurrent: () => true, initial: opts.initial,
  });
  return { screen, calls, done, blobs, timers };
}

const defaultRespond = (method, path) => {
  if (path.startsWith("/api/v2/workspace/etf-collection")) return legacySample();
  if (path.includes("/market-collection/items")) {
    const data = sample();
    return { items: data.items, snapshot_version: data.meta.snapshot_version };
  }
  if (path.includes("/market-collection/export")) return new (class {})();
  return sample();
};

test("first screen: one aggregate request, ≤30-char conclusion, four cards, six-column table", async () => {
  const { screen, done, calls } = open(defaultRespond);
  await done;
  assert.equal(calls.filter(c => c[1].includes("/market-collection?")).length, 1);
  const conclusion = byTestId(screen, "mc-conclusion");
  assert.ok(conclusion.textContent.length <= 30);
  assert.equal(conclusion.textContent, "1 项异常 · 1 项待核");
  assert.equal(byTestId(screen, "mc-cards").children.length, 4);
  assert.match(byTestId(screen, "mc-card-channel").textContent, /已记账通道.*暂无请求|成功率/);
  assert.match(byTestId(screen, "mc-card-channel").textContent, /2\/3/);
  assert.match(byTestId(screen, "mc-card-daily").textContent, /ST 完整.*停复牌 完整.*目录 4\/4/);
  assert.match(byTestId(screen, "mc-card-intraday").textContent, /报价 11\/37.*母基 1\/2.*五档 1\/2.*盘中状态 未观测/);
  assert.match(byTestId(screen, "mc-card-ready").textContent, /11\/26 已评估.*待评估 0 · 待核 1/);
  const headRow = byTestId(screen, "mc-items-table").children[0].children[0].children[0];
  assert.equal(headRow.children.length, 6);
  assert.match(screen.textContent, /母基问题.*2股 \/ 1ETF/);
  assert.match(screen.textContent, /历史证据待核 · 母基证据缺失.*24股 \/ 2ETF/);
  assert.match(screen.textContent, /分段 P95 严禁相加/);
  // 四时钟条：阈值竖线与三段都在 SVG 内。
  const latency = walk(screen, n => cls(n).includes("mc-latency__svg"));
  assert.ok(latency.length >= 2);
  assert.ok(walk(screen, n => cls(n).includes("mc-latency__threshold")).length >= 1);
});

test("card and attribution clicks filter items with snapshot version; capsule switches reload", async () => {
  const { screen, done, calls } = open(defaultRespond);
  await done;
  await byTestId(screen, "mc-card-daily").fire("click");
  let last = calls.at(-1);
  assert.equal(last[0], "GET");
  assert.match(last[1], /\/market-collection\/items\?/);
  assert.match(last[1], /issue_code=DAILY_REF_MISSING/);
  assert.match(last[1], /snapshot_version=mc-abc123/);
  const bars = walk(screen, n => n.tagName === "g" && cls(n).includes("em-svg-clickable"));
  const parentBar = bars.find(g => g.textContent.includes("母基问题"));
  await parentBar.fire("click");
  assert.match(calls.at(-1)[1], /issue_code=PARENT_ISSUE/);
  const stockCapsule = walk(screen, n => n.tagName === "button" && n.textContent === "个股")[0];
  await stockCapsule.fire("click");
  assert.match(calls.at(-1)[1], /\/market-collection\?.*asset_type=stock/);
});

test("ETF view embeds the legacy collection page with backfill and export intact", async () => {
  const { screen, done, calls } = open(defaultRespond, { initial: { asset_type: "etf" } });
  await done;
  await new Promise(r => setImmediate(r));
  assert.ok(calls.some(c => c[1] === "/api/v2/workspace/etf-collection"));
  const legacy = byTestId(screen, "mc-legacy");
  assert.ok(legacy);
  assert.match(legacy.textContent, /ETF 数据采集/);
  assert.match(legacy.textContent, /手动补采 ETF 日线/);
  assert.ok(button(legacy, "补采缺口日线"));
});

test("only_issues, search and pagination go through /items; stale responses never overwrite", async () => {
  const deferred = [];
  const respond = (method, path) => {
    if (path.includes("/etf-collection")) return legacySample();
    if (path.includes("/market-collection/items")) {
      return new Promise(resolve => deferred.push({ path, resolve }));
    }
    return sample();
  };
  const { screen, done, calls } = open(respond);
  await done;
  const search = walk(screen, n => n.tagName === "input" && n.type === "search")[0];
  search.value = "000026";
  await search.fire("input");
  search.value = "000651";
  await search.fire("input");
  assert.equal(deferred.length, 2);
  const second = sample();
  second.items.rows = [item("000651.SZ")];
  second.items.total = 1;
  deferred[1].resolve({ items: second.items, snapshot_version: "mc-abc123" });
  await new Promise(r => setImmediate(r));
  deferred[0].resolve({ items: { rows: [item("000026.SZ")], total: 1, next_cursor: null }, snapshot_version: "mc-abc123" });
  await new Promise(r => setImmediate(r));
  const codes = walk(byTestId(screen, "mc-items-table"), n => n.tagName === "tr")
    .map(tr => tr.children[0]?.textContent || "").filter(t => t.includes(".S"));
  assert.deepEqual(codes, ["000651.SZ样本000651.SZ候选 · 母基 512480.SH"]);
  assert.match(calls.at(-1)[1], /q=000651/);
});

test("snapshot conflict prompts refresh; export carries filters and version", async () => {
  const respond = (method, path, body, responseType) => {
    if (path.includes("/etf-collection")) return legacySample();
    if (path.includes("/market-collection/items")) throw new Error("数据已更新，请刷新后重新导出");
    if (path.includes("/market-collection/export")) {
      assert.match(path, /snapshot_version=mc-abc123/);
      assert.match(path, /only_issues=true/);
      assert.equal(responseType, "blob");
      return "csv-content";
    }
    return sample();
  };
  const { screen, done, calls } = open(respond);
  await done;
  const search = walk(screen, n => n.tagName === "input" && n.type === "search")[0];
  search.value = "x";
  await search.fire("input");
  await new Promise(r => setImmediate(r));
  assert.match(screen.textContent, /数据已更新，请刷新页面后重试/);
  await button(screen, "导出 CSV").fire("click");
  await new Promise(r => setImmediate(r));
  const exportCall = calls.find(c => c[1].includes("/market-collection/export"));
  assert.ok(exportCall);
  assert.equal(exportCall[3], "blob");
  assert.match(screen.textContent, /已导出当前筛选明细/);
});

test("empty day, green bar and pending-only states render independently", async () => {
  const empty = sample();
  empty.meta.empty = "NO_SAMPLES";
  empty.verdict = { level: "IDLE", summary: "所选日期暂无采集或报告样本", issue_count: 0, pending_review_count: 0 };
  empty.items = { rows: [], total: 0, next_cursor: null, page_size: 25, cursor: 0, only_issues: true, issue_code: null, q: "" };
  const first = open((method, path) => path.includes("/etf-collection") ? legacySample() : empty);
  await first.done;
  assert.match(first.screen.textContent, /所选日期暂无采集或报告样本/);
  assert.match(first.screen.textContent, /2026-12-28/); // 不静默回退日期

  const green = sample();
  green.verdict = { level: "OK", summary: "采集通道与数据就绪正常", issue_count: 0, pending_review_count: 0 };
  green.items = { rows: [], total: 0, next_cursor: null, page_size: 25, cursor: 0, only_issues: true, issue_code: null, q: "" };
  const second = open((method, path) => {
    if (path.includes("/etf-collection")) return legacySample();
    if (path.includes("/market-collection/items")) {
      const data = sample();
      data.items.only_issues = false;
      return { items: data.items, snapshot_version: data.meta.snapshot_version };
    }
    return green;
  });
  await second.done;
  assert.ok(byTestId(second.screen, "mc-greenbar"));
  await button(second.screen, "展开全部").fire("click");
  assert.match(second.calls.at(-1)[1], /only_issues=false/);
});

test("cached view switch keeps the refresh button enabled", async () => {
  const { screen, done } = open(defaultRespond);
  await done;
  const stockCapsule = walk(screen, n => n.tagName === "button" && n.textContent === "个股")[0];
  await stockCapsule.fire("click");
  await new Promise(r => setImmediate(r));
  const allCapsule = walk(screen, n => n.tagName === "button" && n.textContent === "全部")[0];
  await allCapsule.fire("click");
  await new Promise(r => setImmediate(r));
  const refresh = button(screen, "刷新数据");
  assert.ok(refresh, "缓存命中后刷新按钮应恢复为「刷新数据」而非停留在「读取中…」");
  assert.equal(refresh.disabled, false);
});

test("detail drawer exposes raw clocks, ids and evidence; row hover focuses the latency panel", async () => {
  const { screen, done } = open(defaultRespond);
  await done;
  const expand = button(byTestId(screen, "mc-items"), "展开");
  await expand.fire("click");
  const detail = walk(screen, n => n.className.includes("mc-detail"))[0];
  assert.ok(detail);
  assert.match(detail.textContent, /原始时钟：源 2026-12-28T10:42:10/);
  assert.match(detail.textContent, /三段耗时：源→接收 1.000s · 接收→可用 1.000s · 可用→决策 21.000s · 总 23s/);
  assert.match(detail.textContent, /诊断码：EVIDENCE_INCOMPLETE、STOCK_STALE/);
  const chip = walk(detail, n => cls(n).includes("id-chip")).find(n => n.children[0].title === "SIM_TEMPLATE_V1");
  assert.ok(chip);
  assert.equal(chip.children[1].textContent, "复制");
});

test("layout hygiene: compact checkbox, full-width ETF panels, latency focus skips empty clocks", async () => {
  const data = sample();
  data.items.rows = [
    item("159930.SZ", { asset_type: "etf", role: "母 ETF", parents: [], parent: null,
      state: "PENDING", label: "历史证据待核", primary_diag: "EVIDENCE_INCOMPLETE", clocks: null }),
    item("000983.SZ", { state: "PENDING", label: "历史证据待核", primary_diag: "EVIDENCE_INCOMPLETE" }),
  ];
  const { screen, done } = open((method, path) => path.includes("/etf-collection") ? legacySample() : data);
  await done;
  // 复选框标签不继承 admin-field（避免 138x44px 巨型框）。
  const onlyLabel = walk(screen, n => n.tagName === "label" && cls(n).includes("mc-only"))[0];
  assert.ok(onlyLabel);
  assert.equal(cls(onlyLabel).includes("admin-field"), false);
  // 全部视图下 ETF 摘要跨双栏全宽，且不包含字面量伪分隔线文本。
  assert.ok(cls(byTestId(screen, "mc-etf-summary")).includes("mc-span-full"));
  assert.equal(screen.textContent.includes("- - - 业务分界"), false);
  // 首行为无时钟的母 ETF 时，四时钟面板自动聚焦具备 clocks 的异常/待核证券。
  const latencyPanel = byTestId(screen, "mc-latency-panel");
  assert.match(latencyPanel.textContent, /000983\.SZ/);
  assert.ok(walk(latencyPanel, n => cls(n).includes("mc-latency__svg")).length >= 1);

  // ETF 视图下内嵌旧采集页跨双栏全宽。
  const etfRes = open(defaultRespond, { initial: { asset_type: "etf" } });
  await etfRes.done;
  await new Promise(r => setImmediate(r));
  assert.ok(cls(byTestId(etfRes.screen, "mc-legacy")).includes("mc-span-full"));
  assert.ok(cls(byTestId(etfRes.screen, "mc-attribution")).includes("mc-span-full"));
});
