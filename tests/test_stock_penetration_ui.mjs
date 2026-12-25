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
