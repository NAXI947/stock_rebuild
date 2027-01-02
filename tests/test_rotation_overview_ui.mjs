import test from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import {readFileSync} from "node:fs";

class Element {
  constructor(tag, doc) {
    this.tagName = tag;
    this.ownerDocument = doc;
    this.children = [];
    this.parent = null;
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.className = "";
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this._text = "";
    const self = this;
    this.classList = {
      add(...xs) { self.className = [...new Set([...self.className.split(/\s+/).filter(Boolean), ...xs])].join(" "); },
      remove(...xs) { self.className = self.className.split(/\s+/).filter(x => x && !xs.includes(x)).join(" "); },
      contains(x) { return self.className.split(/\s+/).includes(x); },
      toggle(x, on) { const has = this.contains(x); if (on === true || (on === undefined && !has)) this.add(x); else if (on === false || has) this.remove(x); },
    };
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(""); }
  set textContent(v) { this._text = String(v ?? ""); this.children = []; }
  append(...nodes) {
    for (const n of nodes) {
      if (n === null || n === undefined || n === "") continue;
      if (typeof n === "string" || typeof n === "number") {
        const t = this.ownerDocument.createTextNode(String(n)); t.parent = this; this.children.push(t);
      } else { n.parent = this; this.children.push(n); }
    }
  }
  prepend(...nodes) { this.children.unshift(...nodes.map(n => typeof n === "string" ? this.ownerDocument.createTextNode(n) : n)); }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "class") this.className = String(v); }
  getAttribute(k) { return this.attributes[k]; }
  addEventListener(name, fn) { (this.listeners[name] ??= []).push(fn); }
  async dispatch(name, ev = {}) { for (const fn of this.listeners[name] || []) await fn({currentTarget: this, target: this, preventDefault(){}, ...ev}); }
  createTHead() { const t = this.ownerDocument.createElement("thead"); this.append(t); return t; }
  createTBody() { const t = this.ownerDocument.createElement("tbody"); this.append(t); return t; }
  insertRow() { const r = this.ownerDocument.createElement("tr"); this.append(r); return r; }
  insertCell() { const c = this.ownerDocument.createElement("td"); this.append(c); return c; }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.children) {
        if (matches(c, sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  contains(node) { if (this === node) return true; return this.children.some(c => c.contains?.(node)); }
}
function matches(el, sel) {
  const m = sel.match(/^\[data-testid="([^"]+)"\]$/);
  if (m) return el.dataset?.testid === m[1];
  if (sel.startsWith(".")) return el.classList?.contains(sel.slice(1));
  return el.tagName === sel;
}

const settle = () => new Promise(r => setImmediate(r));
const DAYS = ["2026-12-25","2026-12-28","2026-12-29","2026-12-30","2026-12-31"];
const SLOTS = ["09:35","10:35","13:05","14:05","14:30"];

function mkMatrix(activeDays, streakBase = 1) {
  const mx = {};
  for (const d of DAYS) {
    mx[d] = {};
    for (const [i, s] of SLOTS.entries()) {
      if (d === "2026-12-30" && s === "09:35") mx[d][s] = {c:"缺",k:"missing",n:0,carried:false,ch:null,reasons:[]};
      else if (activeDays.includes(d)) mx[d][s] = {c:i===0&&d===activeDays[0]?"新":"强",k:i===0&&d===activeDays[0]?"new":"strengthen",n:i===0&&d===activeDays[0]?0:Math.min(5,streakBase+i),carried:false,ch:String(0.01+i*0.005),reasons:["放量走强"]};
      else mx[d][s] = {c:"·",k:"idle",n:0,carried:false,ch:null,reasons:[]};
    }
  }
  return mx;
}

function mkHeld(count) {
  const items = [];
  const specs = [
    ["kaipanla:801085","人工智能","515980.SH","ALERT","REDUCE","12.4","-0.0022"],
    ["kaipanla:801001","芯片","159995.SZ","INFLIGHT","BUY","14.0","0.0008"],
    ["kaipanla:801346","智能电网","159326.SZ","NORMAL",null,"18.5","0.0018"],
    ["kaipanla:801088","有色金属","512400.SH","NORMAL",null,"13.5","0.0024"],
    ["kaipanla:801071","保险","515080.SH","NORMAL",null,"10.0","0.0002"],
    ["kaipanla:801159","机器人","562500.SH","NORMAL",null,"6.0","0.0010"],
    ["kaipanla:801530","中字头","515088.SH","NORMAL",null,"5.0","0.0005"],
  ];
  for (let i = 0; i < count; i++) {
    const [sid, name, etf, tier, action, wt, slope] = specs[i];
    items.push({
      sector_id: sid, name, etf, etf_name: name + "ETF",
      status: action === "BUY" ? "WAIT_BUY" : "OPEN",
      tier, action, block: null, weight_pct: wt, return_pct: action === "BUY" ? null : "1.82",
      budget: action === "BUY" ? "7000" : null, elapsed_days: 1, max_days: 5,
      stop_gap_pct: "2.4", trail_gap_pct: null, weak_days: tier === "ALERT" ? 1 : 0,
      slope_3m: slope, latest_change: "0.025", matrix: mkMatrix(DAYS.slice(-3)), active_days: DAYS.slice(-3),
      t1_locked: i === 2, light_notes: [],
    });
  }
  return {
    items, count, holding_count: items.filter(x=>x.status!=="WAIT_BUY").length,
    pending_count: items.filter(x=>x.status==="WAIT_BUY").length,
    alert_count: items.filter(x=>x.tier==="ALERT").length,
    inflight_count: items.filter(x=>x.tier==="INFLIGHT").length,
    normal_count: items.filter(x=>x.tier==="NORMAL").length,
    slot_cap: count <= 2 ? 2 : 5, ratio_pct: count ? "68.4" : "0.0",
    recent_closed_count: count === 0 ? 1 : 0,
    recent_closed: count === 0 ? [{etf:"512480.SH",name:"半导体ETF",sector_id:"kaipanla:801001",closed_at:"2026-12-30T14:50:00+08:00",return_pct:"2.35"}] : [],
    regime: count <= 2 ? "BEAR_DEFENSE" : "BULL_OFFENSE",
    recommended_layout: count === 0 ? "empty" : count <= 2 ? "cards" : "table",
  };
}

function mkOverview(heldCount = 5) {
  return {
    environment: "test", slots: SLOTS,
    reports: [{id:"r1",at:"2026-12-31T14:30:20+08:00",status:"PARTIAL",slot:"14:30",summary:"摘要"}],
    round_sectors: [], rotation_window: [], rotation: {}, cycles: [],
    qmt_summary: null, market: {observed_at:"2026-12-31T14:32:00+08:00",quality:{etf_quote_count:46}},
    review_report: {directory:"/r",filename:"latest.json",report_at:null,saved_at:null,request:null},
    rotation_board: {
      window_days: 5, default_window: 5, all_trade_dates: DAYS, trade_dates: DAYS, slots: SLOTS, light_slots: ["10:05","11:05","13:35","14:50"],
      cadence: {
        regime: heldCount <= 2 ? "BEAR_DEFENSE" : "BULL_OFFENSE", slot_cap: heldCount <= 2 ? 2 : 5,
        risk: {state:"NORMAL", metrics:{up_ratio:"0.542", board_up_ratio:"0.618"}},
        depth: {fast_depth:true, etf_quote_count:46, sync_state:"LIVE_ONLINE"},
        scan: {status:"READY", source_minute:"14:32", slope_watch_count:2, diff:{NEW:1}},
        rounds: {published:24, expected:25, missing:[{day:"2026-12-30",slot:"09:35",status:"MISSING"}], light_recorded:3, light_total:4, news_published:6, news_total:6},
        active_sectors: 2, persistent_sectors: 1,
      },
      timelines: {
        days: DAYS.map(d => ({day:d, slots:SLOTS.map(s => ({slot:s, status:d==="2026-12-30"&&s==="09:35"?"MISSING":"PUBLISHED"}))})),
        lights: [{slot:"10:05",state:"RECORDED"},{slot:"11:05",state:"RECORDED"},{slot:"13:35",state:"RECORDED"},{slot:"14:50",state:"PENDING"}],
        news: [], latest: "2026-12-31",
        intraday_timeline: [
          {type:"FORMAL",label:"R1",slot:"09:35",status:"PUBLISHED"},
          {type:"RELEASE",label:"早盘放行",slot:"09:41:15",status:"MARKER"},
          {type:"LIGHT",label:"轻1",slot:"10:05",status:"RECORDED"},
          {type:"LUNCH",label:"午休折叠",slot:"11:30",status:"FOLD",range:"11:30–13:00"},
          {type:"LIGHT",label:"退出观察",slot:"14:50",status:"PENDING"},
        ],
      },
      held: mkHeld(heldCount),
      opportunities: [
        {sector_id:"kaipanla:803023",name:"AI应用",active_days:DAYS.slice(1),latest_change:"0.0415",slope:{"1m":"0.001","3m":"0.0028","5m":"0.004"},scan_category:"SLOPE_WATCH",matrix:mkMatrix(DAYS.slice(1)),trend:[{day:"2026-12-28",slot:"14:30",v:0.01},{day:"2026-12-31",slot:"14:30",v:0.0415}],carrier:{etf:"515230.SH",name:"软件ETF",rank:1},gate:{state:"SKIP_CHASE",reason:"+4.15%"},light_notes:[]},
        {sector_id:"kaipanla:801999",name:"一日游",active_days:["2026-12-31"],latest_change:"0.012",slope:{"1m":null,"3m":null,"5m":null},scan_category:null,matrix:mkMatrix(["2026-12-31"]),trend:[],carrier:null,gate:{state:"UNEVALUATED"},light_notes:[]},
      ],
      opportunity_total: 2,
    },
  };
}

function mkDetail(sectorId = "kaipanla:803023", days = 5) {
  const shown = DAYS.slice(-days);
  return {
    sector_id: sectorId, name: sectorId === "kaipanla:801085" ? "人工智能" : "AI应用",
    window_days: days, all_trade_dates: DAYS, trade_dates: shown, slots: SLOTS, light_slots: ["10:05","11:05","13:35","14:50"],
    active_days: shown, held: sectorId === "kaipanla:801085", regime: "BULL_OFFENSE", risk: {state:"NORMAL",metrics:{up_ratio:"0.542"}},
    matrix: mkMatrix(shown),
    series: shown.flatMap(d => SLOTS.map((s,i) => ({day:d,slot:s,status:"PUBLISHED",change:0.01+i*0.005,excess:0.005+i*0.002,median:0.005,low:-0.01,high:0.03,kind:i===0?"new":"strengthen",char:i===0?"新":"强"}))),
    notes: Object.fromEntries(shown.map(d => [d, [
      {slot:"09:35",type:"FORMAL",status:"PUBLISHED",char:"新",kind:"new",count:0,reasons:[d + " 早盘放量"]},
      {slot:"13:35",type:"LIGHT",status:"RECORDED",note:d + " 轻轮观察平稳"},
    ]])),
    carrier: {code:"515230.SH",name:"软件ETF",role:"CANDIDATE",price:0.852,day_gain:0.0588,spread_pct:0.11,bid1:"0.851",ask1:"0.852",bid1_depth:42000,ask1_depth:31000,daily:{ma20_gap_pct:4.2,atr20_pct:2.45,coverage:20},vwap_series:[{at:"09:35:00",price:0.81,vwap:0.805},{at:"14:30:00",price:0.852,vwap:0.838}],latest_vwap:0.838},
    checks: [
      {rule:"系统性风险红灯",threshold:"红灯禁买",actual:"NORMAL",verdict:"PASS"},
      {rule:"禁追高上限",threshold:"< 1.8%",actual:"+4.15%",verdict:"BLOCK"},
    ],
    held_shortcuts: [{sector_id:"kaipanla:801085",name:"人工智能",etf:"515980.SH",status:"OPEN"}],
    opportunity_shortcuts: [{sector_id:"kaipanla:803023",name:"AI应用"}],
  };
}

function harness(heldCount) {
  const nodes = new Map(), calls = [];
  const doc = {
    body: {className:""},
    createElement(tag){ return new Element(tag, this); },
    createElementNS(_ns, tag){ return new Element(tag, this); },
    createTextNode(t){ const n = new Element("#text", this); n.textContent = t; return n; },
    getElementById(id){ if(!nodes.has(id)) nodes.set(id, new Element("div", this)); return nodes.get(id); },
    querySelectorAll(){ return []; },
    querySelector(){ return null; },
  };
  const fetch = async url => {
    calls.push(url);
    if (url.includes("/rotation-sector?")) {
      const u = new URL("http://x" + url);
      return {ok:true, json:async()=>mkDetail(u.searchParams.get("sector_id"), Number(u.searchParams.get("days")||5))};
    }
    return {ok:true, json:async()=>mkOverview(heldCount)};
  };
  const ctx = vm.createContext({
    window:{scrollTo(){}}, document:doc, Node:Element, Intl, Date, URL, URLSearchParams, fetch,
    setTimeout, clearTimeout, navigator:{},
  });
  vm.runInContext(readFileSync(new URL("../web/app.js", import.meta.url), "utf8"), ctx);
  ctx.fixture = mkOverview(heldCount);
  vm.runInContext("state.token='tok';state.page='overview';state.view=fixture;resetOverviewUI();renderOverview();", ctx);
  return {screen: doc.getElementById("screen"), calls, ctx};
}

test("overview defaults to 5d matrix and switches smoothly to 3d and 1d without extra fetches", async () => {
  const {screen, calls} = harness(5);
  assert.equal(screen.querySelector('[data-testid="rot-window-5"]').getAttribute("aria-pressed"), "true");
  assert.ok(screen.textContent.includes("24/25 轮"));
  assert.ok(screen.textContent.includes("缺 1 轮"));
  // Default filter shows persistent (>=3d) only: AI应用 visible, 一日游 hidden
  const opp = screen.querySelector('[data-testid="rot-opportunity-cabin"]');
  assert.ok(opp.textContent.includes("AI应用"));
  assert.ok(!opp.textContent.includes("一日游"));
  // Show all
  await screen.querySelector('[data-testid="opp-filter-all"]').dispatch("click");
  assert.ok(screen.querySelector('[data-testid="rot-opportunity-cabin"]').textContent.includes("一日游"));
  // Switch to 3d
  await screen.querySelector('[data-testid="rot-window-3"]').dispatch("click");
  assert.equal(screen.querySelector('[data-testid="rot-window-3"]').getAttribute("aria-pressed"), "true");
  assert.ok(screen.querySelector('[data-testid="rot-opportunity-cabin"]').textContent.includes("3 天 15 轮"));
  // Switch to 1d -> 9-node interleaved rail
  await screen.querySelector('[data-testid="rot-window-1"]').dispatch("click");
  assert.ok(screen.querySelector('[data-testid="rot-timeline"]').textContent.includes("9 节点交错时间轴"));
  assert.ok(screen.querySelector('[data-testid="rot-timeline"]').textContent.includes("早盘放行"));
  assert.equal(calls.length, 0);
});

test("held cabin adapts dynamically for 0, 2, 5, and 7 positions", async () => {
  // 0 positions -> empty single strip with closed preview toggle
  const h0 = harness(0);
  const c0 = h0.screen.querySelector('[data-testid="rot-held-cabin"]');
  assert.equal(c0.dataset.layout, "empty");
  assert.ok(c0.textContent.includes("空仓 (0 只)"));
  await c0.querySelector(".rot-detail-link").dispatch("click");
  assert.ok(h0.screen.querySelector('[data-testid="rot-held-cabin"]').textContent.includes("半导体ETF"));

  // 2 positions -> cards
  const h2 = harness(2);
  assert.equal(h2.screen.querySelector('[data-testid="rot-held-cabin"]').dataset.layout, "cards");
  assert.ok(h2.screen.querySelector('[data-testid="rot-held-cabin"]').textContent.includes("人工智能"));

  // 5 positions -> table with alert/inflight pinned & filter toggles
  const h5 = harness(5);
  const c5 = h5.screen.querySelector('[data-testid="rot-held-cabin"]');
  assert.equal(c5.dataset.layout, "table");
  assert.ok(c5.textContent.includes("预警"));
  assert.ok(c5.textContent.includes("在途"));
  assert.ok(!h5.screen.querySelector('[data-testid="rot-held-scroll"]').classList.contains("is-capped"));

  // 7 positions -> capped scrolling container
  const h7 = harness(7);
  assert.ok(h7.screen.querySelector('[data-testid="rot-held-scroll"]').classList.contains("is-capped"));
});

test("clicking 详情 opens C detail penetration view, switches days/sectors, and returns", async () => {
  const {screen, calls} = harness(2);
  const oppBtn = screen.querySelector('[data-testid="rot-opportunity-cabin"]').querySelector('[data-testid="rot-open-detail"]');
  await oppBtn.dispatch("click");
  await settle();
  assert.ok(calls.some(u => u.includes("/rotation-sector?sector_id=kaipanla%3A803023&days=5")));
  const dv = screen.querySelector('[data-testid="rot-detail-view"]');
  assert.ok(dv);
  assert.ok(dv.textContent.includes("5 日 × 5 轮二维穿透表"));
  assert.ok(dv.textContent.includes("515230.SH 软件ETF"));
  assert.ok(dv.textContent.includes("BLOCK"));
  assert.ok(dv.textContent.includes("PASS"));
  // Switch to held sector shortcut
  const heldShortcut = dv.querySelector(".is-held");
  await heldShortcut.dispatch("click");
  await settle();
  assert.ok(calls.some(u => u.includes("sector_id=kaipanla%3A801085")));
  assert.ok(screen.querySelector('[data-testid="rot-detail-view"]').textContent.includes("人工智能"));
  // Return to main board
  const backBtn = screen.querySelector('[data-testid="rot-detail-view"]').querySelector(".rot-detail-link");
  await backBtn.dispatch("click");
  assert.ok(screen.querySelector('[data-testid="rot-opportunity-cabin"]'));
});
