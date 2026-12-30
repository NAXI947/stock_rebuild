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
    this.checked = false;
    this.hidden = false;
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
      if (node) {
        node.parent = this;
        this.children.push(node);
      }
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
  async fire(name) {
    for (const fn of this.events[name] || []) await fn({});
  }
}

const walk = (root, ok) => [...(ok(root) ? [root] : []), ...root.children.flatMap(c => walk(c, ok))];
const byText = (root, text) => walk(root, n => n.tagName === "button" && n.textContent.includes(text))[0];

function sampleOverview() {
  return {
    meta: {
      environment: "test",
      namespace: "stock-v4:test:baseline",
      generated_at: "2026-12-12T12:00:00+08:00",
      mapping_version: "maintained-abc123",
      mapping_available_at: "2026-12-12T10:10:00+08:00",
      taxonomy_version: "tax-v1",
      taxonomy_pair_count: 1,
      taxonomy_sector_count: 1,
      candidate_pool_version: "candidate-pool-d4-v1",
      entry_exposure_floor: "0.15",
      turnover_window_days: ["2026-12-10", "2026-12-11"],
      policy_warning: null,
      latest_maintenance: {
        job_id: "job-1",
        status: "PARTIAL",
        mode: "market",
        business_date: "2026-12-11",
        requests_used: 48,
        request_budget: 120,
        finished_at: "2026-12-12T10:15:00+08:00",
      },
    },
    kpis: {
      products: { total: 4, admitted: 3, rejected: 1, with_weights: 2, missing_strategy_weights: 1, static_ready: 2, entry_ready: 1, held_count: 1, pending_buy_count: 0 },
      sectors: { total: 2, usable_members: 2, invalid_members: 0, entry_ready: 1, static_only_low_turnover: 0, broad_total: 1, broad_attributed: 0, broad_blocked_ge15: 1, low_exposure_or_no_weight: 0 },
      weights: { total: 2, complete: 2, partial: 0, invalid_or_future: 0, pending_new_evidence: 0 },
      qmt_whitelist: { sync_state: "FRESH", snapshot_at: "2026-12-12T11:30:00+08:00", account_alias: "hermes-auto", allowed_count: 1, in_admitted_count: 1, in_entry_ready_count: 1, missing_active_strategy_count: 1, non_strategy_overlap_count: 0 },
      manual: {
        high_count: 2,
        medium_count: 1,
        total_count: 3,
        by_category: [
          { category: "BROAD_SECTOR_TAXONOMY", label: "大板块待人工登记产业归属", severity: "HIGH", count: 1 },
          { category: "QMT_ACTIVE_NOT_ALLOWED", label: "QMT 实盘白名单冲突", severity: "HIGH", count: 1 },
          { category: "MAINT_PENDING_AUTO", label: "维护队列自动重试中", severity: "MEDIUM", count: 1 },
        ],
      },
    },
    charts: {
      whitelist_funnel: [
        { key: "total", label: "全目录 ETF", count: 4, pct_of_total: 100, tone: "unknown", note: "" },
        { key: "admitted", label: "策略准入白名单", count: 3, pct_of_total: 75, tone: "brand", note: "" },
        { key: "entry_ready", label: "动态成交额达标（可开仓）", count: 1, pct_of_total: 25, tone: "ok", note: "" },
      ],
      rejection_breakdown: [
        { key: "NAME_BOND_MONEY", label: "债券 / 货币类剔除", stage: "ADMISSION", count: 1, tone: "unknown" },
      ],
      sector_status_breakdown: [
        { key: "ENTRY_READY", label: "已完成穿透（可开仓）", count: 1, pct: 50, tone: "ok", needs_manual: false },
        { key: "BROAD_UNATTRIBUTED", label: "大板块待人工登记产业归属", count: 1, pct: 50, tone: "danger", needs_manual: true },
      ],
      manual_breakdown: [
        { category: "BROAD_SECTOR_TAXONOMY", label: "大板块待人工登记产业归属", severity: "HIGH", count: 1 },
        { category: "QMT_ACTIVE_NOT_ALLOWED", label: "QMT 实盘白名单冲突", severity: "HIGH", count: 1 },
        { category: "MAINT_PENDING_AUTO", label: "维护队列自动重试中", severity: "MEDIUM", count: 1 },
      ],
    },
    tables: {
      manual_actions: [
        { id: "taxonomy:kaipanla:801", category: "BROAD_SECTOR_TAXONOMY", category_label: "大板块待人工登记产业归属", severity: "HIGH", target_code: "kaipanla:801", target_name: "人工智能大板块", metric_text: "成员 320 · 最高暴露 45.0%", detail_text: "被 BROAD_SECTOR_UNATTRIBUTED 拦截", action_hint: "登记产业归属" },
        { id: "qmt:512480.SH", category: "QMT_ACTIVE_NOT_ALLOWED", category_label: "QMT 实盘白名单冲突", severity: "HIGH", target_code: "512480.SH", target_name: "半导体ETF", metric_text: "模拟:持仓中 / 实盘:非策略持仓", detail_text: "未在 allowed_etfs 内", action_hint: "更新 pos-sync.config.json" },
        { id: "maint:weights:399266.SZ", category: "MAINT_PENDING_AUTO", category_label: "维护队列自动重试中", severity: "MEDIUM", target_code: "weights:399266.SZ", target_name: "weights:399266.SZ", metric_text: "重试 2 次", detail_text: "等待自动重采", action_hint: "观察下次维护" },
      ],
      sectors: [
        { sector_id: "kaipanla:801", name: "人工智能大板块", member_count: 320, as_of_date: "2026-12-11", usable_members: true, is_broad: true, taxonomy_registered: false, status: "BROAD_UNATTRIBUTED", needs_manual: true, ready_etf_count: 0, static_etf_count: 0, max_exposure_pct: 45, top_etfs: [], blocked_candidates: [{ index_code: "399975.SZ", known_exposure: "0.45" }], blocked_count: 1 },
        { sector_id: "kaipanla:802", name: "半导体", member_count: 60, as_of_date: "2026-12-11", usable_members: true, is_broad: false, taxonomy_registered: false, status: "ENTRY_READY", needs_manual: false, ready_etf_count: 1, static_etf_count: 1, max_exposure_pct: 60, top_etfs: ["512480.SH"], blocked_candidates: [], blocked_count: 0 },
      ],
      whitelist: [
        { code: "512480.SH", name: "半导体ETF", index_code: "H30184.CSI", index_name: "中华半导体芯片", list_status: "L", etf_type: "纯境内", price_limit_ratio: "0.1", admitted: true, reject_reason: null, weight_state: "COMPLETE", weight_as_of: "2026-12-11", tier: "ENTRY_READY", matched_sector_count: 1, top_sector: "半导体", top_exposure_pct: 60, turnover_days: 5, mean_amount_cny: "120000000.00", turnover_status: "READY", in_sim_active: true, in_qmt_allowed: false, needs_manual: true },
        { code: "511010.SH", name: "国债ETF", index_code: "000012.SH", index_name: "国债指数", list_status: "L", etf_type: "纯境内", price_limit_ratio: null, admitted: false, reject_reason: "债券 / 货币类剔除", weight_state: "MISSING", weight_as_of: null, tier: "REJECTED", matched_sector_count: 0, top_sector: null, top_exposure_pct: null, turnover_days: 0, mean_amount_cny: null, turnover_status: "NOT_CHECKED", in_sim_active: false, in_qmt_allowed: false, needs_manual: false },
      ],
      qmt_comparison: [
        { code: "512480.SH", name: "半导体ETF", in_qmt_allowed: false, in_strategy_admitted: true, in_entry_ready: true, sim_state: "持仓中", qmt_position_bucket: "非策略持仓", qmt_shares: 1000, status: "ACTIVE_NOT_IN_QMT", needs_manual: true, note: "模拟盘活跃标的未加入 QMT allowed_etfs" },
      ],
    },
  };
}

