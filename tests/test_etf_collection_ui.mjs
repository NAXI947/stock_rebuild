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
  async fire(name) {
    for (const fn of this.events[name] || []) await fn({});
  }
}

const walk = (root, ok) => [...(ok(root) ? [root] : []), ...root.children.flatMap(c => walk(c, ok))];
const button = (root, text) => walk(root, n => n.tagName === "button" && n.textContent.includes(text))[0];
const tableRows = (root, heading) => {
  const card = walk(root, n => n.tagName === "section" && n.children[0]?.textContent.startsWith(heading))[0];
  return walk(card, n => n.tagName === "tbody")[0]?.children ?? [];
};

function etf(code, name, scope, state, extra = {}) {
  return {
    code, name, scope, state, tier: null, held: scope === "HELD", pending: false, days: 20, expected: 20, missing: [],
    missing_count: 0, pending_last: false, latest: "2026-12-15", collected_at: "2026-12-16T05:01:10+08:00", list_date: null,
    atr20: "0.021500", atr_as_of: "2026-12-15", atr_lag: 0, atr_days: 20, trend: "READY", receipt: "READY",
    receipt_at: "2026-12-16T05:02:00+08:00", receipt_mode: "eod_history", receipt_error: null, ...extra,
  };
}

function sample() {
  return {
    meta: {
      environment: "production", namespace: "stock-v4:prod:baseline", generated_at: "2026-12-16T09:40:00+08:00",
      mapping_version: "maintained-abc", today: "2026-12-16", trading_day: true, overview_available: true,
      window: { first: "2026-11-18", last: "2026-12-15", sessions: 20, due: true },
    },
    verdict: {
      state: "BAD", bad: 1, warn: 1,
      issues: [
        { level: "BAD", key: "etf_daily", label: "ETF 日线与除权因子", text: "20 日齐全 2 只，入库落后于窗口 1 只",
          details: ["持仓、待买或可开仓池内缺日线：515880.SH 通信ETF"] },
        { level: "WARN", key: "aum", label: "ETF 规模与份额", text: "最新规模日期 2026-12-11，3 只已核验", details: [] },
      ],
    },
    datasets: [
      { key: "etf_daily", label: "ETF 日线与除权因子", source: "TickFlow", cadence: "交易日 05:00，10:00 与 14:15 补缺", status: "BAD",
        summary: "20 日齐全 2 只，入库落后于窗口 1 只", complete: 2, total: 5, latest: "2026-12-15",
        collected_at: "2026-12-16T05:01:10+08:00", details: ["持仓、待买或可开仓池内缺日线：515880.SH 通信ETF"] },
      { key: "aum", label: "ETF 规模与份额", source: "Tushare etf_share_size", cadence: "交易日 10:00", status: "WARN",
        summary: "最新规模日期 2026-12-11，3 只已核验", complete: 3, total: 5, latest: "2026-12-11", collected_at: null, details: [] },
      { key: "calendar", label: "交易日历", source: "Tushare trade_cal", cadence: "每 7 天核对", status: "OK",
        summary: "覆盖至 2027-12-31，今天是交易日", complete: null, total: null, latest: "2027-12-31", collected_at: null, details: [] },
    ],
    etfs: [
      etf("515880.SH", "通信ETF", "ENTRY", "GAP", { days: 18, missing: ["2026-12-14", "2026-12-15"], missing_count: 2,
        latest: "2026-12-11", atr20: null, atr_as_of: null, atr_days: 18, trend: "UNKNOWN", receipt: "UNAVAILABLE",
        receipt_error: "CONNECTION_FAILED" }),
      etf("512480.SH", "半导体ETF", "HELD", "READY"),
      etf("159039.SZ", "新上市ETF", "ENTRY", "NEW_LISTING", { days: 6, expected: 6, list_date: "2026-12-07", atr20: null,
        atr_as_of: null, atr_days: 6, trend: "UNKNOWN" }),
      // Rows arrive without their empty fields.
      { code: "160629.SZ", name: "某LOF", scope: "ADMITTED", state: "SOURCE_EMPTY", days: 0, expected: 20,
        missing: ["2026-11-18"], missing_count: 20, trend: "UNKNOWN", receipt: "EMPTY", receipt_at: "2026-12-16T05:02:00+08:00",
        receipt_mode: "eod_history" },
      { code: "511010.SH", name: "国债ETF", scope: "CATALOG", state: "READY", days: 20, expected: 20, trend: "READY",
        latest: "2026-12-15", collected_at: "2026-12-16T05:01:10+08:00" },
    ],
    schedule: [
      { day: "2026-12-16", operator_runs: 0, cells: [
        { mode: "eod_history", label: "05:00 日线补采", state: "SUCCEEDED", attention: false, job_id: "lr-backfill-1", text: "ETF历史统计：日线就绪1441只" },
        { mode: "market", label: "10:00 主维护", state: "UPCOMING", attention: false, job_id: null, text: "" },
        { mode: "retry", label: "14:15 缺项复核", state: "UPCOMING", attention: false, job_id: null, text: "" }] },
      { day: "2026-12-15", operator_runs: 1, cells: [
        { mode: "eod_history", label: "05:00 日线补采", state: "MISSED", attention: true, job_id: null, text: "" },
        { mode: "market", label: "10:00 主维护", state: "PARTIAL", attention: false, job_id: "lr-backfill-2", text: "板块与ETF资料：资料更新24项" },
        { mode: "retry", label: "14:15 缺项复核", state: "PARTIAL", attention: true, job_id: "lr-backfill-3", text: "ETF历史统计：日线就绪0只，待补2只" }] },
    ],
    jobs: [
      { job_id: "lr-backfill-1", mode: "eod_history", mode_label: "05:00", operator: false, status: "SUCCEEDED",
        scheduled_date: "2026-12-16", business_date: "2026-12-15", requests_used: 16, request_budget: 96, error_code: null,
        created_at: "2026-12-16T05:00:01+08:00", started_at: "2026-12-16T05:00:02+08:00", finished_at: "2026-12-16T05:01:30+08:00",
        elapsed_seconds: 88, phase: "COMPLETE", planned: 1589, history: { products: 1589, states: { READY: 1441 } },
        notes: ["ETF历史统计：日线就绪1441只，来源无数据146只"], issues: [], issue_count: 0, attention: false },
      { job_id: "lr-backfill-9", mode: "operator_history", mode_label: "手动补采", operator: true, status: "PARTIAL",
        scheduled_date: "2026-12-15", business_date: "2026-12-15", requests_used: 2, request_budget: 96, error_code: null,
        created_at: "2026-12-15T17:38:00+08:00", started_at: "2026-12-15T17:38:01+08:00", finished_at: "2026-12-15T17:38:20+08:00",
        elapsed_seconds: 19, phase: "COMPLETE", planned: 148, history: null,
        notes: [], issues: ["ETF历史统计：日线就绪2只，待补1只"], issue_count: 1, attention: true },
    ],
    backfill: { allowed: true, reason: null, targets: 148, batches: 1, requests: 2, used_today: 1, daily_limit: 6, active: null },
  };
}

function open(respond) {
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
    JSON, String, Number, Object, Array, Set, Promise, Intl, Math, Date,
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; }, clearTimeout: () => {},
  });
  vm.runInContext(readFileSync(new URL("../web/admin-charts.js", import.meta.url), "utf8"), context);
  vm.runInContext(readFileSync(new URL("../web/etf-collection.js", import.meta.url), "utf8"), context);
  const calls = [];
  const screen = new Node("div");
  const api = async (path, method = "GET", body) => {
    calls.push([method, path, body]);
    return respond(method, path, body);
  };
  const done = window.renderEtfCollection({
    screen, api, apiRoot: "/api/v2/workspace", newRequestId: () => "11111111-2222-4333-8444-555555555555", isCurrent: () => true,
  });
  return { screen, calls, done, blobs, timers };
}

test("shows the verdict, every dataset, the schedule and the pool rows without inline styles", async () => {
  const { screen, done, calls, timers } = open(() => sample());
  await done;
  assert.deepEqual(calls, [["GET", "/api/v2/workspace/etf-collection", undefined]]);
  assert.match(screen.textContent, /需处理 1 项 · 需关注 1 项/);
  assert.match(screen.textContent, /2026-12-15 的日线已到采集时间/);
  assert.equal(tableRows(screen, "数据集概览").length, 3);
  assert.equal(walk(screen, n => n.tagName === "tr" && n.classList.contains("em-row--manual-medium")).length, 2);  // aum, operator job
  const schedule = tableRows(screen, "定时维护执行情况");
  assert.equal(schedule.length, 2);
  assert.match(schedule[1].textContent, /没有执行.*完成，资料轮换中.*部分完成.*1 次/);
  // Default scope: held, pending and the entry pool; the fault row is first and marked.
  const etfs = tableRows(screen, "ETF 日线明细");
  assert.deepEqual(etfs.map(row => row.children[0].textContent.slice(0, 9)), ["515880.SH", "512480.SH", "159039.SZ"]);
  assert.ok(etfs[0].classList.contains("em-row--manual-high"));
  assert.match(etfs[0].textContent, /入库落后.*缺 2026-12-14 等 2 日.*18\/20.*档位默认值.*可用 18\/20 日.*请求失败/);
  assert.match(etfs[1].textContent, /持仓.*20 日齐全.*2\.15%.*实测，截至 2026-12-15.*20 日收盘齐全/);
  assert.match(etfs[2].textContent, /上市 2026-12-07/);
  assert.ok(walk(screen, n => n.tagName === "svg").length >= 5);
  assert.equal(tableRows(screen, "维护任务记录").length, 2);
  assert.match(tableRows(screen, "维护任务记录")[1].textContent, /手动补采.*部分完成.*2 \/ 96.*19 秒.*待补1只/);
  assert.equal(timers.length, 0);                                       // nothing to poll without a running job
});