function open(respond) {
  const blobs = [];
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
    constructor(parts, opts) {
      this.parts = parts;
      this.opts = opts;
      blobs.push(parts.join(""));
    }
  }
  const MockURL = { createObjectURL: () => "blob:test-url", revokeObjectURL: () => {} };
  const context = vm.createContext({ window, document, Blob: FakeBlob, URL: MockURL, JSON, String, Number, Object, Array, Set, Promise, Intl, encodeURIComponent, Math, Date, setTimeout });
  vm.runInContext(readFileSync(new URL("../web/admin-charts.js", import.meta.url), "utf8"), context);
  vm.runInContext(readFileSync(new URL("../web/etf-mapping.js", import.meta.url), "utf8"), context);
  const calls = [];
  const screen = new Node("div");
  const api = async path => {
    calls.push(path);
    return respond(path);
  };
  const done = window.renderEtfMapping({ screen, api, apiRoot: "/api/v2/workspace", isCurrent: () => true });
  return { screen, calls, done, blobs };
}

test("renders SVG gauges/charts without inline style and highlights manual review items", async () => {
  const { screen, done, calls } = open(path => {
    if (path === "/api/v2/workspace/etf-mapping") return sampleOverview();
    throw new Error("unexpected path " + path);
  });
  await done;
  assert.deepEqual(calls, ["/api/v2/workspace/etf-mapping"]);
  const svgs = walk(screen, n => n.tagName === "svg");
  assert.ok(svgs.length >= 8);
  assert.match(screen.textContent, /需人工核验重点提醒：重点核验 2 项/);
  const highRows = walk(screen, n => n.tagName === "tr" && n.classList.contains("em-row--manual-high"));
  assert.equal(highRows.length, 2);
});