test("filters by scope, state and text, jumps from the verdict and exports the filtered rows", async () => {
  const { screen, done, blobs } = open(() => sample());
  await done;
  const selects = () => walk(screen, n => n.tagName === "select");
  const codes = () => tableRows(screen, "ETF 日线明细").map(row => row.children[0].textContent.slice(0, 9));
  selects()[0].value = "ALL";
  await selects()[0].fire("change");
  assert.equal(codes().length, 5);
  selects()[0].value = "ADMITTED";
  await selects()[0].fire("change");
  assert.deepEqual(codes(), ["515880.SH", "512480.SH", "159039.SZ", "160629.SZ"]);
  const lof = tableRows(screen, "ETF 日线明细")[3];
  assert.match(lof.textContent, /来源无数据.*缺 2026-11-18 等 20 日.*0\/20.*不在可开仓池.*不足，按未知放行.*来源无数据/);
  selects()[1].value = "NO_ATR";
  await selects()[1].fire("change");
  assert.deepEqual(codes(), ["515880.SH", "159039.SZ"]);                 // only where an entry can happen
  selects()[1].value = "LIMIT";
  await selects()[1].fire("change");
  assert.deepEqual(codes(), ["159039.SZ", "160629.SZ"]);
  const search = walk(screen, n => n.tagName === "input")[0];
  search.value = "lof";
  await search.fire("input");
  assert.deepEqual(codes(), ["160629.SZ"]);
  assert.match(screen.textContent, /共 1 只 · 第 1\/1 页/);

  await button(screen, "查看缺口产品").fire("click");
  assert.deepEqual(codes(), ["515880.SH"]);
  assert.deepEqual(selects().map(node => node.value), ["ALL", "FAULT"]);
  await button(screen, "导出当前筛选 CSV").fire("click");
  assert.ok(blobs.at(-1).startsWith("\ufeff代码,名称,范围"));
  assert.match(blobs.at(-1), /515880\.SH,通信ETF,可开仓池,入库落后,18,20,2026-12-14 2026-12-15,2026-12-11/);
  assert.equal(blobs.at(-1).split("\r\n").length, 2);
});

test("backfill asks for confirmation, posts one request id and polls while the job runs", async () => {
  let state = sample();
  const { screen, done, calls, timers } = open((method, path) => {
    if (method === "POST") {
      state = sample();
      state.backfill = { ...state.backfill, allowed: false, reason: "MAINTENANCE_ACTIVE", used_today: 2,
        active: { job_id: "lr-backfill-10", status: "QUEUED", mode: "operator_history" } };
      return { run_id: "lr-backfill-10", state: "QUEUED" };
    }
    assert.equal(path, "/api/v2/workspace/etf-collection");
    return state;
  });
  await done;
  assert.match(screen.textContent, /有 148 只产品的 25 日窗口不完整.*分 1 批采集，约 2 次请求；今日已手动补采 1\/6 次/);
  assert.equal(button(screen, "确认提交"), undefined);
  await button(screen, "补采缺口日线").fire("click");
  await button(screen, "取消").fire("click");
  assert.equal(calls.length, 1);
  await button(screen, "补采缺口日线").fire("click");
  await button(screen, "确认提交").fire("click");
  assert.deepEqual(calls[1].slice(0, 2), ["POST", "/api/v2/workspace/etf-collection/backfill"]);
  assert.equal(JSON.stringify(calls[1][2]), '{"request_id":"11111111-2222-4333-8444-555555555555"}');
  assert.equal(calls[2][0], "GET");
  assert.match(screen.textContent, /补采任务已提交，当前排队中/);
  assert.match(screen.textContent, /维护任务排队中，页面每 5 秒刷新一次进度/);
  assert.equal(button(screen, "补采缺口日线").disabled, true);
  assert.deepEqual(timers.map(timer => timer.ms), [5000]);

  state = sample();                                                    // the job finished: polling stops
  await timers[0].fn();
  assert.equal(calls.length, 4);
  assert.equal(timers.length, 1);
  assert.equal(button(screen, "补采缺口日线").disabled, false);
});

test("a refused backfill explains why and a blocked gate disables the button", async () => {
  const blocked = sample();
  blocked.backfill = { ...blocked.backfill, allowed: false, reason: "MAINTENANCE_WINDOW" };
  const first = open(() => blocked);
  await first.done;
  assert.equal(button(first.screen, "补采缺口日线").disabled, true);
  assert.match(first.screen.textContent, /正处于定时维护窗口，本窗口的任务会采集同一批产品/);

  const second = open(method => {
    if (method === "POST") throw new Error("BACKFILL_DAILY_LIMIT");
    return sample();
  });
  await second.done;
  await button(second.screen, "补采缺口日线").fire("click");
  await button(second.screen, "确认提交").fire("click");
  assert.match(second.screen.textContent, /提交失败：今日手动补采次数已用完/);
  assert.equal(second.calls.length, 2);

  const failed = open(() => { throw new Error("WORKSPACE_UNAVAILABLE"); });
  await failed.done;
  assert.match(failed.screen.textContent, /采集状态读取失败：WORKSPACE_UNAVAILABLE/);
});

const byTestId = (root, id) => walk(root, n => n.dataset && n.dataset.testid === id)[0];

test("paper header: ≤30-char conclusion, badge, four KPIs; version and namespace sink into the caliber fold", async () => {
  const { screen, done } = open(() => sample());
  await done;
  const conclusion = byTestId(screen, "ec-conclusion");
  assert.ok(conclusion.textContent.length <= 30, conclusion.textContent);
  assert.equal(conclusion.textContent, "需处理 1 项 · 需关注 1 项");
  assert.ok(byTestId(screen, "ec-badge").className.includes("badge-abnormal"));
  const kpis = byTestId(screen, "ec-kpis");
  assert.equal(kpis.children.length, 4);
  assert.equal(byTestId(screen, "ec-kpi-bad").children[1].textContent, "1");
  assert.ok(byTestId(screen, "ec-kpi-bad").children[1].className.includes("abnormal"));
  assert.equal(byTestId(screen, "ec-kpi-ready").children[1].textContent, "1/3");
  assert.equal(byTestId(screen, "ec-kpi-backfill").children[1].textContent, "1/6");
  const caliber = byTestId(screen, "ec-caliber");
  assert.equal(caliber.tagName, "details");
  assert.ok(caliber.textContent.includes("maintained-abc"));
  const chip = walk(caliber, n => n.className.includes("id-chip")).find(n => n.children[0].title === "stock-v4:prod:baseline");
  assert.ok(chip);
  assert.equal(chip.children[0].textContent, "stock-v4…line");
  assert.equal(chip.children[1].textContent, "复制");
  // 映射版本不再出现在页头胶囊里。
  const header = walk(screen, n => n.tagName === "header")[0];
  assert.ok(!header.textContent.includes("映射版本"));
});

test("detail table keeps 7 columns, long receipt errors truncate with copy, and job records fold away", async () => {
  const { screen, done } = open(() => sample());
  await done;
  const wrap = byTestId(screen, "ec-etf-table");
  const headRow = wrap.children[0].children[0].children[0];
  assert.equal(headRow.children.length, 7);
  const chip = walk(screen, n => n.className.includes("id-chip")).find(n => n.children[0].title === "CONNECTION_FAILED");
  assert.ok(chip);
  assert.equal(chip.children[0].textContent, "CONNECTI…ILED");
  assert.equal(chip.children[1].textContent, "复制");
  const jobs = byTestId(screen, "ec-jobs");
  const body = jobs.children[1];
  assert.ok(body.className.includes("ec-folded"));
  assert.equal(tableRows(screen, "维护任务记录").length, 2);   // 折叠仍保留 DOM
  const toggle = walk(jobs, n => n.tagName === "button" && n.textContent === "展开记录")[0];
  await toggle.fire("click");
  assert.ok(!body.className.includes("ec-folded"));
  assert.equal(toggle.textContent, "收起记录");
  assert.equal(toggle.attributes["aria-expanded"], "true");
});