test("supports tab switching, filtering, and BOM CSV downloads", async () => {
  const { screen, done, calls, blobs } = open(path => {
    if (path === "/api/v2/workspace/etf-mapping") return sampleOverview();
    if (path.includes("/etf-mapping/export")) {
      return { dataset: "sectors", generated_at: "2026-12-12T12:00:00+08:00", columns: ["板块", "状态"], rows: [["人工智能大板块", "待登记"]] };
    }
    throw new Error("unexpected path " + path);
  });
  await done;
  await byText(screen, "板块穿透明细 (2)").fire("click");
  assert.match(screen.textContent, /人工智能大板块/);
  assert.match(screen.textContent, /半导体/);

  const checkbox = walk(screen, n => n.tagName === "input" && n.type === "checkbox")[0];
  checkbox.checked = true;
  await checkbox.fire("change");
  assert.match(screen.textContent, /人工智能大板块/);

  await byText(screen, "导出板块穿透明细").fire("click");
  assert.equal(calls.at(-1), "/api/v2/workspace/etf-mapping/export?dataset=sectors");
  assert.ok(blobs.at(-1).startsWith("\ufeff"));
  assert.match(blobs.at(-1), /"板块","状态"|板块,状态/);
});

test("renders governance_note cleanly for rule-excluded broad sectors without inline styles", async () => {
  const sample = sampleOverview();
  sample.tables.sectors.push({
    sector_id: "kaipanla:801999",
    name: "超跌",
    member_count: 420,
    as_of_date: "2026-12-11",
    usable_members: true,
    is_broad: true,
    taxonomy_registered: false,
    status: "NO_QUALIFIED_ETF",
    needs_manual: false,
    ready_etf_count: 0,
    static_etf_count: 0,
    max_exposure_pct: null,
    top_etfs: [],
    blocked_candidates: [],
    blocked_count: 0,
    governance_note: "状态/综合标签或宽基板块，按归属规则不登记单一行业指数",
  });
  const { screen, done } = open(path => {
    if (path === "/api/v2/workspace/etf-mapping") return sample;
    throw new Error("unexpected path " + path);
  });
  await done;
  await byText(screen, "板块穿透明细 (3)").fire("click");
  assert.match(screen.textContent, /按规则不登记产业归属/);
  assert.match(screen.textContent, /状态\/综合标签或宽基板块，按归属规则不登记单一行业指数/);
});

const byTestId = (root, id) => walk(root, n => n.dataset && n.dataset.testid === id)[0];
const openOverview = () => open(path => {
  if (path === "/api/v2/workspace/etf-mapping") return sampleOverview();
  throw new Error("unexpected path " + path);
});

test("paper header: ≤30-char conclusion, badge, four KPIs; meta sinks into the caliber fold", async () => {
  const { screen, done } = openOverview();
  await done;
  const conclusion = byTestId(screen, "em-conclusion");
  assert.ok(conclusion.textContent.length <= 30, conclusion.textContent);
  assert.equal(conclusion.textContent, "重点核验 2 项 · 待关注 1 项");
  assert.ok(byTestId(screen, "em-badge").className.includes("badge-abnormal"));
  const kpis = byTestId(screen, "em-kpis");
  assert.equal(kpis.children.length, 4);
  assert.equal(byTestId(screen, "em-kpi-admitted").children[1].textContent, "3/4");
  assert.equal(byTestId(screen, "em-kpi-sectors").children[1].textContent, "1/2");
  assert.equal(byTestId(screen, "em-kpi-weights").children[1].textContent, "2/2");
  assert.equal(byTestId(screen, "em-kpi-manual").children[1].textContent, "2");
  assert.ok(byTestId(screen, "em-kpi-manual").children[1].className.includes("abnormal"));
  const caliber = byTestId(screen, "em-caliber");
  assert.equal(caliber.tagName, "details");
  const chip = walk(caliber, n => n.className.includes("id-chip")).find(n => n.children[0].title === "maintained-abc123");
  assert.ok(chip);
  assert.equal(chip.children[0].textContent, "maintain…c123");
  assert.equal(chip.children[1].textContent, "复制");
  assert.ok(caliber.textContent.includes("开仓暴露门槛"));
  // 元信息条不再出现在页头。
  const header = walk(screen, n => n.tagName === "header")[0];
  assert.ok(!header.textContent.includes("映射版本"));
});

test("keeps 2 donuts + funnel + sector chart, folds extra charts; every tab table ≤7 columns", async () => {
  const { screen, done } = openOverview();
  await done;
  assert.equal(byTestId(screen, "em-gauges").children.length, 2);
  assert.ok(byTestId(screen, "em-funnel"));
  assert.ok(byTestId(screen, "em-sector-chart"));
  const more = byTestId(screen, "em-more-charts");
  assert.equal(more.tagName, "details");
  // 折叠仍保留权重/核验圆环与原因/待办图（DOM 不删除）。
  assert.ok(walk(more, n => n.tagName === "svg").length >= 4);
  const cols = () => byTestId(screen, "em-detail-table").children[0].children[0].children[0].children.length;
  assert.equal(cols(), 5);                                  // 需人工核验清单
  await byText(screen, "板块穿透明细 (2)").fire("click");
  assert.equal(cols(), 6);                                  // 板块穿透明细
  await byText(screen, "ETF 交易白名单 (2)").fire("click");
  assert.equal(cols(), 6);                                  // ETF 交易白名单
  await byText(screen, "QMT 实盘白名单对照 (1)").fire("click");
  assert.equal(cols(), 6);                                  // QMT 实盘白名单对照
});
