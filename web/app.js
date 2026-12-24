"use strict";

const apiRoot = "/api/v2/workspace";
const backtests = "/api/v2/backtests";
const OVERVIEW_REUSE_MS = 15000;
const state = {token: "", page: "overview", view: null, viewFetchedAt: 0, draft: null, editor: null, parent: null, mode: "auto", timer: null, compareDraftIds: [], autoPeriod: "recent"};
const backtestUI = {tab: "active", q: "", curveMetric: "pnl", focusEtf: ""};
const tradesUI = {tab: "positions", fillQ: "", fillSource: "ALL", fillFee: "ALL", fillPage: 1, fillPageSize: 20, syncState: null};
const panoramaUI = {reload:null, token:"", data:null, slot:null};
const sectorEtfUI = {request:0, timer:null, reload:null, kind:"sectors", q:"", sort:"return_desc", page:1};
const lrDefaults = () => ({min_left:70,min_right_gain:3,max_ma20_distance:0.10});
const lrUI = {request:0,timer:null,family:"RIGHT",trade_date:"",q:"",page:1,structure_mode:"ALL",parameters:lrDefaults()};
const hotUI = {request:0,timer:null,days:"5",limit:"10",q:"",selected:"",selectedDay:"",metric:"strength_raw",data:null,reload:null};
const actions = {BUY:"买入",ADD:"加仓",REDUCE:"减仓",SELL:"卖出",EXIT:"清仓"};
const sizes = {AMOUNT:"金额",SHARES:"份额",CASH_RATIO:"现金比例",POSITION_RATIO:"持仓比例",ALL:"全部"};
const modes = {BUY:["AMOUNT","SHARES","CASH_RATIO"],ADD:["AMOUNT","SHARES","CASH_RATIO"],
  REDUCE:["POSITION_RATIO","SHARES"],SELL:["ALL","SHARES"]};
const statuses = {PARTIAL:"局部证据",READY:"就绪",UNAVAILABLE:"数据待补",UNKNOWN:"待核实",WAIT_BUY:"待买入",
  OPEN:"持仓中",WAIT_EXIT:"待清仓",CLOSED:"已结束",DRAFT:"草稿",QUEUED:"排队",RUNNING:"计算中",
  CANCELLED:"已取消",SUCCEEDED:"已完成",FAILED:"失败",WAIT_DATA:"待补数据",FILLED:"已成交",PENDING:"待执行",
  SUPERSEDED:"已替代",CONFLICT:"有冲突",INCOMPLETE:"未完成",COMPLETE:"计算完成",WAIT_T1:"等待 T+1",
  WAIT_PRICE:"待价格",WAIT_CALENDAR:"待交易日历",INSUFFICIENT_CASH:"现金不足",WAITING_REPORT:"待报告",
  RULE_REVIEW_REQUIRED:"产品规则待复核，暂停新入场",SETTLEMENT_RULE_CONFLICT:"结算规则冲突待核验",
  ENTRY_ADMISSION_UNAVAILABLE:"准入资料读取失败，暂停新买",ENTRY_REFERENCE_UNPUBLISHED:"正式准入资料未发布",
  PRODUCT_RULE_UNVERIFIED:"交易规则待核验",TRADE_UNIT_CHANGED:"交易单位与冻结规则冲突"};
const v22Version = "hermes_signal_cycle_v2_2";
const regimes = {BULL_OFFENSE:["强势进攻","bull"],RANGE_ROTATION:["震荡轮动","range"],BEAR_DEFENSE:["弱势防御","bear"]};
const exitReasons = {REPORT_ENTRY:"研判入场",STOP_LOSS_HIT:"成本止损",BREAKEVEN_PROTECT:"余仓保本",TRAILING_TAKE_PROFIT:"移动止盈",
  TIME_EXIT_STAGNANT:"滞涨到期",TIME_EXIT_MAX_DAYS:"持有到期",TARGET_PROFIT_REDUCE:"目标止盈减半",AI_RETREAT:"明确退潮",
  AI_WEAK_CROSS_DAY_2:"跨日第2次转弱",BEAR_EARLY_WEAK_EXIT:"弱势档早衰",AI_FIRST_WEAK_REDUCE:"首次转弱减半"};
const exitFlags = {ATR_UNAVAILABLE:"ATR20 缺失，各线取下限",REGIME_FALLBACK_RANGE:"大盘数据不足，按震荡档",
  MIGRATED_FROM_V1:"由 v1 周期迁入"};
const roundStates = {RUNNING:"研判中",PUBLISHED:"报告已保存",FAILED:"轮次失败",MISSING:"未发布"};
const deliveryStates = {SENT:"已接收",NOT_QUEUED:"无投递记录",PENDING:"待投递",SENDING:"投递处理中",FAILED:"投递失败"};
const qqFormatStates = {
  PENDING:"等待 OCTOP 排版", FORMATTING:"OCTOP 排版中", RETRYING:"等待重试排版",
  FAILED:"排版失败", READY:"OCTOP Markdown 已排版", HISTORICAL:"历史文本", UNAVAILABLE:"暂无归档正文",
};
const deliveryErrors = {
  QQFormatUnavailable:"OCTOP 排版暂时不可用", QQFormatRejected:"OCTOP 未能使用简报模板排版",
  DeliveryUncertain:"QQ 接收结果未知", DeliveryPermanent:"QQ 未接受此次推送", TimeoutError:"投递超时或暂时不可用",
  DELIVERY_LEASE_EXPIRED:"处理超时",
};
const labels = {up:"上涨",down:"下跌",flat:"持平",unknown:"未知"};
const $ = id => document.getElementById(id);
const display = x => x ?? "—";
const statusName = s => statuses[s] || display(s);
const time = x => x ? String(x).replace("T"," ").replace("+08:00","") : "—";
const pct = (x, scale = 1) => x === null || x === undefined || x === "" || !Number.isFinite(Number(x)) ? "—" : (Number(x)*scale).toFixed(2)+"%";
const decimalText = (x, digits = 2) => x === null || x === undefined || x === "" || !Number.isFinite(Number(x)) ? "—" : Number(x).toFixed(digits);
const pnlTone = x => x === null || x === undefined || x === "" || !Number.isFinite(Number(x)) || Number(x) === 0 ? "" : Number(x) > 0 ? "up" : "down";
const fmtSignedDecimal = (x, digits = 2) => {
  if (x === null || x === undefined || x === "" || !Number.isFinite(Number(x))) return "—";
  const n = Number(x);
  return (n > 0 ? "+" : "") + n.toFixed(digits);
};
const fmtSignedPct = (x, scale = 1) => {
  if (x === null || x === undefined || x === "" || !Number.isFinite(Number(x))) return "—";
  const n = Number(x) * scale;
  return (n > 0 ? "+" : "") + n.toFixed(2) + "%";
};
function pill(text, tone = "muted") {
  return elt("span", text, "pill pill-" + tone);
}
function kpiCard(label, valueText, {tone = "", subNodes = [], switchNode = null, progressPct = null} = {}) {
  const box = elt("section", undefined, "card kpi-card");
  const head = elt("div", undefined, "kpi-head");
  head.append(elt("span", label, "kpi-label"));
  if (switchNode) head.append(switchNode);
  const val = elt("strong", display(valueText), "kpi-value" + (tone ? " " + tone : ""));
  box.append(head, val);
  if (progressPct != null && Number.isFinite(Number(progressPct))) {
    const bar = elt("progress", undefined, "kpi-progress");
    bar.max = 100;
    bar.value = Math.max(0, Math.min(100, Number(progressPct)));
    box.append(bar);
  }
  if (subNodes.length) {
    const sub = elt("div", undefined, "kpi-sub");
    sub.append(...subNodes);
    box.append(sub);
  }
  return box;
}
function cellStack(mainNode, subNode = null, {mainTone = "", subTone = ""} = {}) {
  const wrap = elt("div", undefined, "cell-stack");
  const main = mainNode instanceof Node ? mainNode : elt("strong", display(mainNode), mainTone ? "numeric " + mainTone : "numeric");
  wrap.append(main);
  if (subNode !== null && subNode !== undefined && subNode !== "") {
    const sub = subNode instanceof Node ? subNode : elt("small", subNode, subTone || undefined);
    wrap.append(sub);
  }
  return wrap;
}
function svgElt(name, attrs = {}) {
  const ns = "http://www.w3.org/2000/svg";
  const node = typeof document.createElementNS === "function" ? document.createElementNS(ns, name) : document.createElement(name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
  return node;
}
function openDialog(dialog) {
  if (!dialog) return;
  if (typeof dialog.showModal === "function") dialog.showModal();
  else dialog.open = true;
}
function closeDialog(dialog) {
  if (!dialog) return;
  if (typeof dialog.close === "function") dialog.close();
  else dialog.open = false;
}
function makeModal(titleText, subtitleText = "") {
  const dialog = elt("dialog", undefined, "lr-dialog");
  const head = elt("div", undefined, "lr-dialog-head");
  const copy = elt("div");
  const titleEl = elt("h2", titleText);
  const subEl = elt("p", subtitleText, "muted");
  subEl.hidden = !subtitleText;
  copy.append(titleEl, subEl);
  const closeBtn = button("关闭", () => closeDialog(dialog));
  head.append(copy, closeBtn);
  const body = elt("div", undefined, "lr-dialog-body bt-dialog-body");
  dialog.append(head, body);
  dialog.addEventListener("click", event => { if (event.target === dialog) closeDialog(dialog); });
  return {dialog, body, titleEl, subEl};
}
async function jumpToBacktestEtf(etf) {
  backtestUI.mode = "auto";
  state.mode = "auto";
  backtestUI.tab = "all";
  backtestUI.q = etf;
  backtestUI.focusEtf = etf;
  await navigate("backtest", {reuseView: false});
}

const PRIORITY_BLOCK_LABELS = {
  PRIORITY_NOT_GIVEN: "未给顺位",
  CARRIER_FLAGS: "所选 ETF 均有载体提示",
  RESEARCH_MISSING: "缺少研判理由",
  CARRIER_DIVERGENT: "ETF 匹配成分与板块反向",
  CARRIER_BREADTH_LOW: "ETF 匹配成分上涨权重不足一半",
};
function priorityCheckLabel(warning) {
  if (!warning) return "已确认";
  if (warning.startsWith("PRIORITY_DEMOTED:")) return "程序降级到队尾，仍可买入：" + priorityBlockLabel(warning.slice(17));
  return {BUY_PRIORITY_MISSING:"未给顺位，排在队尾", BUY_PRIORITY_DUPLICATE:"顺位重复，排在队尾",
    BUY_PRIORITY_INVALID:"顺位无效，排在队尾"}[warning] || warning;
}
function priorityBlockLabel(reason) {
  if (typeof reason !== "string") return "已拦截";
  if (reason.startsWith("RATIONALE_CONTRADICTION:")) return "理由与结论矛盾（" + reason.slice(24) + "）";
  return PRIORITY_BLOCK_LABELS[reason] || reason;
}
function elt(tag,text,cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}
function button(label, click, cls) {
  const node = elt("button",label,cls);
  node.type = "button";
  node.addEventListener("click", () => action(click));
  return node;
}
function card(title) {
  const node = elt("section",undefined,"card");
  node.append(elt("h2",title));
  return node;
}
function empty(text) { return elt("p",text,"empty"); }
function tag(text) { return elt("span",text,"tag"); }
function title(name, context, control) {
  const row = elt("div",undefined,"head"), copy = elt("div");
  copy.append(elt("h1",name),elt("p",context));
  row.append(copy);
  if (control) row.append(control);
  return row;
}
function metrics(items) {
  const grid = elt("div",undefined,"grid");
  for (const [label,value] of items) {
    const block = elt("section",undefined,"card");
    block.append(elt("span",label,"muted"),elt("strong",display(value),"metric"));
    grid.append(block);
  }
  return grid;
}
function table(columns, rows, missing, onRow) {
  if (!rows.length) return empty(missing);
  const scroll = elt("div",undefined,"table-scroll"), t = elt("table"), head = t.createTHead().insertRow();
  for (const c of columns) { const th = elt("th",c); th.scope="col"; head.append(th); }
  const body = t.createTBody();
  rows.forEach((line, index) => {
    const row = body.insertRow();
    for (const cell of line) {
      const td = row.insertCell();
      if (cell instanceof Node) td.append(cell); else td.textContent = display(cell);
    }
    if (onRow) onRow(row, index);
  });
  scroll.append(t);
  return scroll;
}
function field(label,node) {
  const wrap=elt("label",label);
  wrap.append(node);
  return wrap;
}
function input(type,name,required=false) {
  const node=elt("input");
  node.type=type; node.name=name; node.required=required;
  return node;
}
function select(name, options) {
  const node=elt("select"); node.name=name;
  for (const [value,label] of options) {
    const option=elt("option",label); option.value=value; node.append(option);
  }
  return node;
}
function newRequestId() {
  // getRandomValues is also available when the workspace is served over HTTP.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2,"0")).join("");
  return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join("-");
}
function chinaTimestamp(value) {
  return value+(value.length===16?":00":"")+"+08:00";
}
function chinaInput() {
  return new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai",dateStyle:"short",timeStyle:"short"})
    .format(new Date()).replace(" ","T");
}
function note(text="", bad=false) {
  const box=$("message"); box.textContent=text; box.hidden=!text; box.classList.toggle("error",bad);
}
async function action(fn) {
  try { await fn(); } catch (error) { note(error.message || "请求失败",true); }
}
async function api(path, method="GET", body) {
  const headers = {Authorization:"Bearer "+state.token};
  if (body !== undefined) headers["Content-Type"]="application/json";
  const response=await fetch(path,{method,headers,body:body===undefined?undefined:JSON.stringify(body),cache:"no-store"});
  const data=await response.json();
  if (!response.ok) {
    const errors={AUTH_REQUIRED:"访问令牌无效",QUEUE_FULL:"回测队列已满",FILL_REQUEST_CONFLICT:"此请求编号对应另一笔成交",
      INVALID_REQUEST:"请核对字段、时间与数值格式",WORKSPACE_UNAVAILABLE:"调测数据库暂不可用",
      NO_LOCAL_HISTORY:"所选区间暂无已保存的可用报价",HISTORY_RANGE_TOO_LARGE:"请缩短查询区间",
      FILL_NOT_FOUND:"未找到对应的成交记录",
      SCREEN_BUSY:"形态筛选正在计算中，请稍候片刻再试",
      SCREEN_UNAVAILABLE:"形态筛选服务暂时繁忙，请稍候重试",
      HTTP_BUSY:"服务请求繁忙，请稍候重试",
      TEMP_STORAGE_LIMIT:"临时空间已达上限，请稍后下载"};
    throw new Error(errors[data.error] || data.error || "服务请求失败");
  }
  return data;
}
function stopPoll() {
  clearTimeout(state.timer);
  state.timer=null;
}
function logout() {
  stopMarketStream();
  stopPoll();
  Object.assign(panoramaUI,{reload:null,token:"",data:null,slot:null});
  clearTimeout(sectorEtfUI.timer);
  Object.assign(sectorEtfUI,{request:sectorEtfUI.request+1,timer:null,reload:null,kind:"sectors",q:"",sort:"return_desc",page:1});
  clearTimeout(lrUI.timer);clearTimeout(hotUI.timer);
  Object.assign(lrUI,{request:lrUI.request+1,timer:null,family:"RIGHT",trade_date:"",q:"",page:1,structure_mode:"ALL",parameters:lrDefaults()});
  Object.assign(hotUI,{request:hotUI.request+1,timer:null,days:"5",limit:"10",q:"",selected:"",selectedDay:"",metric:"strength_raw",data:null,reload:null});
  Object.assign(state,{token:"",page:"overview",view:null,viewFetchedAt:0,draft:null,editor:null,parent:null,mode:"auto",compareDraftIds:[],autoPeriod:"recent"});
  Object.assign(backtestUI,{tab:"active",q:"",curveMetric:"pnl",focusEtf:""});
  Object.assign(tradesUI,{tab:"positions",fillQ:"",fillSource:"ALL",fillFee:"ALL",fillPage:1,fillPageSize:20,syncState:null});
  $("workspace").hidden=true; $("screen").replaceChildren(); $("login").hidden=false; $("logout").hidden=true;
  $("login-form").reset(); $("freshness").textContent=""; $("login-status").textContent="";
}
async function refresh() {
  const token = state.token, page = state.page, view = await api(apiRoot+"/overview");
  if (!token || token !== state.token || page !== state.page) return false;
  state.view = view;
  state.viewFetchedAt = Date.now();
  $("environment").textContent=view.environment==="test"?"冻结调测":view.environment==="development"?"开发调测":"当前环境";
  $("freshness").textContent=view.market?.observed_at ? "行情观测 "+time(view.market.observed_at) : "行情待更新";
  return true;
}
async function navigate(page, {reuseView = false} = {}) {
  if (!state.token) return;
  stopPoll(); note();
  if (page!=="market") panoramaUI.reload=null;
  clearTimeout(sectorEtfUI.timer);sectorEtfUI.request++;sectorEtfUI.reload=null;
  clearTimeout(lrUI.timer);clearTimeout(hotUI.timer);lrUI.request++;hotUI.request++;hotUI.reload=null;
  document.querySelector(".lr-dialog[open]")?.close();
  state.page=page;
  for (const node of document.querySelectorAll("[data-page]")) {
    if (node.dataset.page===page) node.setAttribute("aria-current","page"); else node.removeAttribute("aria-current");
  }
  if (page==="trades") await renderTrades();
  else if (page==="backtest") {
    const freshEnough = Boolean(state.view) && (reuseView || (Date.now() - state.viewFetchedAt < OVERVIEW_REUSE_MS));
    await renderBacktests({forceRefresh: !freshEnough});
  }
  else if (page==="status") await renderRuntimeStatus();
  else if (page==="exit-thresholds") {
    const token=state.token;
    await window.renderExitThresholds({screen:$("screen"),api,apiRoot,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="validation") await renderValidation();
  else if (page==="data-updates" || page==="collections") {
    const token=state.token;
    await (page==="data-updates"?window.renderDataUpdates:window.renderDataUpdateJobs)({screen:$("screen"),api,apiRoot,newRequestId,navigate,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="etf-mapping") {
    const token=state.token;
    await window.renderEtfMapping({screen:$("screen"),api,apiRoot,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="etf-collection") {
    const token=state.token;
    await window.renderEtfCollection({screen:$("screen"),api,apiRoot,newRequestId,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="sector-etf") await renderSectorEtf();
  else if (page==="left-right") await renderLeftRight();
  else if (page==="hot-sectors") await renderHotSectors();
  else if (page==="market") await renderMarket();
  else if (reuseView && state.view) renderOverview();
  else if (await refresh() && state.page===page) renderOverview();
}
const roundMarks = {NEW:["＋","新增"],STRENGTHEN:["▲","加强"],MAINTAIN:["—","维持"],WEAKEN:["▼","减弱"],
  RETREAT:["✕","退潮"],UNKNOWN:["?","待确认"]};
const roundSkips = {DUPLICATE_EVIDENCE:"证据与上一轮相同，状态沿用",NO_ACTIVE_DIRECTION:"不在活动方向内，未判新增不入场",
  ALREADY_IN_CHAIN:"已在活动方向内，再判新增不重复入场",COINCIDENT_REPORT_SUPERSEDED:"同一时刻另一份报告的判断已生效"};
// View switches of the five-round card; the page rebuilds it on every refresh.
const roundsUI = {source:false, idle:false};

// How one sector stands after one round: entered, counted, left, carried over, or outside the active directions.
function roundCell(cell) {
  if (!cell) return null;
  const mark=phase=>roundMarks[phase] || [];
  const counted=phase=>({kind:phase.toLowerCase(),mark:mark(phase),count:cell.streak>1 ? cell.streak : 0});
  if (cell.advanced==="NEW") return {kind:"new",mark:mark("NEW"),count:0};
  if (cell.advanced==="RETREAT" && cell.was_active!==false) return {kind:"retreat",mark:mark("RETREAT"),count:0};
  if (cell.advanced && cell.advanced!=="RETREAT") return counted(cell.advanced);
  if (cell.active) return {...(cell.phase ? counted(cell.phase) : {kind:"held",mark:["","沿用"],count:0}),carried:true};
  return {kind:"idle",mark:cell.covered ? ["",mark(cell.judged)[1] || "待确认"] : ["","·"],count:0};
}
function roundCellNote(name, slot, cell, shape) {
  const lines=[name+" · "+slot];
  const label=shape.mark[1]+(shape.count ? "×"+shape.count : "");
  if (shape.kind==="retreat") lines.push(cell.was_active ? "本轮退潮，退出活动方向" : "本轮退潮；此前是否在活动方向内，超出已加载的报告范围");
  else if (shape.kind==="idle") lines.push("不在活动方向内");
  else lines.push((shape.carried ? "状态沿用：" : "活动方向：")+label);
  if (!cell.covered) lines.push("本轮报告未覆盖该板块");
  else {
    lines.push("AI 本轮判断："+(roundMarks[cell.judged]?.[1] || "待确认"));
    if (roundSkips[cell.skipped]) lines.push(roundSkips[cell.skipped]);
    if (cell.reasons?.length) lines.push(cell.reasons.join("；"));
  }
  return lines.join("\n");
}
function roundChip(name, slot, cell) {
  const shape=roundCell(cell);
  if (!shape) return elt("span","·","rm-wait");
  const chip=elt("span",undefined,"rm-chip rm-"+shape.kind+(shape.carried ? " rm-carried" : ""));
  if (shape.carried) chip.append(elt("span","=","rm-sign"));
  if (shape.mark[0]) chip.append(elt("span",shape.mark[0],"rm-sign"));
  // Narrow cards drop the word of a counted phase and keep its sign and count.
  chip.append(elt("span",shape.mark[1],["strengthen","maintain","weaken"].includes(shape.kind) ? "rm-word" : undefined));
  if (shape.count) chip.append(elt("span","×"+shape.count,"rm-count numeric"));
  const box=elt("div",undefined,"rm-cell");
  box.title=roundCellNote(name,slot,cell,shape);
  box.append(chip);
  const change=cell.covered && cell.change!=null && cell.change!=="" ? Number(cell.change) : NaN;
  if (Number.isFinite(change) && shape.kind!=="idle")
    box.append(elt("span",(change>0 ? "+" : "")+(change*100).toFixed(2)+"%","rm-change numeric "+(change>0 ? "up" : change<0 ? "down" : "")));
  return box;
}
// The active directions, one line per phase with the longest streak first.
function rotationGroups(rotation) {
  const rows=Object.entries(rotation || {}).map(([id,row])=>({id,...row}));
  if (!rows.length) return empty("当前暂无已确认的活动方向");
  const order=["STRENGTHEN","NEW","MAINTAIN","WEAKEN"], list=elt("dl",undefined,"dir-groups");
  for (const phase of [...order,...new Set(rows.map(row=>row.phase).filter(phase=>!order.includes(phase)))]) {
    const members=rows.filter(row=>row.phase===phase).sort((a,b)=>(b.streak||0)-(a.streak||0)),
          [sign,word]=roundMarks[phase] || ["",statusName(phase)],
          kind=order.includes(phase) ? phase.toLowerCase() : "held",
          head=elt("dt",undefined,"rm-chip rm-"+kind), body=elt("dd");
    if (sign) head.append(elt("span",sign,"rm-sign"));
    head.append(elt("span",word),elt("span",members.length,"rm-count numeric"));
    for (const row of members) {
      const item=elt("span",undefined,"dir-item dir-"+kind+(row.streak>1 ? " dir-run" : ""));
      item.append(elt("span",row.name || row.id,"dir-name"),elt("span",row.label || word,"dir-state"));
      item.title=[row.name ? row.id : "未取得板块名称",row.report_id ? "最近一次变动的报告 "+row.report_id : ""].filter(Boolean).join("\n");
      body.append(item);
    }
    if (!members.length) body.append(elt("span","无","muted"));
    list.append(head,body);
  }
  return list;
}
// Rows are sectors, columns the five rounds; sectors that were never active today stay folded away.
function roundMatrix(view, day, repaint) {
  const slots=view.slots || [], order=["STRENGTHEN","NEW","MAINTAIN","WEAKEN"];
  const reports=slots.map(slot=>day ? (view.reports || []).find(r=>r.slot===slot && r.at.slice(0,10)===day) : undefined);
  const sectors=(view.round_sectors || []).map((sector,index)=>{
    const cells=slots.map(slot=>sector.rounds?.[slot]), last=cells.filter(Boolean).at(-1);
    const live=cells.some(cell=>cell && roundCell(cell).kind!=="idle");
    const rank=!live ? 9 : !last?.active ? 5 : order.includes(last.phase) ? order.indexOf(last.phase) : 4;
    return {name:sector.name || sector.id,cells,live,rank,index};
  }).sort((a,b)=>a.rank-b.rank || a.index-b.index);
  const idle=sectors.filter(sector=>!sector.live).length;
  const wrap=elt("div",undefined,"round-matrix-wrap");
  const bar=elt("div",undefined,"round-bar"), legend=elt("ul",undefined,"round-legend");
  for (const [kind,sign,word] of [["new","＋","新增入场"],["strengthen","▲","加强"],["maintain","—","维持"],["weaken","▼","减弱"],
    ["retreat","✕","退潮离场"]]) {
    const item=elt("li"), chip=elt("span",undefined,"rm-chip rm-"+kind);
    chip.append(elt("span",sign,"rm-sign"),elt("span",word));
    item.append(chip);
    legend.append(item);
  }
  const carried=elt("li"), carriedChip=elt("span",undefined,"rm-chip rm-held rm-carried");
  carriedChip.append(elt("span","=","rm-sign"),elt("span","状态沿用"));
  carried.append(carriedChip);
  legend.append(carried,elt("li","×N 连续次数","rm-key"));
  const toggle=(label,key)=>{
    const node=button(label,()=>{roundsUI[key]=!roundsUI[key];repaint();});
    node.setAttribute("aria-pressed",String(roundsUI[key]));
    return node;
  };
  const switches=elt("div",undefined,"tabs round-switches");
  if (idle) switches.append(toggle("非活动板块 "+idle,"idle"));
  switches.append(toggle("看摘要","source"));
  bar.append(legend,switches);
  wrap.append(bar);
  if (roundsUI.source) {
    slots.forEach((slot,index)=>{
      const report=reports[index], row=elt("div",undefined,"slot");
      row.append(elt("strong",slot,"numeric"));
      if (report) row.append(elt("p",report.summary || statusName(report.status)));
      else row.append(elt("span","待报告","muted"));
      wrap.append(row);
    });
    return wrap;
  }
  const scroll=elt("div",undefined,"table-scroll"), grid=elt("table",undefined,"round-matrix"), head=grid.createTHead().insertRow();
  const corner=elt("th","板块");
  corner.scope="col";
  head.append(corner);
  slots.forEach((slot,index)=>{
    const th=elt("th"), report=reports[index];
    th.scope="col";
    th.append(elt("strong",slot,"numeric"));
    if (!report) {
      const round=day && (view.rotation_window || []).find(r=>r.trade_date===day && r.slot===slot);
      th.append(elt("span",["FAILED","MISSING"].includes(round?.status) ? roundStates[round.status] : "待报告","muted"));
    }
    head.append(th);
  });
  const body=grid.createTBody();
  for (const sector of sectors) {
    if (!sector.live && !roundsUI.idle) continue;
    const row=body.insertRow(), name=elt("th",sector.name);
    name.scope="row";
    if (!sector.live) row.className="rm-idle-row";
    row.append(name);
    sector.cells.forEach((cell,index)=>row.insertCell().append(roundChip(sector.name,slots[index],cell)));
  }
  scroll.append(grid);
  wrap.append(scroll);
  if (!body.rows.length) wrap.append(empty(sectors.length ? "今日暂无活动方向" : "暂无已落库的板块判断"));
  return wrap;
}
function chainNode(label, value, note, kind="") {
  const node=elt("div",undefined,"chain-node"+(kind?" chain-"+kind:""));
  node.append(elt("span",label,"chain-label"),elt("strong",value || "—"));
  if (note) node.append(elt("small",note));
  return node;
}
function cycleStart(cycle) {
  return cycle.orders?.[0]?.requested_at || cycle.opened_at || "";
}
function tradingChainCard(view, {activeOnly=false, limit=5}={}) {
  const panel=card("交易链 · 研判到成交");
  const cycles=view.cycles || [];
  const active=cycles.filter(c=>["WAIT_BUY","OPEN","WAIT_EXIT"].includes(c.status));
  const source=activeOnly && active.length ? active : cycles;
  const rows=[...source].sort((a,b)=>{
    const activeWeight=c=>["WAIT_BUY","OPEN","WAIT_EXIT"].includes(c.status)?0:1;
    return activeWeight(a)-activeWeight(b) || cycleStart(b).localeCompare(cycleStart(a));
  }).slice(0,limit);
  if (!rows.length) {
    panel.append(empty("暂无自动周期，交易链会在首个研判入场后显示"));
    return panel;
  }
  const sectorNames=new Map((view.round_sectors || []).map(row=>[row.id,row.name]));
  const list=elt("div",undefined,"trade-chain");
  for (const cycle of rows) {
    const direction=view.rotation?.[cycle.primary_sector];
    const sectorName=direction?.name || sectorNames.get(cycle.primary_sector) || cycle.primary_sector;
    const currentOrder=[...(cycle.orders || [])].reverse().find(o=>o.status==="PENDING") || cycle.orders?.at(-1);
    const fills=cycle.book?.fills || [], lastFill=fills.at(-1);
    const entryOrder=(cycle.orders || []).find(o=>o.action==="BUY");
    const directionLabel=entryOrder?.evidence?.label || direction?.label || ({UP:"方向向上",HOLD:"维持",WEAK:"转弱",EXIT:"退潮"})[cycle.last_decision] || statusName(cycle.last_decision);
    const orderNote=currentOrder ? [
      exitReasons[currentOrder.trigger_reason],
      currentOrder.status==="PENDING" ? executionLabel(currentOrder.close_reason ?? currentOrder.last_block ?? cycle.pending_reason) : null,
    ].filter(x=>x && x!=="—").join(" · ") : null;
    const holdingShares=cycle.valuation?.shares;
    const cancelled=cycle.status==="CANCELLED" || currentOrder?.status==="CANCELLED";
    const fillValue=holdingShares ? "持仓 "+holdingShares+"份"
      : lastFill ? actions[lastFill.action]+" "+lastFill.quantity+"份 @ "+lastFill.price
      : cancelled ? "未成交 · 已取消" : "等待成交";
    const fillNote=[
      holdingShares && lastFill ? "最近"+actions[lastFill.action]+" @ "+lastFill.price : null,
      pct(cycle.valuation?.return_pct),
      cycle.pending_reason ? executionLabel(cycle.pending_reason) : null,
    ].filter(x=>x && x!=="—").join(" · ");
    const row=elt("div",undefined,"chain-row chain-status-"+String(cycle.status).toLowerCase());
    row.append(
      chainNode("研判",directionLabel,backtestTime(cycleStart(cycle)),"signal"),
      chainNode("板块",sectorName,cycle.primary_sector,"sector"),
      chainNode("ETF",cycleLabel(cycle),cycle.display_name ? cycle.etf : null,"etf"),
      chainNode("订单",currentOrder ? actions[currentOrder.action]+" · "+statusName(currentOrder.status) : statusName(cycle.status),orderNote,"order"),
      chainNode("成交 / 持仓",fillValue,fillNote,"fill"),
    );
    row.title=[cycleLabel(cycle),sectorName,statusName(cycle.status),orderNote,fillNote].filter(Boolean).join("\n");
    list.append(row);
  }
  panel.append(list);
  if (activeOnly && !active.length && cycles.length) panel.append(elt("p","当前无活动持仓，显示最近闭合的交易链。","muted chain-note"));
  return panel;
}
function overviewColumns(rounds,timeline,holding,review,chain) {
  const grid=elt("div",undefined,"overview-columns"), primary=elt("div",undefined,"overview-primary"), side=elt("div",undefined,"overview-side");
  primary.append(rounds,timeline);
  side.append(holding,chain,review);
  grid.append(primary,side);
  return grid;
}
const reviewRequestStates={PENDING:"等待后台生成",RUNNING:"正在生成",SAVED:"已生成",FAILED:"生成失败"};
const reviewRequestErrors={NO_REPORT:"暂无已发布的报告",BudgetError:"临时空间不足",OperationalError:"数据库暂不可用"};
function reviewReportBusy(saved) {
  return ["PENDING","RUNNING"].includes(saved?.request?.status);
}
async function pollReviewReport() {
  stopPoll();
  if (state.page!=="overview" || !await refresh() || state.page!=="overview") return;
  renderOverview();
}
function reviewReportCard(saved) {
  if (!saved) {
    const review=card("复核报告");
    review.append(empty("当前环境未配置报告留存"));
    return review;
  }
  const busy=reviewReportBusy(saved), request=saved.request;
  const trigger=button(busy?"生成中…":"生成报告",async()=>{
    trigger.disabled=true;
    try { await api(apiRoot+"/review-report","POST"); }
    catch (error) { trigger.disabled=false; throw error; }
    note("已提交复核报告生成，完成后自动刷新");
    await pollReviewReport();
  },"primary");
  trigger.disabled=busy;
  const review=elt("section",undefined,"card"), head=elt("div",undefined,"head");
  head.append(elt("h2","复核报告"),trigger);
  review.append(head,elt("p","报告目录 "+saved.directory),elt("p","文件 "+saved.filename));
  if (saved.report_at) {
    review.append(elt("p","最新留存报告 "+time(saved.report_at)),elt("p","文件更新时间 "+time(saved.saved_at)));
  } else {
    review.append(elt("p",saved.error ? "暂时无法读取留存信息" : "尚未生成","muted"));
  }
  if (request) {
    const at=request.finished_at || request.started_at || request.requested_at;
    const error=request.status==="FAILED" ? "（"+(reviewRequestErrors[request.error] || request.error || "未知原因")+"）" : "";
    review.append(elt("p","最近一次手动生成："+(reviewRequestStates[request.status] || request.status)+error+(at?" · "+time(at):""),
      request.status==="FAILED"?"muted error":"muted"));
  }
  review.append(elt("p","手动触发：点击「生成报告」留存当前最新一份已发布报告","muted"));
  return review;
}
function renderOverview() {
  const view=state.view, market=view.market, screen=$("screen");
  const header=title("轮动与机会","查看五轮研判、板块状态与已有模拟持仓",button("刷新",async()=>{if(await refresh())renderOverview();}));
  const dayReports=view.reports.length ? view.reports[0].at.slice(0,10) : null;
  const strip=metrics([
    ["最新报告日",dayReports],["活动方向",Object.keys(view.rotation).length],
    ["自动持仓与待执行",view.evaluation.open_or_pending],["ETF 报价",market?.quality.etf_quote_count],
  ]);
  const rounds=elt("section",undefined,"card round-card");
  const paintRounds=()=>rounds.replaceChildren(elt("h2","五轮报告"),roundMatrix(view,dayReports,paintRounds));
  paintRounds();
  const review=reviewReportCard(view.review_report);
  const directions=card("活动轮动方向");
  directions.append(rotationGroups(view.rotation));
  const timeline=card("1.5 日轮动轨迹");
  timeline.append(table(["交易日","轮次","状态","报告"],view.rotation_window.map(r=>[
    r.trade_date,r.slot,roundStates[r.status] || statusName(r.status),r.report_id
  ]),"暂无已保存的轮动轨迹"));
  const sectorNames=new Map((view.round_sectors || []).map(row=>[row.id,row.name]));
  const holding=card("自动持仓与待执行");
  holding.append(table(["ETF","关联板块","状态","执行进度"],view.cycles
    .filter(c=>["WAIT_BUY","OPEN","WAIT_EXIT"].includes(c.status))
    .map(c=>[c.etf,view.rotation[c.primary_sector]?.name || sectorNames.get(c.primary_sector) || c.primary_sector,
      statusName(c.status),executionLabel(c.pending_reason)]),"暂无活动周期"));
  const tradeChain=tradingChainCard(view,{activeOnly:true,limit:4});
  const liveCard=qmtOverviewCard(view.qmt_summary);
  const blocks=[header,strip];
  if (liveCard) blocks.push(liveCard);
  blocks.push(tradeChain,overviewColumns(rounds,timeline,holding,review,directions),archiveSearch("reports"));
  screen.replaceChildren(...blocks);
  if (reviewReportBusy(view.review_report) && !state.timer) state.timer=setTimeout(()=>action(pollReviewReport),3000);
}
function syncStateText(info) {
  const state=info?.sync_state;
  const ageText = info?.age_seconds != null && Number.isFinite(Number(info.age_seconds)) ? Math.round(Number(info.age_seconds)) : "—";
  if (state==="LIVE_ONLINE") return "在线（"+ageText+" 秒前）";
  if (state==="LIVE_STALE") return "盘中延时（"+ageText+" 秒前）";
  if (state==="MARKET_CLOSED") return "休市 · 已留存最近快照（"+time(info.snapshot_at || info.snapshot?.snapshot_at)+"）";
  return "未同步";
}
function qmtOverviewCard(qs) {
  if (!qs) return null;
  const box=elt("section",undefined,"card");
  const head=elt("div",undefined,"head");
  const copy=elt("div");
  copy.append(elt("h2","实盘账户与持仓摘要"),elt("p",
    qs.snapshot_at
      ? (qs.account_alias || "hermes-auto")+(qs.account_tail?"（尾号 "+qs.account_tail+"）":"")+" · "+syncStateText(qs)
      : "尚未接入 QMT 实盘只读快照","muted"));
  head.append(copy,button("进入实盘记账",()=>navigate("trades"),"primary"));
  box.append(head);
  if (!qs.snapshot_at && !qs.incomplete_count) {
    box.append(empty("暂无 QMT 实盘快照"));
    return box;
  }
  box.append(metrics([
    ["策略可用基数（元）",decimalText(qs.strategy_asset_base)],
    ["策略持仓 / 仓位%",qs.strategy_market_value!=null && qs.strategy_market_value!==""?(decimalText(qs.strategy_market_value)+(qs.strategy_position_ratio_pct!=null?"（"+pct(qs.strategy_position_ratio_pct)+"）":"")):"—"],
    ["可用资金 / 占比",qs.cash_available!=null && qs.cash_available!==""?(decimalText(qs.cash_available)+(qs.cash_ratio_pct!=null?"（"+pct(qs.cash_ratio_pct)+"）":"")):"—"],
    ["实盘浮盈 / 已实现 / 费用（元）",[decimalText(qs.qmt_float_profit_cny),decimalText(qs.ledger_realized_pnl_cny),decimalText(qs.total_fees_cny)].join(" / ")],
  ]));
  const alerts=[];
  if (qs.incomplete_count) alerts.push("有 "+qs.incomplete_count+" 个标的缺少历史买入成本，请前往实盘记账补录");
  if (qs.unconfirmed_fee_count) alerts.push("有 "+qs.unconfirmed_fee_count+" 笔成交费用为规则估算或未填，可核销确认");
  if (alerts.length) box.append(elt("p",alerts.join("；"),"muted"));
  if (qs.top_positions?.length) {
    const reconLabels={MATCHED:"一致",TARGET_UNKNOWN:"目标待核对",RED_LIGHT_SKIPPED:"红灯未跟",TARGET_DIFF:"目标偏差",LEDGER_DIFF:"账本偏差",T1_LOCKED:"暂无可卖",NO_SNAPSHOT:"无快照"};
    box.append(table(["ETF","名称","QMT 实盘份额","市值（元）","仓位占比","浮盈（元）","状态"],qs.top_positions.map(p=>[
      p.etf,p.name ?? "—",p.qmt_shares,decimalText(p.qmt_market_value),pct(p.weight_pct),
      decimalText(p.qmt_float_profit),reconLabels[p.status] ?? p.status,
    ]),"暂无策略实盘持仓"));
  }
  return box;
}
function qqDeliveryLabel(brief) {
  if (brief.format_state==="FAILED") return "尚未发送";
  if (["PENDING","FORMATTING","RETRYING"].includes(brief.format_state)) return "等待排版后投递";
  return deliveryStates[brief.state] || statusName(brief.state);
}
function qqBrief(brief, refreshReport) {
  const section = elt("section");
  section.append(elt("h3","QQ 简报"));
  if (!brief || brief.state === "NOT_QUEUED") {
    section.append(empty("该报告暂无 QQ 投递记录"));
    return section;
  }
  section.append(elt("p",[
    qqFormatStates[brief.format_state],
    qqDeliveryLabel(brief),
    brief.delivered_at ? "接收于 "+time(brief.delivered_at) : null,
  ].filter(Boolean).join(" · "),"muted"));
  if (brief.template) {
    const [, source, revision] = brief.template.split(":");
    const template = source==="workspace" ? "my-stock 工作区模板" : "部署模板";
    section.append(elt("p",template+" · "+revision.slice(0,12),"muted"));
  }
  if (brief.template_fallback) section.append(elt("p","my-stock 工作区模板校验未通过，已用部署模板排版","muted"));
  if (brief.error) section.append(elt("p",deliveryErrors[brief.error] || brief.error,"muted"));
  if (brief.text) section.append(elt("pre",brief.text,"details"));
  if (["PENDING","SENDING"].includes(brief.state)) section.append(button("刷新简报状态",refreshReport));
  return section;
}
function checkStatus(value) {
  return ({PASS:"通过",FAIL:"未通过",UNKNOWN:"待核验",COMPLETE:"已核验",PARTIAL:"部分未核验",FAILED:"明确超限",
    NOT_APPLICABLE:"不适用",OBSERVE_ONLY:"仅观察",pass:"通过",fail:"未通过",unknown:"待核验",
    not_applicable:"不适用",observe_only:"仅观察",VERIFIED:"已核验",READY:"就绪",PENDING:"待资料",BLOCKED:"执行受限"})[value] || "待核验";
}
function recommendationStatus(value, directionFirst=false) {
  if (directionFirst) return ({CONFIRMED:"AI已选·执行就绪",PENDING:"AI已选·执行资料待补",OBSERVE:"关联观察",REJECTED:"执行受限"})[value] || "待核验";
  return ({CONFIRMED:"动向已确认",STATIC_ONLY:"仅静态匹配",PENDING:"待核验",REJECTED:"静态未通过"})[value] || "待核验";
}
function etfCoverageRows(statistics, accountOrders) {
  const {sectors,pairs,indexes,products,orders}=statistics;
  const tiers=pairs.selectable_by_tier;
  return [
    ["可选板块",sectors.with_selectable+"/"+sectors.total],
    ["可选配对",pairs.selectable+"/"+pairs.total],
    ["有权重指数",indexes.weights_available+"/"+indexes.total],
    ["可选 ETF",products.selectable+"/"+products.total],
    ...(orders.source==="v22_accounts" ? [["发布时订单",orders.total]] : accountOrders ? [] : [["本轮节点",orders.total]]),
    ["主干配对",tiers.core],["低暴露配对",tiers.below_core],["未知暴露配对",tiers.unknown],
  ];
}
function reportDetail(panel,row,refreshReport) {
  const data=JSON.parse(row.raw);
  const recovery=row.input_meta?.manual_recovery;
  panel.replaceChildren(elt("h2",row.round_slot+(recovery ? "轮·手动恢复" : " 轮报告")),tag(statusName(row.status)),elt("p",data.summary || "", "details"));
  const reportClock=recovery ? "事实截止 "+time(recovery.source_cutoff)+" · 恢复发布 "+time(recovery.executed_at)
    : "发布 "+time(row.at)+" · 数据 "+time(row.data_as_of);
  panel.append(elt("p",reportClock,"muted"),qqBrief(row.qq_brief,refreshReport));
  const scope = row.input_meta?.market_scope;
  if (scope) {
    const counts=scope.board_counts;
    panel.append(metrics([["板块",scope.board_count],["上涨",counts.up],["下跌",counts.down],
      ["ETF 报价",scope.etf_count],["已映射板块",scope.mapped_count],["策略研判板块",scope.analyzed_count]]));
  }
  const etfStatistics=row.input_meta?.representation?.statistics;
  if (etfStatistics) panel.append(metrics(etfCoverageRows(etfStatistics,row.account_orders)));
  if (row.account_orders) {
    const orders=row.account_orders;
    panel.append(elt("h3","本报告的账户订单"),metrics([["账本累计订单",orders.total],
      ...Object.entries(orders.by_status).map(([status,count])=>[statusName(status),count])]));
    if (orders.as_of) panel.append(elt("p","账本更新 "+time(orders.as_of),"muted"));
  }
  const names = Object.fromEntries((data.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  const ranking = row.input_meta?.octop;
  if (ranking?.buy_priority_contract === "eligible-entries-v1") {
    const ranked = ranking.buy_priority_order.map((sid, index) =>
      [index + 1, names[sid] || sid, ranking.buy_priority_etfs[sid].join("、"),
        priorityCheckLabel(ranking.buy_priority_warnings[sid])]);
    panel.append(elt("h3","开仓顺位"), ranked.length
      ? table(["顺位","板块","合格 ETF","排位校验"],ranked)
      : elt("p","本轮无合格开仓候选","muted"));
    const notes = Object.entries(ranking.buy_priority_carrier_notes || {})
      .filter(([sid]) => !(ranking.buy_priority_demoted || {})[sid]);
    if (notes.length) {
      panel.append(elt("p", "载体提示（未改变顺位）：" + notes.map(([sid, flags]) =>
        (names[sid] || sid) + " " + Object.entries(flags).map(([code, reason]) => code + " " + priorityBlockLabel(reason)).join("、")
      ).join("；"), "muted"));
    }
  }
  const withoutCarrier=Object.entries(row.input_meta?.representation?.pairs || {})
    .filter(([,group])=>!Object.keys(group || {}).length).map(([sid])=>names[sid] || sid);
  if (withoutCarrier.length) panel.append(elt("p","当前资料范围未找到："+withoutCarrier.join("、"),"muted"));
  const phaseLabels = {NEW:"新增",MAINTAIN:"维持",STRENGTHEN:"加强",WEAKEN:"减弱",RETREAT:"退潮",UNKNOWN:"待核实"};
  panel.append(table(["板块","轮动判断","证据"],(data.sectors||[]).map(s=>{
    const decision=row.sectors?.["kaipanla:"+s.kaipanla_plate_id];
    return [s.sector_name,decision?.label || phaseLabels[decision?.phase] || statusName(s.observation_state),(s.reasons||[]).join(" · ")];
  }),"本轮没有板块判断"));
  const hybrid=row.input_meta?.etf_recommendations;
  const directionFirst=["etf-direction-first-v2","etf-direction-first-v3"].includes(hybrid?.method);
  const explain=(hybrid || row.input_meta?.penetration)?.sectors || {};
  // Reports saved before the strategy-scope count carry only the catalogue-wide one.
  const weightGaps=Object.values(explain).map(s=>s.coverage_gaps?.weights || {});
  const missingWeights=Math.max(0,...weightGaps.map(gap=>gap.scope_products || 0));
  if (missingWeights) panel.append(elt("p","资料待补：策略范围内"+missingWeights+"只ETF缺可用成分权重，穿透待核验。","muted"));
  const rejectionLabels = {
    SECTOR_MEMBERS_UNAVAILABLE:"缺板块成分", WEIGHTS_UNVERIFIED:"权重待核验", PRODUCT_RULE_UNVERIFIED:"交易规则待核验",
    MAINBOARD_LOW_OR_UNKNOWN:"主板权重不足或待核验", EXPOSURE_LOW:"板块暴露不足", CORE_EXPOSURE_LOW:"核心股暴露不足",
    LIQUIDITY_BELOW_MINIMUM:"流动性不足", AUM_BELOW_MINIMUM:"规模不足", TRADING_SUSPENDED:"停牌",
    TRADE_UNIT_UNVERIFIED:"交易单位待核验", PRODUCT_IDENTITY_INVALID:"产品身份待核验", PRODUCT_IDENTITY_UNVERIFIED:"产品身份待核验",
    PRODUCT_OUTSIDE_SCOPE:"产品交易范围不符", PRODUCT_NOT_LISTED:"产品非上市交易状态", TRADING_UNAVAILABLE:"当前暂停交易",
    USABLE_PRICE_UNAVAILABLE:"有效报价待补", MARKET_DATE_MISMATCH:"行情日期待更新", EOD_OBSERVATION_ONLY:"收盘快照仅供观察",
    RULE_UNVERIFIED:"交易规则待核验", TRADE_UNIT_CHANGED:"交易单位与冻结规则冲突",
    RULE_REVIEW_REQUIRED:"产品规则待复核，暂停新入场", SETTLEMENT_RULE_CONFLICT:"结算规则冲突待核验",
    ENTRY_ADMISSION_UNAVAILABLE:"准入资料读取失败，暂停新买", ENTRY_REFERENCE_UNPUBLISHED:"正式准入资料未发布",
    NO_OVERLAP_CONFIRMED:"正式板块无正权重交集", WEAK_OVERLAP_REJECTED:"弱关联观察", BROAD_SECTOR_UNATTRIBUTED:"大板块待产业归属", CANDIDATE_POOL_NOT_ACTIVATED:"D4 候选池未激活，暂停新开仓",
    LOW_TURNOVER_REJECTED:"近期日成交额不足500万", TURNOVER_UNAVAILABLE:"近期成交额数据不足",
    SINGLE_STOCK_CROSSOVER_REJECTED:"单股跨界观察", WEAK_OVERLAP_UPPER_BOUND_REJECTED:"暴露上界低于底线",
    REPRESENTATIVENESS_UNKNOWN:"代表性待核验", ASSOCIATION_UNCONFIRMED:"关联待核验",
    EMPTY_AFTER_WEAK_PAIR_STRIP:"弱关联剔除后本轮未选",
  };
  const rows=Object.entries(explain).flatMap(([sector,s])=>{
    const name=names[sector] || sector;
    if (s.reason && !s.products?.length) return [hybrid
      ? [name,null,null,null,null,null,null,rejectionLabels[s.reason] || s.reason]
      : [name,null,null,null,null,null,rejectionLabels[s.reason] || s.reason]];
    return (s.products||[]).map(p=>{
      const rejected=(p.rejection_reasons || []).map(reason=>rejectionLabels[reason] || reason);
      const selected=(row.candidates?.[p.etf] || []).some(candidate=>candidate.sector_id===sector);
      const state=rejected.length ? rejected.join(" · ") : selected ? "本轮候选"
        : s.representatives?.includes(p.etf) ? "穿透观察" : "已通过筛选";
      if (hybrid) {
        const pair=p.representativeness;
        const exposure=pair ? pair.known_exposure : s.scope_mode==="event_members" ? p.metrics?.E : p.metrics?.E_sector;
        const representative=s.representatives?.includes(p.etf);
        const placement=representative ? " · 代表 ETF" : s.static_representatives?.includes(p.etf)
          ? " · 静态代表" : p.recommendation_status==="CONFIRMED" ? " · 备选" : "";
        const scope=pair
          ? " · "+({COMPLETE:"完整",KNOWN_LOWER_BOUND:"已知下界",UNAVAILABLE:"待数据"}[pair.exposure_basis]||"待数据")
            +" · 匹配 "+(pair.matched_count??"待查")+"，正权重 "+(pair.positive_weight_matched_count??"待查")
            +" · 上界 "+(pair.upper_bound_status==="PROVEN" ? pct(pair.max_possible_exposure,100) : "待证实")
          : p.exposure_basis==="KNOWN_LOWER_BOUND"
          ? " · 已知下界（成员 "+p.coverage.known_members+"/"+(p.coverage.reported_members??"未知")+"，已知权重 "+pct(p.coverage.known_weight,100)+"）" : "";
        const limits=directionFirst && p.ai_selected && ["PENDING","REJECTED"].includes(p.recommendation_status)
          ? (p.execution_reasons||[]).map(reason=>rejectionLabels[reason] || reason).join(" · ") : "";
        return [name,p.etf,pct(exposure,100)+scope,pct(p.metrics?.Q,100),
          checkStatus(directionFirst ? p.association_status : p.static_status),checkStatus(p.momentum_status),
          checkStatus(directionFirst ? p.execution_eligibility : p.execution_status),
          (rejectionLabels[pair?.representativeness_status]||recommendationStatus(p.recommendation_status,directionFirst))
            +placement+(limits ? " · "+limits : "")];
      }
      return [name,p.etf,pct(p.metrics?.E_sector,100),pct(p.metrics?.Q,100),p.iopv?.iopv,time(p.iopv?.observed_at),state];
    });
  });
  panel.append(table(hybrid ? ["板块","ETF","板块暴露","报价覆盖",directionFirst ? "关联证据" : "静态匹配",directionFirst ? "动向参考" : "动向确认","交易条件","推荐评价"]
    : ["板块","ETF","权重暴露","报价覆盖","IOPV","IOPV 观测时间","筛选状态"],rows,"暂无 ETF 穿透结果"));
  const support=row.input_meta?.representation?.current_support || [];
  if (support.length) panel.append(table(["ETF","来源板块","有效加强分支","入选分支","并集暴露","方向冲突"],
    support.map(group=>[group.etf,group.source_sector_ids.map(sid=>names[sid]||sid).join("、"),
      group.up_branch_count,group.selected_up_branch_count,pct(group.union_exposure,100),
      Object.keys(group.direction_conflicts).join("、") || "—"]),"暂无同源支持"));
  if (hybrid) {
    panel.append(elt("p",directionFirst ? "AI依据板块方向和关联证据选择ETF。策略指标用于参考，交易条件决定是否生成模拟入场候选。" : "推荐评价依据当轮已保存的证据；模拟节点单独按信号周期记录。","muted"));
    const labels={product:"产品规则",weights:"指数权重",mainboard:"主板占比",exposure:"目标暴露",
      liquidity:"历史流动性",aum:"基金规模",core:"核心股穿透",heavyweight:"重仓共振",resonance:"重仓共振",etf_return:"ETF 涨幅",vwap:"均价承接",ma5:"五日均线",
      follow:"相对跟随",follow_ratio:"相对跟随",volume_ratio:"分时量比",vr:"分时量比",premium:"IOPV 溢价",
      spread:"盘口价差",divergence:"拟合偏离",quote:"当轮报价",direction:"板块方向",trade_unit:"交易单位",entry_quote:"入场报价",execution_registry:"冻结执行规则"};
    for (const [sid,sector] of Object.entries(explain)) {
      for (const product of sector.products || []) {
        if (!product.checks || !Object.keys(product.checks).length) continue;
        const detail=elt("details"), summary=elt("summary",(names[sid]||sid)+" · "+product.etf+" · 逐项核验");
        detail.append(summary,table(["检查项","用途","结果","观测值"],Object.entries(product.checks||{}).map(([key,c])=>[
          labels[key] || key,c.effect==="REFERENCE" ? "研判参考" : c.required===false ? "补充资料" : "必要核验",checkStatus(c.result),c.value===null || c.value===undefined ? "待数据" :
            typeof c.value==="object" ? JSON.stringify(c.value) : String(c.value)
        ]),"暂无逐项核验"));
        panel.append(detail);
      }
    }
  }
  const breadthRows=Object.entries(data.source_facts || {}).filter(([,f])=>f?.breadth).map(([sid,f])=>{
    const b=f.breadth;
    return [names[sid]||sid,b.member_count,b.observed_count,pct(b.coverage,100),b.up,b.down,
      pct(b.up_ratio,100),pct(b.median_return,100)];
  });
  if (breadthRows.length) panel.append(table(["板块广度","成员数","有效报价","覆盖","上涨","下跌","上涨占比","涨幅中位数"],breadthRows));
  const discovery=row.input_meta?.octop?.discovery;
  if (discovery) panel.append(elt("p","市场初筛 "+discovery.observed_count+" 个板块，本轮研判 "+discovery.analyzed_count+
    " 个；其余 "+discovery.unevaluated_count+" 个未逐项研判。","muted"));
  const leaders=row.input_meta?.octop?.core_leaders || {};
  if (Object.keys(leaders).length) panel.append(table(["板块","领涨／中军证据","识别状态"],Object.entries(leaders).map(([sid,v])=>[
    names[sid]||sid,(v.codes||[]).join("、")||"暂无",v.status==="VERIFIED"?"已核验":"待核验"
  ])));
  const watch = row.input_meta?.stock_watchlist || {};
  const stockEvidence = row.input_meta?.octop?.stock_research || {};
  const research = row.input_meta?.octop?.research_explanations || {};
  const researchRoles = {MAINLINE:"主线",ROTATION:"轮动",WATCH:"观察",EVENT_FIRST:"事件驱动"};
  const counterStatuses = {FOUND:"已发现",NOT_FOUND:"比较后未发现",NOT_CHECKED:"待核实"};
  const researchRows = Object.entries(research).map(([sector, item])=>[
    names[sector] || sector, researchRoles[item.role],
    Array.isArray(item.program_facts)
      ? [item.qualitative_rationale, ...(item.fact_evidence || []).map(fact=>fact.text)].filter(Boolean).join("；") || item.rationale
      : item.rationale,
    [counterStatuses[item.counter_evidence_status], ...(item.counter_evidence_refs || [])].filter(Boolean).join(" · "),
    item.invalidation_condition, item.key_unknown,
  ]);
  if (researchRows.length) panel.append(table(["板块","角色","研判依据","反证","失效条件","待核实"],researchRows));
  const stocks = Object.entries(watch).flatMap(([sector,codes])=>codes.map(code=>{
    const evidence = (stockEvidence[sector] || []).find(item=>item.code===code);
    return [names[sector] || sector,code,evidence?.price_cny,pct(evidence?.return_ratio,100),
      time(evidence?.observed_at),evidence?.source];
  }));
  const stockGap = ["NOT_COLLECTED","UNAVAILABLE"].includes(scope?.stock_quotes)
    ? "缺本轮已核验个股报价" : "本轮无已核验个股观察标的";
  panel.append(table(["板块","个股观察","报价（元）","涨跌幅","观测时间","来源"],stocks,stockGap));
}
function panoramaNumber(value) {
  if (value === null || value === undefined || typeof value === "boolean" || String(value).trim() === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}
function panoramaAmount(value) {
  const n=panoramaNumber(value);
  return n===null || n<0 ? "—" : (n/1e8).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
}
function panoramaRatio(value, signed=false) {
  const n=panoramaNumber(value);
  return n===null ? "—" : (signed && n>0 ? "+" : "")+(n*100).toFixed(2)+"%";
}
function panoramaTone(value) {
  const n=panoramaNumber(value);
  return n===null || n===0 ? "neutral" : n>0 ? "up" : "down";
}
function panoramaCount(value) {
  const n=panoramaNumber(value);
  return n===null || n<0 ? "—" : n.toLocaleString("zh-CN");
}
function panoramaSvg(name, attributes={}) {
  const node=document.createElementNS("http://www.w3.org/2000/svg",name);
  for (const [key,value] of Object.entries(attributes)) node.setAttribute(key,String(value));
  return node;
}
function panoramaSection(name, subtitle) {
  const section=elt("section",undefined,"card panorama-section"), heading=elt("header",undefined,"panorama-section-heading");
  const copy=elt("div"); copy.append(elt("h2",name));
  if (subtitle) copy.append(elt("p",subtitle,"muted"));
  heading.append(copy); section.append(heading);
  section.setAttribute("aria-label",name);
  return {section,heading};
}
function panoramaSource(data, daily=false) {
  const footer=elt("div",undefined,"panorama-source");
  if (data?.source) footer.append(elt("span",data.source));
  footer.append(elt("span",data?.observed_at ? (daily ? "日线日期 "+String(data.observed_at).slice(0,10) : "数据时间 "+time(data.observed_at)) : "数据时间未提供"));
  if (data?.collected_at) footer.append(elt("span","采集时间 "+time(data.collected_at)));
  return footer;
}
// OCTOP v2.2.1 intraday systemic-risk light, read from the saved snapshot (no provider call).
const SYS_RISK_LABELS={NORMAL:"正常",RED:"红灯",DATA_STALE_SILENT:"数据静默"};
function renderIntradayRisk(data) {
  const {section,heading}=panoramaSection("盘中系统性风险","涨股占比与板块涨跌，每分钟评估");
  const state=data?.state, badge=elt("span",undefined,"panorama-badge sys-risk-"+String(state||"unknown").toLowerCase());
  badge.append(elt("span","状态"),elt("b",SYS_RISK_LABELS[state]||"暂无快照"));
  heading.append(badge);
  const m=data?.metrics||{}, list=elt("dl",undefined,"sys-risk-facts");
  const rows=[["触发条件",state==="RED"?(data.trigger||"—"):"—"],["点亮时间",data?.lit_at?time(data.lit_at):"—"],
    ["涨股占比",panoramaRatio(m.up_ratio)],["上涨板块占比",panoramaRatio(m.board_up_ratio)],
    ["跌停家数",m.limit_down_count==null?"—":String(m.limit_down_count)],["当日峰值",panoramaRatio(m.peak_up_ratio)],
    ["评估时间",data?.evaluated_at?time(data.evaluated_at):"—"]];
  if (state==="DATA_STALE_SILENT" && Array.isArray(data.stale_reasons)) rows.push(["静默原因",data.stale_reasons.join("、")||"—"]);
  for (const [k,v] of rows) list.append(elt("dt",k),elt("dd",v,"numeric"));
  section.append(list,panoramaSource(data ? {source:"开盘啦 018/041 · 分钟采样",observed_at:data.data_at} : null));
  return section;
}
function renderMarketBackground(data, previous) {
  const {section,heading}=panoramaSection("市场背景","上涨与下跌家数");
  const badge=elt("span",undefined,"panorama-badge");
  badge.append(elt("span","涨股占涨跌股"),elt("b",panoramaRatio(data?.up_ratio),"numeric"));
  heading.append(badge);
  const up=panoramaNumber(data?.up_count),down=panoramaNumber(data?.down_count);
  const total=up!==null && down!==null && up>=0 && down>=0 ? up+down : null;
  const body=elt("div",undefined,"breadth-body"),figure=elt("figure",undefined,"breadth-figure");
  const svg=panoramaSvg("svg",{viewBox:"0 0 160 160",role:"img","aria-label":"上涨 "+panoramaCount(up)+" 家，下跌 "+panoramaCount(down)+" 家，平盘单列"});
  svg.append(panoramaSvg("circle",{cx:80,cy:80,r:64,fill:"none","stroke-width":16,class:"breadth-ring-track"}));
  if (total>0) {
    const circumference=2*Math.PI*64, share=up/total;
    svg.append(panoramaSvg("circle",{cx:80,cy:80,r:64,fill:"none","stroke-width":16,class:"breadth-ring-down"}));
    svg.append(panoramaSvg("circle",{cx:80,cy:80,r:64,fill:"none","stroke-width":16,
      class:"breadth-ring-up","stroke-dasharray":`${circumference*share} ${circumference*(1-share)}`,
      transform:"rotate(-90 80 80)"}));
  }
  const count=panoramaSvg("text",{x:80,y:77,"text-anchor":"middle",class:"breadth-ring-value"}); count.textContent=panoramaCount(total);
  const caption=panoramaSvg("text",{x:80,y:100,"text-anchor":"middle",class:"breadth-ring-label"}); caption.textContent="涨跌家数";
  svg.append(count,caption); figure.append(svg,elt("figcaption",total===null?"等待市场采样":"上涨 / 下跌"));
  const legend=elt("div",undefined,"breadth-legend");
  for (const [name,key,tone,subset] of [["上涨","up_count","up",false],["涨停","limit_up_count","up",true],
    ["下跌","down_count","down",false],["跌停","limit_down_count","down",true]]) {
    const row=elt("div",undefined,"breadth-legend-row"+(subset?" breadth-subset":""));
    const label=elt("span",undefined,"breadth-label"),dot=elt("i",undefined,"breadth-dot "+tone);
    dot.setAttribute("aria-hidden","true"); label.append(dot,elt("span",name));
    if(subset)label.append(elt("small","子集"));
    const value=panoramaNumber(data?.[key]);
    row.append(label,elt("b",panoramaCount(value),"numeric "+tone),elt("span",panoramaRatio(total>0 && value!==null?value/total:null),"numeric muted"));
    legend.append(row);
  }
  const context=elt("div",undefined,"breadth-context");
  context.append(elt("span","交易日","muted"),elt("strong",data?.trade_date || "—","numeric"),
    elt("span","平盘","muted"),elt("strong",panoramaCount(data?.flat_count)+" 家","numeric"));
  body.append(figure,legend,context); section.append(body);
  const definition=elt("details",undefined,"panorama-definition");
  definition.open=Boolean(previous?.querySelector("details")?.open);
  const summary=elt("summary","平盘单列 · 查看占比口径");
  summary.dataset.control="definition";
  definition.append(summary,elt("p","圆环仅包含上涨和下跌家数，图例以两者之和为分母；涨停、跌停分别属于上涨、下跌子集。"));
  section.append(definition,panoramaSource(data));
  return section;
}
function renderMarketRegime(data) {
  const names=(data?.indexes || []).map(item=>item.name).join(" + ");
  const {section,heading}=panoramaSection("大盘三档",(names || "指数日K线")+" · 近5个交易日收盘判定");
  const days=Array.isArray(data?.days)?data.days:[];
  if (!days.length) {
    section.append(empty("暂无已保存的指数日K线，收盘后采集到数据即显示"),panoramaSource(data,true));
    return section;
  }
  const latest=days[days.length-1],[latestName,latestTone]=regimes[latest.market_regime] || ["数据不足","missing"];
  const badge=elt("span",undefined,"panorama-badge");
  badge.append(elt("span",latest.trade_date+" 收盘"),elt("b",latestName,"regime-text-"+latestTone));heading.append(badge);
  const levels=["BULL_OFFENSE","RANGE_ROTATION","BEAR_DEFENSE"],width=430,step=width/days.length,rowHeight=38;
  const x=index=>step*(index+.5),y=regime=>rowHeight*(levels.indexOf(regime)+.5);
  const summary=days.map(day=>day.trade_date.slice(5)+" "+(regimes[day.market_regime]?.[0] || "数据不足")).join("，");
  const svg=panoramaSvg("svg",{viewBox:"0 0 "+width+" "+rowHeight*3,role:"img","aria-label":"近5个交易日大盘档位："+summary,class:"regime-chart"});
  // Row names are HTML beside the drawing so they keep their size on a narrow screen.
  const labels=elt("div",undefined,"regime-levels");labels.setAttribute("aria-hidden","true");
  for (const [index,level] of levels.entries()) {
    svg.append(panoramaSvg("rect",{x:0,y:rowHeight*index+2,width,height:rowHeight-4,rx:4,class:"regime-band regime-band-"+regimes[level][1]}));
    labels.append(elt("span",regimes[level][0]));
  }
  // Only consecutive judged sessions are joined; a gap stays visible as a gap.
  for (let index=1;index<days.length;index++) {
    const [before,after]=[days[index-1],days[index]];
    if (regimes[before.market_regime] && regimes[after.market_regime])
      svg.append(panoramaSvg("line",{x1:x(index-1),y1:y(before.market_regime),x2:x(index),y2:y(after.market_regime),class:"regime-line"}));
  }
  for (const [index,day] of days.entries()) {
    if (regimes[day.market_regime]) svg.append(panoramaSvg("circle",{cx:x(index),cy:y(day.market_regime),r:8,class:"regime-dot regime-dot-"+regimes[day.market_regime][1]}));
    else svg.append(panoramaSvg("line",{x1:x(index),y1:8,x2:x(index),y2:rowHeight*3-8,class:"regime-gap"}));
  }
  const strip=elt("div",undefined,"regime-days");strip.style.setProperty("--regime-days",String(days.length));
  for (const day of days) {
    const [name,tone]=regimes[day.market_regime] || ["数据不足","missing"],cell=elt("div",undefined,"regime-day");
    const ratio=elt("small",undefined,"numeric muted regime-ratio");
    ratio.append(elt("span","量能比"),elt("span",day.volume_ratio==null?"—":Number(day.volume_ratio).toFixed(2)));
    const label=elt("strong",undefined,"regime-text-"+tone);label.setAttribute("aria-label",name);
    // A phone column fits two characters: the first two name the regime on their own.
    label.append(elt("span",name.slice(0,2)),elt("span",name.slice(2),"regime-name-rest"));
    cell.append(elt("span",day.trade_date.slice(5),"numeric muted"),label,ratio);
    for (const item of day.indexes || []) {
      const line=elt("small",undefined,"muted regime-index");
      line.append(elt("span",item.name),elt("span",item.above_ma20==null?"待补":(item.above_ma20?"MA20上方":"MA20下方")+(item.ma20_rising?" ↗":" ↘")));
      line.title=item.above_ma20==null?item.name+"：数据待补":item.name+" 收盘 "+item.close+"，MA20 "+item.ma20+"，均线较5个交易日前"+(item.ma20_rising?"上升":"未上升");
      cell.append(line);
    }
    strip.append(cell);
  }
  const chart=elt("div",undefined,"regime-figure");chart.append(labels,svg,strip);
  section.append(chart,elt("p","每个交易日收盘后判定一次，用于下一交易日买入成交的 v2 周期。量能比为近5日均额除以近20日均额；↗ / ↘ 表示 MA20 较5个交易日前上升 / 未上升。数据不足的交易日不判档。","panorama-note"),panoramaSource(data,true));
  return section;
}
function renderMarketTurnover(data, previous) {
  const {section,heading}=panoramaSection("市场成交",(data?.scope || "沪深A股")+" · 近5个交易日");
  if (data?.trade_date) heading.append(elt("span",data.trade_date+" · 北京时间","panorama-badge numeric"));
  section.append(elt("p","上证A股指数与深证A股指数成交额合计；按同一时点比较累计成交额。","panorama-note"));
  const slotTimes=["09:35","10:35","11:35","13:05","14:05","15:00"];
  const slots=Array.isArray(data?.slots)?data.slots:[];
  const current=slotTimes.includes(panoramaUI.slot) ? panoramaUI.slot : slotTimes.includes(data?.default_slot)?data.default_slot:"15:00";
  const selected=slots.find(s=>s.time===current);
  const controls=elt("div",undefined,"toolbar panorama-slots"); controls.setAttribute("role","group"); controls.setAttribute("aria-label","累计成交额采样时段（北京时间）");
  for (const value of slotTimes) {
    const control=button(value,()=>{
      panoramaUI.slot=value;
      const replacement=renderMarketTurnover(data); section.replaceWith(replacement);
      replacement.querySelector('[data-slot="'+value+'"]').focus({preventScroll:true});
    });
    control.dataset.slot=value;control.dataset.control=value;
    control.setAttribute("aria-pressed",String(current===value));controls.append(control);
  }
  section.append(controls);
  const strip=elt("div",undefined,"turnover-metrics");
  const baseline=panoramaNumber(selected?.baseline_count);
  for (const [label,value,detail,tone] of [
    [(data?.trade_date || "交易日待更新")+" · "+current+" 累计（亿元）",panoramaAmount(selected?.current_amount_cny),current==="15:00"?"收盘成交额":current==="11:35"?"上午收盘累计成交额":"时段累计成交额","neutral"],
    ["较上一交易日同一时点",panoramaRatio(selected?.previous_ratio,true),selected?.previous_ratio==null?"等待上一交易日同一时点数据":"上一交易日同一时点比较",panoramaTone(selected?.previous_ratio)],
    ["较前5日同一时点均值",panoramaRatio(selected?.average5_ratio,true),"有效基线 "+panoramaCount(baseline)+" / 5 日",panoramaTone(selected?.average5_ratio)],
  ]) {
    const item=elt("div",undefined,"turnover-metric");
    item.append(elt("span",label,"muted"),elt("strong",value,"numeric "+tone),elt("small",detail,"muted"));strip.append(item);
  }
  section.append(strip);
  const figure=elt("figure",undefined,"turnover-chart"),caption=elt("figcaption");
  caption.append(elt("strong","累计成交额（亿元）"),elt("span",selected?.average5_amount_cny==null?"前5日基线待补齐":"前5日均值 "+panoramaAmount(selected.average5_amount_cny)+" 亿元","muted"));figure.append(caption);
  const points=Array.isArray(selected?.points)?selected.points:[];
  const amounts=points.map(p=>panoramaNumber(p.amount_cny)).filter(n=>n!==null && n>=0);
  const scale=amounts.length?Math.max(...amounts):null;
  const expanded=new Set(Array.from(previous?.querySelectorAll('[aria-expanded="true"]') || [],node=>node.dataset.control));
  if (!points.length) figure.append(empty("暂无该时段的交易日快照"));
  for (const [index,point] of points.entries()) {
    const row=elt("div",undefined,"turnover-day"+(point.trade_date===data?.trade_date?" turnover-day-current":""));
    const date=elt("span",point.trade_date?.slice(5) || "—","numeric turnover-date");date.title=point.trade_date || "";
    const amount=panoramaNumber(point.amount_cny),valid=amount!==null && amount>=0;
    const chart=panoramaSvg("svg",{viewBox:"0 0 100 12",preserveAspectRatio:"none","aria-hidden":"true",class:"turnover-bar-chart"});
    chart.append(panoramaSvg("rect",{x:0,y:1,width:100,height:10,rx:1,class:"turnover-track"}));
    if(valid && scale>0)chart.append(panoramaSvg("rect",{x:0,y:1,width:Math.min(100,amount/scale*100),height:10,rx:1,class:"turnover-bar"}));
    const detail=elt("p",undefined,"turnover-detail");detail.hidden=true;detail.id="turnover-detail-"+current.replace(":","")+"-"+index;
    const sourceClock=point.observed_at ? (current==="15:00"?"日线日期 "+String(point.observed_at).slice(0,10):"数据时间 "+time(point.observed_at)) : "数据时间未提供";
    detail.textContent=point.trade_date+" · "+current+" · "+(valid?String(point.amount_cny)+" 元":"成交额待补")+" · "+sourceClock;
    if(point.collected_at)detail.textContent+=" · 采集时间 "+time(point.collected_at);
    const value=valid?button(panoramaAmount(amount),()=>{detail.hidden=!detail.hidden;value.setAttribute("aria-expanded",String(!detail.hidden));},"turnover-amount numeric"):elt("span","—","turnover-amount numeric muted");
    if (valid) {
      value.setAttribute("aria-label",point.trade_date+"，"+panoramaAmount(amount)+"亿元，查看金额及数据时间");
      value.dataset.control=current+"/"+point.trade_date;
      detail.hidden=!expanded.has(value.dataset.control);
      value.setAttribute("aria-expanded",String(!detail.hidden));value.setAttribute("aria-controls",detail.id);
    }
    row.append(date,valid?chart:elt("span","数据待补","turnover-missing"),value,detail);figure.append(row);
  }
  section.append(figure);
  const currentPoint=points.find(p=>p.trade_date===data?.trade_date);
  section.append(panoramaSource({...data,observed_at:currentPoint?.observed_at || null,collected_at:currentPoint?.collected_at || null},current==="15:00"));
  return section;
}
function renderGlobalIndices(data, previous) {
  const {section,heading}=panoramaSection("全球指数","全球市场行情");
  heading.append(elt("span","红涨 · 绿跌 · 灰平/缺失","panorama-note"));
  const groups=elt("div",undefined,"global-sections");
  const items=Array.isArray(data?.items)?data.items:[];
  const expanded=new Set(Array.from(previous?.querySelectorAll('[aria-expanded="true"]') || [],node=>node.dataset.control));
  for (const [group,label] of [["全球股指","全球大盘指数"],["股指期货","股指期货"],["全球商品","全球商品"],["汇率","汇率与美元指数"]]) {
    const part=elt("section",undefined,"global-section"),rows=items.filter(item=>item.group===group);
    const groupHeading=elt("div",undefined,"global-heading");groupHeading.append(elt("h3",label),elt("span",rows.length+" 项","muted"));part.append(groupHeading);
    const grid=elt("div",undefined,"global-grid"),detail=elt("div",undefined,"global-detail");detail.hidden=true;
    let selected=null;
    function selectTile(tile,item) {
      const open=selected!==tile;
      if(selected){selected.setAttribute("aria-pressed","false");selected.setAttribute("aria-expanded","false");}
      selected=open?tile:null;detail.hidden=!open;
      if(open){
        tile.setAttribute("aria-pressed","true");tile.setAttribute("aria-expanded","true");
        detail.replaceChildren(elt("strong",item.name),elt("span",item.code,"numeric muted"),
          elt("p","指数或价格 "+display(item.price)+" · 涨跌幅 "+panoramaRatio(item.return_ratio,true)),
          elt("p",item.observed_at?"数据时间 "+time(item.observed_at):"数据时间未提供","muted"));
      }
    }
    for (const item of rows) {
      const tone=panoramaTone(item.return_ratio),tile=button("",()=>selectTile(tile,item),"global-tile global-"+tone);
      tile.dataset.control=group+"/"+item.code;
      tile.setAttribute("aria-pressed","false");tile.setAttribute("aria-expanded","false");
      tile.setAttribute("aria-label",item.name+"，"+panoramaRatio(item.return_ratio,true)+"，查看详情");
      tile.append(elt("strong",item.name),elt("b",panoramaRatio(item.return_ratio,true),"numeric"),elt("span",item.price==null?"暂无报价":item.price,"numeric"));
      grid.append(tile);
      if(expanded.has(tile.dataset.control))selectTile(tile,item);
    }
    if(rows.length)part.append(grid,detail);else part.append(elt("p","暂无已保存行情","global-empty"));
    groups.append(part);
  }
  section.append(groups,panoramaSource(data));return section;
}
async function renderMarket() {
  if (panoramaUI.reload) return panoramaUI.reload();
  const token=state.token, refreshButton=button("刷新行情",()=>load(true),"primary");
  const head=title("大盘全景","市场广度、成交比较与全球指数",refreshButton),body=elt("div",undefined,"panorama");
  const notice=elt("p","","panorama-notice");notice.hidden=true;notice.setAttribute("role","status");
  const panels=[
    ["background","市场背景",renderMarketBackground],["intraday_risk","盘中系统性风险",renderIntradayRisk],
    ["regime","大盘三档",renderMarketRegime],
    ["turnover","市场成交",renderMarketTurnover],["global_indices","全球指数",renderGlobalIndices],
  ];
  const signatures=[];
  function draw(data) {
    panels.forEach(([key,,render],index)=>{
      const value=data?.[key] ?? null, signature=JSON.stringify(value);
      if (signatures[index]===signature) return;
      const previous=body.children[index], next=render(value,previous);
      const focused=previous?.contains(document.activeElement) ? document.activeElement.dataset.control : null;
      if (previous) previous.replaceWith(next);
      else body.append(next);
      if (focused) Array.from(next.querySelectorAll("[data-control]")).find(node=>node.dataset.control===focused)?.focus({preventScroll:true});
      signatures[index]=signature;
    });
  }
  const saved=panoramaUI.token===token && panoramaUI.data;
  if (saved) draw(saved);
  else for (const [,name] of panels) {
    const {section}=panoramaSection(name);
    section.append(elt("div","正在读取已保存行情…","panorama-loading"));body.append(section);
  }
  $("screen").replaceChildren(head,notice,body);
  $("freshness").textContent="数据时间见各区域";
  let loading=false, queued=false;
  const current=()=>panoramaUI.reload===load && state.token===token && state.page==="market" && body.isConnected;
  async function load(showBusy=false) {
    if (!current()) return;
    if (showBusy) {
      refreshButton.disabled=true;refreshButton.textContent="读取中…";
    }
    if (loading) { queued=true; return; }
    loading=true;
    body.setAttribute("aria-busy","true");
    try {
      do {
        queued=false;
        try {
          const data=await api(apiRoot+"/market-panorama");
          if (!current()) return;
          draw(data);
          panoramaUI.token=token;panoramaUI.data=data;notice.hidden=true;
        } catch(error) {
          if (!current()) return;
          const hasSnapshot=panoramaUI.token===token && panoramaUI.data;
          if (!hasSnapshot) draw(null);
          notice.textContent="大盘行情读取失败，请重试。"+(hasSnapshot?" 当前显示上次读取的快照。":"");
          notice.hidden=false;
        }
      } while (queued && current());
    } finally {
      loading=false;
      refreshButton.disabled=false;refreshButton.textContent="刷新行情";body.setAttribute("aria-busy","false");
    }
  }
  panoramaUI.reload=load;
  await load(!saved);
}
function sectorEtfSummary(market) {
  const group=elt("div",undefined,"sector-etf-summary");
  group.append(metrics([["交易日",market?.trade_date],["板块数",market?.quality?.board_count],
    ["ETF 报价数",market?.quality?.etf_quote_count],["ETF 快照成交额（亿元）",panoramaAmount(market?.etf_amount_cny)]]));
  group.append(elt("p","ETF 成交额按当前快照中的 "+panoramaCount(market?.etf_amount_count)+" 只有效报价汇总。","sector-etf-scope"));
  const panes=elt("div",undefined,"split sector-etf-panels"),breadth=card("板块涨跌分布"),leaders=card("涨幅靠前板块");
  const counts=market?.counts || {},total=Object.values(counts).reduce((sum,value)=>sum+(panoramaNumber(value)||0),0);
  for(const key of ["up","down","flat","unknown"]){
    const value=panoramaNumber(counts[key]),row=elt("div",undefined,"bar-row");
    const bar=elt("progress",undefined,"sector-breadth-"+key);bar.max=total||1;bar.value=value||0;
    bar.setAttribute("aria-label",labels[key]+"板块");
    row.append(elt("span",labels[key]),bar,elt("span",panoramaCount(value),"numeric"));breadth.append(row);
  }
  breadth.append(panoramaSource(market));
  const rows=Array.isArray(market?.leaders)?market.leaders:[];
  leaders.append(table(["板块","涨跌幅"],rows.map(row=>[
    row.name || row.id,elt("span",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio))
  ]),"暂无已保存板块涨跌数据"));
  panes.append(breadth,leaders);group.append(panes);return group;
}
function sectorEtfRows(items,kind) {
  const isEtf=kind==="etfs";
  const columns=isEtf?["ETF / 代码","报价（元）","涨跌幅","成交额（亿元）","成交量（万份）","已存报告关联","来源与时间"]:["板块 / 标识","涨跌幅","板块强度","已存报告关联","来源与时间"];
  const rows=items.map(row=>{
    const identity=elt("div",undefined,"sector-etf-identity"),code=row.code || row.id;
    identity.append(elt("strong",row.name || code || "—"),elt("span",row.name?(code || "—"):"名称待补",row.name?"numeric muted":"muted"));
    const provenance=elt("details",undefined,"sector-etf-provenance");
    provenance.dataset.code=code;
    provenance.append(elt("summary","查看来源与时间"),elt("p",row.source || "来源未提供"),
      elt("p",row.observed_at?"数据时间 "+time(row.observed_at):"数据时间未提供","numeric"));
    if(row.collected_at)provenance.append(elt("p","采集时间 "+time(row.collected_at),"numeric"));
    const related=isEtf?row.sectors:row.etfs;
    let association=elt("span","暂无已存关联","muted");
    if(Array.isArray(related) && related.length){
      association=elt("details",undefined,"sector-etf-associations");
      association.append(elt("summary",related.length+(isEtf?" 个板块":" 只 ETF")));
      const list=elt("ul");
      for(const entry of related){
        const item=elt("li"),identity=entry.name?[entry.name,entry.code || entry.id].filter(Boolean).join(" · "):(entry.code || entry.id || "—");
        item.append(elt("strong",identity),elt("p","报告时间 "+time(entry.report_at)),elt("p",entry.report_id || "报告标识待补","numeric"));list.append(item);
      }
      association.append(list);
    }
    const values=[identity];
    if(isEtf)values.push(elt("span",display(row.price_cny),"numeric"));
    values.push(elt("span",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio)));
    if(isEtf){
      const volume=panoramaNumber(row.volume_shares);
      values.push(elt("span",panoramaAmount(row.amount_cny),"numeric"),elt("span",volume===null?"—":(volume/1e4).toLocaleString("zh-CN",{maximumFractionDigits:2}),"numeric"));
    }else values.push(elt("span",display(row.strength),"numeric"));
    values.push(association,provenance);
    return values;
  });
  const content=table(columns,rows,"没有匹配的"+(isEtf?"ETF 报价":"板块")+"，可调整名称或代码重新搜索。");
  content.classList.add("sector-etf-results");
  const resultTable=content.querySelector("table");
  if(resultTable){
    resultTable.classList.add("sector-etf-table");
    for(const row of resultTable.tBodies[0].rows)for(const [index,cell] of [...row.cells].entries())cell.dataset.label=columns[index];
  }
  return content;
}
async function renderSectorEtf() {
  const token=state.token,screen=$("screen"),pageRoot=elt("div",undefined,"sector-etf-page");
  const summary=elt("div"),panel=card("板块与 ETF 信息"),results=elt("div"),notice=elt("p","正在读取已保存行情…","sector-etf-notice");
  notice.setAttribute("role","status");
  const search=input("search","q");search.placeholder="搜索名称或代码";search.maxLength=80;search.value=sectorEtfUI.q;
  const ordering=select("sort",[]);
  function populateSort(){
    const options=[["return_desc","涨幅从高到低"],["return_asc","涨幅从低到高"],
      sectorEtfUI.kind==="etfs"?["amount_desc","成交额从高到低"]:["strength_desc","板块强度从高到低"],
      ["name_asc","名称顺序"],["code_asc","代码顺序"]];
    if(!options.some(([value])=>value===sectorEtfUI.sort))sectorEtfUI.sort="return_desc";
    ordering.replaceChildren(...options.map(([value,label])=>{const option=elt("option",label);option.value=value;return option;}));
    ordering.value=sectorEtfUI.sort;
  }
  populateSort();
  const form=elt("form",undefined,"sector-etf-filters"),submit=elt("button","搜索","primary");submit.type="submit";
  form.append(field("名称或代码",search),field("排序",ordering),submit);
  const tabs=elt("div",undefined,"toolbar tabs sector-etf-tabs");tabs.setAttribute("role","group");tabs.setAttribute("aria-label","行情类别");
  const controls=[];
  for(const [kind,label] of [["sectors","板块列表"],["etfs","已采集 ETF 行情"]]){
    const tab=button(label,()=>{
      sectorEtfUI.kind=kind;sectorEtfUI.page=1;
      populateSort();
      for(const item of controls)item.setAttribute("aria-pressed",String(item.dataset.kind===kind));
      return load();
    });
    tab.dataset.kind=kind;tab.setAttribute("aria-pressed",String(sectorEtfUI.kind===kind));controls.push(tab);tabs.append(tab);
  }
  const pagination=elt("div",undefined,"sector-etf-pagination"),pageLabel=elt("span","","muted");
  const previous=button("上一页",()=>{sectorEtfUI.page--;return load();});
  const next=button("下一页",()=>{sectorEtfUI.page++;return load();});
  previous.disabled=true;next.disabled=true;pagination.append(pageLabel,previous,next);
  const reload=button("刷新行情",()=>load());
  const head=title("板块与 ETF","查看板块强弱与 ETF 行情",reload);
  panel.append(tabs,form,elt("p","关联来自已保存报告，展开可查看报告时间。","sector-etf-scope"),notice,results,pagination);pageRoot.append(head,summary,panel);screen.replaceChildren(pageRoot);
  async function load(){
    clearTimeout(sectorEtfUI.timer);sectorEtfUI.timer=null;
    if(state.page!=="sector-etf" || token!==state.token || !pageRoot.isConnected)return;
    const request=++sectorEtfUI.request,kind=sectorEtfUI.kind;
    const params=new URLSearchParams({kind,q:sectorEtfUI.q,sort:sectorEtfUI.sort,page:String(sectorEtfUI.page),page_size:"20"});
    notice.textContent="正在读取已保存行情…";notice.hidden=false;notice.classList.remove("error");results.setAttribute("aria-busy","true");
    previous.disabled=true;next.disabled=true;reload.disabled=true;submit.disabled=true;
    try{
      const data=await api(apiRoot+"/sector-etf-info?"+params);
      if(request!==sectorEtfUI.request || state.page!=="sector-etf" || token!==state.token || !pageRoot.isConnected)return;
      const items=Array.isArray(data.items)?data.items:[];
      const openDetails=new Set(Array.from(results.querySelectorAll(".sector-etf-provenance[open]"),item=>item.dataset.code));
      const content=sectorEtfRows(items,kind);
      for(const item of content.querySelectorAll(".sector-etf-provenance"))item.open=openDetails.has(item.dataset.code);
      summary.replaceChildren(sectorEtfSummary(data.summary));results.replaceChildren(content);
      sectorEtfUI.page=data.page;
      const pages=Math.max(1,data.pages || Math.ceil(data.total/data.page_size));
      pageLabel.textContent="共 "+panoramaCount(data.total)+" 项 · 第 "+data.page+" / "+pages+" 页";
      notice.hidden=true;previous.disabled=data.page<=1;next.disabled=data.page>=pages;
      $("freshness").textContent=data.summary?.observed_at?"行情观测 "+time(data.summary.observed_at):"数据时间见各条目";
    }catch(error){
      if(request!==sectorEtfUI.request || state.page!=="sector-etf" || token!==state.token || !pageRoot.isConnected)return;
      results.replaceChildren();pageLabel.textContent="";
      notice.textContent="行情读取失败，请重新搜索或刷新。";notice.classList.add("error");
    }finally{
      if(request===sectorEtfUI.request && pageRoot.isConnected){reload.disabled=false;submit.disabled=false;results.setAttribute("aria-busy","false");}
    }
  }
  function scheduleSearch(){
    sectorEtfUI.q=search.value.trim();sectorEtfUI.page=1;sectorEtfUI.request++;
    clearTimeout(sectorEtfUI.timer);previous.disabled=true;next.disabled=true;
    sectorEtfUI.timer=setTimeout(()=>action(load),250);
  }
  let composing=false;
  search.addEventListener("compositionstart",()=>{composing=true;clearTimeout(sectorEtfUI.timer);sectorEtfUI.request++;});
  search.addEventListener("compositionend",()=>{composing=false;scheduleSearch();});
  search.addEventListener("input",()=>{if(!composing)scheduleSearch();});
  ordering.addEventListener("change",()=>{sectorEtfUI.sort=ordering.value;sectorEtfUI.page=1;action(load);});
  form.addEventListener("submit",event=>{event.preventDefault();sectorEtfUI.q=search.value.trim();sectorEtfUI.page=1;action(load);});
  sectorEtfUI.reload=()=>composing?undefined:load();
  await load();
}
function researchNumber(value, digits=2) {
  const n=panoramaNumber(value);
  return n===null?"—":n.toLocaleString("zh-CN",{minimumFractionDigits:digits,maximumFractionDigits:digits});
}
function researchStrings(value) {
  if(Array.isArray(value))return value.flatMap(researchStrings);
  if(value && typeof value==="object")return Object.entries(value).flatMap(([key,item])=>researchStrings(item).map(text=>key+"："+text));
  return value===null || value===undefined || value===""?[]:[String(value)];
}
function researchIssues(issues) {
  const lines=researchStrings(issues),box=elt("details",undefined,"research-issues");
  if(lines.length){box.append(elt("summary","数据说明（"+lines.length+"）"));const list=elt("ul");for(const line of lines)list.append(elt("li",line));box.append(list);}
  box.hidden=!lines.length;return box;
}
function researchSearch(search,form,ui,load) {
  let composing=false;
  function schedule(){ui.q=search.value.trim();if("page" in ui)ui.page=1;ui.request++;clearTimeout(ui.timer);ui.timer=setTimeout(()=>action(load),250);}
  search.addEventListener("compositionstart",()=>{composing=true;clearTimeout(ui.timer);ui.request++;});
  search.addEventListener("compositionend",()=>{composing=false;schedule();});
  search.addEventListener("input",()=>{if(!composing)schedule();});
  form.addEventListener("submit",event=>{event.preventDefault();if(composing)return;ui.q=search.value.trim();if("page" in ui)ui.page=1;action(load);});
  return ()=>composing;
}
const lrPartNames={left_wash:"活跃收敛",convergence:"量价收敛",safety:"均线安全",resistance:"上方阻力",ma_state:"均线基底",weekly:"周线状态",relative_strength:"相对板块",trend:"趋势位置",slope:"均线斜率",memory:"活跃记忆",efficiency:"量价效率"};
const lrReasonNames={ADJ_FACTOR_MISSING:"复权因子缺失",INVALID_OR_MISSING_PRICE_FACTOR:"价格或复权因子缺失、无效",COST85_UNAVAILABLE:"筹码成本缺失",SECTOR_RETURN_UNAVAILABLE:"板块五日收益缺失",STOCK_RETURN_UNAVAILABLE:"股票区间收益缺失",WEEKLY_INSUFFICIENT_COMPLETED_WEEKS:"完整周线不足26周",WEEKLY_CLOSE_INVALID:"周线收盘价无效",TURNOVER_UNAVAILABLE:"换手率缺失",MA20_UNAVAILABLE:"MA20资料不足",MA_UNAVAILABLE:"均线资料不足",MA_NON_POSITIVE:"均线价格无效",MA_SLOPE_UNAVAILABLE:"均线斜率资料不足",INSUFFICIENT_HISTORY_FOR_MEMORY:"活跃记忆日线窗口不足",INSUFFICIENT_HISTORY_FOR_EFFICIENCY:"量价效率日线窗口不足",INSUFFICIENT_HISTORY_FOR_A_B:"活跃收敛日线窗口不足",INSUFFICIENT_HISTORY_FOR_A:"量价收敛日线窗口不足",AMPLITUDE_UNKNOWN:"振幅资料缺失",VOLUME_RATIO_PARTIAL:"量比资料不完整",VOLUME_RATIO_FALLBACK_UNAVAILABLE:"成交量窗口不足",BASE_WINDOW_UNKNOWN:"基准窗口资料缺失",A_WINDOW_INPUT_MISSING:"近期量价资料缺失",A_WINDOW_ZERO_BASELINE:"近期量价基准为零",CHAOS_UNAVAILABLE:"量价效率资料缺失",INPUT_MISSING:"必要输入缺失",CONDITION_UNKNOWN:"必要条件待核实",INVALID_BOUNDS:"指标范围无效",NO_ASSESSMENT:"该日暂无评分记录"};
function lrReason(value){return lrReasonNames[value] || (lrPartNames[value]?lrPartNames[value]+"资料待补":String(value));}
function lrStatus(value){return value==="MISSING"?"资料待补":statusName(value);}
function lrMissing(row){
  if(row.missing_reason)return lrReason(row.missing_reason);
  const reasons=[...new Set(researchStrings(row.reasons).map(lrReason))];
  return reasons.length?reasons.join("、"):row.note || "该日必要评分资料待补";
}
function lrHistoryModel(data,cutoff){
  const dayPattern=/^\d{4}-\d{2}-\d{2}$/;
  const items=Array.isArray(data.items)?data.items:[],bars=Array.isArray(data.bars)?data.bars:[];
  const days=[...new Set(Array.isArray(data.trade_dates)?data.trade_dates:[...items,...bars].map(row=>row.trade_date))]
    .filter(day=>typeof day==="string"&&dayPattern.test(day)&&(!cutoff||day<=cutoff)).sort().slice(-30);
  const prices=new Map(bars.map(row=>[row.trade_date,row]));
  const scores=new Map(items.map(row=>[row.trade_date+":"+row.family,row]));
  const values={LEFT:[],RIGHT:[],PRICE:[]};
  days.forEach((day,index)=>{
    for(const family of ["LEFT","RIGHT"]){
      const row=scores.get(day+":"+family),n=panoramaNumber(row?.setup_score);
      values[family].push({day,index,row,value:row?.status==="READY"&&n!==null&&n>=0&&n<=100?n:null,version:row?.version_id || null});
    }
    const row=prices.get(day),n=panoramaNumber(row?.close);
    values.PRICE.push({day,index,row,value:n!==null&&n>0?n:null,version:"price"});
  });
  const segments={};
  for(const key of Object.keys(values)){
    const parts=[];let current=[];
    for(const point of values[key]){
      if(point.value===null){if(current.length)parts.push(current);current=[];continue;}
      if(current.length&&(key!=="PRICE"&&(!point.version||current.at(-1).version!==point.version))){parts.push(current);current=[];}
      current.push(point);
    }
    if(current.length)parts.push(current);segments[key]=parts;
  }
  return {days,values,segments};
}
function lrHistoryChart(data,cutoff){
  const model=lrHistoryModel(data,cutoff),section=elt("section",undefined,"lr-history"),heading=elt("div",undefined,"lr-history-head");
  heading.append(elt("h3","近30个交易日 · 评分与收盘价"));
  const legend=elt("div",undefined,"lr-history-legend"),visible=new Set(["LEFT","RIGHT","PRICE"]),chart=elt("div");
  legend.setAttribute("role","group");legend.setAttribute("aria-label","趋势曲线显示开关");
  for(const [key,label] of [["LEFT","LEFT"],["RIGHT","RIGHT"],["PRICE","收盘价"]]){
    const toggle=button(label,()=>{if(visible.has(key))visible.delete(key);else visible.add(key);toggle.setAttribute("aria-pressed",String(visible.has(key)));draw();},"lr-legend-"+key.toLowerCase());
    toggle.setAttribute("aria-pressed","true");legend.append(toggle);
  }
  heading.append(legend);section.append(heading,elt("p","左轴为结构分，右轴为未复权收盘价（元）。缺数和评分版本变化处断线。","muted lr-history-note"),chart);
  function draw(){
    chart.replaceChildren();
    if(!model.days.length){chart.append(empty("所选日期之前暂无已保存的评分与行情"));return;}
    const scroll=elt("div",undefined,"lr-history-scroll"),content=elt("div",undefined,"lr-history-content");
    scroll.tabIndex=0;scroll.setAttribute("role","region");scroll.setAttribute("aria-label","近30个交易日趋势与明细，可横向滚动");
    const width=Math.max(980,model.days.length*70+240),right=width-80,x=index=>160+(index+0.5)*(width-240)/model.days.length;
    content.style.width=width+"px";
    const svg=panoramaSvg("svg",{viewBox:`0 0 ${width} 214`,width,height:214,role:"img","aria-label":"LEFT、RIGHT 盘后结构分与收盘价趋势"});
    const prices=model.values.PRICE.filter(point=>point.value!==null).map(point=>point.value);
    const low=prices.length?Math.min(...prices):0,high=prices.length?Math.max(...prices):1,padding=Math.max((high-low)*.15,high*.005,.01),priceMin=Math.max(0,low-padding),priceMax=high+padding;
    const y=(value,key)=>18+(key==="PRICE"?(priceMax-value)/(priceMax-priceMin):(100-value)/100)*152;
    for(let i=0;i<5;i++){
      const yy=18+i*38,line=panoramaSvg("line",{x1:58,x2:right,y1:yy,y2:yy,class:"lr-history-grid"}),label=panoramaSvg("text",{x:48,y:yy+4,"text-anchor":"end"});label.textContent=String(100-i*25);svg.append(line,label);
      if(visible.has("PRICE")&&prices.length){const price=panoramaSvg("text",{x:right+10,y:yy+4,class:"lr-price-axis"});price.textContent=researchNumber(priceMax-(priceMax-priceMin)*i/4);svg.append(price);}
    }
    for(const key of visible){
      for(const segment of model.segments[key]){
        if(segment.length>1)svg.append(panoramaSvg("polyline",{points:segment.map(point=>`${x(point.index)},${y(point.value,key)}`).join(" "),class:"lr-history-line lr-history-"+key.toLowerCase()}));
        for(const point of segment){
          const dot=panoramaSvg("circle",{cx:x(point.index),cy:y(point.value,key),r:3.5,class:"lr-history-point lr-history-"+key.toLowerCase()}),tooltip=panoramaSvg("title");
          tooltip.textContent=point.day+" · "+(key==="PRICE"?"收盘价 "+researchNumber(point.value)+" 元 · "+panoramaRatio(point.row?.return_ratio,true):key+" "+researchNumber(point.value,1)+" 分 · "+display(point.version));dot.append(tooltip);svg.append(dot);
        }
      }
    }
    model.days.forEach((day,index)=>{const label=panoramaSvg("text",{x:x(index),y:202,"text-anchor":"middle"});label.textContent=day.slice(5);svg.append(label);});
    if(!visible.size)content.append(empty("选择上方曲线即可显示趋势"));else content.append(svg);
    const rows=[];
    for(const family of ["LEFT","RIGHT"]){
      rows.push([family==="LEFT"?"LEFT 左侧结构":"RIGHT 右侧启动",...model.values[family].map(point=>{const cell=elt("span",researchNumber(point.value,1));cell.title=point.value===null?point.row?lrMissing(point.row):"该日暂无评分记录":display(point.version);return cell;})]);
    }
    rows.push(["收盘价（元）",...model.values.PRICE.map(point=>researchNumber(point.value))]);
    rows.push(["日涨跌幅",...model.values.PRICE.map(point=>elt("span",panoramaRatio(point.row?.return_ratio,true),panoramaTone(point.row?.return_ratio)))]);
    const detail=table(["盘后评分 / 行情",...model.days.map(day=>day.slice(5))],rows,"暂无历史明细");detail.classList.add("lr-history-table");content.append(detail);scroll.append(content);chart.append(scroll);
    if(!Object.values(model.values).some(points=>points.some(point=>point.value!==null)))chart.append(empty("此窗口的评分与行情资料待补"));
  }
  draw();return section;
}
function lrScore(row) {
  const wrap=elt("div",undefined,"lr-score"),score=panoramaNumber(row.setup_score);
  wrap.append(elt("strong",researchNumber(score,1),"numeric"));
  if(score!==null && score>=0 && score<=100){const bar=elt("progress");bar.max=100;bar.value=score;bar.setAttribute("aria-label",row.family+" 结构分 "+score);wrap.append(bar);}
  else {const missing=elt("span",lrStatus(row.status),"muted");missing.title=lrMissing(row);wrap.append(missing);}
  return wrap;
}
function showLrDetail(row,parent) {
  parent.querySelector(".lr-dialog")?.remove();
  const dialog=elt("dialog",undefined,"lr-dialog"),head=elt("header",undefined,"lr-dialog-head"),copy=elt("div");
  const heading=elt("h2",row.name || row.ts_code);heading.id="lr-detail-title";dialog.setAttribute("aria-labelledby",heading.id);
  copy.append(heading,elt("p",display(row.ts_code)+" · "+display(row.family)+" · "+display(row.trade_date),"muted"));
  const close=button("关闭详情",()=>dialog.close());head.append(copy,close);
  const body=elt("div",undefined,"lr-dialog-body");
  body.append(metrics([["结构分",researchNumber(row.setup_score,1)],["批次收盘价（元）",researchNumber(row.close)],["日涨跌幅",panoramaRatio(row.return_ratio,true)],["评分状态",lrStatus(row.status)]]));
  const history=card("近期趋势"),historyNotice=elt("p","正在读取近30个交易日…","muted");historyNotice.setAttribute("role","status");history.append(historyNotice);body.append(history);
  if(row.structure){
    const structure=row.structure,pattern=card((structure.label || "转强形态")+" · "+(structure.stage_label || display(structure.stage)));
    pattern.append(metrics([["LEFT",researchNumber(structure.left_score,1)],["RIGHT",researchNumber(structure.right_score,1)],["RIGHT两日净增",researchNumber(structure.right_gain_2d,1)],["LEFT前5日峰值",researchNumber(structure.left_peak,1)]]));
    const confirmed=elt("ul");for(const reason of researchStrings(structure.reasons))confirmed.append(elt("li",reason));pattern.append(confirmed);
    if(structure.pending_confirmations?.length){const pending=elt("div",undefined,"lr-pending");pending.append(elt("strong","待确认条件"));const list=elt("ul");for(const reason of researchStrings(structure.pending_confirmations))list.append(elt("li",reason));pending.append(list);pattern.append(pending);}
    body.append(pattern);
  }
  const parts=card("结构分构成"),source=row.subscores || {},values=source.parts || {},weights=source.weights || {};
  parts.append(table(["已保存分项","分项分","权重"],Object.entries(values).map(([key,value])=>[lrPartNames[key] || key,researchNumber(value,1),panoramaRatio(weights[key])]),"该批次未保存分项数值"));
  const reason=card("批次说明"),reasons=[...new Set(researchStrings(row.reasons).map(lrReason))];
  if(row.note)reason.append(elt("p",researchStrings(row.note).join("\n"),"details"));
  if(reasons.length){const list=elt("ul");for(const line of reasons)list.append(elt("li",line));reason.append(list);}
  if(!row.note&&!reasons.length)reason.append(empty("该批次未保存文字说明"));
  const evidence=card("指标与来源");
  evidence.append(table(["项目","已保存值"],[
    ["量比",researchNumber(row.volume_ratio)],["换手率",panoramaRatio(row.turnover_ratio)],
    ["评分状态",lrStatus(row.status)],["评分日期",row.trade_date],["策略版本",row.version_id],
    ["日线条数",panoramaCount(row.quality?.daily_count)],["完整周线",panoramaCount(row.quality?.completed_weeks)],
    ["板块五日收益",typeof row.quality?.sector_return_available==="boolean"?(row.quality.sector_return_available?"已有资料":"资料待补"):"—"],
    ["数据时间",time(row.observed_at)],["发布时间",time(row.published_at)],["来源",row.source],["记录编号",row.assessment_id],
  ],"暂无指标"));
  const sectors=card("已存板块关联");
  sectors.append(table(["板块","成员日期","来源 / 批次"],(row.sectors || []).map(item=>[item.name || item.id,item.membership_date,[item.source,item.source_batch].filter(Boolean).join(" · ") || "—"]),"该记录暂无已保存的板块关联"));
  body.append(parts,reason,evidence,sectors);dialog.append(head,body);parent.append(dialog);
  dialog.addEventListener("click",event=>{if(event.target===dialog){const box=dialog.getBoundingClientRect();if(event.clientX<box.left||event.clientX>box.right||event.clientY<box.top||event.clientY>box.bottom)dialog.close();}});
  dialog.showModal();close.focus();
  const token=state.token;
  async function loadHistory(){
    history.replaceChildren(elt("h2","近期趋势"),historyNotice);historyNotice.textContent="正在读取近30个交易日…";
    try{
      const data=await api(apiRoot+"/left-right-history?"+new URLSearchParams({ts_code:row.ts_code,trade_date:row.trade_date,days:"30"}));
      if(token!==state.token||!dialog.isConnected||!dialog.open)return;
      history.replaceChildren(lrHistoryChart(data,row.trade_date));
    }catch(error){
      if(token!==state.token||!dialog.isConnected||!dialog.open)return;
      historyNotice.textContent="近期趋势读取失败，请重试。";history.replaceChildren(elt("h2","近期趋势"),historyNotice,button("重试读取趋势",loadHistory));
    }
  }
  loadHistory();return dialog;
}
function lrRows(items,parent,mode="ALL") {
  const structureMode=items.some(row=>row.structure),columns=["排名","股票 / 代码","批次收盘（元）","日涨跌幅",structureMode?"LEFT / RIGHT":"结构分",structureMode?"形态进展":"量比 / 换手率","评分日期 / 版本","详情"];
  const rows=items.map((row,index)=>{
    const identity=elt("div",undefined,"sector-etf-identity");identity.append(elt("strong",row.name || row.ts_code),elt("span",row.ts_code,"muted numeric"));
    const activity=elt("div",undefined,"lr-cell-stack");activity.append(elt("span",researchNumber(row.volume_ratio)+" 倍"),elt("span",panoramaRatio(row.turnover_ratio),"muted"));
    const batch=elt("div",undefined,"lr-cell-stack");batch.append(elt("span",display(row.trade_date),"numeric"),elt("span",display(row.version_id),"muted"));
    const scores=structureMode?elt("div",undefined,"lr-dual-score"):lrScore(row),progress=structureMode?elt("div",undefined,"lr-cell-stack"):activity;
    if(structureMode){const structure=row.structure || {};scores.append(elt("span","L "+researchNumber(structure.left_score,1)+" · R "+researchNumber(structure.right_score,1),"numeric"),elt("small","RIGHT两日净增 "+researchNumber(structure.right_gain_2d,1),"muted"));progress.append(tag(structure.stage_label || (structure.stage==="CONFIRMED"?"条件齐备":"观察中")),elt("span",panoramaCount(structure.confirmed_count)+" / "+panoramaCount(structure.confirmation_total)+" 项确认","muted"));}
    return [elt("span",String((lrUI.page-1)*20+index+1),"numeric muted"),identity,elt("span",researchNumber(row.close),"numeric"),elt("span",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio)),scores,progress,batch,button("详情与趋势",()=>showLrDetail(row,parent))];
  });
  const result=table(columns,rows,mode==="ALL"?"所选日期、家族和搜索条件下暂无已保存评分":"暂无匹配结果");
  const t=result.querySelector("table");if(t){t.classList.add("lr-table","sector-etf-table");for(const row of t.tBodies[0].rows)Array.from(row.cells).forEach((cell,index)=>cell.dataset.label=columns[index]);}
  return result;
}
async function renderLeftRight() {
  const token=state.token,root=elt("div",undefined,"lr-page"),summary=elt("div",undefined,"lr-summary"),panel=card("盘后结构评分榜");
  const results=elt("div"),issues=elt("div"),notice=elt("p","正在读取已发布评分…","sector-etf-notice"),batch=elt("p","","research-batch");notice.setAttribute("role","status");
  const date=select("trade_date",[["","最新已发布日期"]]),search=input("search","q");date.value=lrUI.trade_date;search.value=lrUI.q;search.maxLength=80;search.placeholder="搜索股票名称或代码";
  const mode=select("structure_mode",[["ALL","原始结构分榜"],["STARTUP","整理后刚转强"],["PULLBACK","回调后再转强"]]);mode.value=lrUI.structure_mode;
  const form=elt("form",undefined,"sector-etf-filters lr-filters"),submit=elt("button","搜索","primary");submit.type="submit";form.append(field("股票名称或代码",search),field("评分日期",date),field("筛选方式",mode),submit);
  const parameters=elt("details",undefined,"lr-parameters"),parameterHeading=elt("summary","形态筛选参数"),parameterForm=elt("form",undefined,"lr-parameter-form"),parameterNotice=elt("p","","lr-parameter-note muted");parameterNotice.setAttribute("role","status");
  const parameterInputs={};
  for(const [key,label,min,max,scale] of [["min_left","LEFT前5日峰值优先参考",50,90,1],["min_right_gain","RIGHT近2日最低净增",1,15,1],["max_ma20_distance","距MA20最大偏离（%）",3,20,100]]){
    const node=input("number",key,true);node.min=String(min);node.max=String(max);node.step="1";node.value=String(lrUI.parameters[key]*scale);parameterInputs[key]=node;parameterForm.append(field(label,node));
  }
  const apply=elt("button","应用参数","primary");apply.type="submit";
  const reset=button("恢复默认",()=>{lrUI.parameters=lrDefaults();for(const [key,node] of Object.entries(parameterInputs))node.value=String(lrUI.parameters[key]*(key==="max_ma20_distance"?100:1));lrUI.page=1;return load();});
  const parameterActions=elt("div",undefined,"toolbar");parameterActions.append(apply,reset);parameterForm.append(parameterActions);
  parameters.append(parameterHeading,parameterForm,parameterNotice,elt("p","LEFT峰值用于优先参考；RIGHT需近2日净增达标且最新一天回升。形态结果按RIGHT结构分降序排列。","lr-parameter-note muted"));
  parameterForm.addEventListener("submit",event=>{event.preventDefault();if(!parameterForm.reportValidity())return;lrUI.parameters={min_left:Number(parameterInputs.min_left.value),min_right_gain:Number(parameterInputs.min_right_gain.value),max_ma20_distance:Number(parameterInputs.max_ma20_distance.value)/100};lrUI.page=1;action(load);});
  for(const node of Object.values(parameterInputs))node.addEventListener("input",()=>{parameterNotice.textContent="参数尚未应用，榜单仍使用已应用条件。";});
  const tabs=elt("div",undefined,"toolbar tabs");tabs.setAttribute("role","group");tabs.setAttribute("aria-label","评分家族");
  for(const [family,label] of [["LEFT","LEFT 左侧结构"],["RIGHT","RIGHT 右侧启动"]]){
    const tab=button(label,()=>{lrUI.family=family;lrUI.structure_mode="ALL";mode.value="ALL";lrUI.page=1;return load();});
    tab.dataset.family=family;tab.setAttribute("aria-pressed",String(lrUI.family===family&&lrUI.structure_mode==="ALL"));tabs.append(tab);
  }
  const pager=elt("div",undefined,"sector-etf-pagination lr-pagination"),pageLabel=elt("span","","muted"),previous=button("上一页",()=>{lrUI.page=Math.max(1,lrUI.page-1);return load();}),next=button("下一页",()=>{lrUI.page++;return load();});pager.append(pageLabel,previous,next);
  const reload=button("刷新评分",()=>load());
  const coverage=elt("p","","lr-coverage muted");
  panel.append(tabs,form,parameters,batch,coverage,notice,issues,results,pager);root.append(title("LEFT / RIGHT","盘后结构评分 · 转强形态筛选 · 近期趋势",reload),summary,panel);$("screen").replaceChildren(root);
  function active(request){return request===lrUI.request&&token===state.token&&state.page==="left-right"&&root.isConnected;}
  async function load(){
    clearTimeout(lrUI.timer);if(!root.isConnected||token!==state.token)return;const request=++lrUI.request;
    parameters.hidden=lrUI.structure_mode==="ALL";for(const child of tabs.children)child.setAttribute("aria-pressed",String(child.dataset.family===lrUI.family&&lrUI.structure_mode==="ALL"));
    parameterNotice.textContent="已应用：LEFT峰值参考 "+lrUI.parameters.min_left+" · RIGHT两日净增 ≥ "+lrUI.parameters.min_right_gain+" · MA20偏离 ≤ "+researchNumber(lrUI.parameters.max_ma20_distance*100,0)+"%";
    notice.textContent=lrUI.structure_mode==="ALL"?"正在读取已发布评分…":"正在全市场筛选形态（首次计算约需数秒）…";notice.hidden=false;notice.classList.remove("error");results.setAttribute("aria-busy","true");previous.disabled=next.disabled=reload.disabled=submit.disabled=true;
    try{
      const data=await api(apiRoot+"/left-right-info?"+new URLSearchParams({family:lrUI.structure_mode==="ALL"?lrUI.family:"RIGHT",structure_mode:lrUI.structure_mode,...lrUI.parameters,trade_date:lrUI.trade_date,q:lrUI.q,page:String(lrUI.page),page_size:"20"}));if(!active(request))return;
      const s=data.summary || {},upCount=panoramaNumber(s.up_count),returnCount=panoramaNumber(s.valid_return_count),ratio=returnCount>0&&upCount!==null?upCount/returnCount:null;
      summary.replaceChildren(metrics([["已保存候选",panoramaCount(s.total)],["最高结构分",researchNumber(s.max_score,1)],["上涨占比",panoramaRatio(ratio)],["涨幅 ≥ 9.5%",panoramaCount(s.high_return_count)]]));
      date.replaceChildren(...[["","最新已发布日期"],...(data.available_dates || []).map(day=>[day,day])].map(([value,label])=>{const item=elt("option",label);item.value=value;return item;}));date.value=lrUI.trade_date;
      batch.textContent="评分日期 "+display(data.selected_trade_date)+" · "+display(data.batch?.version_id)+" · 发布 "+time(data.batch?.published_at)+" · 有效评分 "+panoramaCount(s.valid_score_count)+" / "+panoramaCount(s.total)+" · "+(lrUI.structure_mode==="ALL"?lrUI.family:"RIGHT")+"结构分降序";
      const counts=data.structure_counts;coverage.hidden=!counts;
      coverage.textContent=counts?"底池 "+panoramaCount(counts.universe)+" · 可判定 "+panoramaCount(counts.evaluated)+" · 匹配 "+panoramaCount(counts.matched)+" · 资料待补 "+panoramaCount(counts.insufficient)+" · 观察中 "+panoramaCount(counts.watch)+" · 条件齐备 "+panoramaCount(counts.confirmed):"";
      lrUI.page=data.page;results.replaceChildren(lrRows(data.items || [],root,lrUI.structure_mode));issues.replaceChildren(researchIssues([...(data.issues || []),...(data.insufficient_reasons || []).map(item=>lrReason(item.reason)+" · "+panoramaCount(item.count)+"只")]));
      const pages=Math.max(1,data.pages || 0);pageLabel.textContent="共 "+panoramaCount(data.total)+" 项 · 第 "+data.page+" / "+pages+" 页";previous.disabled=data.page<=1;next.disabled=data.page>=pages;notice.hidden=true;
      $("freshness").textContent="盘后评分 "+display(data.selected_trade_date);
    }catch(error){if(!active(request))return;results.replaceChildren();summary.replaceChildren();issues.replaceChildren();batch.textContent="";coverage.textContent="";pageLabel.textContent="";notice.textContent=error?.message || "评分读取失败，请重新搜索或刷新。";notice.classList.add("error");}
    finally{if(active(request)){reload.disabled=submit.disabled=false;results.setAttribute("aria-busy","false");}}
  }
  researchSearch(search,form,lrUI,load);for(const event of ["input","compositionstart"])search.addEventListener(event,()=>{previous.disabled=next.disabled=true;});date.addEventListener("change",()=>{lrUI.trade_date=date.value;lrUI.page=1;action(load);});mode.addEventListener("change",()=>{lrUI.structure_mode=mode.value;lrUI.page=1;action(load);});await load();
}
function hotMetric(value,key) {
  const number=panoramaNumber(value);return number===null?"—":researchNumber(key==="net_cny"?number/1e8:number,key==="net_cny"?2:0);
}
function hotSectorChart(days,selected,key) {
  const width=days.length*280,svg=panoramaSvg("svg",{viewBox:"0 0 "+width+" 110",width,height:110,role:"img","aria-label":(key==="net_cny"?"主力净额（亿元）":"板块强度")+"历史曲线，缺数断开"});svg.classList.add("hot-curve");
  const points=days.map((day,index)=>{const sector=(day.top_sectors || []).find(item=>item.sector_id===selected);return {day,sector,index,value:panoramaNumber(sector?.[key])};});
  const values=points.filter(point=>point.value!==null).map(point=>point.value),lo=values.length?Math.min(...values):0,hi=values.length?Math.max(...values):0;
  const y=value=>hi===lo?56:88-(value-lo)/(hi-lo)*64;
  const baseline=hi>=0&&lo<=0?y(0):88;svg.append(panoramaSvg("line",{x1:30,x2:Math.max(30,width-30),y1:baseline,y2:baseline,class:"hot-chart-grid"}));
  let segment=[];function finish(){if(segment.length>1)svg.append(panoramaSvg("polyline",{points:segment.map(point=>point.join(",")).join(" "),class:"hot-chart-line"}));segment=[];}
  for(const point of points){if(point.value===null){finish();continue;}segment.push([point.index*280+140,y(point.value)]);}finish();
  for(const point of points){const x=point.index*280+140,label=panoramaSvg("text",{x,y:105,"text-anchor":"middle"});label.textContent=point.value===null?"缺数":hotMetric(point.value,key)+(key==="net_cny"?" 亿元":"");svg.append(label);
    if(point.value!==null){const dot=panoramaSvg("circle",{cx:x,cy:y(point.value),r:5,class:"hot-chart-dot"}),tip=panoramaSvg("title");tip.textContent=point.day.trade_date+" · "+display(point.sector?.name)+" · "+hotMetric(point.value,key);dot.append(tip);svg.append(dot);}}
  return svg;
}
function renderHotBoard(data,root,canvas,heading) {
  const days=[...(data.days || [])].sort((a,b)=>String(b.trade_date).localeCompare(String(a.trade_date)));
  const available=days.flatMap(day=>day.top_sectors || []);
  if(!available.some(item=>item.sector_id===hotUI.selected)){hotUI.selected=available[0]?.sector_id || "";hotUI.selectedDay=days[0]?.trade_date || "";}
  const selected=available.find(item=>item.sector_id===hotUI.selected);
  heading.textContent=(selected?.name || "暂无板块")+" · "+(hotUI.metric==="net_cny"?"主力净额（亿元）":"板块强度");
  if(!days.length){canvas.replaceChildren(empty("所选范围暂无已保存的热门板块快照"));return;}
  const track=elt("div",undefined,"hot-track"),columns=elt("div",undefined,"hot-columns");
  track.append(hotSectorChart(days,hotUI.selected,hotUI.metric));
  for(const day of days){
    const column=elt("section",undefined,"hot-day-column"),header=elt("header",undefined,"hot-day-heading");
    const latest=day.trade_date===data.latest_trade_date,today=day.trade_date===data.today_shanghai,boardOnly=latest||today||day.stock_mode!=="HISTORICAL_LR";
    header.append(elt("h3",day.trade_date),tag(boardOnly?(latest?"最新 · 仅板块":"当日 · 仅板块"):"历史归档"));
    const context=elt("details",undefined,"hot-day-source");context.append(elt("summary","采样 "+time(day.source_observed_at)),elt("p","来源 "+display(day.source)+" · 采集 "+time(day.collected_at)),elt("p","覆盖 "+panoramaCount(day.coverage?.loaded)+" / "+panoramaCount(day.coverage?.reported_total)),elt("p","源批次 "+researchStrings(day.source_batches).join(" · ")));
    header.append(context);column.append(header);
    const labels=elt("div",undefined,"hot-rank-labels");labels.append(elt("span","名次 / 板块"),elt("span","强度"),elt("span","净额（亿）"));column.append(labels);
    const ranking=elt("div",undefined,"hot-ranking");
    for(const sector of day.top_sectors || []){
      const row=button("",()=>{hotUI.selected=sector.sector_id;hotUI.selectedDay=day.trade_date;const scroll=canvas.scrollLeft;renderHotBoard(data,root,canvas,heading);canvas.scrollLeft=scroll;canvas.querySelector('[data-sector="'+CSS.escape(sector.sector_id)+'"][data-day="'+CSS.escape(day.trade_date)+'"]')?.focus({preventScroll:true});},"hot-sector-row");
      row.dataset.sector=sector.sector_id;row.dataset.day=day.trade_date;row.setAttribute("aria-pressed",String(sector.sector_id===hotUI.selected));row.classList.toggle("focused",sector.sector_id===hotUI.selected&&day.trade_date===hotUI.selectedDay);
      row.setAttribute("aria-label",day.trade_date+" "+sector.name+" 第 "+sector.rank+" 名");
      const name=elt("span",undefined,"hot-sector-name");name.append(elt("small",String(sector.rank ?? "—").padStart(2,"0"),"numeric"),elt("strong",sector.name || sector.sector_id));
      row.append(name,elt("span",hotMetric(sector.strength_raw,"strength_raw"),"numeric "+panoramaTone(sector.strength_raw)),elt("span",hotMetric(sector.net_cny,"net_cny"),"numeric "+panoramaTone(sector.net_cny)));ranking.append(row);
    }
    if(!(day.top_sectors || []).length)ranking.append(empty("该日暂无匹配板块"));column.append(ranking);
    const stocks=elt("section",undefined,"hot-stocks"),sector=(day.top_sectors || []).find(item=>item.sector_id===hotUI.selected);
    stocks.append(elt("h3",selected?.name || "板块历史"));
    if(boardOnly)stocks.append(elt("p","最新交易日与当天仅展示板块。","hot-stock-note"));
    else{
      stocks.append(elt("p","盘后评分 "+display(day.score_trade_date),"hot-stock-note"));
      for(const [family,threshold] of [["LEFT",75],["RIGHT",70]]){
        const group=elt("section",undefined,"hot-stock-group"),items=sector?.stock_groups?.[family] || [];
        group.append(elt("h4",family+" ≥ "+threshold+" 分 · "+panoramaCount(sector?.group_totals?.[family])+" 只"));
        for(const row of items){const item=button("",()=>showLrDetail(row,root),"hot-stock-card"),copy=elt("span",undefined,"hot-stock-identity"),scores=elt("span",undefined,"hot-stock-values");const memberDate=(row.sectors || []).filter(link=>link.id===sector.sector_id&&link.membership_date&&link.membership_date<=row.trade_date).map(link=>link.membership_date).sort().at(-1);copy.append(elt("strong",row.name || row.ts_code),elt("small",row.ts_code,"numeric muted"),elt("small","成员关系 "+display(memberDate),"muted"));scores.append(elt("b",researchNumber(row.setup_score,1)+" 分","numeric"),elt("small",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio)));item.append(copy,scores);group.append(item);}
        if(!items.length)group.append(elt("p",!sector?"该板块未在当日展示范围内":!day.score_trade_date?"该日暂无已保存评分":"暂无有效关联且达标的评分记录","hot-stock-note"));stocks.append(group);
      }
      stocks.append(elt("p","按评分日及之前最新已存成员关系筛选，结构分降序，每组最多 5 只。","hot-stock-note"));
    }
    if(sector)stocks.append(elt("p","板块涨跌 "+panoramaRatio(sector.return_ratio,true)+" · 数据时间 "+time(sector.observed_at),"hot-stock-note"));
    column.append(stocks);columns.append(column);
  }
  track.append(columns);canvas.replaceChildren(track);
}
async function renderHotSectors() {
  const token=state.token,root=elt("div",undefined,"hot-page"),panel=card("热门板块历史"),summary=elt("div",undefined,"research-batch"),issues=elt("div"),notice=elt("p","正在读取已保存板块…","sector-etf-notice");notice.setAttribute("role","status");
  const search=input("search","q");search.value=hotUI.q;search.maxLength=80;search.placeholder="搜索板块名称或代码";
  const days=select("days",[["5","近 5 个交易日"],["10","近 10 个交易日"],["20","近 20 个交易日"]]),limit=select("limit",[["10","每列前 10"],["20","每列前 20"],["50","每列前 50"]]);days.value=hotUI.days;limit.value=hotUI.limit;
  const form=elt("form",undefined,"hot-filters"),submit=elt("button","搜索","primary");submit.type="submit";form.append(field("板块名称或代码",search),field("历史范围",days),field("显示数量",limit),submit);
  const toolbar=elt("div",undefined,"toolbar tabs"),heading=elt("h3","","hot-selected-title"),canvas=elt("div",undefined,"hot-canvas");canvas.tabIndex=0;canvas.setAttribute("role","region");canvas.setAttribute("aria-label","热门板块多日对照，可横向滚动");
  for(const [key,label] of [["strength_raw","强度曲线"],["net_cny","净额曲线"]]){const tab=button(label,()=>{hotUI.metric=key;for(const child of toolbar.children)child.setAttribute("aria-pressed",String(child.dataset.metric===key));if(hotUI.data){const scroll=canvas.scrollLeft;renderHotBoard(hotUI.data,root,canvas,heading);canvas.scrollLeft=scroll;}});tab.dataset.metric=key;tab.setAttribute("aria-pressed",String(key===hotUI.metric));toolbar.append(tab);}
  const reload=button("刷新板块",()=>load());panel.append(form,summary,issues,notice,toolbar,heading,elt("p","最新日期在左；点击板块查看跨日强度及历史 LEFT / RIGHT 股票。左右滚动查看更多日期。","sector-etf-scope"),canvas);root.append(title("热门板块","多日板块强度与历史评分关联",reload),panel);$("screen").replaceChildren(root);
  function active(request){return request===hotUI.request&&token===state.token&&state.page==="hot-sectors"&&root.isConnected;}
  async function load(){
    clearTimeout(hotUI.timer);if(!root.isConnected||token!==state.token)return;const request=++hotUI.request;notice.hidden=false;notice.textContent="正在读取已保存板块…";notice.classList.remove("error");canvas.setAttribute("aria-busy","true");reload.disabled=submit.disabled=true;
    try{
      const data=await api(apiRoot+"/hot-sectors-info?"+new URLSearchParams({days:hotUI.days,limit:hotUI.limit,q:hotUI.q}));if(!active(request))return;
      hotUI.data=data;const scroll=canvas.scrollLeft;renderHotBoard(data,root,canvas,heading);canvas.scrollLeft=scroll;issues.replaceChildren(researchIssues(data.issues));
      summary.textContent="最新交易日 "+display(data.latest_trade_date)+" · 已保存 "+panoramaCount(data.days?.length)+" 个交易日 · 搜索保留原始排名";notice.hidden=true;$("freshness").textContent="板块数据时间见各日期";
    }catch(error){if(!active(request))return;hotUI.data=null;canvas.replaceChildren();summary.textContent="";heading.textContent="";issues.replaceChildren();notice.textContent="板块读取失败，请重新搜索或刷新。";notice.classList.add("error");}
    finally{if(active(request)){reload.disabled=submit.disabled=false;canvas.setAttribute("aria-busy","false");}}
  }
  const composing=researchSearch(search,form,hotUI,load);for(const control of [days,limit])control.addEventListener("change",()=>{hotUI[control.name]=control.value;action(load);});hotUI.reload=()=>composing()?undefined:load();await load();
}
// Numbers come from the rule snapshot the server will give the next new cycle, never from this file.
function rulePercent(value) {
  const n=Number(value);
  return Number.isFinite(n) ? (n*100).toFixed(1)+"%" : "—";
}
function flowChain(steps, label) {
  const chain=elt("ol",undefined,"flow-chain");
  if (label) chain.setAttribute("aria-label",label);
  const box=(name,detail)=>{
    const node=elt("div",undefined,"flow-node");node.append(elt("strong",name));
    if (detail) node.append(elt("span",detail));
    return node;
  };
  for (const [name,detail,otherwise] of steps) {
    const step=elt("li",undefined,"flow-step");
    // A step given as a list of [name, detail] pairs is a set of alternative outcomes, stacked.
    if (Array.isArray(name)) { const split=elt("div",undefined,"flow-split");split.append(...name.map(pair=>box(...pair)));step.append(split); }
    else step.append(box(name,detail));
    if (otherwise) {
      const drop=elt("p",undefined,"flow-drop");
      drop.append(elt("b","否则"),document.createTextNode(otherwise));step.append(drop);
    }
    chain.append(step);
  }
  return chain;
}
function flowBranch(name, context, rows) {
  const branch=elt("section",undefined,"flow-branch"),list=elt("ol",undefined,"flow-rules");
  branch.append(elt("h4",name),elt("p",context,"flow-branch-context"));
  for (const [label,condition,action,tone] of rows) {
    const row=elt("li",undefined,"flow-rule"),copy=elt("div",undefined,"flow-rule-condition");
    copy.append(elt("strong",label),elt("span",condition));
    row.append(copy,elt("span",action,"flow-action flow-action-"+tone));list.append(row);
  }
  branch.append(list);
  return branch;
}
function exitLineTable(rule) {
  const order=["BEAR_DEFENSE","RANGE_ROTATION","BULL_OFFENSE"],table=elt("table",undefined,"flow-table");
  const head=table.createTHead().insertRow();head.append(elt("th","各线取值"));
  for (const key of order) { const cell=elt("th",regimes[key][0],"regime-text-"+regimes[key][1]);cell.scope="col";head.append(cell); }
  const body=table.createTBody(),bull=rule.regime_bull_volume_ratio,bear=rule.regime_bear_volume_ratio;
  const line=key=>row=>row[key][0]+" × ATR20，限 "+rulePercent(row[key][1])+"–"+rulePercent(row[key][2]);
  const rows=[
    ["判定档位",key=>({BEAR_DEFENSE:"各指数收盘低于 MA20，且任一 MA20 下行或量能比 ≤ "+bear,
      RANGE_ROTATION:"其余情况；指数数据不足时也按本档并标注",
      BULL_OFFENSE:"各指数收盘高于 MA20、MA20 上行，且量能比 ≥ "+bull})[key]],
    ["止损线",line("stop_loss")],["移动止盈启动线",line("trail_start")],["自峰值回撤线",line("trail_drawdown")],
    ["目标止盈线",line("target_reduce")],
    ["滞涨退出",row=>"T+"+row.stagnant_days+" 起浮盈低于 +"+rulePercent(row.stagnant_return)],
    ["持有上限",row=>"T+"+row.max_days],
  ];
  for (const [label,value] of rows) {
    const tr=body.insertRow(),name=elt("th",label);name.scope="row";tr.append(name);
    for (const key of order) tr.append(elt("td",label==="判定档位" ? value(key) : value(rule.exit_table[key])));
  }
  const wrap=elt("div",undefined,"flow-table-wrap");wrap.append(table);
  return wrap;
}
// Rule sections the reader has opened; the workbench rebuilds the notice on every refresh.
const openRuleSections=new Set();
function ruleSection(key, number, name, gist) {
  const section=elt("details",undefined,"flow-section"),summary=elt("summary"),heading=elt("h3");
  heading.append(elt("span",number,"backtest-rule-number"),document.createTextNode(name));
  summary.append(heading,elt("span",gist,"flow-gist"));
  section.open=openRuleSections.has(key);
  section.addEventListener("toggle",()=>{ if (section.open) openRuleSections.add(key); else openRuleSections.delete(key); });
  section.append(summary);
  return section;
}
function backtestV22Rules(rule) {
  const notice=elt("aside",undefined,"backtest-rules");
  const heading=elt("div",undefined,"backtest-rules-heading");
  heading.append(elt("h2","板块穿透 ETF · 自动模拟规则"),elt("span","新周期规则 "+rule.version,"tag"));
  notice.append(heading);
  const entry=ruleSection("entry-v22","01","入场与资金","五轮研判、入场门槛与按账户额度撮合");
  entry.append(flowChain([
    ["五轮研判","按模型选择的 ETF 与跨板块优先级排队，维持、转弱和退潮不新开仓"],
    ["入场检查","已核验产品，板块暴露至少 15%，成交额至少 500 万元，具备有效参考价；已有持仓、当日硬止损和暂停状态限制新买"],
    ["资金池与盘口","按大盘档位、持仓资金、待买预占和现金分配额度；买入读取卖一价并检查盘口、停牌、涨停和价格偏离"],
  ],"入场流程"));
  if (rule.allocation) entry.append(table(["大盘档位","持仓与待买上限","资金占用上限"],
    Object.entries(rule.allocation).map(([key,a])=>[regimes[key]?.[0] ?? key,a.positions,pct(a.invested_ratio,100)]),"暂无额度配置"));
  const exit=ruleSection("exit-v22","02","持仓与退出","盘中采样、盘前重算和 T+1 撮合");
  exit.append(flowChain([
    ["退出阈值","按前收盘双指数档位与 ETF ATR20 计算，ATR20 缺失时取阈值下限；盘前可重算，周期详情记录调整"],
    ["盘中监控","依据落库行情判断硬止损、余仓保本、移动止盈、目标止盈减半和时间退出；报告可触发转弱减半、跨日第二次转弱或退潮清仓"],
    ["待卖与复核","按 T+1 可卖份额和买一盘口撮合。隔夜订单先复核，目标止盈减半单在 09:40 起复核"],
  ],"退出流程"));
  if (rule.exit_table) exit.append(exitLineTable(rule));
  notice.append(entry,exit);
  return notice;
}

let backtestRulesOpen=false;
function wrapBacktestRules(notice, rule) {
  const shell=elt("details",undefined,"backtest-rules-shell"), summary=elt("summary"), copy=elt("span",undefined,"backtest-rules-summary");
  copy.append(elt("strong","自动模拟规则"),elt("span","五轮研判 → ETF 准入 → 买入/等待 → 退出监控 → 成交","backtest-rules-path"));
  summary.append(copy,elt("span",rule?.version ? rule.version.replace("hermes_signal_cycle_","") : "说明","tag"));
  shell.open=backtestRulesOpen;
  shell.addEventListener("toggle",()=>{backtestRulesOpen=shell.open;});
  shell.append(summary,notice);
  return shell;
}
function backtestRulesNotice(rule) {
  if (rule?.version === v22Version) return wrapBacktestRules(backtestV22Rules(rule),rule);
  const exits=rule?.exit_table ? rule : null,half=rulePercent(rule?.reduce_ratio ?? "0.50").replace(".0%","%");
  const notice=elt("aside",undefined,"backtest-rules");
  notice.setAttribute("aria-labelledby","backtest-rules-title");
  const heading=elt("div",undefined,"backtest-rules-heading"),name=elt("h2","板块穿透 ETF · 自动模拟规则");
  name.id="backtest-rules-title";
  heading.append(name,elt("span",rule?.version ? "新周期规则 "+rule.version : "规则说明","tag"));
  notice.append(heading,elt("p","适用于自动周期；手动组合按您设置的节点执行。每个周期开仓时冻结当时的规则，下方为之后新开周期使用的规则，点标题展开。","backtest-rules-intro"));

  const screen=ruleSection("screen","01","筛选逻辑 · 什么情况下买入","五轮研判 → 板块方向 → AI 选 ETF → 代表性 → 资料核验 → 活动周期 → 登记买入");
  screen.append(flowChain([
    ["五轮研判","09:35、10:35、13:05、14:05、14:30，AI 逐板块判断方向"],
    ["板块方向","本轮为新增或加强","维持只观察或继续持仓，不加仓；转弱、退潮不买"],
    ["AI 选 ETF","从已冻结的板块—指数关联里明确选出，每板块至多 3 只","未选中或引用有误，不入场"],
    ["代表性","板块成分与指数权重的重合未被否决；成员不少于 300 只的大板块须有已发布的产业归属或显式关联","仅作观察项"],
    ["资料核验","境内被动行业/主题 ETF 的身份、交易规则、交易单位、上市状态和当日报价均已核验","待复核期间暂停新开仓"],
    ["活动周期","该 ETF 当前没有未结束的周期","沿用原周期，不重复开仓"],
    ["登记买入","由节点之后第一条有效报价成交，资金须够一手及费用","成交前板块转弱或退潮，撤销买入"],
  ],"筛选逻辑"));

  const trade=ruleSection("trade","02","交易逻辑 · 买入后怎么卖",exits
    ? "买入成交 → 冻结退出计划 → 报价与报告触发 → 登记卖单 → 减仓或全清"
    : "买入成交 → 报告触发 → 登记卖单 → 减仓或全清");
  const report=[["明确退潮","绑定板块被判为退潮","全清","exit"]];
  if (exits) {
    trade.append(flowChain([
      ["买入成交","成本取实际成交价，当日买入的份额次日才可卖"],
      ["冻结退出计划","按买入前一交易日的大盘档位（"+(exits.regime_mode==="DUAL" ? "沪深300 + 中证1000" : "上证指数")+"）和该 ETF 的 ATR20 算出各线，之后不再变"],
      ["持仓","之后每条报价、每份报告各判一次，先撮合已有订单再判规则"],
    ],"开仓"));
    const quote=[
      ["成本止损","浮盈 ≤ −止损线","全清","exit"],
      ["余仓保本","已减过仓，峰值浮盈到过 +"+rulePercent(exits.breakeven_arm_return)+" 或已目标止盈，现价 ≤ 成本 × "+exits.breakeven_buffer,"全清","exit"],
      ["移动止盈","峰值浮盈 ≥ 启动线，且自峰值回撤 ≥ 回撤线","全清","exit"],
    ];
    if (exits.time_exit_enabled) quote.push(["到期退出","14:05 起：持有交易日到上限；或到滞涨天数且浮盈低于滞涨线","全清","exit"]);
    quote.push(["目标止盈","未减过仓，浮盈 ≥ 目标线","减"+half+"，并启用保本","reduce"]);
    report.push(["首次转弱","绑定板块首次被判转弱，同一周期只减一次","减"+half,"reduce"],
      ["再次转弱","跨交易日第 "+exits.weak_exit_trade_days+" 次转弱，同一天多次只计一次","全清","exit"]);
    if (exits.bear_early_weak_exit) report.push(["弱势档早衰","弱势档、保本未启用、成交次日起现价低于成本时首次转弱","全清","exit"]);
    report.push(exits.hold_clears_weak_days===false
      ? ["转强或维持","转强时转弱计数清零；维持、待核实或本轮未覆盖则不变","继续持有","hold"]
      : ["转强或维持","转弱计数清零；待核实或本轮未覆盖则不变","继续持有","hold"]);
    const fork=elt("div",undefined,"flow-fork");
    fork.append(flowBranch("每条报价","五轮采样和轮后补价；自上而下判，命中第一条即停",quote),
      flowBranch("每份研判报告","只看本周期绑定的板块",report));
    trade.append(fork);
  } else {
    trade.append(flowChain([
      ["买入成交","成本取实际成交价，当日买入的份额次日才可卖"],
      ["持仓","只由研判报告触发卖出，没有按价格或持有天数的退出"],
    ],"开仓"));
    report.push(["首次转弱","绑定板块首次被判转弱，同一周期只减一次","减"+half,"reduce"],
      ["转强或维持","已登记的待卖目标保留","继续持有","hold"]);
    const fork=elt("div",undefined,"flow-fork");fork.append(flowBranch("每份研判报告","只看本周期绑定的板块",report));
    trade.append(fork);
  }
  trade.append(flowChain([
    ["登记卖单","全清覆盖未成交的减仓；减仓按交易单位向下取整"],
    ["等待成交","由之后第一条有效报价成交，遵守 T+1；每轮后 30、120、300 秒补价至多 3 次，轮次失败时也为卖单补价"],
    [[["减仓成交","余仓继续持有，回到上面的判定"],["全清成交","周期结束，计入胜率与收益"]]],
  ],"成交"));
  if (exits) trade.append(exitLineTable(exits));

  const notes=ruleSection("notes","03","口径说明","研判参考、取价口径、历史周期"),foot=elt("div",undefined,"backtest-rules-foot");
  for (const [label,text] of [
    ["研判参考","主板占比、板块暴露、核心股、当日报价、规模和日均成交额供 AI 综合研判；规模与流动性保留资料日期、覆盖和缺失状态，不设统一数值准入线。"],
    ["取价口径","浮盈和峰值只用轮次采样到的报价，不用日线最高价；ATR20 取买入前 20 个交易日，缺失时各线取下限并标注。"],
    ["历史周期",exits ? "按 v1 开仓的周期没有价格和时间退出，只有首次转弱减"+half+"、明确退潮全清；每笔实际使用的规则和各线见下方周期的退出计划。"
      : "已有持仓退出沿用创建时冻结的规则；实际进度见下方节点与成交记录。"],
  ]) {
    const line=elt("p");line.append(elt("strong",label),document.createTextNode(text));foot.append(line);
  }
  notes.append(foot);
  notice.append(screen,trade,notes);
  return wrapBacktestRules(notice,rule);
}

async function renderBacktests({forceRefresh = true} = {}) {
  if (forceRefresh || !state.view) {
    if (!await refresh() || state.page!=="backtest") return;
  }
  const tabs=elt("div",undefined,"toolbar tabs compact-tabs");
  for (const [mode,name] of [["auto","自动周期"],["manual","手动组合"]]) {
    const b=button(name,()=>{state.mode=mode;return renderBacktests({forceRefresh:false});});
    b.setAttribute("aria-pressed",String(state.mode===mode)); tabs.append(b);
  }
  const screen=$("screen");
  const account=state.view.v22_account;
  const rule={...state.view.new_cycle_rule,...(account?{exit_table:account.exit_table,allocation:account.allocation}:null)};
  const headControls=elt("div",undefined,"toolbar");
  headControls.append(tabs);
  let rulesDialog=null;
  if (state.mode==="auto") {
    const rulesModal=makeModal("自动模拟规则","五轮研判 → ETF 准入 → 买入/等待 → 退出监控 → 成交");
    rulesModal.body.append(backtestRulesNotice(rule));
    rulesDialog=rulesModal.dialog;
    headControls.append(button("规则说明",()=>openDialog(rulesDialog)),button("刷新账本",()=>renderBacktests({forceRefresh:true})));
  }
  screen.replaceChildren(title("回测工作台",state.mode==="auto"?"自动模拟账户净值、持仓风控与周期生命周期":"手动节点组合编辑与独立历史重放",headControls));
  if (state.mode==="auto") {
    stopPoll();
    renderAutomaticBacktests(screen,state.view,rulesDialog);
    return;
  }
  const saved=await api(apiRoot+"/drafts");
  if (state.page!=="backtest" || state.mode!=="manual") return;
  const pane=elt("div",undefined,"split"), editor=card("组合编辑");
  const drafts=renderSavedDrafts(saved.drafts);
  const pick=input("file","bundle"); pick.accept=".json,application/json";
  pick.addEventListener("change",()=>action(async()=>{
    const file=pick.files[0]; if(!file)return;
    if(file.size>8*1024*1024) throw new Error("证据包超过 8 MiB");
    const bundle=JSON.parse(await file.text());
    if(bundle.schema_version!=="stock-v4-manual-v1" || !Array.isArray(bundle.nodes) || !bundle.instruments || !Array.isArray(bundle.quotes)) {
      throw new Error("请选择 stock-v4-manual-v1 证据包");
    }
    state.editor=bundle; state.draft=null; state.parent=null; await renderBacktests({forceRefresh:false});
  }));
  editor.append(field("导入本地历史证据包",pick));
  const history=elt("details");
  history.append(elt("summary","从已保存行情选取报价"));
  const historyForm=elt("form",undefined,"fields");
  const historyCode=input("text","etf",true); historyCode.placeholder="512480.SH";
  const historyFrom=input("datetime-local","from",true);
  const historyCutoff=input("datetime-local","cutoff",true);
  const merge=input("checkbox","merge");
  const historySubmit=elt("button","读取报价"); historySubmit.type="submit";
  historyForm.append(field("ETF 代码",historyCode),field("开始时间（北京时间）",historyFrom),
    field("截止时间（北京时间）",historyCutoff),field("加入当前组合",merge),historySubmit);
  historyForm.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    const bundle=await api(apiRoot+"/history","POST",{etf:historyCode.value.trim().toUpperCase(),
      from:historyFrom.value+":00+08:00",cutoff:historyCutoff.value+":00+08:00"});
    if (merge.checked && state.editor) {
      if (bundle.cutoff!==state.editor.cutoff || bundle.price_mode!==state.editor.price_mode ||
          JSON.stringify(bundle.calendar)!==JSON.stringify(state.editor.calendar)) {
        throw new Error("合并报价时，截止时间、价格模式和交易日历须一致");
      }
      const savedQuotes=new Map(state.editor.quotes.map(q=>[q.id,q]));
      for (const quote of bundle.quotes) savedQuotes.set(quote.id,quote);
      Object.assign(state.editor.instruments,bundle.instruments);
      state.editor.quotes=[...savedQuotes.values()];
    } else {
      state.editor=bundle; state.draft=null; state.parent=null;
    }
    await renderBacktests({forceRefresh:false});
  });});
  history.append(historyForm); editor.append(history);
  const nodePreview=state.editor?renderEditor(editor):null;
  if (!state.editor) editor.append(empty("从已保存场景、自动周期或本地证据包开始"));
  pane.append(editor,drafts.panel); screen.append(pane);
  if (nodePreview) screen.append(nodePreview);
  if (drafts.comparisonCard) screen.append(drafts.comparisonCard);
  if (state.editor || state.draft) {
    const result=card("回测结果"); result.id="job-result"; screen.append(result);
    renderResult(state.draft?.job);
  }
  if (state.draft) await poll();
  const touch=await api(apiRoot+"/touch");
  if (state.page!=="backtest" || state.mode!=="manual" || !touch.result) return;
  const section=card("三日历史触达");
  const groups=Object.entries(touch.result?.by_original_signal||{});
  section.append(elt("p",(touch.frozen?"冻结样本 · ":"")+"截止 "+time(touch.result.as_of),"muted"));
  section.append(table(["原提示","有效样本","触达","触达率","待满窗","缺价格"],groups.map(([key,r])=>[
    key,r.valid,r.touched,pct(r.touch_pct),r.wait_window,r.missing_price
  ]),"暂无已接入的三日触达结果"));
  screen.append(section);
}
function cycleLabel(cycle) {
  return [cycle.etf,cycle.display_name].filter(Boolean).join(" ");
}

const executionReasons = {
  WAIT_BOOK:"等待盘口", WAIT_BID:"等待买一报价", HALTED:"停牌",
  WAIT_REVIEW:"等待隔夜复核", ENTRY_WITHDRAWN:"研判撤回买入",
  SKIP_THIN_BOOK:"盘口深度不足", SKIP_PRICE_DEVIATION:"价格偏离", SKIP_CHASE_DAY_GAIN:"当日涨幅达到禁追高上限",
  SKIP_CHASE_DAY_HIGH:"日内最高涨幅达到禁追高上限",
  SKIP_LIMIT_UP:"涨停", SKIP_ENTRY_CUTOFF:"超出买入时段",
  PRODUCT_REVIEW_REQUIRED:"产品资料待复核", PRE_APPROVAL_QUOTE:"等待审核后的报价",
  OVERNIGHT_REVIEW_CANCELLED:"隔夜复核取消", BELOW_TRADING_UNIT:"不足一手",
  MARKET_FEED_UNAVAILABLE:"行情连续异常",
};
const executionLabel=reason=>executionReasons[reason] ?? statusName(reason);
const regimeLabel=value=>regimes[value]?.[0] ?? value;
const fractionPct=value=>pct(value,100);
const backtestTime=value=>time(value).replace(/(\d{2}:\d{2}:\d{2})\.\d+$/, "$1");

function automaticCycleButton(cycle) {
  if (!cycle.book.fills.length && cycle.rule.version===v22Version) return null;
  return button("复制到手动",async()=>{
    const result=await api(apiRoot+"/copy-auto","POST",{cycle_id:cycle.id});
    state.mode="manual"; await openDraft(result.id);
  });
}

function automaticExitTable(cycles) {
  const rows=cycles.filter(c=>c.book.fills.length).map(cycle=>{
    const seen=cycle.exit_view, plan=cycle.exit_plan;
    if (cycle.rule.version===v22Version && seen?.stop_loss_price!=null) {
      const protection=seen.trailing_price ?? "未激活";
      const window=seen.max_days==null?"—":"T+"+cycle.elapsed_trade_days+" / T+"+seen.max_days;
      const notes=[
        seen.atr_missing?"ATR20 缺失，阈值取下限":null,
        seen.last_reprice?"更新 "+seen.last_reprice:null,
        seen.weak_days?.length?"转弱 "+seen.weak_days.length+" 日":null,
      ].filter(Boolean).join(" · ");
      return [cycleLabel(cycle),cycle.rule.version,regimeLabel(seen.regime),fractionPct(seen.atr20),
        seen.stop_loss_price,protection+" · 保本启动 "+fractionPct(seen.arm_ratio)+" / 回撤 "+fractionPct(seen.drawdown_ratio),
        fractionPct(seen.target_ratio),fractionPct(seen.return_ratio),fractionPct(seen.peak_return_ratio),
        seen.breakeven_price ?? "未激活",window,notes || null];
    }
    if (!plan) {
      const note=cycle.rule.version===v22Version?"退出数据待核实":"无价格退出";
      return [cycleLabel(cycle),cycle.rule.version,null,null,null,null,null,null,null,null,null,note];
    }
    return [cycleLabel(cycle),cycle.rule.version,regimeLabel(plan.market_regime),fractionPct(plan.atr20),
      "-"+fractionPct(plan.stop_loss),fractionPct(plan.trail_start)+" / "+fractionPct(plan.trail_drawdown),fractionPct(plan.target_reduce),
      fractionPct(seen?.return_ratio),fractionPct(seen?.peak_return_ratio),
      seen?.breakeven_armed ? (seen.remainder?"已武装 · 余仓生效":"已武装 · 待减仓") : "未武装",
      seen?.held_days==null ? "— / T+"+plan.max_days : "T+"+seen.held_days+" / T+"+plan.max_days,
      plan.flags.map(flag=>exitFlags[flag] || flag).join(" · ") || null];
  });
  return table(["ETF","规则版本","大盘档位","ATR20","止损线","移动止盈 / 阈值","目标止盈减半","采样浮盈","采样峰值","余仓保本","持有日 / 上限","标注"],rows,"暂无已成交的自动周期");
}

function automaticOrdersTable(cycles) {
  if (cycles.length && cycles.every(c=>c.rule.version!==v22Version)) {
    const rows=cycles.flatMap(cycle=>{
      const price=new Map(cycle.book.fills.map(f=>[f.order_id,f.price]));
      return cycle.orders.map(o=>[
        cycleLabel(cycle),actions[o.action],backtestTime(o.requested_at),o.theoretical,o.target,o.remaining,
        o.action==="REDUCE" && Number(o.theoretical)>0 ? pct(Number(o.target)*Number(cycle.rule.reduce_ratio)/Number(o.theoretical),100) : null,
        statusName(o.status),exitReasons[o.trigger_reason] ?? o.trigger_reason,o.trigger_price,price.get(o.id),
      ]);
    });
    return table(["ETF","动作","节点时间","理论份额","取整后目标","剩余份额","取整后减仓比例","状态","触发原因","触发价","成交价"],rows,"暂无自动节点");
  }
  const rows=cycles.flatMap(cycle=>{
    const fills=new Map();
    for (const f of cycle.book.fills) {
      const items=fills.get(f.order_id) ?? [];
      items.push(f);
      fills.set(f.order_id,items);
    }
    return cycle.orders.map(order=>{
      const matched=fills.get(order.id) ?? [];
      return [
        cycleLabel(cycle),actions[order.action],backtestTime(order.requested_at),order.budget,order.target,
        matched.length?matched.reduce((n,f)=>n+f.quantity,0):null,order.remaining,statusName(order.status),
        exitReasons[order.trigger_reason] ?? order.trigger_reason,
        executionLabel(order.close_reason ?? (order.status==="PENDING"?order.last_block:null)),
        order.trigger_price ?? order.reference_price,matched.at(-1)?.price,
      ];
    });
  });
  return table(["ETF","动作","节点时间（北京）","预占（元）","目标份额","已成交份额","待成交份额","状态","触发原因","执行原因","触发 / 参考价","末次成交价"],rows,"暂无自动节点");
}

function automaticFillsTable(cycles) {
  return table(["ETF","动作","成交时间（北京）","行情源时间（北京）","参考价","成交价","成交份额","成交额（元）","费用（元）"],cycles.flatMap(c=>c.book.fills.map(f=>[
    cycleLabel(c),actions[f.action],backtestTime(f.filled_at),backtestTime(f.data_at),f.raw_price,f.price,f.quantity,f.amount,f.fee,
  ])),"暂无成交");
}

function automaticLotsTable(cycles) {
  return table(["ETF","买入日","可卖日期","剩余份额"],cycles.flatMap(c=>c.book.lots.filter(l=>l.remaining).map(l=>[
    cycleLabel(c),l.bought_on,l.sellable_from,l.remaining,
  ])),"暂无持仓批次");
}

function detailCard(name,...contents) {
  const panel=elt("details",undefined,"card detail-card"),summary=elt("summary");
  summary.append(elt("h2",name));
  panel.append(summary,...contents);
  return panel;
}
function compactCycleCell(cycle) {
  const cell=elt("div",undefined,"cycle-main-cell");
  cell.append(elt("strong",cycleLabel(cycle)),elt("small",cycleHoldingTime(cycle)+" · "+resultBasisName(cycle.valuation?.basis)));
  return cell;
}
function compactProfitCell(cycle) {
  const v=cycle.valuation || {}, cell=elt("div",undefined,"cycle-profit-cell");
  cell.append(elt("strong",pct(v.return_pct),"numeric"),elt("small",[v.price_cny?"估值 "+v.price_cny:null,backtestTime(cycle.valuation_price_at)].filter(x=>x && x!=="—").join(" · ")));
  return cell;
}
function compactAmountCell(cycle) {
  const v=cycle.valuation || {}, cell=elt("div",undefined,"cycle-amount-cell");
  cell.append(elt("strong",display(v.unrealized),"numeric"),elt("small","已实现 "+display(v.realized)));
  return cell;
}
const CYCLE_STATUS_TONES = {
  OPEN:"brand", WAIT_BUY:"info", WAIT_EXIT:"warn", CLOSED:"muted", CANCELLED:"danger",
};
function isActiveCycle(cycle) {
  return ["OPEN","WAIT_BUY","WAIT_EXIT"].includes(cycle.status);
}
function derivePnlCurve(cycles, capitalStr) {
  const cap = Number(capitalStr);
  const baseCap = Number.isFinite(cap) && cap > 0 ? cap : 0;
  const byDay = new Map();
  let hasUnrealized = false, openUnrealized = 0, totalRealized = 0, latestAt = "";
  const entryDays = [];
  for (const c of cycles || []) {
    const firstFill = c.book?.fills?.[0]?.filled_at || c.opened_at || "";
    if (firstFill) entryDays.push(firstFill.slice(0,10));
    const realized = Number(c.valuation?.realized ?? 0);
    if (Number.isFinite(realized)) totalRealized += realized;
    const stamp = c.valuation_price_at || c.closed_at || firstFill;
    if (stamp && stamp > latestAt) latestAt = stamp;
    if (c.status === "CLOSED") {
      const day = (c.closed_at || firstFill).slice(0,10);
      if (!day) continue;
      const prev = byDay.get(day) || {pnl:0,count:0};
      prev.pnl += Number.isFinite(realized) ? realized : 0;
      prev.count += 1;
      byDay.set(day, prev);
    } else if (c.valuation?.unrealized != null && Number.isFinite(Number(c.valuation.unrealized))) {
      hasUnrealized = true;
      openUnrealized += Number(c.valuation.unrealized);
    }
  }
  const days = [...byDay.keys()].sort();
  const points = [];
  const firstDay = entryDays.length ? [...entryDays].sort()[0] : null;
  if (firstDay && (days.length || hasUnrealized) && (!days.length || firstDay < days[0])) {
    points.push({day:firstDay, day_pnl:"0.00", cumulative_pnl:"0.00", equity:baseCap.toFixed(2), return_pct:"0.0000", closed_count:0, baseline:true});
  }
  let cum = 0;
  for (const day of days) {
    const {pnl, count} = byDay.get(day);
    cum += pnl;
    const eq = baseCap + cum;
    points.push({
      day,
      day_pnl: pnl.toFixed(2),
      cumulative_pnl: cum.toFixed(2),
      equity: eq.toFixed(2),
      return_pct: baseCap > 0 ? ((cum / baseCap) * 100).toFixed(4) : "0.0000",
      closed_count: count,
      current: false,
    });
  }
  const latestDay = latestAt ? latestAt.slice(0,10) : "";
  if (latestDay && (hasUnrealized || days.length)) {
    const totalPnl = totalRealized + (hasUnrealized ? openUnrealized : 0);
    const eq = baseCap + totalPnl;
    const ret = baseCap > 0 ? ((totalPnl / baseCap) * 100).toFixed(4) : "0.0000";
    if (points.length && points.at(-1).day === latestDay && !points.at(-1).baseline) {
      Object.assign(points.at(-1), {cumulative_pnl:totalPnl.toFixed(2), equity:eq.toFixed(2), return_pct:ret, current:true});
    } else {
      points.push({day:latestDay, day_pnl:(hasUnrealized?openUnrealized:0).toFixed(2), cumulative_pnl:totalPnl.toFixed(2), equity:eq.toFixed(2), return_pct:ret, closed_count:0, current:true});
    }
  }
  return points;
}
function renderBacktestCurveCard(account, cycles) {
  const panel = elt("section", undefined, "card");
  const points = account?.pnl_curve?.length ? account.pnl_curve : derivePnlCurve(cycles, account?.capital ?? "0");
  const head = elt("div", undefined, "card-head-row");
  head.append(elt("h2", "账户净值与累计盈亏曲线"));
  const sw = elt("div", undefined, "kpi-switch");
  sw.setAttribute("role", "group");
  const body = elt("div");
  const paint = () => {
    const isPct = backtestUI.curveMetric === "pct";
    for (const btn of sw.children) btn.setAttribute("aria-pressed", String(btn.dataset.metric === backtestUI.curveMetric));
    if (!points.length) {
      body.replaceChildren(empty("暂无已闭合或已成交曲线数据"));
      return;
    }
    const vals = points.map(p => Number(isPct ? p.return_pct : p.cumulative_pnl)).filter(Number.isFinite);
    if (!vals.length) {
      body.replaceChildren(empty("暂无有效收益点"));
      return;
    }
    const width = 760, height = 196, pad = {l:62, r:18, t:14, b:26};
    let lo = Math.min(...vals, 0), hi = Math.max(...vals, 0);
    if (hi - lo < (isPct ? 0.5 : 10)) {
      const span = isPct ? 0.25 : 5;
      hi += span; lo -= span;
    }
    const x = i => pad.l + (points.length === 1 ? (width - pad.l - pad.r) / 2 : i * (width - pad.l - pad.r) / (points.length - 1));
    const y = v => pad.t + (hi - v) / (hi - lo) * (height - pad.t - pad.b);
    const fmtTick = v => isPct ? fmtSignedPct(v) : fmtSignedDecimal(v);
    const svg = svgElt("svg", {viewBox:`0 0 ${width} ${height}`, role:"img", class:"curve-chart", "aria-label":"自动模拟账户累计收益曲线"});
    const ticks = lo < 0 && hi > 0 ? [lo, 0, hi] : [lo, (lo + hi) / 2, hi];
    for (const tick of ticks) {
      svg.append(svgElt("line", {x1:pad.l, x2:width - pad.r, y1:y(tick), y2:y(tick), class:tick === 0 ? "validation-zero" : "validation-grid"}));
      const lbl = svgElt("text", {x:pad.l - 6, y:y(tick) + 4, "text-anchor":"end", class:"validation-axis"});
      lbl.textContent = fmtTick(tick);
      svg.append(lbl);
    }
    const every = Math.max(1, Math.ceil(points.length / 8));
    points.forEach((p, i) => {
      if (i % every === 0 || i === points.length - 1) {
        const lbl = svgElt("text", {x:x(i), y:height - 6, "text-anchor":"middle", class:"validation-axis"});
        lbl.textContent = p.day.slice(5);
        svg.append(lbl);
      }
    });
    const coords = points.map((p, i) => [x(i), y(Number(isPct ? p.return_pct : p.cumulative_pnl))]);
    if (coords.length > 1) {
      const areaPts = [[coords[0][0], y(0)], ...coords, [coords.at(-1)[0], y(0)]].map(c => c.join(",")).join(" ");
      svg.append(svgElt("polygon", {points:areaPts, class:"curve-area"}));
      svg.append(svgElt("polyline", {points:coords.map(c => c.join(",")).join(" "), class:"curve-line"}));
    }
    points.forEach((p, i) => {
      const v = Number(isPct ? p.return_pct : p.cumulative_pnl);
      const tone = pnlTone(v);
      const dot = svgElt("circle", {
        cx:coords[i][0], cy:coords[i][1], r:p.current ? 4.5 : 3.2,
        class:"curve-dot" + (tone ? " " + tone : "") + (p.current ? " curve-dot-current" : ""),
      });
      const tip = svgElt("title");
      tip.textContent = [
        p.day + (p.current ? "（当前盯市）" : p.baseline ? "（起始基准）" : ""),
        "累计盈亏 " + fmtSignedDecimal(p.cumulative_pnl) + " 元",
        "收益率 " + fmtSignedPct(p.return_pct),
        p.equity ? "总权益 " + decimalText(p.equity) + " 元" : null,
      ].filter(Boolean).join(" · ");
      dot.append(tip);
      svg.append(dot);
    });
    const last = points.at(-1);
    const legend = elt("div", undefined, "curve-legend");
    const lastItem = elt("span", undefined, "curve-legend-item");
    lastItem.append(elt("i", undefined, "curve-swatch"), elt("span", "最新净值 " + decimalText(last.equity) + " 元"),
      elt("b", fmtSignedDecimal(last.cumulative_pnl) + " 元（" + fmtSignedPct(last.return_pct) + "）", "numeric " + pnlTone(last.cumulative_pnl)));
    legend.append(lastItem, elt("span", "共 " + points.length + " 个采样日（已实现 + 当前盯市）", "muted"));
    const figure = elt("figure", undefined, "curve-figure");
    figure.append(legend, svg);
    body.replaceChildren(figure);
  };
  for (const [key, label] of [["pnl","累计盈亏（元）"],["pct","收益率（%）"]]) {
    const b = button(label, () => { backtestUI.curveMetric = key; paint(); });
    b.dataset.metric = key;
    sw.append(b);
  }
  head.append(sw);
  panel.append(head, body);
  paint();
  return panel;
}
function riskDefenseCell(cycle) {
  const seen = cycle.exit_view, plan = cycle.exit_plan;
  if (cycle.rule?.version === v22Version && seen?.stop_loss_price != null) {
    const curPrice = Number(cycle.valuation?.price_cny);
    const slPrice = Number(seen.stop_loss_price);
    const dist = Number.isFinite(curPrice) && curPrice > 0 && Number.isFinite(slPrice)
      ? " (" + fmtSignedPct((slPrice - curPrice) / curPrice, 100) + ")"
      : "";
    const main = "止损 " + seen.stop_loss_price + dist;
    const subParts = [
      seen.trailing_price != null ? "移盈 " + seen.trailing_price : (seen.arm_ratio != null ? "保本启 " + fractionPct(seen.arm_ratio) : null),
      seen.breakeven_price != null ? "保本 " + seen.breakeven_price : (seen.target_ratio != null ? "目标 +" + fractionPct(seen.target_ratio) : null),
      seen.weak_days?.length ? "转弱" + seen.weak_days.length + "日" : null,
      seen.atr_missing ? "ATR20 缺失" : null,
    ].filter(Boolean);
    return cellStack(main, subParts.join(" · ") || "风控已武装", {subTone:seen.weak_days?.length ? "warn" : ""});
  }
  if (plan) {
    return cellStack("止损 -" + fractionPct(plan.stop_loss), "移盈 " + fractionPct(plan.trail_start) + "/" + fractionPct(plan.trail_drawdown) + " · 限 T+" + plan.max_days);
  }
  if (!cycle.book?.fills?.length) return cellStack("未入场", "成交后按盘前档位生成", {mainTone:"muted"});
  return cellStack("退出参数", cycle.rule?.version === v22Version ? "退出数据待核实" : "仅研判信号触发", {mainTone:"muted"});
}
function latestOrderCell(cycle) {
  const orders = cycle.orders || [];
  const last = [...orders].reverse().find(o => o.status === "PENDING") || orders.at(-1);
  if (!last) return cellStack("—", null, {mainTone:"muted"});
  const main = (actions[last.action] || last.action) + " · " + statusName(last.status);
  const sub = [
    exitReasons[last.trigger_reason] ?? last.trigger_reason,
    backtestTime(last.requested_at),
    last.budget ? "预占 " + decimalText(last.budget) : (last.target ? "目标 " + last.target + " 份" : null),
  ].filter(Boolean).join(" · ");
  return cellStack(main, sub);
}
function renderCycleModalBody(cycle, view, body) {
  const v = cycle.valuation || {};
  const singleChain = tradingChainCard({...view, cycles:[cycle]}, {activeOnly:false, limit:1});
  const miniKpi = elt("div", undefined, "kpi-grid");
  miniKpi.append(
    kpiCard("周期收益率", fmtSignedPct(v.return_pct), {tone:pnlTone(v.return_pct), subNodes:[elt("span", "口径 " + resultBasisName(v.basis) + " · 持有 " + cycleHoldingTime(cycle))]}),
    kpiCard("当前市值 / 成本", decimalText(v.market_value ?? v.entry_cost), {subNodes:[elt("span", "持仓 " + display(v.shares) + " 份 · 成本 " + decimalText(v.cost_basis))]}),
    kpiCard("浮动盈亏（元）", fmtSignedDecimal(v.unrealized), {tone:pnlTone(v.unrealized), subNodes:[elt("span", "估值 " + display(v.price_cny) + " · " + backtestTime(cycle.valuation_price_at))]}),
    kpiCard("已实现盈亏（元）", fmtSignedDecimal(v.realized), {tone:pnlTone(v.realized), subNodes:[elt("span", "状态 " + statusName(cycle.status) + (cycle.pending_reason ? " · " + executionLabel(cycle.pending_reason) : ""))]}),
  );
  const nodes = [miniKpi, singleChain];
  const addSec = (label, node) => {
    const sec = elt("section", undefined, "bt-dialog-section");
    sec.append(elt("h3", label), node);
    nodes.push(sec);
  };
  addSec("退出防线与参数", automaticExitTable([cycle]));
  if (cycle.exit_view?.adjustments?.length) {
    addSec("盘前调整记录", table(["交易日","调整前档位","调整后档位","止损线","保本线","移动止盈线"],
      cycle.exit_view.adjustments.map(a => [a.day, regimeLabel(a.previous_regime), regimeLabel(a.regime), ...a.prices_after]), "暂无盘前调整"));
  }
  addSec("订单与节点记录", automaticOrdersTable([cycle]));
  const execWrap = elt("div", undefined, "stack");
  execWrap.append(automaticFillsTable([cycle]), automaticLotsTable([cycle]));
  addSec("成交与 T+1 批次", execWrap);
  const copyBtn = automaticCycleButton(cycle);
  if (copyBtn) {
    const foot = elt("div", undefined, "modal-actions");
    foot.append(copyBtn);
    nodes.push(foot);
  }
  body.replaceChildren(...nodes);
}
function renderAutomaticBacktests(screen,view,rulesDialog=null) {
  const cycles=view.cycles || [];
  const a=view.v22_account;
  const entered=cycles.filter(cycle=>cycle.book?.fills?.length>0);
  const closed=entered.filter(cycle=>cycle.status==="CLOSED").length;
  const archived={...(view.evaluation||{}),entered:view.evaluation?.entered??entered.length,closed:view.evaluation?.closed??closed};
  const recent=view.evaluation_recent;
  const sectorNames=new Map((view.round_sectors || []).map(row=>[row.id,row.name]));

  // 1. Alert banner when paused / feed failures / account alerts exist
  const alertParts=[];
  if (a?.paused) alertParts.push("新开仓已暂停");
  if (a?.failures) alertParts.push("行情连续异常 "+a.failures+" 次");
  for (const msg of a?.alerts || []) alertParts.push(typeof msg==="string"?msg:JSON.stringify(msg));
  if (alertParts.length) {
    const banner=elt("div",undefined,"alert-banner"+(a?.failures?" danger":""));
    const list=elt("div",undefined,"alert-banner-list");
    list.append(pill("风控告警",a?.failures?"danger":"warn"),elt("strong",alertParts.join(" · ")));
    banner.append(list);
    screen.append(banner);
  }

  // 2. Single-line account status strip (replaces large cards for text/clock fields)
  if (a) {
    const regimeKey=a.regime;
    const capCfg=regimeKey && a.allocation ? a.allocation[regimeKey] : null;
    const strip=elt("div",undefined,"status-strip");
    const dotCls=a.failures?"dot-off":a.paused?"dot-stale":"dot-online";
    const s0=elt("span",undefined,"status-strip-item");
    s0.append(elt("span",undefined,"status-dot "+dotCls),elt("span","大盘档位"),pill(regimeLabel(regimeKey)||"—",regimeKey==="BULL_OFFENSE"?"danger":regimeKey==="BEAR_DEFENSE"?"ok":"warn"));
    const s1=elt("span",undefined,"status-strip-item");
    s1.append(elt("span","持仓上限"),elt("strong",capCfg?(String(a.positions_count??0)+" / "+capCfg.positions+" 只"):String(a.positions_count??0)+" 只"),capCfg?elt("span","（资金上限 "+pct(capCfg.invested_ratio,100)+"）","muted"):"");
    const s2=elt("span",undefined,"status-strip-item");
    s2.append(elt("span","新开仓"),pill(a.paused?"暂停":"启用",a.paused?"warn":"ok"),elt("span","待执行"),elt("strong",String(a.pending_orders_count??0)+" 笔"));
    const s3=elt("span",undefined,"status-strip-item");
    s3.append(elt("span","账本时间"),elt("strong",backtestTime(a.last_event_at),"numeric"));
    strip.append(s0,elt("span","|","status-strip-sep"),s1,elt("span","|","status-strip-sep"),s2,elt("span","|","status-strip-sep"),s3);
    screen.append(strip);
  }

  // 3. 4-column core KPI strip (with front-end fallback if older snapshot lacks v22_account fields)
  const calcRealized=cycles.reduce((s,c)=>s+(Number(c.valuation?.realized)||0),0);
  const calcUnrealized=cycles.reduce((s,c)=>s+(c.status!=="CLOSED"&&c.valuation?.unrealized!=null?Number(c.valuation.unrealized):0),0);
  const hasAnyUnrealized=cycles.some(c=>c.status!=="CLOSED"&&c.valuation?.unrealized!=null);
  const capitalNum=Number(a?.capital);
  const usedNum=Number(a?.used??0), reservedNum=Number(a?.reserved??0);
  const equityVal=a?.equity ?? (Number.isFinite(capitalNum)?(capitalNum+calcRealized+(hasAnyUnrealized?calcUnrealized:0)).toFixed(2):null);
  const totalProfitVal=a?.total_profit ?? (cycles.length?(calcRealized+(hasAnyUnrealized?calcUnrealized:0)).toFixed(2):null);
  const totalRetVal=a?.total_return_pct ?? (Number.isFinite(capitalNum)&&capitalNum>0&&totalProfitVal!=null?((Number(totalProfitVal)/capitalNum)*100).toFixed(4):null);
  const totalRealizedVal=a?.total_realized ?? calcRealized.toFixed(2);
  const totalUnrealizedVal=a?.unrealized ?? (hasAnyUnrealized?calcUnrealized.toFixed(2):null);
  const investedPctVal=a?.invested_ratio_pct ?? (Number.isFinite(capitalNum)&&capitalNum>0?(((usedNum+reservedNum)/capitalNum)*100).toFixed(2):null);

  const statSwitch=elt("div",undefined,"kpi-switch");
  statSwitch.setAttribute("role","group");
  const statVal=elt("strong","—","kpi-value"), statSub=elt("div",undefined,"kpi-sub");
  const statCard=elt("section",undefined,"card kpi-card");
  const statHead=elt("div",undefined,"kpi-head");
  statHead.append(elt("span","闭合胜率与盈亏比","kpi-label"),statSwitch);
  statCard.append(statHead,statVal,statSub);
  const paintStat=()=>{
    const hasRecent=Boolean(recent);
    const useRecent=hasRecent && state.autoPeriod==="recent";
    const ev=useRecent?recent:archived;
    const basisKey=ev.basis || (ev.NET?.closed ? "NET" : "GROSS");
    const v={...ev[basisKey],...ev.profit_statistics?.[basisKey]};
    const open=Math.max(0,(ev.entered??0)-(ev.closed??0));
    const pendingBuy=Math.max(0,(ev.open_or_pending??open)-open);
    statVal.textContent=v.win_pct!=null?pct(v.win_pct):"—";
    statSub.replaceChildren(
      elt("span","盈利 "+String(v.wins??0)+"/"+String(v.closed??0)+" 周期 · 盈亏比 "+decimalText(v.payoff_ratio,2)),
      elt("div","均盈 "+fmtSignedDecimal(v.average_profit)+" · 均亏 "+decimalText(v.average_loss)+" 元 · "+resultBasisName(basisKey)),
      elt("div","入场 "+String(ev.entered??0)+" · 持仓 "+open+" · 待买 "+pendingBuy+" · 取消 "+String(ev.cancelled_before_entry??0)),
    );
    for (const btn of statSwitch.children) btn.setAttribute("aria-pressed",String(btn.dataset.period===(useRecent?"recent":"all")));
  };
  if (recent) {
    for (const [key,label] of [["recent","近20日"],["all","全部"]]) {
      const b=button(label,()=>{state.autoPeriod=key;paintStat();});
      b.dataset.period=key;
      statSwitch.append(b);
    }
  } else {
    state.autoPeriod="all";
    statSwitch.append(pill("全部","muted"));
  }
  paintStat();

  const kpiGrid=elt("div",undefined,"kpi-grid");
  kpiGrid.append(
    kpiCard("模拟总权益（元）",decimalText(equityVal ?? a?.capital),{
      subNodes:[
        elt("span","累计收益率 "),
        elt("span",fmtSignedPct(totalRetVal),pnlTone(totalRetVal)),
        elt("div","本金 "+decimalText(a?.capital)+" · 可用现金 "+decimalText(a?.cash)),
      ],
    }),
    kpiCard("账户累计盈亏（元）",fmtSignedDecimal(totalProfitVal),{
      tone:pnlTone(totalProfitVal),
      subNodes:[
        elt("span","浮盈 "),elt("span",fmtSignedDecimal(totalUnrealizedVal),pnlTone(totalUnrealizedVal)),
        elt("span"," · 已实现 "),elt("span",fmtSignedDecimal(totalRealizedVal),pnlTone(totalRealizedVal)),
        elt("div","累计费用 "+decimalText(a?.total_fees ?? "0")+" 元"),
      ],
    }),
    kpiCard("仓位与资金占用",investedPctVal!=null?pct(investedPctVal):"—",{
      progressPct:investedPctVal,
      subNodes:[
        elt("span","持仓成本 "+decimalText(a?.used)+" · 市值 "+decimalText(a?.market_value)),
        elt("div","待买预占 "+decimalText(a?.reserved)+" 元"),
      ],
    }),
    statCard,
  );
  screen.append(kpiGrid);

  // 4. P2 Equity & PnL Curve
  screen.append(renderBacktestCurveCard(a, cycles));

  // 5. Cycle detail modal (opened on row click, button click, or archive search)
  const detailModal=makeModal("周期详情","");
  detailModal.dialog.classList.add("bt-dialog-wide");
  const openCycleModal=(cycle)=>{
    detailModal.titleEl.textContent=cycleLabel(cycle)+" · "+statusName(cycle.status);
    detailModal.subEl.textContent=[
      view.rotation?.[cycle.primary_sector]?.name || sectorNames.get(cycle.primary_sector) || cycle.primary_sector,
      cycle.opened_at ? "开仓 "+backtestTime(cycle.opened_at) : null,
      cycle.closed_at ? "闭合 "+backtestTime(cycle.closed_at) : null,
    ].filter(Boolean).join(" · ");
    detailModal.subEl.hidden=!detailModal.subEl.textContent;
    renderCycleModalBody(cycle, view, detailModal.body);
    openDialog(detailModal.dialog);
  };

  // 6. Main Cycle Table Card with Status Tabs & Search
  const activeCount=cycles.filter(isActiveCycle).length;
  const closedCount=cycles.filter(c=>c.status==="CLOSED").length;
  const cancelledCount=cycles.filter(c=>c.status==="CANCELLED").length;
  if (backtestUI.tab==="active" && !activeCount && cycles.length && !backtestUI.focusEtf) backtestUI.tab="all";

  const autoCard=card("自动模拟周期");
  const filterBar=elt("div",undefined,"filter-bar");
  const statusTabs=elt("div",undefined,"toolbar tabs compact-tabs");
  const filterControls=elt("div",undefined,"filter-controls");
  const searchInput=input("search","cycle_q");
  searchInput.placeholder="搜 ETF / 板块名称";
  searchInput.value=backtestUI.q;
  const tableWrap=elt("div");

  const renderCycleTable=()=>{
    const q=backtestUI.q.trim().toLowerCase();
    for (const btn of statusTabs.children) btn.setAttribute("aria-pressed",String(btn.dataset.tab===backtestUI.tab));
    const filtered=cycles.filter(c=>{
      if (backtestUI.tab==="active" && !isActiveCycle(c)) return false;
      if (backtestUI.tab==="closed" && c.status!=="CLOSED") return false;
      if (backtestUI.tab==="cancelled" && c.status!=="CANCELLED") return false;
      if (!q) return true;
      const sName=view.rotation?.[c.primary_sector]?.name || sectorNames.get(c.primary_sector) || c.primary_sector || "";
      return [c.etf, c.display_name, sName, c.id].some(x=>x && String(x).toLowerCase().includes(q));
    });
    const rows=filtered.map(cycle=>{
      const v=cycle.valuation || {};
      const sectorName=view.rotation?.[cycle.primary_sector]?.name || sectorNames.get(cycle.primary_sector) || cycle.primary_sector || "—";
      const holdSpan=cycle.exit_view?.max_days!=null ? "T+"+cycle.elapsed_trade_days+" / T+"+cycle.exit_view.max_days : cycleHoldingTime(cycle);
      const etfCell=cellStack(cycleLabel(cycle),sectorName+" · "+holdSpan);

      const stCell=elt("div",undefined,"cell-stack");
      stCell.append(pill(statusName(cycle.status),CYCLE_STATUS_TONES[cycle.status]||"muted"));
      if (cycle.pending_reason) stCell.append(elt("small",executionLabel(cycle.pending_reason)));

      const lockLot=(cycle.book?.lots||[]).find(l=>l.remaining>0);
      const buyFills=(cycle.book?.fills||[]).filter(f=>f.action==="BUY");
      const buyQty=buyFills.reduce((n,f)=>n+(f.quantity||0),0);
      const buyAmt=buyFills.reduce((n,f)=>n+Number(f.price||0)*(f.quantity||0),0);
      const avgCost=buyQty>0?(buyAmt/buyQty).toFixed(3):null;
      const sharesCell=cellStack(v.shares!=null?String(v.shares):"0",lockLot?"可卖 "+lockLot.sellable_from:"—");
      const priceSub=[avgCost?"成本 "+avgCost:null, cycle.valuation_price_at?backtestTime(cycle.valuation_price_at):null].filter(Boolean).join(" · ");
      const priceCell=cellStack(v.price_cny ?? "—",priceSub || null);

      const pnlVal=cycle.status==="CLOSED"?v.realized:(v.unrealized ?? v.realized);
      const profitCell=cellStack(fmtSignedPct(v.return_pct),
        "浮 "+fmtSignedDecimal(v.unrealized)+" / 实 "+fmtSignedDecimal(v.realized),
        {mainTone:pnlTone(v.return_pct), subTone:pnlTone(pnlVal)});

      const opWrap=elt("div",undefined,"toolbar");
      const detailBtn=button("详情",()=>openCycleModal(cycle));
      const copyBtn=automaticCycleButton(cycle);
      opWrap.append(detailBtn);
      if (copyBtn) opWrap.append(copyBtn);

      return {
        cycle,
        cells:[etfCell,stCell,sharesCell,priceCell,profitCell,riskDefenseCell(cycle),latestOrderCell(cycle),opWrap],
      };
    });
    const tNode=table(["ETF / 板块","状态","持仓 / 可卖","现价 / 成本","收益率 / 盈亏","风控防线","最新节点","操作"],rows.map(r=>r.cells),"暂无匹配的自动周期",(tr,idx)=>{
      tr.classList.add("bt-row-clickable");
      tr.addEventListener("click",e=>{
        const hitBtn=e.target && (e.target.tagName==="BUTTON" || (typeof e.target.closest==="function" && e.target.closest("button")));
        if (hitBtn) return;
        openCycleModal(rows[idx].cycle);
      });
    });
    tableWrap.replaceChildren(tNode);
  };

  for (const [key,label] of [
    ["active","当前活动 ("+activeCount+")"],
    ["closed","已闭合 ("+closedCount+")"],
    ["cancelled","已取消 ("+cancelledCount+")"],
    ["all","全部 ("+cycles.length+")"],
  ]) {
    const b=button(label,()=>{backtestUI.tab=key;renderCycleTable();});
    b.dataset.tab=key;
    statusTabs.append(b);
  }
  searchInput.addEventListener("input",()=>{backtestUI.q=searchInput.value;renderCycleTable();});
  filterControls.append(searchInput);
  filterBar.append(statusTabs,filterControls);
  autoCard.append(filterBar,tableWrap);
  renderCycleTable();
  screen.append(autoCard);

  // 7. Consolidated collapsible full ledger audit card (keeps full tables accessible without cluttering viewport)
  const fullAudit=detailCard("完整账本明细（退出计划 · 订单 · 成交与 T+1）",
    automaticExitTable(cycles),
    automaticOrdersTable(cycles),
    automaticFillsTable(cycles),
    automaticLotsTable(cycles),
  );
  screen.append(fullAudit,archiveSearch("cycles",async id=>{
    const c=await api(apiRoot+"/cycle?id="+encodeURIComponent(id));
    openCycleModal(c);
  }),detailModal.dialog);
  if (rulesDialog) screen.append(rulesDialog);

  if (backtestUI.focusEtf) {
    const targetEtf=backtestUI.focusEtf.toUpperCase();
    backtestUI.focusEtf="";
    const match=cycles.find(c=>c.etf===targetEtf && isActiveCycle(c)) || cycles.find(c=>c.etf===targetEtf);
    if (match) openCycleModal(match);
  }
}

function cycleHoldingTime(cycle) {
  const first=cycle.book.fills[0]?.filled_at;
  if (!first) return "—";
  const end=cycle.closed_at;
  const duration=end?(Date.parse(end)-Date.parse(first))/1000:cycle.position_duration_seconds;
  if (!Number.isFinite(duration) || duration<0) return "—";
  const days=Math.floor(duration/86400), hours=Math.floor(duration%86400/3600);
  const minutes=Math.floor(duration%3600/60);
  const formatted=days?days+" 天 "+hours+" 小时":hours?hours+" 小时 "+minutes+" 分钟":
    minutes?minutes+" 分钟":Math.floor(duration)+" 秒";
  return formatted+(end?"":" · 截至账本");
}
function priceModeName(mode) {
  return mode === "ASSUMPTION" ? "假设价格" : "历史报价";
}
function resultBasisName(basis) {
  return basis === "NET" ? "净收益" : basis === "GROSS" ? "毛收益" : "—";
}
function renderSavedDrafts(drafts) {
  const panel=card("已保存的场景");
  if (!drafts.length) {
    panel.append(empty("暂无手动回测修订"));
    return {panel};
  }
  const draftIds=new Set(drafts.map(draft=>draft.id));
  const selected=new Set(state.compareDraftIds.filter(id=>draftIds.has(id)));
  const comparisonCard=card("场景比较"), comparisons=elt("div");
  comparisonCard.hidden=true;
  comparisons.setAttribute("aria-live","polite");
  comparisonCard.append(comparisons);
  const choices=[];
  let loading=false;
  const updateControls=()=>{
    compare.disabled=loading || selected.size<2;
    for (const choice of choices) {
      choice.disabled=loading || (selected.size>=3 && !choice.checked);
    }
  };
  const compare=button("比较所选",async()=>{
    const ids=[...selected], token=state.token, rows=[];
    loading=true;
    updateControls();
    comparisonCard.hidden=false;
    comparisons.replaceChildren(elt("p","正在读取已保存的结果…","muted"));
    try {
      for (const id of ids) {
        const draft=await api(backtests+"/"+encodeURIComponent(id));
        if (state.token!==token || !panel.isConnected) return;
        const result=draft.job?.result;
        rows.push([
          id.slice(-10), statusName(draft.job?.status||"DRAFT"),
          result?.initial_cash??draft.bundle.initial_cash??"10000.00",
          time(result?.cutoff??draft.bundle.cutoff),priceModeName(result?.price_mode??draft.bundle.price_mode),
          resultBasisName(result?.basis),pct(result?.return_pct),result?.realized,result?.unrealized,
          result ? statusName(result.status) : "待计算",
          time(draft.bundle.nodes.map(n=>n.at).sort()[0]),
          JSON.stringify(draft.bundle.costs??{}),result?.price_evidence_sha256??"旧版未记录",
        ]);
      }
      comparisons.replaceChildren(table(
        ["修订","任务状态","初始资金（元）","截止（北京）","价格模式","收益口径","收益率",
          "已实现（元）","未实现（元）","结果状态","首节点时间","成本参数","报价证据版本"],rows,"暂无可比较的结果"
      ));
    } catch (error) {
      comparisonCard.hidden=true;
      comparisons.replaceChildren();
      throw error;
    } finally {
      loading=false;
      updateControls();
    }
  });
  const tableRows=drafts.map(draft=>{
    const choice=input("checkbox","compare");
    choice.checked=selected.has(draft.id);
    choice.setAttribute("aria-label","比较修订 "+draft.id.slice(-10));
    choice.addEventListener("change",()=>{
      if (choice.checked) selected.add(draft.id); else selected.delete(draft.id);
      state.compareDraftIds=[...selected];
      comparisonCard.hidden=true;
      comparisons.replaceChildren();
      updateControls();
    });
    choices.push(choice);
    return [choice,draft.id.slice(-10),statusName(draft.status),button("打开",()=>openDraft(draft.id))];
  });
  const toolbar=elt("div",undefined,"toolbar");
  toolbar.append(compare,elt("span","选择 2 至 3 个已保存场景","muted"));
  panel.append(table(["比较","修订","状态",""],tableRows,"暂无手动回测修订"),toolbar,archiveSearch("drafts",openDraft));
  updateControls();
  // The comparison table sits below the editor and spans the workspace.
  return {panel,comparisonCard};
}
async function openDraft(id) {
  const data=await api(backtests+"/"+encodeURIComponent(id));
  state.draft=data; state.editor=structuredClone(data.bundle); state.parent=id;
  await renderBacktests({forceRefresh:false});
}
function archiveSearch(kind,open) {
  const panel=card(kind==="reports"?"历史报告检索":kind==="cycles"?"历史周期检索":"历史场景检索");
  const day=input("date","date",false), identifier=input("text","id",false), etf=input("text","etf",false), results=elt("div");
  let cursor=null;
  const load=async(reset)=>{
    if (reset) cursor=null;
    const params=new URLSearchParams({kind});
    if(day.value)params.set("date",day.value);
    if(identifier.value.trim())params.set("id",identifier.value.trim());
    if(kind==="cycles" && etf.value.trim())params.set("etf",etf.value.trim());
    if(cursor)params.set("cursor",cursor);
    const data=await api(apiRoot+"/archive?"+params);
    cursor=data.next_cursor;
    const headings=open ? ["时间","标识",""] : ["时间","标识"];
    results.replaceChildren(table(headings,data.items.map(r=>open
      ? [time(r.at),r.id,button("打开",()=>open(r.id))] : [time(r.at),r.id]),"没有匹配记录"));
    next.disabled=!cursor;
  };
  const next=button("下一页",()=>load(false));next.disabled=true;
  const form=elt("div",undefined,"fields archive-form");
  if(kind==="cycles") form.append(field("ETF（如 512800.SH）",etf));
  form.append(field("日期（可空）",day),field(kind==="cycles"?"周期标识（可空）":"完整报告 / 修订标识（可空）",identifier),button("检索",()=>load(true)),next);
  panel.append(form,results);
  return panel;
}
const timelineClock=new Intl.DateTimeFormat("sv-SE",{
  timeZone:"Asia/Shanghai",dateStyle:"short",timeStyle:"medium",
});
function timelineInput(at) {
  return timelineClock.format(new Date(at)).replace(" ","T");
}
function savedNodeTimes(bundle,code,reports) {
  const cutoff=Date.parse(bundle.cutoff), days=new Set(bundle.calendar??[]);
  const valid=at=>Date.parse(at)<=cutoff && days.has(timelineInput(at).slice(0,10));
  const quotes=bundle.quotes
    .filter(q=>q.etf===code && q.tradeable && Date.parse(q.received_at)<=cutoff)
    .sort((a,b)=>Date.parse(b.observed_at)-Date.parse(a.observed_at)||(b.revision??0)-(a.revision??0));
  const used=new Set(), choices=[];
  for (const q of quotes) {
    if (!valid(q.observed_at) || used.has(q.observed_at)) continue;
    used.add(q.observed_at);
    choices.push([q.observed_at,"报价 "+timelineInput(q.observed_at).replace("T"," ")+" · "+(q.price_cny??q.price)]);
    if (choices.length===50) break;
  }
  for (const report of reports) {
    if (valid(report.at)) choices.push([
      report.at,"报告 "+timelineInput(report.at).replace("T"," ")+(report.slot?" · "+report.slot+" 轮":""),
    ]);
  }
  return choices.sort((a,b)=>Date.parse(b[0])-Date.parse(a[0]));
}
function renderEditor(section) {
  const bundle=state.editor;
  const money=input("text","initial_cash",true);
  money.inputMode="decimal"; money.value=bundle.initial_cash||"10000.00";
  money.addEventListener("input",()=>{bundle.initial_cash=money.value;});
  const initial=field("初始资金（元）",money);
  const row=elt("div",undefined,"toolbar");
  const caption=elt("p","报价 "+bundle.quotes.length+" 条 · 截止 "+time(bundle.cutoff),"muted");
  row.append(initial,caption); section.append(row);
  if (bundle.source?.kind==="V22_AUTOMATIC_CYCLE") {
    section.append(elt("p","来源周期 "+bundle.source.cycle_id+"。手动组合按历史报价重放，原自动盘口成交可在周期详情核对。","muted"));
  }
  const form=elt("form",undefined,"fields");
  const code=select("etf",Object.keys(bundle.instruments).map(k=>[k,k]));
  const at=input("datetime-local","at",true); at.step="1";
  const savedTimes=select("saved_at",[]);
  const fillTimes=()=>{
    const choices=[["","手动输入时间"],...savedNodeTimes(bundle,code.value,state.view?.reports??[])];
    savedTimes.replaceChildren(...choices.map(([value,label])=>{
      const option=elt("option",label);
      option.value=value;
      return option;
    }));
  };
  code.addEventListener("change",fillTimes); fillTimes();
  savedTimes.addEventListener("change",()=>{
    if (savedTimes.value) at.value=timelineInput(savedTimes.value);
  });
  at.addEventListener("input",()=>{savedTimes.value="";});
  const act=select("action",Object.entries(actions).filter(([key])=>key!=="EXIT"));
  const size=input("text","size",true); size.inputMode="decimal";
  const mode=select("size_mode",[]);
  const update=()=>{
    mode.replaceChildren(...modes[act.value].map(k=>{const opt=elt("option",sizes[k]);opt.value=k;return opt;}));
    size.value=act.value==="REDUCE"?"0.5":"";
    size.required=mode.value!=="ALL"; size.disabled=!size.required;
  };
  act.addEventListener("change",update);
  mode.addEventListener("change",()=>{size.required=mode.value!=="ALL";size.disabled=!size.required;});
  update();
  const submit=elt("button","添加节点"); submit.type="submit";
  let editing=null;
  form.append(field("ETF",code),field("报告 / 报价时间线",savedTimes),field("节点时间（北京时间）",at),field("动作",act),field("数量基准",mode),field("数值",size),submit);
  form.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    const raw=size.value.trim(), value=mode.value==="ALL"?null:mode.value==="SHARES"?Number(raw):raw;
    if (mode.value==="SHARES" && (!Number.isSafeInteger(value)||value<=0)) throw new Error("份额须为正整数");
    const original=editing===null?null:bundle.nodes[editing];
    const atValue=savedTimes.value || (original && timelineInput(original.at)===at.value
      ? original.at : chinaTimestamp(at.value));
    const node={id:original?.id??"node-"+newRequestId(),
      etf:code.value,at:atValue,action:act.value,size_mode:mode.value,size:value};
    if (editing===null) bundle.nodes.push(node); else bundle.nodes[editing]=node;
    await renderBacktests({forceRefresh:false});
  });});
  section.append(form);
  section.append(table(["时间","ETF","动作","数量",""],bundle.nodes.map((n,index)=>{
    const controls=elt("div",undefined,"toolbar");
    controls.append(button("编辑",()=>{
      editing=index; code.value=n.etf; fillTimes(); at.value=timelineInput(n.at);
      act.value=n.action; update(); mode.value=n.size_mode; size.value=n.size??"";
      size.required=mode.value!=="ALL"; size.disabled=!size.required;
      submit.textContent="更新节点"; at.focus();
    }),button("移除",async()=>{bundle.nodes.splice(index,1);await renderBacktests({forceRefresh:false});}));
    return [time(n.at),n.etf,actions[n.action],sizes[n.size_mode]+" "+(n.size ?? ""),controls];
  }),"暂无节点"));
  const costs=elt("details",undefined,"card manual-costs-box");
  const costsSummary=elt("summary");
  const updateCostsLabel=()=>{
    const c=bundle.costs||{};
    const hasAny=c.fee_rate!=null || c.minimum_fee!=null || c.slippage_bps!=null;
    costsSummary.textContent=hasAny
      ? "费用与滑点 · 费率 "+(c.fee_rate??"未填")+" · 最低 "+(c.minimum_fee??"未填")+" 元 · 滑点 "+(c.slippage_bps??"未填")+" bps"
      : "费用与滑点 · 当前按毛收益计算（点击配置）";
  };
  updateCostsLabel();
  const costFields=elt("div",undefined,"fields");
  for (const [key,label] of [["fee_rate","手续费率（小数）"],["minimum_fee","最低手续费（元）"],["slippage_bps","滑点（基点）"]]) {
    const control=input("text",key,false); control.inputMode="decimal"; control.value=bundle.costs?.[key]??"";
    control.addEventListener("change",()=>{
      const value=control.value.trim(); bundle.costs??={};
      if (!value) delete bundle.costs[key];
      else if (!Number.isFinite(Number(value)) || Number(value)<0) {control.setCustomValidity("请输入非负数");return;}
      else bundle.costs[key]=value;
      control.setCustomValidity("");
      updateCostsLabel();
    });
    costFields.append(field(label,control));
  }
  costs.append(costsSummary,costFields,elt("p","三项均留空时计算毛收益；计算净收益请完整填写三项，可填写 0。","muted"));
  section.append(costs);
  const controls=elt("div",undefined,"toolbar");
  const preview=card("节点预览");
  preview.classList.add("node-preview");
  let previewRevision=0;
  const showPreview=async()=>{
    if (![...costs.querySelectorAll("input")].every(control=>control.reportValidity())) return;
    const revision=++previewRevision;
    if (!bundle.nodes.length) return;
    const result=await api(apiRoot+"/preview","POST",{bundle});
    if (revision!==previewRevision || !preview.isConnected) return;
    preview.replaceChildren(elt("h2","节点预览 · 已保存报价"));
    preview.append(table(["意图时间","ETF","参考价","目标份额","当时可卖","预计成交时间","成交后现金","状态"],result.nodes.map(n=>{
      const fills=result.fills.filter(f=>f.node_id===n.id), last=fills.at(-1);
      return [time(n.at),n.etf,n.reference_quote?.price_cny,n.target_quantity,n.sellable_at_intent,
        last?time(last.filled_at):"待价格 / T+1",last?.cash_after,statusName(n.reason||n.status)];
    })));
    preview.append(table(["ETF","成交后持仓","可卖"],result.positions.map(p=>[p.etf,p.shares,p.sellable])));
  };
  controls.append(button("更新预览",showPreview));
  if (bundle.nodes.length<=64 && bundle.quotes.length<=4000) setTimeout(()=>{
    if (preview.isConnected) action(showPreview);
  },0);
  controls.append(button("保存并计算",async()=>{
    if (![...costs.querySelectorAll("input")].every(control=>control.reportValidity())) return;
    if (!bundle.nodes.length) throw new Error("请先添加交易节点");
    const changed = !state.draft || JSON.stringify(bundle)!==JSON.stringify(state.draft.bundle);
    const id=changed ? (await api(backtests+"/manual","POST",{bundle,parent_id:state.parent})).id : state.draft.id;
    const retry=!changed && ["FAILED","CANCELLED"].includes(state.draft?.job?.status);
    await api(backtests+"/"+id+"/run","POST",retry?{retry:true}:{});
    await openDraft(id);
  },"primary"));
  if (state.draft) {
    const sourceId=state.draft.id;
    let cloneRequestId=null;
    const clone=button("复制草稿",async()=>{
      if(clone.disabled)return;
      clone.disabled=true;
      try {
        cloneRequestId ||= newRequestId();
        const id=(await api(backtests+"/"+sourceId+"/clone","POST",{request_id:cloneRequestId})).id;
        await openDraft(id);
        cloneRequestId=null;
      } finally { clone.disabled=false; }
    });
    controls.append(clone);
  }
  section.append(controls);
  return preview;
}
function renderResult(job) {
  const panel=$("job-result");
  if (!panel) return;
  panel.replaceChildren(elt("h2","回测结果"));
  if (!job) {panel.append(empty("保存并提交后在此查看"));return;}
  panel.append(tag(statusName(job.status)));
  if (["QUEUED","RUNNING"].includes(job.status)) {
    const b=button(job.cancel_requested?"取消处理中":"取消回测",async()=>{
      await api(backtests+"/"+state.draft.id+"/cancel","POST",{});
      await poll();
    });
    b.disabled=job.cancel_requested; panel.append(b);
  }
  if(job.error_code)panel.append(elt("p",statusName(job.error_code),"muted"));
  const result=job.result;
  if(!result)return;
  if (state.draft) {
    const id = state.draft.id;
    panel.append(button("下载结果",async()=>{
      const data = await api(backtests+"/"+id+"/download");
      const url = URL.createObjectURL(new Blob([JSON.stringify(data)],{type:"application/json"}));
      const link = elt("a");
      link.href=url; link.download=id+".json"; link.click();
      setTimeout(()=>URL.revokeObjectURL(url),1000);
    }));
  }
  panel.append(metrics([
    ["组合收益率",pct(result.return_pct)],["初始资金（元）",result.initial_cash],["现金（元）",result.cash],
    ["已实现（元）",result.realized],["未实现（元）",result.unrealized],
  ]));
  panel.append(elt("p",[
    "截止 "+time(result.cutoff)+"（北京时间）",priceModeName(result.price_mode),
    resultBasisName(result.basis),statusName(result.status),
    result.positions.length?"含期末持仓估值":null,
  ].filter(Boolean).join(" · "),"muted"));
  panel.append(elt("p","成本参数：手续费率 "+(result.rules?.fee_rate??"未提供")+" · 最低手续费 "+(result.rules?.minimum_fee??"未提供")+" 元 · 滑点 "+(result.rules?.slippage_bps??"未提供")+" 基点","muted"));
  if (result.limitations?.includes("CORPORATE_ACTIONS_NOT_INCLUDED")) {
    panel.append(elt("p","未完整计入分红和份额事件","muted"));
  } else if (result.limitations?.includes("CORPORATE_ACTIONS_SUPPLIED_ONLY")) {
    panel.append(elt("p","按导入的事件登记 · 应收分红 "+result.distribution_receivable_cny+" 元","muted"));
    const statuses={RECORDED:"已登记",RECEIVABLE:"应收",PAID:"已到账",APPLIED:"已调整"};
    panel.append(table(["ETF","事件","生效时间","状态","现金或份额","来源"],result.corporate_actions.map(event=>[
      event.etf,event.kind==="CASH_DIVIDEND"?"现金分红":"份额调整",event.ex_date || event.effective_date,
      statuses[event.status],event.cash_cny==null?event.shares_before+" → "+event.shares_after:event.cash_cny+" 元",
      event.source,
    ]),"截止时间前暂无已登记事件"));
  }
  panel.append(table(["节点时间","ETF","动作","数量基准","参考报价时间","目标份额","当时可卖","状态"],result.nodes.map(n=>[
    time(n.at),n.etf,actions[n.action],sizes[n.size_mode]+" "+(n.size??""),time(n.reference_quote?.observed_at),
    n.target_quantity,n.sellable_at_intent,statusName(n.reason||n.status),
  ]),"暂无节点"));
  panel.append(tradeTimeline(result));
  panel.append(table(["节点时间","成交时间","ETF","成交量","价格","顺延"],result.fills.map(f=>[
    time(f.intent_at),time(f.filled_at),f.etf,f.quantity,f.price,f.deferred_t1?"T+1":"—",
  ]),"暂无成交"));
  panel.append(table(["ETF","剩余份额","可卖","估值价格时间"],result.positions.map(p=>[
    p.etf,p.shares,p.sellable,time(p.price_quote?.observed_at)
  ]),"期末暂无剩余持仓"));
}
function tradeTimeline(result) {
  const section=card("意图与成交时间线");
  section.append(elt("p","圆点：节点意图 · 方点：实际模拟成交 · 橙色连线：T+1 顺延。图示前 50 个节点，完整明细见下表。","muted"));
  const nodes=result.nodes.slice(0,50);
  if(!nodes.length)return section;
  const first=Math.min(...nodes.map(n=>Date.parse(n.at))), last=Date.parse(result.cutoff);
  const x=at=>180+580*(Date.parse(at)-first)/Math.max(1,last-first);
  const ns="http://www.w3.org/2000/svg", svg=document.createElementNS(ns,"svg");
  svg.setAttribute("viewBox",`0 0 800 ${nodes.length*32+50}`);svg.setAttribute("width","100%");
  svg.setAttribute("role","img");svg.setAttribute("aria-label","交易意图与模拟成交时间线");
  const shape=(name,attrs,label)=>{
    const item=document.createElementNS(ns,name);
    for(const [key,value] of Object.entries(attrs))item.setAttribute(key,value);
    if(label){const title=document.createElementNS(ns,"title");title.textContent=label;item.append(title);}
    svg.append(item);return item;
  };
  nodes.forEach((node,index)=>{
    const y=30+index*32;
    const label=shape("text",{x:4,y:y+4,fill:"currentColor","font-size":12});label.textContent=node.etf+" "+actions[node.action];
    shape("line",{x1:180,y1:y,x2:760,y2:y,stroke:"#8b93a5","stroke-opacity":.25});
    shape("circle",{cx:x(node.at),cy:y,r:5,fill:"#517cc5"},"意图 "+time(node.at));
    for(const fill of result.fills.filter(f=>f.node_id===node.id)){
      const color=fill.deferred_t1?"#bc782e":"#37846a";
      shape("line",{x1:x(node.at),y1:y,x2:x(fill.filled_at),y2:y,stroke:color,"stroke-width":2});
      shape("rect",{x:x(fill.filled_at)-4,y:y-4,width:8,height:8,fill:color},time(fill.filled_at)+" · "+fill.quantity+" 份"+(fill.deferred_t1?" · T+1":""));
    }
  });
  section.append(svg);return section;
}
async function poll() {
  stopPoll();
  if (!state.draft || state.page!=="backtest" || state.mode!=="manual") return;
  const id=state.draft.id, next=await api(backtests+"/"+id);
  if (state.draft?.id!==id || state.page!=="backtest" || state.mode!=="manual") return;
  state.draft=next; renderResult(next.job);
  if (["QUEUED","RUNNING"].includes(next.job?.status)) state.timer=setTimeout(()=>action(poll),1250);
}
const fillSourceLabels = {QMT_SYNC:"QMT 同步",MANUAL:"人工录入"};
const feeSourceLabels = {MANUAL_CONFIRMED:"已核实",BROKER_ACTUAL:"券商回报",ESTIMATED:"规则估算",NONE:"未填"};
const ledgerIssueLabels = {
  MISSING_PRIOR_BUY:"缺历史买入",
  INSUFFICIENT_SELLABLE:"可卖不足 / T+1 冲突",
  MISSING_QUANTITY:"份额缺失",
  NON_TRADING_DAY:"非交易日",
  CALENDAR_END:"日历边界",
};

function estimateFeePreview(side, priceText, qtyValue, rules) {
  const p = Number(priceText), q = Number(qtyValue);
  if (!Number.isFinite(p) || p <= 0 || !Number.isInteger(q) || q <= 0 || !rules) return null;
  const gross = p * q;
  const commRate = Number(rules.etf_commission_rate ?? 0.00025);
  const minFee = Number(rules.etf_min_fee_cny ?? 0);
  const transferRate = Number(rules.transfer_fee_rate ?? 0);
  const stampRate = side === "SELL" ? Number(rules.stamp_duty_sell_rate ?? 0) : 0;
  let comm = Math.round((gross * commRate + 1e-12) * 100) / 100;
  if (minFee > 0 && gross > 0) comm = Math.max(comm, Math.round((minFee + 1e-12) * 100) / 100);
  const transfer = Math.round((gross * transferRate + 1e-12) * 100) / 100;
  const stamp = Math.round((gross * stampRate + 1e-12) * 100) / 100;
  const total = Math.round((comm + transfer + stamp + 1e-12) * 100) / 100;
  return total.toFixed(2);
}

const RECON_META = {
  MATCHED:["一致","ok"],
  TARGET_UNKNOWN:["目标待核对","muted"],
  RED_LIGHT_SKIPPED:["红灯未跟","muted"],
  TARGET_DIFF:["目标偏差","warn"],
  LEDGER_DIFF:["账本偏差","danger"],
  T1_LOCKED:["暂无可卖","info"],
  NO_SNAPSHOT:["无快照","muted"],
};
function formatFeeSummary(rules) {
  const rate = Number(rules.etf_commission_rate);
  const wan = Number.isFinite(rate) ? (rate * 10000).toFixed(rate * 10000 % 1 === 0 ? 1 : 2).replace(/\.0$/, "") : "—";
  const min = Number(rules.etf_min_fee_cny);
  const minText = Number.isFinite(min) && min > 0 ? "最低 " + decimalText(min) + " 元" : "无最低";
  return "万 " + wan + " · " + minText;
}

// Read-only base lines. Use the strategy sample for every distance, including after hours.
const exitPrice = value => Number(value)>0 ? decimalText(value,6) : "—";
function exitBadges(r, sync) {
  const v=r.exit_indicators, badges=elt("div",undefined,"pill-row");
  const price=Number(v.price);
  if (v.status==="WAIT_EXIT") badges.append(pill("等待退出","warn"));
  if (v.reduce_pending) badges.append(pill("减仓在途","info"));
  if (v.locked_until) badges.append(pill("策略 T+1","info"));
  if (!(price>0)) badges.append(pill("缺策略报价"));
  else if (v.quote_tradeable===false) badges.append(pill("策略行情不可交易"));
  else if (!v.quote_live || sync.sync_state!=="LIVE_ONLINE") badges.append(pill("历史快照"));
  else if (v.status==="OPEN") {
    const floor=Math.max(Number(v.stop_loss_price)||0, v.after_open ? Number(v.breakeven_price)||0 : 0,
                         v.after_open ? Number(v.trailing_price)||0 : 0);
    const buffer=(price-floor)/price;
    if (floor>price*0.99) {
      badges.append(pill(buffer<=0 ? "已到保护线" : "距保护线 "+fractionPct(buffer), floor>price*0.995 ? "danger" : "near"));
    }
    const upside=(Number(v.target_price)-price)/price;
    if (v.after_open && !v.reduce_pending && !v.reduced && !v.target_filled && v.target_price>0 && Number(v.target_price)<price*1.005) {
      badges.append(pill(upside<=0 ? "已到止盈价" : "距止盈 "+fractionPct(upside),"warn"));
    }
  }
  return badges;
}
function exitSummary(r, sync) {
  const v=r.exit_indicators;
  if (!v) return elt("span",r.qmt_shares>0 ? "周期指标待核对" : "—","muted");
  const box=elt("div",undefined,"exit-summary");
  const badges=exitBadges(r,sync);
  const be=v.breakeven_price>0, trail=v.trailing_price>0;
  const target=v.reduced || v.target_filled ? "止盈参考" : "首次止盈";
  box.append(elt("span","止损 "+exitPrice(v.stop_loss_price)+" · "+target+" "+exitPrice(v.target_price)),
    elt("span",be ? "保本已激活 "+exitPrice(v.breakeven_price) : v.arm_price>0 ? "保本待激活 "+exitPrice(v.arm_price) : "保本待核对",be?"exit-armed":"muted"),
    elt("span",trail ? "移动止盈 "+exitPrice(v.trailing_price) : "移动止盈未激活",trail?"exit-armed":"muted"));
  if (v.reduced || v.target_filled) box.append(elt("span",v.target_filled ? "目标减仓有成交" : "已减仓","muted"));
  if (badges.children.length) box.append(badges);
  return box;
}
function showExitDetail(modal, r, sync) {
  const v=r.exit_indicators, price=Number(v.price);
  modal.titleEl.textContent=r.etf+" · 策略退出指标";
  modal.subEl.textContent=[v.strategy_revision_id || "版本待核对",regimeLabel(v.regime),"策略采样 "+time(v.sampled_at)].filter(Boolean).join(" · ");
  modal.subEl.hidden=false;
  const facts=items=>{
    const grid=elt("dl",undefined,"exit-facts");
    for (const [label,value] of items) {
      const entry=elt("div");
      entry.append(elt("dt",label),elt("dd",display(value)));
      grid.append(entry);
    }
    return grid;
  };
  const line=(label,level,rule,status)=>{
    const gap=price>0 && level>0 ? Number(level)-price : null;
    return [cellStack(label,status),cellStack(exitPrice(level),rule),
      gap==null ? "—" : cellStack(fmtSignedDecimal(gap,6),fmtSignedPct(gap/price,100))];
  };
  const reduced=v.target_filled ? "目标减仓有成交" : v.reduced ? "已减仓" : "未减仓";
  const days=n=>n==null ? "—" : "T+"+n;
  const costGap=r.qmt_unit_cost>0 ? Number(r.qmt_unit_cost)-Number(v.strategy_cost) : null;
  const tightened=v.peak_return_ratio!=null && v.high_ratio!=null && Number(v.peak_return_ratio)>=Number(v.high_ratio);
  const width=v.drawdown_ratio==null ? null : Number(v.drawdown_ratio)*(tightened ? 0.75 : 1);
  const widthText=width==null ? "—" : Number((width*100).toFixed(4))+"%";
  const lines=table(["基础线 / 状态","价格（元） / 规则","价差（元） / 幅度"],[
    line("止损",v.stop_loss_price,"成本下方 "+fractionPct(v.stop_ratio),v.stop_loss_price>0 ? "基础保护" : "待核对"),
    line("保本激活",v.arm_price,"涨幅 "+fractionPct(v.arm_ratio),v.breakeven_price>0 ? "已激活" : v.arm_price>0 ? "待激活" : "待核对"),
    line("保本保护",v.breakeven_price,"策略保存值",v.breakeven_price>0 ? "已启用" : "未启用"),
    line("首次止盈",v.target_price,"涨幅 "+fractionPct(v.target_ratio),reduced),
    line("移动止盈",v.trailing_price,"回撤 "+widthText,v.trailing_price>0 ? "已激活" : "未激活"),
  ]);
  lines.className+=" exit-lines";
  modal.body.replaceChildren(
    facts([["策略采样价",exitPrice(v.price)],["策略成本",exitPrice(v.strategy_cost)],["券商成本",exitPrice(r.qmt_unit_cost)],
      ["成本差（券商 − 策略）",fmtSignedDecimal(costGap,6)],["峰值 / 峰值涨幅",exitPrice(v.peak_price)+" / "+fractionPct(v.peak_return_ratio)],
      ["ATR20",v.atr_missing ? "原始值缺失" : fractionPct(v.atr20)]]),
    exitBadges(r,sync),lines,
    elt("p","价差为线价减策略采样价，幅度以采样价为分母。正值在采样价上方，负值在下方。","muted"),
    facts([["持有交易日 / 上限",days(v.elapsed_trade_days)+" / "+days(v.max_days)],
      ["滞涨检查",days(v.stagnant_days)+" 起低于 "+fractionPct(v.stagnant_return)],
      ["转弱交易日",v.weak_days==null ? "—" : v.weak_days+" 天"],
      ["基础回撤 / 收紧涨幅",fractionPct(v.drawdown_ratio)+" / "+fractionPct(v.high_ratio)],
      ["策略交收",v.locked_until ? "T+1 · "+v.locked_until+" 起可卖" : "未标记 T+1 锁定"],
      ["QMT 可卖 / 实持",display(r.qmt_sellable)+" / "+display(r.qmt_shares)+" 份"]]),
    elt("p","09:35 起检查保本和止盈。峰值达到收紧涨幅后，回撤宽度乘以 0.75。14:05 起检查滞涨与期限，到期可因强势豁免。红灯临时规则、转弱信号及可卖限制另行判断。","muted"),
  );
  openDialog(modal.dialog);
  modal.dialog.scrollTop=0;
}

// Live ledger auto refresh: while the page is open, re-read the saved QMT sync and ledger
// data (10 s during live sync, 60 s otherwise). Paused while a dialog is open, a text
// field has focus or the browser tab is hidden, so drafts are never wiped.
const TRADES_REFRESH_LIVE_MS=10000, TRADES_REFRESH_IDLE_MS=60000;
function tradesRefreshDelay() {
  return ["LIVE_ONLINE","LIVE_STALE"].includes(tradesUI.syncState) ? TRADES_REFRESH_LIVE_MS : TRADES_REFRESH_IDLE_MS;
}
function tradesPageBusy() {
  if ([...$("screen").querySelectorAll("dialog")].some(d=>d.open)) return true;
  const tag=String(document.activeElement?.tagName || "").toUpperCase();
  return tag==="INPUT" || tag==="TEXTAREA";
}
function scheduleTradesRefresh() {
  stopPoll();
  if (state.page!=="trades" || !state.token) return;
  const token=state.token;
  state.timer=setTimeout(async()=>{
    state.timer=null;
    if (state.page!=="trades" || state.token!==token) return;
    if (document.hidden || tradesPageBusy()) { scheduleTradesRefresh(); return; }
    try { await renderTrades({auto:true}); } catch { /* keep the last rendered data */ }
  },tradesRefreshDelay());
}
document.addEventListener?.("visibilitychange",()=>{
  if (document.hidden || state.page!=="trades" || !state.token || tradesPageBusy()) return;
  renderTrades({auto:true}).catch(()=>{});
});
async function renderTrades({auto = false} = {}) {
  const screen=$("screen"), token=state.token;
  let data, qmtSync;
  try {
    [data, qmtSync] = await Promise.all([
      api(apiRoot+"/trades"),
      api(apiRoot+"/qmt-sync").catch(()=>null),
    ]);
  } catch (error) {
    if (state.page==="trades" && state.token===token) scheduleTradesRefresh();
    throw error;
  }
  if (state.page!=="trades" || state.token!==token) return;
  // A background refresh never replaces the page with a degraded view or under an open form.
  if (auto && (!qmtSync || document.hidden || tradesPageBusy())) { scheduleTradesRefresh(); return; }
  tradesUI.syncState=qmtSync?.sync_state ?? null;

  const snap=qmtSync?.snapshot;
  const ps=qmtSync?.portfolio_summary || {};
  const rules=data.fee_rules || {etf_commission_rate:"0.00025",etf_min_fee_cny:"0",transfer_fee_rate:"0",stamp_duty_sell_rate:"0"};
  const reconList=qmtSync?.reconciliation ?? [];
  const closedList=qmtSync?.closed_summary ?? data.closed_summary ?? [];
  const nonStratList=qmtSync?.non_strategy_positions ?? [];

  const exitModal=makeModal("策略退出指标");
  const entryModal=makeModal("录入真实成交","支持人工记账与补录历史买入以闭合 FIFO 成本");
  const form=elt("form",undefined,"modal-form-grid");
  const code=input("text","etf",true); code.placeholder="512480.SH";
  const side=select("side",[["BUY","买入"],["SELL","卖出"]]);
  const at=input("datetime-local","executed_at",true); at.value=chinaInput();
  const price=input("text","price_cny",true); price.inputMode="decimal";
  const qty=input("number","quantity"); qty.min="1"; qty.step="1";
  const fees=input("text","fees_cny"); fees.inputMode="decimal"; fees.placeholder="留空自动按规则估算";
  const feeNote=input("text","fee_note"); feeNote.placeholder="如：补录 2026-12-01 历史买入";
  const submit=elt("button","保存成交","primary"); submit.type="submit";
  let requestId=null, feesTouched=false;
  const syncFeeEstimate=()=>{
    if (feesTouched) return;
    const est=estimateFeePreview(side.value, price.value.trim(), qty.value, rules);
    if (est !== null) fees.value=est;
  };
  const calcBtn=button("按费率估算",()=>{
    const est=estimateFeePreview(side.value, price.value.trim(), qty.value, rules);
    if (est === null) { note("请先填写有效的价格与整数份额",true); return; }
    fees.value=est; feesTouched=false;
    note("已按当前规则估算费用 "+est+" 元");
  });
  const entryActions=elt("div",undefined,"modal-actions modal-form-full");
  entryActions.append(calcBtn,button("取消",()=>closeDialog(entryModal.dialog)),submit);
  const noteField=field("备注（可选）",feeNote); noteField.classList.add("modal-form-full");
  form.append(
    field("ETF 代码",code),
    field("方向",side),
    field("成交时间（北京时间）",at),
    field("价格（元）",price),
    field("份额（可留空）",qty),
    field("费用（元）",fees),
    noteField,
    entryActions,
  );
  fees.addEventListener("input",()=>{feesTouched=Boolean(fees.value.trim()); requestId=null;});
  [code,side,at,price,qty,feeNote].forEach(el=>el.addEventListener("input",()=>{requestId=null; syncFeeEstimate();}));
  side.addEventListener("change",()=>{requestId=null; syncFeeEstimate();});
  form.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    if(submit.disabled)return; submit.disabled=true;
    try {
      requestId ||= newRequestId();
      await api(apiRoot+"/trades","POST",{
        request_id:requestId,
        etf:code.value.trim().toUpperCase(),
        side:side.value,
        executed_at:chinaTimestamp(at.value),
        price_cny:price.value.trim(),
        quantity:qty.value?Number(qty.value):null,
        fees_cny:fees.value.trim()||null,
        fee_note:feeNote.value.trim()||null,
      });
      closeDialog(entryModal.dialog);
      await renderTrades(); note("成交已保存");
    } finally { submit.disabled=false; }
  });});
  entryModal.body.append(form);

  const feeModal=makeModal("实盘费率设置","规则更新时间："+(rules.updated_at ? time(rules.updated_at) : "默认实盘口径（万分之 2.5，无最低）"));
  const feeForm=elt("form",undefined,"modal-form-grid");
  const fComm=input("text","etf_commission_rate",true); fComm.value=rules.etf_commission_rate; fComm.inputMode="decimal";
  const fMin=input("text","etf_min_fee_cny",true); fMin.value=rules.etf_min_fee_cny; fMin.inputMode="decimal";
  const fTrans=input("text","transfer_fee_rate",true); fTrans.value=rules.transfer_fee_rate; fTrans.inputMode="decimal";
  const fStamp=input("text","stamp_duty_sell_rate",true); fStamp.value=rules.stamp_duty_sell_rate; fStamp.inputMode="decimal";
  const fSubmit=elt("button","保存费率规则","primary"); fSubmit.type="submit";
  const feeActions=elt("div",undefined,"modal-actions modal-form-full");
  feeActions.append(button("取消",()=>closeDialog(feeModal.dialog)),fSubmit);
  feeForm.append(
    field("ETF 佣金费率",fComm),
    field("最低佣金（元，0 为无最低）",fMin),
    field("过户费率",fTrans),
    field("卖出印花税率（ETF 为 0）",fStamp),
    feeActions,
  );
  feeForm.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    if(fSubmit.disabled)return; fSubmit.disabled=true;
    try {
      await api(apiRoot+"/trades/fee-rules","POST",{
        etf_commission_rate:fComm.value.trim(),
        etf_min_fee_cny:fMin.value.trim(),
        transfer_fee_rate:fTrans.value.trim(),
        stamp_duty_sell_rate:fStamp.value.trim(),
      });
      closeDialog(feeModal.dialog);
      await renderTrades(); note("实盘费率规则已保存");
    } finally { fSubmit.disabled=false; }
  });});
  feeModal.body.append(elt("p","只用于同步自动记账估算与录入预填，已核实成交与历史模拟不受影响。","muted"),feeForm);

  const adjustModal=makeModal("核销实盘费用","");
  let activeAdjustId=null;
  const adjTitle=elt("p","","muted");
  const adjForm=elt("form",undefined,"modal-form-grid");
  const adjFee=input("text","adj_fees_cny",true); adjFee.inputMode="decimal";
  const adjNote=input("text","adj_fee_note"); adjNote.placeholder="如：交割单实扣 0.03 元";
  const adjSave=elt("button","确认核销费用","primary"); adjSave.type="submit";
  const adjActions=elt("div",undefined,"modal-actions modal-form-full");
  adjActions.append(button("取消",()=>{activeAdjustId=null;closeDialog(adjustModal.dialog);}),adjSave);
  adjForm.append(field("实扣费用（元）",adjFee),field("备注（可选）",adjNote),adjActions);
  adjForm.addEventListener("submit",e=>{e.preventDefault();action(async()=>{
    if (!activeAdjustId) return;
    await api(apiRoot+"/trades/fee-adjust","POST",{
      request_id:activeAdjustId,
      fees_cny:adjFee.value.trim(),
      fee_note:adjNote.value.trim()||null,
    });
    activeAdjustId=null;
    closeDialog(adjustModal.dialog);
    await renderTrades();
    note("实盘费用已核销确认");
  });});
  adjustModal.body.append(adjTitle,adjForm);
  const openAdjust=(row)=>{
    activeAdjustId=row.request_id;
    adjTitle.textContent=time(row.executed_at)+" · "+row.etf+"（"+actions[row.side]+" "+display(row.quantity)+" 份 @ "+decimalText(row.price_cny)+"）";
    adjFee.value=row.fees_cny ?? estimateFeePreview(row.side,row.price_cny,row.quantity,rules) ?? "0";
    adjNote.value=row.fee_note ?? "";
    openDialog(adjustModal.dialog);
    adjFee.focus();
  };

  const jumpToBackfill=(bf)=>{
    code.value=bf.etf || "";
    side.value=bf.side || "BUY";
    qty.value=bf.quantity != null ? String(bf.quantity) : "";
    if (bf.suggested_before) {
      const prevDate=new Date(Date.parse(bf.suggested_before)-86400000);
      const dayStr=new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai"}).format(prevDate);
      at.value=dayStr+"T13:57";
    }
    feeNote.value="补录历史买入以闭合 "+bf.etf+" FIFO 成本";
    feesTouched=false;
    syncFeeEstimate();
    requestId=null;
    openDialog(entryModal.dialog);
    price.focus();
    note("已预填 "+bf.etf+" 补录参数，请核对成交时间、价格与费用后点击保存");
  };

  // 1. Page header + action buttons + single-line sync status strip
  const headActions=elt("div",undefined,"toolbar");
  headActions.append(
    button("+ 录入成交",()=>{requestId=null;openDialog(entryModal.dialog);code.focus();},"primary"),
    button("费率设置",()=>openDialog(feeModal.dialog)),
    button("刷新",()=>renderTrades()),
  );
  const pageHeader=title("实盘记账","QMT 只读持仓同步、三方对账与费用核销",headActions);

  const syncDotCls=qmtSync?.sync_state==="LIVE_ONLINE"?"dot-online":qmtSync?.sync_state==="LIVE_STALE"?"dot-stale":qmtSync?.sync_state==="MARKET_CLOSED"?"dot-closed":"dot-off";
  const statusStrip=elt("div",undefined,"status-strip");
  const s1=elt("span",undefined,"status-strip-item");
  s1.append(elt("span",undefined,"status-dot "+syncDotCls),elt("strong",syncStateText(qmtSync)));
  const s2=elt("span",undefined,"status-strip-item");
  s2.append(elt("span","账户"),elt("strong",snap ? (snap.account_alias+(snap.account_tail?"（尾号 "+snap.account_tail+"）":"")) : "未连接"));
  statusStrip.append(s1,elt("span","|","status-strip-sep"),s2);
  if (snap && qmtSync?.sync_state!=="MARKET_CLOSED") {
    const sTime=elt("span",undefined,"status-strip-item");
    sTime.append(elt("span","快照"),elt("strong",time(snap.snapshot_at),"numeric"));
    statusStrip.append(elt("span","|","status-strip-sep"),sTime);
  }
  const s3=elt("span",undefined,"status-strip-item");
  s3.append(elt("span","冻结资金"),elt("strong",decimalText(snap?.cash_frozen ?? "0")+" 元","numeric"));
  const s4=elt("span",undefined,"status-strip-item");
  s4.append(elt("span","费率"),elt("strong",formatFeeSummary(rules)));
  const s5=elt("span",undefined,"status-strip-item");
  const loadedAt=new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).format(new Date());
  s5.append(elt("span","自动刷新 "+tradesRefreshDelay()/1000+" 秒"),elt("strong","更新于 "+loadedAt,"numeric"));
  statusStrip.append(elt("span","|","status-strip-sep"),s3,elt("span","|","status-strip-sep"),s4,elt("span","|","status-strip-sep"),s5);

  // 2. Actionable anomaly alert banner (only when deviations/missing buys/unconfirmed fees exist)
  const diffRows=reconList.filter(r=>r.status==="TARGET_DIFF" || r.status==="LEDGER_DIFF" || r.ledger_issue);
  const targetDiffCount=ps.target_diff_count ?? reconList.filter(r=>r.status==="TARGET_DIFF").length;
  const ledgerIssueCount=data.summary?.incomplete_count ?? reconList.filter(r=>r.ledger_issue).length;
  const ledgerDiffCount=ps.ledger_diff_count ?? reconList.filter(r=>r.status==="LEDGER_DIFF").length;
  const unconfirmedCount=ps.unconfirmed_fee_count ?? data.summary?.unconfirmed_fee_count ?? 0;
  const firstBackfill=reconList.find(r=>r.suggested_backfill)?.suggested_backfill;

  const blocks=[pageHeader,statusStrip];
  const alertMsgs=[];
  if (targetDiffCount) alertMsgs.push(targetDiffCount+" 只与跟单目标存在偏差");
  if (ledgerDiffCount) alertMsgs.push(ledgerDiffCount+" 只存在账本偏差");
  if (ledgerIssueCount) alertMsgs.push(ledgerIssueCount+" 只缺历史买入成本");
  if (unconfirmedCount) alertMsgs.push(unconfirmedCount+" 笔成交待核销费用");

  // Predeclare tabs/filters switchers referenced by banner quick actions
  let switchReconTab=()=>{};
  let focusUnconfirmedFills=()=>{};
  let filterFillsByEtf=()=>{};

  if (alertMsgs.length) {
    const banner=elt("div",undefined,"alert-banner"+((ledgerIssueCount||ledgerDiffCount)?" danger":""));
    const list=elt("div",undefined,"alert-banner-list");
    list.append(pill("待处理",(ledgerIssueCount||ledgerDiffCount)?"danger":"warn"),elt("strong",alertMsgs.join(" · ")));
    const quick=elt("div",undefined,"alert-banner-actions");
    if (diffRows.length) quick.append(button("仅看偏差 ("+diffRows.length+")",()=>switchReconTab("diff")));
    if (firstBackfill) quick.append(button("补录 "+firstBackfill.etf,()=>jumpToBackfill(firstBackfill),"primary"));
    if (unconfirmedCount) quick.append(button("仅看待核销 ("+unconfirmedCount+")",()=>focusUnconfirmedFills()));
    banner.append(list,quick);
    blocks.push(banner);
  }

  // 3. 4 independent KPI cards (no slash-concatenated numbers)
  const floatVal=ps.qmt_float_profit_cny;
  const realizedVal=ps.ledger_realized_pnl_cny ?? data.summary?.realized_pnl_cny;
  const totalPnlVal=ps.total_pnl_cny ?? (floatVal!=null && realizedVal!=null ? (Number(floatVal)+Number(realizedVal)).toFixed(2) : (floatVal ?? realizedVal));
  const posPct=ps.strategy_position_ratio_pct;
  const kpiGrid=elt("div",undefined,"kpi-grid");
  kpiGrid.append(
    kpiCard("策略可用基数（元）",decimalText(ps.strategy_asset_base ?? snap?.strategy_asset_base),{
      subNodes:[elt("span","总资产 "+decimalText(ps.total_asset ?? snap?.total_asset)+" · 非策略隔离 "+decimalText(ps.non_strategy_market_value ?? snap?.non_strategy_market_value ?? "0"))],
    }),
    kpiCard("策略仓位占比",posPct!=null?pct(posPct):"—",{
      progressPct:posPct,
      subNodes:[
        elt("span","持仓市值 "+decimalText(ps.strategy_market_value)),
        elt("div","可用资金 "+decimalText(ps.cash_available)+(ps.cash_ratio_pct!=null?"（"+pct(ps.cash_ratio_pct)+"）":"")),
      ],
    }),
    kpiCard("实盘总盈亏（元）",fmtSignedDecimal(totalPnlVal),{
      tone:pnlTone(totalPnlVal),
      subNodes:[
        elt("span","浮盈 "),elt("span",fmtSignedDecimal(floatVal),pnlTone(floatVal)),
        elt("span"," · 已实现 "),elt("span",fmtSignedDecimal(realizedVal),pnlTone(realizedVal)),
      ],
    }),
    kpiCard("累计费用（元）",decimalText(ps.total_fees_cny ?? data.summary?.total_fees_cny ?? "0"),{
      subNodes:[
        unconfirmedCount
          ? elt("span","待核销 "+unconfirmedCount+" 笔（规则估算或未填）","warn")
          : elt("span","全部成交费用已核实"),
      ],
    }),
  );
  blocks.push(kpiGrid);

  // 4. Unified Strategy Positions & Three-Way Reconciliation Card (with Tabs)
  const reconCard=card("策略实盘持仓与三方对账");
  const reconBar=elt("div",undefined,"filter-bar");
  const reconTabs=elt("div",undefined,"toolbar tabs compact-tabs");
  const buildReconTable=(items, emptyMsg)=>table(
    ["ETF / 名称","状态","实盘 vs 跟单目标","QMT 现价 / 成本","策略基础线（元）","市值 / 占比","浮盈 / 收益率","账本核对","操作"],
    items.map(r=>{
      const [statusText,statusTone]=RECON_META[r.status] || [r.status,"muted"];
      const nameNode=cellStack(r.etf,r.name ?? "—");
      nameNode.className+=" recon-symbol";
      if (r.exit_indicators) {
        const detail=button("指标详情",()=>showExitDetail(exitModal,r,qmtSync),"exit-detail");
        detail.setAttribute("aria-label",r.etf+" 指标详情");
        nameNode.append(detail);
      }
      const stNode=pill(statusText,statusTone);

      const diffTarget=r.target_minus_qmt;
      const diffParts=[];
      if (diffTarget!=null && diffTarget!==0) diffParts.push("差 "+(diffTarget>0?"+":"")+diffTarget+" 份");
      diffParts.push("可卖 "+String(r.qmt_sellable ?? 0));
      const shareNode=cellStack(
        "实盘 "+r.qmt_shares+" / 跟单目标 "+(r.status==="RED_LIGHT_SKIPPED" ? "不跟（红灯期间入场）" : r.target_shares ?? "待核对"),
        diffParts.join(" · "),
        {subTone:(diffTarget!=null && diffTarget!==0)?"warn":""},
      );
      if (r.sim_shares!=null) {
        const ratio=r.follow_ratio==null ? "—" : Number(r.follow_ratio).toFixed(4);
        shareNode.append(elt("small","模拟持仓 "+r.sim_shares+" · 跟单系数 "+ratio));
      }

      const priceNode=cellStack(decimalText(r.qmt_current_price,4),"成本 "+decimalText(r.qmt_unit_cost,4));
      const exitNode=exitSummary(r,qmtSync);
      const mvNode=cellStack(decimalText(r.qmt_market_value ?? "0"),pct(r.weight_pct));
      const pnlNode=cellStack(
        fmtSignedDecimal(r.qmt_float_profit),
        r.qmt_return_pct!=null?fmtSignedPct(r.qmt_return_pct):"—",
        {mainTone:pnlTone(r.qmt_float_profit), subTone:pnlTone(r.qmt_return_pct)},
      );

      const ledgerCell=elt("div",undefined,"cell-stack");
      if (r.ledger_issue) {
        const issuePill=pill(ledgerIssueLabels[r.ledger_issue] || r.ledger_issue,"danger");
        if (r.ledger_issue_detail) issuePill.title=r.ledger_issue_detail;
        const rowWrap=elt("div",undefined,"pill-row");
        rowWrap.append(issuePill);
        if (r.suggested_backfill) rowWrap.append(button("补录历史买入",()=>jumpToBackfill(r.suggested_backfill)));
        ledgerCell.append(rowWrap);
        if (r.ledger_issue_detail) ledgerCell.append(elt("small",r.ledger_issue_detail,"warn"));
      } else {
        const diffLedger=r.qmt_minus_ledger!=null && r.qmt_minus_ledger!==0 ? " · 账差 "+(r.qmt_minus_ledger>0?"+":"")+r.qmt_minus_ledger : "";
        ledgerCell.append(
          elt("strong","账本 "+String(r.ledger_shares ?? "—")+" 份"+diffLedger,"numeric"),
          elt("small","成本 "+decimalText(r.ledger_basis_cny)+" · 已实现 "+fmtSignedDecimal(r.ledger_realized_pnl_cny),pnlTone(r.ledger_realized_pnl_cny)),
        );
      }

      const ops=elt("div",undefined,"toolbar");
      ops.append(
        button("看成交",()=>filterFillsByEtf(r.etf)),
        button("回测周期",()=>jumpToBacktestEtf(r.etf)),
      );
      return [nameNode,stNode,shareNode,priceNode,exitNode,mvNode,pnlNode,ledgerCell,ops];
    }),emptyMsg);

  const allReconWrap=elt("div");
  allReconWrap.append(buildReconTable(reconList,"暂无策略持仓对账记录"));
  const diffReconWrap=elt("div");
  diffReconWrap.append(buildReconTable(diffRows,"暂无已确认的持仓或账本偏差"));
  const closedWrap=elt("div");
  if (closedList.length) {
    const sumRealized=closedList.reduce((s,c)=>s+(Number(c.realized_pnl_cny)||0),0);
    const sumFees=closedList.reduce((s,c)=>s+(Number(c.total_fees_cny)||0),0);
    const closedRows=closedList.map(c=>[
      cellStack(c.etf,c.name ?? "—"),
      cellStack(String(c.buy_quantity)+" 份",decimalText(c.buy_amount_cny)+" 元"),
      cellStack(String(c.sell_quantity)+" 份",decimalText(c.sell_amount_cny)+" 元"),
      decimalText(c.total_fees_cny),
      elt("strong",fmtSignedDecimal(c.realized_pnl_cny),"numeric "+pnlTone(c.realized_pnl_cny)),
      button("看成交",()=>filterFillsByEtf(c.etf)),
    ]);
    closedRows.push([
      "合计 ("+closedList.length+" 只)","—","—",decimalText(sumFees),
      elt("strong",fmtSignedDecimal(sumRealized),"numeric "+pnlTone(sumRealized)),"—",
    ]);
    const tClosed=table(["ETF / 名称","累计买入","累计卖出","累计费用（元）","已实现净盈亏（元）","操作"],closedRows,"暂无已清仓标的",(row,idx)=>{
      if (idx===closedList.length) row.className="summary-row";
    });
    closedWrap.append(tClosed);
  } else {
    closedWrap.append(empty("暂无已清仓标的"));
  }

  if (tradesUI.tab==="diff" && !diffRows.length) tradesUI.tab="positions";
  if (tradesUI.tab==="closed" && !closedList.length) tradesUI.tab="positions";
  const exitNote=elt("p","基础线按策略成本计算，距离以刷新时的策略采样价为准。保护线取已启用的最高保护价。点击「指标详情」查看采样时间和价差。","muted exit-note");
  const applyReconTab=()=>{
    exitNote.hidden=tradesUI.tab==="closed";
    allReconWrap.hidden=tradesUI.tab!=="positions";
    diffReconWrap.hidden=tradesUI.tab!=="diff";
    closedWrap.hidden=tradesUI.tab!=="closed";
    for (const btn of reconTabs.children) btn.setAttribute("aria-pressed",String(btn.dataset.tab===tradesUI.tab));
  };
  switchReconTab=(tab)=>{tradesUI.tab=tab;applyReconTab();};
  for (const [key,label] of [
    ["positions","策略持仓 ("+reconList.length+")"],
    ["diff","仅看偏差 ("+diffRows.length+")"],
    ["closed","已清仓统计 ("+closedList.length+")"],
  ]) {
    const b=button(label,()=>switchReconTab(key));
    b.dataset.tab=key;
    reconTabs.append(b);
  }
  reconBar.append(reconTabs);
  reconCard.append(reconBar,exitNote,allReconWrap,diffReconWrap,closedWrap);
  applyReconTab();
  blocks.push(reconCard);

  // 5. Collapsible non-strategy isolated positions (only rendered when non-empty)
  if (nonStratList.length) {
    const nonStratSummaryText=[
      "非策略隔离持仓（仅只读）",
      nonStratList.length+" 只",
      "市值 "+decimalText(ps.non_strategy_market_value ?? snap?.non_strategy_market_value ?? "0")+" 元",
      ps.non_strategy_float_profit_cny!=null ? "浮盈 "+fmtSignedDecimal(ps.non_strategy_float_profit_cny)+" 元" : null,
    ].filter(Boolean).join(" · ");
    const nonStratCard=elt("details",undefined,"card detail-card");
    const nonSummary=elt("summary");
    nonSummary.append(elt("h2",nonStratSummaryText));
    nonStratCard.append(
      nonSummary,
      table(["代码 / 名称","总份额 / 可卖","市值（元）","占总资产%","成本价","浮盈（元）"],
        nonStratList.map(p=>[
          cellStack(p.symbol,p.name ?? "—"),
          cellStack(String(p.total_shares),"可卖 "+String(p.sellable_shares)),
          decimalText(p.market_value),
          pct(p.total_asset_weight_pct),
          decimalText(p.unit_cost),
          elt("span",fmtSignedDecimal(p.float_profit),"numeric "+pnlTone(p.float_profit)),
        ]),"暂无非策略持仓"),
    );
    blocks.push(nonStratCard);
  }

  // 6. Fills & Fee Confirmation Card with Filters & Pagination
  const fillsCard=card("实盘成交明细与费用核销");
  const fillBar=elt("div",undefined,"filter-bar");
  const fillFilters=elt("div",undefined,"filter-controls");
  const fillSearch=input("search","fill_q"); fillSearch.placeholder="搜索 ETF 代码"; fillSearch.value=tradesUI.fillQ;
  const fillSourceSel=select("fill_source",[["ALL","全部来源"],["QMT_SYNC","QMT 同步"],["MANUAL","人工录入"]]);
  fillSourceSel.value=tradesUI.fillSource;
  const fillFeeSel=select("fill_fee",[["ALL","全部费用状态"],["UNCONFIRMED","仅看待核销"],["CONFIRMED","已核实"]]);
  fillFeeSel.value=tradesUI.fillFee;
  const fillPageSizeSel=select("fill_page_size",[["20","20 条/页"],["50","50 条/页"],["999999","全部显示"]]);
  fillPageSizeSel.value=String(tradesUI.fillPageSize);
  const fillTableWrap=elt("div");
  const fillPager=elt("div",undefined,"inline-pager");

  const renderFillsTable=()=>{
    const q=tradesUI.fillQ.trim().toUpperCase();
    const filtered=(data.fills || []).filter(r=>{
      if (q && !String(r.etf||"").toUpperCase().includes(q)) return false;
      if (tradesUI.fillSource!=="ALL" && r.source!==tradesUI.fillSource) return false;
      if (tradesUI.fillFee==="UNCONFIRMED" && !["ESTIMATED","NONE"].includes(r.fee_source)) return false;
      if (tradesUI.fillFee==="CONFIRMED" && ["ESTIMATED","NONE"].includes(r.fee_source)) return false;
      return true;
    });
    const pageSize=Number(tradesUI.fillPageSize) || 20;
    const totalPages=Math.max(1,Math.ceil(filtered.length/pageSize));
    if (tradesUI.fillPage>totalPages) tradesUI.fillPage=totalPages;
    if (tradesUI.fillPage<1) tradesUI.fillPage=1;
    const startIdx=(tradesUI.fillPage-1)*pageSize;
    const pageItems=filtered.slice(startIdx,startIdx+pageSize);

    fillTableWrap.replaceChildren(table(
      ["时间 / 来源","ETF","方向","价格","份额","成交额（元）","费用（元）","费用状态 / 备注","操作"],
      pageItems.map(r=>{
        const isUnconfirmed=["ESTIMATED","NONE"].includes(r.fee_source);
        const srcCell=cellStack(time(r.executed_at),fillSourceLabels[r.source] || r.source);
        const feeCell=elt("div",undefined,"cell-stack");
        feeCell.append(pill(feeSourceLabels[r.fee_source] || r.fee_source, isUnconfirmed?"warn":"ok"));
        if (r.fee_note) feeCell.append(elt("small",r.fee_note));
        const sideNode=elt("strong",actions[r.side] || r.side,r.side==="BUY"?"up":"down");
        return [
          srcCell,
          r.etf,
          sideNode,
          decimalText(r.price_cny),
          r.quantity ?? "—",
          decimalText(r.amount_cny),
          decimalText(r.fees_cny),
          feeCell,
          button(r.fee_source==="MANUAL_CONFIRMED"?"修改费用":"核销费用",()=>openAdjust(r),isUnconfirmed?"primary":undefined),
        ];
      }),"暂无匹配的成交记录"));

    if (!filtered.length) {
      fillPager.replaceChildren(elt("span","共 0 笔成交"));
      return;
    }
    const pageInfo=elt("span","共 "+filtered.length+" 笔成交 · 第 "+tradesUI.fillPage+" / "+totalPages+" 页");
    const pagerBtns=elt("div",undefined,"inline-pager-controls");
    const prevBtn=button("上一页",()=>{tradesUI.fillPage--;renderFillsTable();});
    prevBtn.disabled=tradesUI.fillPage<=1;
    const nextBtn=button("下一页",()=>{tradesUI.fillPage++;renderFillsTable();});
    nextBtn.disabled=tradesUI.fillPage>=totalPages;
    pagerBtns.append(prevBtn,nextBtn);
    fillPager.replaceChildren(pageInfo,pagerBtns);
  };

  const resetFills=()=>{
    tradesUI.fillQ=""; tradesUI.fillSource="ALL"; tradesUI.fillFee="ALL"; tradesUI.fillPage=1;
    fillSearch.value=""; fillSourceSel.value="ALL"; fillFeeSel.value="ALL";
    renderFillsTable();
  };
  fillSearch.addEventListener("input",()=>{tradesUI.fillQ=fillSearch.value;tradesUI.fillPage=1;renderFillsTable();});
  fillSourceSel.addEventListener("change",()=>{tradesUI.fillSource=fillSourceSel.value;tradesUI.fillPage=1;renderFillsTable();});
  fillFeeSel.addEventListener("change",()=>{tradesUI.fillFee=fillFeeSel.value;tradesUI.fillPage=1;renderFillsTable();});
  fillPageSizeSel.addEventListener("change",()=>{tradesUI.fillPageSize=Number(fillPageSizeSel.value);tradesUI.fillPage=1;renderFillsTable();});

  focusUnconfirmedFills=()=>{
    tradesUI.fillFee="UNCONFIRMED"; tradesUI.fillPage=1; fillFeeSel.value="UNCONFIRMED";
    renderFillsTable();
    fillsCard.scrollIntoView?.({behavior:"smooth",block:"start"});
  };
  filterFillsByEtf=(etfCode)=>{
    tradesUI.fillQ=etfCode; tradesUI.fillPage=1; fillSearch.value=etfCode;
    renderFillsTable();
    fillsCard.scrollIntoView?.({behavior:"smooth",block:"start"});
  };

  fillFilters.append(fillSearch,fillSourceSel,fillFeeSel,fillPageSizeSel,button("重置",resetFills));
  fillBar.append(fillFilters);
  fillsCard.append(fillBar,fillTableWrap,fillPager);
  renderFillsTable();
  blocks.push(fillsCard,entryModal.dialog,feeModal.dialog,adjustModal.dialog,exitModal.dialog);

  const scrollY=window.scrollY, tableScroll=auto ? [...screen.querySelectorAll(".table-scroll")].map(n=>n.scrollLeft) : [];
  screen.replaceChildren(...blocks);
  if (auto) {
    [...screen.querySelectorAll(".table-scroll")].forEach((n,i)=>{ if (tableScroll[i]) n.scrollLeft=tableScroll[i]; });
    if (Number.isFinite(scrollY)) window.scrollTo?.(0,scrollY);
  }
  scheduleTradesRefresh();
}
async function renderRuntimeStatus() {
  const data = await api(apiRoot+"/status");
  if (!state.token || state.page!=="status") return;
  const disk = data.temporary;
  const worker = data.worker;
  const storage = card("临时目录");
  storage.append(table(["范围","受管用量","条目","上次回收","回收条目","失败"],[["应用全局",disk]].map(([name,info])=>[
    name,info?.managed_bytes==null?null:(info.managed_bytes/(1024**2)).toFixed(2)+" MiB",
    info?.managed_entries,time(info?.last_cleanup?.at),info?.last_cleanup?.removed,
    info?.last_cleanup?.error || info?.usage_error || info?.last_cleanup?.failed,
  ])));
  storage.append(table(["服务","占用（MiB）","条目"],Object.entries(disk?.services??{}).map(([role,info])=>[
    role,(info.bytes/(1024**2)).toFixed(2),info.entries,
  ])));
  const gib = n => n == null ? "—" : (n / (1024**3)).toFixed(2)+" GiB";
  const enabled = value => value == null ? "未收到运行状态" : value ? "启用" : "关闭";
  const rounds = card("近期轮次"), delivery = card("最近报告的投递"), schedule = card("定时任务");
  const octop = card("OCTOP 研判与排障"), latest = data.octop;
  octop.append(table(["项目","当前记录"],[
    ["模型配置来源",latest?.model_expert ?? "最近报告未记录专家"],
    ["最近研判模型",latest?.configured_model],
    ["报告发布时间",time(latest?.published_at)],
    ["报告编号",latest?.report_id],
    ["最近轮次失败",latest?.last_failure
      ? [latest.last_failure.trade_date,latest.last_failure.slot,latest.last_failure.error].join(" · ") : "暂无"],
    ["QQ 通道","my-stock 私聊"],
  ],"暂无 OCTOP 记录"));
  octop.append(elt("p","默认模型在 OCTOP 的 my-stock 专家设置中修改。工作台显示最近实际用于研判的模型。","muted"));
  schedule.append(elt("p","Stock V4 worker 调度五轮，调用 OCTOP 研判并保存报告。","muted"));
  schedule.append(elt("p","常规轮次 "+(data.schedule?.slots || []).join(" · ")+"（北京时间）","muted"));
  if (worker) schedule.append(elt("p","Worker 状态更新 "+time(worker.observed_at),"muted"));
  schedule.append(table(["交易日","轮次","计划时间"],(data.schedule?.upcoming || []).map(r=>[
    r.trade_date,r.slot,time(r.planned_at)
  ]),"日历尚无后续轮次"));
  rounds.append(table(["交易日","轮次","状态","错误"],data.rounds.map(r=>[
    r.trade_date,r.slot,roundStates[r.state] || statusName(r.state),r.error
  ]),"暂无轮次记录"));
  delivery.append(table(["目标","最近报告","排版","本次投递","本次接收","最近一次接收","错误"],(data.deliveries || []).map(r=>{
    const qq = r.target==="octop";
    return [qq?"QQ":r.target==="redis"?"Redis":r.target,r.report_id,
      qq && r.state!=="NOT_QUEUED" ? qqFormatStates[r.format_state] : null,
      r.report_id ? qqDeliveryLabel(r) : "暂无报告",time(r.delivered_at),time(r.last_sent_at),deliveryErrors[r.error] || r.error];
  }),"暂无报告投递记录"));
  delivery.append(table(["待处理目标","状态","条数"],data.notifications.map(r=>[
    r.target==="octop"?"QQ":r.target,deliveryStates[r.state] || statusName(r.state),r.count
  ]),"暂无待投递或失败记录"));
  $("screen").replaceChildren(title("运行状态","调度、投递和临时目录",button("刷新",renderRuntimeStatus)),
    metrics([["维护状态",data.paused?"已暂停":"正常"],["Hermes 五轮",enabled(worker?.hermes_schedule)],
      ["共享行情采集",enabled(worker?.official_collection)],["个股研究报价",enabled(worker?.stock_research)],
      ["QQ 项目通知",enabled(worker?.qq_push)],["Findesk IOPV",enabled(worker?.findesk_iopv)],
      ["临时盘可用",gib(disk?.filesystem_free_bytes)],["应用临时预算",gib(disk?.budget_bytes)],
      ["文件系统硬配额",disk?disk.hard_limit?"已确认":"按应用预算":"—"]]),
    schedule,octop,rounds,delivery,storage);
  const news = await api(apiRoot+"/news-windows").catch(() => null);
  if (!state.token || state.page!=="status") return;
  const names = Object.fromEntries((state.view?.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  $("screen").append(...newsOpsCards(news, sid => names[sid] || String(sid).replace("kaipanla:","")));
}

// News plan P1-P3: what the AI queue and the shadow rule draft earned over the following sessions.
const validationUI = {start:"", end:"", series:"top", restrictionCat:"ALL", restrictionRule:"", showZeroRules:true, showAllEvents:false};
const VALIDATION_GROUPS = {Q1:"队列第 1", Q2:"队列第 2", Q3:"队列第 3", "Q4+":"队列第 4 及以后"};
const NEWS_GROUPS = {HEAT_TOP10:"板块新闻热度前 10", HEAT_OTHER:"有正向热度（10 名以后）", NO_HEAT:"无正向热度",
  NO_SNAPSHOT:"当时还没有已发布的新闻窗口"};
// Old rule: the live OCTOP AI queue, market data only. New rule: program scoring with news heat, shadow only.
const ENGINE_NAMES = {AI:"旧规则 · AI 研判（现行下单）", RULE:"新规则 · 规则打分（影子）"};
const ENGINE_SHORT = {AI:"旧规则", RULE:"新规则"};
const signedPct = x => x === null || x === undefined || !Number.isFinite(Number(x)) ? "—" :
  (Number(x) > 0 ? "+" : "")+(Number(x)*100).toFixed(2)+"%";
const toneOf = x => x === null || x === undefined || !Number.isFinite(Number(x)) || Number(x) === 0 ? "" : Number(x) > 0 ? "up" : "down";
function validationQuery() {
  const query = new URLSearchParams();
  if (validationUI.start) query.set("start", validationUI.start);
  if (validationUI.end) query.set("end", validationUI.end);
  return query.toString() ? "?"+query : "";
}
function csvDownload(name, columns, rows) {
  const cell = v => { const text = v === null || v === undefined ? "" : String(v); return /[",\n]/.test(text) ? '"'+text.replace(/"/g,'""')+'"' : text; };
  const body = "\ufeff"+[columns.map(c=>cell(c[0])).join(","), ...rows.map(r=>columns.map(c=>cell(c[1](r))).join(","))].join("\n");
  const url = URL.createObjectURL(new Blob([body],{type:"text/csv;charset=utf-8"}));
  const link = elt("a"); link.href = url; link.download = name; link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
async function exportValidation(kind) {
  const data = await api(apiRoot+"/candidate-validation/export"+validationQuery());
  const names = Object.fromEntries((state.view?.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  const sector = sid => sid ? (names[sid] || String(sid).replace("kaipanla:","")) : "";
  const suffix = data.range.start+"_"+data.range.end+".csv";
  if (kind === "rounds") return csvDownload("轮次对照_"+suffix, [
    ["交易日",r=>r.trade_date],["轮次",r=>r.slot],["报告编号",r=>r.report_id],["旧规则第1顺位",r=>sector(r.ai_top)],
    ["新规则第1顺位",r=>sector(r.rule_top)],["旧规则队列",r=>r.ai_queue.map(sector).join("、")],
    ["新规则队列",r=>r.rule_queue.map(sector).join("、")],["队列重合度",r=>r.overlap]], data.rounds);
  csvDownload("候选明细_"+suffix, [
    ["交易日",r=>r.trade_date],["轮次",r=>r.slot],["规则",r=>ENGINE_NAMES[r.engine] || r.engine],["报告编号",r=>r.report_id],
    ["板块",r=>sector(r.sector_id)],["板块ID",r=>r.sector_id],["ETF",r=>r.etf],["状态",r=>r.phase],
    ["进入队列",r=>r.queued?"是":"否"],["队列位置",r=>r.queue_position],["降级原因",r=>r.demotion],
    ["新闻分组",r=>NEWS_GROUPS[r.news_group] || r.news_group],["新闻热度排名",r=>r.heat_rank],["新闻窗口",r=>r.window_name],
    ["参考价",r=>r.reference_price],["T+1 开盘",r=>r.r_t1_open],["T+1 收盘",r=>r.r_t1_close],["3日最高",r=>r.r_3d_max],
    ["3日最低",r=>r.r_3d_min],["结果",r=>TOUCH_LABELS[r.touch_first] || (r.status==="NO_BAR"?"缺行情":r.status?"待更多交易日":"待行情")],
    ["账户",r=>r.account_status]], data.candidates);
}
const TOUCH_LABELS = {TARGET:"先触达止盈", STOP:"先触达止损", BOTH:"同日双触", TIMEOUT:"持仓期满未触及",
  BREAKEVEN:"触保本平仓", STAGNANT:"滞涨退出",
  UNFILLABLE:"不可成交", SAME_DAY_BOUGHT:"同日已买·计价差", CAPACITY_FULL:"满额·换仓对照"};
function validationRow(label, stats) {
  return [label, stats.samples, stats.decided, pct(stats.target_first,100), pct(stats.stop_first,100),
    pct(stats.t1_up,100), signedPct(stats.mean_t1_close), signedPct(stats.mean_3d_max), signedPct(stats.mean_3d_min)];
}
const VALIDATION_COLUMNS = ["分组","样本","已判定","先止盈","先止损","T+1 收涨","T+1 均值","3日最高均值","3日最低均值"];
function validationMetrics(data) {
  const strip = elt("div",undefined,"turnover-metrics validation-metrics");
  const ai = data.engines.AI.queued, rule = data.engines.RULE.queued, agree = data.agreement;
  for (const [label, value, detail, tone] of [
    ["旧规则（AI 研判，现行下单）· 先止盈率", pct(ai.target_first,100), ai.decided+" 个已判定 · T+1 均值 "+signedPct(ai.mean_t1_close), ""],
    ["新规则（规则打分，影子）· 先止盈率", pct(rule.target_first,100), rule.decided+" 个已判定 · T+1 均值 "+signedPct(rule.mean_t1_close), ""],
    ["新旧规则第 1 顺位相同", (agree.same_top ?? 0)+" / "+(agree.rounds ?? 0)+" 轮",
     "进入队列的板块平均重合 "+(agree.mean_overlap == null ? "—" : pct(agree.mean_overlap,100)), ""]]) {
    const item = elt("div",undefined,"turnover-metric");
    item.append(elt("span",label,"muted"),elt("strong",value,"numeric "+tone),elt("small",detail,"muted"));
    strip.append(item);
  }
  return strip;
}
function ruleDefinitions() {
  const node = card("新旧规则的区别");
  node.append(table(["","旧规则（现行）","新规则（影子）"], [
    ["谁来排买入顺位","OCTOP AI 专家逐板块研判后给顺位","程序按固定公式打分排序（rule-engine-v1）"],
    ["用到的数据","行情、板块成分、ETF 资料（纯数据，不读新闻）","同一份冻结数据 + 板块新闻热度（新闻分占 20%）"],
    ["新闻数据","不读","12-07 起每天 6 个新闻窗口提供；此前新闻分为 0，等同纯数据打分"],
    ["是否下单","是，账户按它买入","否，收盘后补算，只用来对照"]], ""));
  return node;
}
function validationChart(data) {
  const {section,heading} = panoramaSection("收益对比：旧规则 vs 新规则","按交易日累计 T+1 收盘涨跌（每天取当日各轮候选的平均值）");
  const controls = elt("div",undefined,"toolbar panorama-slots"); controls.setAttribute("role","group");
  for (const [key,label] of [["top","队列第 1"],["queued","全部入队"]]) {
    const control = button(label,()=>{ validationUI.series = key; section.replaceWith(validationChart(data)); });
    control.setAttribute("aria-pressed",String(validationUI.series===key)); controls.append(control);
  }
  heading.append(controls);
  const field = validationUI.series === "top" ? "top_mean" : "queued_mean";
  const days = [...new Set(["AI","RULE"].flatMap(e => data.engines[e].daily.map(d=>d.trade_date)))].sort();
  const series = ["AI","RULE"].map(engine => {
    const byDay = Object.fromEntries(data.engines[engine].daily.map(d=>[d.trade_date,d]));
    let total = 0, seen = false;
    return {engine, points: days.map(day => {
      const value = byDay[day]?.[field];
      if (value != null) { total += Number(value); seen = true; }
      return seen ? {day, total, daily: value} : null;
    })};
  });
  if (!days.length) { section.append(empty("所选区间还没有带 T+1 行情的候选")); return section; }
  const width = 720, height = 240, pad = {l:52, r:16, t:14, b:30};
  const values = series.flatMap(s => s.points.filter(Boolean).map(p=>p.total)).concat([0]);
  let lo = Math.min(...values), hi = Math.max(...values);
  if (hi - lo < 0.01) { hi += 0.005; lo -= 0.005; }
  const x = i => pad.l + (days.length === 1 ? (width-pad.l-pad.r)/2 : i*(width-pad.l-pad.r)/(days.length-1));
  const y = v => pad.t + (hi - v)/(hi - lo)*(height-pad.t-pad.b);
  const svg = panoramaSvg("svg",{viewBox:"0 0 "+width+" "+height,role:"img",class:"validation-chart",
    "aria-label":"旧规则与新规则累计 T+1 收盘涨跌"});
  for (const tick of (lo < 0 && hi > 0 ? [lo, 0, hi] : [lo, (lo+hi)/2, hi])) {
    svg.append(panoramaSvg("line",{x1:pad.l,x2:width-pad.r,y1:y(tick),y2:y(tick),class:"validation-grid"}));
    const label = panoramaSvg("text",{x:pad.l-6,y:y(tick)+4,"text-anchor":"end",class:"validation-axis"}); label.textContent = signedPct(tick); svg.append(label);
  }
  svg.append(panoramaSvg("line",{x1:pad.l,x2:width-pad.r,y1:y(0),y2:y(0),class:"validation-zero"}));
  const every = Math.max(1, Math.ceil(days.length/8));
  days.forEach((day,i) => { if (i % every === 0 || i === days.length-1) {
    const label = panoramaSvg("text",{x:x(i),y:height-8,"text-anchor":"middle",class:"validation-axis"}); label.textContent = day.slice(5); svg.append(label);
  }});
  for (const s of series) {
    const pts = s.points.map((p,i)=>p?[x(i),y(p.total)]:null).filter(Boolean);
    if (pts.length > 1) svg.append(panoramaSvg("polyline",{points:pts.map(p=>p.join(",")).join(" "),class:"validation-line validation-"+s.engine}));
    s.points.forEach((p,i) => { if (!p) return;
      const dot = panoramaSvg("circle",{cx:x(i),cy:y(p.total),r:3.5,class:"validation-dot validation-"+s.engine});
      const tip = panoramaSvg("title"); tip.textContent = ENGINE_NAMES[s.engine]+" "+p.day+"：当日 "+signedPct(p.daily)+"，累计 "+signedPct(p.total);
      dot.append(tip); svg.append(dot);
    });
  }
  const legend = elt("div",undefined,"validation-legend");
  for (const s of series) {
    const last = s.points.filter(Boolean).at(-1);
    const item = elt("span",undefined,"validation-legend-item");
    item.append(elt("i",undefined,"validation-swatch validation-"+s.engine), elt("span",ENGINE_NAMES[s.engine]),
      elt("b",last ? signedPct(last.total) : "—","numeric "+toneOf(last?.total)));
    legend.append(item);
  }
  const figure = elt("figure",undefined,"validation-figure"); figure.append(legend, svg);
  section.append(figure, elt("p","累计值为每日平均 T+1 收盘涨跌之和，只用来比较两种排序的相对表现，不代表账户收益。","panorama-note"));
  return section;
}
function engineTable(data) {
  const node = card("按队列位置对比：旧规则 vs 新规则");
  const ai = data.engines.AI.by_queue, rule = data.engines.RULE.by_queue;
  node.append(table(["队列位置","旧规则 已判定","旧规则 先止盈","旧规则 T+1 均值","新规则 已判定","新规则 先止盈","新规则 T+1 均值"],
    ["Q1","Q2","Q3","Q4+"].map(key => [VALIDATION_GROUPS[key], ai[key]?.decided ?? 0, pct(ai[key]?.target_first,100),
      signedPct(ai[key]?.mean_t1_close), rule[key]?.decided ?? 0, pct(rule[key]?.target_first,100), signedPct(rule[key]?.mean_t1_close)]),
    "所选区间暂无候选记录"));
  return node;
}
function newsCompareTable(news) {
  const node = card("新闻热度是否有用：旧规则买入队列按板块新闻热度分组");
  if (!news) { node.append(elt("p","新闻接口暂不可用。","muted")); return node; }
  node.append(elt("p","这里只看现行下单的旧规则队列：按买入时该板块的新闻热度分组，比较后续结果。热度高的组明显更好，说明新规则里的新闻分有效。12-07 之前没有新闻数据，全部落在最后一组。","muted"));
  node.append(table(VALIDATION_COLUMNS, Object.keys(NEWS_GROUPS).filter(key => news.compare_queued[key]).map(key =>
    validationRow(NEWS_GROUPS[key], news.compare_queued[key])), "暂无"));
  return node;
}
// Full restriction impact view: whether each trading gate avoided a loss or gave up a profit.
const RESTRICTION_EVENT_LIMIT = 50;
function restrictionVerdictPill(rule, triggers, decided, verdict) {
  if (!triggers) return pill("区间未触发", "muted");
  if (!decided) return pill("待行情验证", "muted");
  if (verdict === "AVOIDED_RISK") return pill(rule.mechanism === "EXIT_HOLD" ? "净保住利润" : "净规避风险", "ok");
  if (verdict === "MISSED_PROFIT") return pill(rule.mechanism === "EXIT_HOLD" ? "净扩大回撤" : "净丢失利润", "warn");
  return pill("影响持平", "info");
}
function restrictionEventPill(mechanism, verdict) {
  if (verdict === "AVOIDED_RISK") return pill(mechanism === "EXIT_HOLD" ? "保住利润" : "规避风险", "ok");
  if (verdict === "MISSED_PROFIT") return pill(mechanism === "EXIT_HOLD" ? "扩大回撤" : "丢失利润", "warn");
  if (verdict === "NEUTRAL") return pill("影响持平", "info");
  return pill("待行情", "muted");
}
function restrictionRegimeLabel(regime) {
  return regimes[regime]?.[0] || regime || "—";
}
async function exportRestrictionImpacts(cached) {
  const data = cached?.events ? cached : await api(apiRoot+"/restriction-impacts"+validationQuery());
  const ruleNames = Object.fromEntries((data.rules || []).map(r => [r.rule_id, r.name]));
  const catNames = Object.fromEntries((data.categories || []).map(c => [c.id, c.label]));
  const names = Object.fromEntries((state.view?.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  const sector = sid => sid ? (names[sid] || String(sid).replace("kaipanla:","")) : "";
  const suffix = data.range.start+"_"+data.range.end+".csv";
  const verdictName = e => e.verdict === "AVOIDED_RISK" ? (e.mechanism === "EXIT_HOLD" ? "保住利润" : "规避风险")
    : e.verdict === "MISSED_PROFIT" ? (e.mechanism === "EXIT_HOLD" ? "扩大回撤" : "丢失利润")
    : e.verdict === "NEUTRAL" ? "影响持平" : "待行情";
  csvDownload("限制规则影响_"+suffix, [
    ["交易日",r=>r.trade_date],["时间",r=>String(r.at).replace("T"," ").replace("+08:00","")],["轮次",r=>r.slot || ""],
    ["分类",r=>catNames[r.category] || r.category],["规则ID",r=>r.rule_id],["限制规则",r=>ruleNames[r.rule_id] || r.rule_id],
    ["ETF",r=>r.etf],["名称",r=>r.name || ""],["板块",r=>sector(r.sector_id)],
    ["大盘档位",r=>restrictionRegimeLabel(r.regime)],["拦截环节",r=>r.stage],["原因码",r=>r.reason],["触发详情",r=>r.detail],
    ["参考价",r=>r.ref_price],["对比价",r=>r.compare_price],["T+1 涨跌",r=>r.t1_return],["评估期涨跌",r=>r.eval_return],
    ["触线结果",r=>TOUCH_LABELS[r.touch_first] || r.touch_first || ""],["基准金额（元）",r=>r.budget_or_amount_cny],
    ["规则净贡献（元）",r=>r.rule_impact_cny],["门限版本",r=>r.parameters_version != null ? "v"+r.parameters_version : ""],
    ["ATR来源",r=>r.atr_source || ""],["生效ATR",r=>r.effective_atr || ""],
    ["当笔止损线",r=>r.threshold_lines?.stop || ""],["当笔保本线",r=>r.threshold_lines?.arm || ""],
    ["当笔目标线",r=>r.threshold_lines?.target || ""],["当笔回撤线",r=>r.threshold_lines?.drawdown || ""],
    ["最大天数",r=>r.threshold_lines?.max_days ?? ""],
    ["同日首次计入",r=>r.dedup_primary ? "是" : "否"],["单笔结论",verdictName]],
    data.events || []);
}
function thresholdBasisPanel(thresholds) {
  if (!thresholds || !thresholds.regimes) return null;
  const wrap = elt("div",undefined,"validation-thresholds-basis");
  const verLabel = "门限 v"+(thresholds.active_version ?? 0);
  const revLabel = thresholds.strategy_revision_id ? " · 策略 "+thresholds.strategy_revision_id : "";
  const used = thresholds.versions_used || [];
  const multiNote = used.length > 1 ? "（区间涉及门限 "+used.map(v => "v"+v).join(" / ")+"，各笔按当时生效版本计算）" : "";
  wrap.append(elt("p","当前交易底座 · "+verLabel+revLabel+multiNote,"muted validation-note"));
  const fmtRange = (arr, sign="") => arr ? (sign+(Number(arr[1])*100).toFixed(2)+"%–"+(Number(arr[2])*100).toFixed(2)+"%（"+arr[0]+"×ATR）") : "—";
  const order = ["BEAR_DEFENSE", "RANGE_ROTATION", "BULL_OFFENSE"];
  wrap.append(table(
    ["大盘档位","硬止损","保本触发","目标减半","峰值回撤","滞涨退出","最大持有"],
    order.filter(k => thresholds.regimes[k]).map(k => {
      const r = thresholds.regimes[k];
      return [
        restrictionRegimeLabel(k),
        fmtRange(r.stop, "−"),
        fmtRange(r.arm, "+"),
        fmtRange(r.target, "+"),
        fmtRange(r.drawdown, "−"),
        r.stagnant_days+" 日 <+"+(Number(r.stagnant_return)*100).toFixed(1)+"%",
        r.max_days+" 日",
      ];
    }),
    "暂无门限配置"
  ));
  return wrap;
}
function restrictionImpactsCard(impacts) {
  const node = card("交易限制规则影响：规避风险 vs 丢失利润");
  if (!impacts) { node.append(elt("p","限制规则影响接口暂不可用。","muted")); return node; }
  node.append(elt("p","覆盖盘中红灯、大盘档位容量、趋势与禁追高、选基准入与去重、盘口撤单、卖出确认及实盘跟单五大类限制。入场拦截取决策时刻的最新报价，按事件当时生效的三档止盈止损门限版本与标的 20 日 ATR（缺失按策略修订备用值/档位下限）在 T+1 起的最大持有期内模拟（含止损、保本、目标减半、峰值回撤、滞涨退出及账户佣金与滑点）；同日稍后账户已买入同一标的时只计延迟入场的价差；涨停无卖盘和停牌、陈旧盘口记为不可成交（0 元），同日同时触及止盈止损线无法判先后，记为持平（0 元）。档位持仓与仓位上限按 5 只 / 90% 本金封顶维护只读影子槽位池，仅将受档位压降留空的可用额度计入限仓净贡献，超出封顶容量的候选对比同期在持组合收益（满额换仓对照，不重复累加本金）。红灯提前卖出优先对比同一周期随后按基础线卖出的价格，没有后续基础线成交时对比 T+1 收盘价；转弱延迟卖出对比周期后续实际出场价。次数、均值与净贡献统一按同日同标的首次触发去重统计（正值表示少亏或保住利润，负值表示少赚或扩大回撤）。","muted"));
  const basisPanel = thresholdBasisPanel(impacts.thresholds);
  if (basisPanel) node.append(basisPanel);
  const t = impacts.totals || {};
  const strip = elt("div",undefined,"turnover-metrics validation-metrics");
  const posRate = t.decided ? pct(t.positive_count / t.decided, 100) : "—";
  for (const [label, value, detail, tone] of [
    ["启用限制规则", (t.active_rules ?? 0)+" / "+(t.catalog_rules ?? 0)+" 项触发",
     "区间共触发 "+(t.triggers ?? 0)+" 次 · 去重决策 "+(t.unique_triggers ?? t.triggers ?? 0)+" 次（已判定 "+(t.decided ?? 0)+" 次）", ""],
    ["正向生效（规避风险 / 保利）", (t.positive_count ?? 0)+" 次", "占已判定 "+posRate, ""],
    ["负向代价（丢失利润 / 回撤）", (t.negative_count ?? 0)+" 次",
     "中性/双触 "+(t.neutral_count ?? 0)+" · 待行情 "+(t.pending_count ?? 0), ""],
    ["去重估算净贡献（元）", fmtSignedDecimal(t.total_net_impact_cny),
     t.early_exit_net_impact_cny != null
       ? "入场 "+fmtSignedDecimal(t.entry_net_impact_cny)+" · 红灯早卖 "+fmtSignedDecimal(t.early_exit_net_impact_cny)+" · 转弱缓卖 "+fmtSignedDecimal(t.exit_hold_net_impact_cny)+" · 实盘未跟 "+fmtSignedDecimal(t.live_net_impact_cny)
       : "入场 "+fmtSignedDecimal(t.entry_net_impact_cny)+" · 卖出 "+fmtSignedDecimal(t.exit_net_impact_cny)+" · 实盘 "+fmtSignedDecimal(t.live_net_impact_cny),
     toneOf(t.total_net_impact_cny)]]) {
    const item = elt("div",undefined,"turnover-metric");
    item.append(elt("span",label,"muted"),elt("strong",value,"numeric "+tone),elt("small",detail,"muted"));
    strip.append(item);
  }
  const bodyWrap = elt("div");
  const ruleMap = Object.fromEntries((impacts.rules || []).map(r => [r.rule_id, r]));
  const sectorNames = Object.fromEntries((state.view?.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  const sectorText = sid => sid ? (sectorNames[sid] || String(sid).replace("kaipanla:","")) : "";
  const signed = (value, text) => elt("span",text,"numeric "+toneOf(value));
  const paint = () => {
    const catSection = elt("div",undefined,"restriction-cat-section");
    catSection.append(elt("p","各风控机制独立收益（点击卡片筛选，再次点击恢复全部）","muted restriction-cat-title"));
    const catGrid = elt("div",undefined,"restriction-cat-grid");
    for (const cat of (impacts.categories || [])) {
      const catRulesAll = (impacts.rules || []).filter(r => r.category === cat.id);
      const catRulesNonDiag = catRulesAll.filter(r => !r.diagnostic);
      const catNet = cat.net_impact_cny != null
        ? cat.net_impact_cny
        : catRulesNonDiag.reduce((s, r) => s + Number(r.net_impact_cny || 0), 0).toFixed(2);
      const activeRules = cat.active_rules ?? catRulesAll.filter(r => r.triggers > 0).length;
      const catalogRules = cat.catalog_rules ?? catRulesAll.length;
      const pos = cat.positive_count ?? catRulesNonDiag.reduce((s, r) => s + (r.positive_count || 0), 0);
      const neg = cat.negative_count ?? catRulesNonDiag.reduce((s, r) => s + (r.negative_count || 0), 0);
      const decided = cat.decided ?? catRulesNonDiag.reduce((s, r) => s + (r.decided || 0), 0);
      const triggers = cat.triggers ?? catRulesNonDiag.reduce((s, r) => s + (r.triggers || 0), 0);
      const verdict = cat.verdict !== undefined
        ? cat.verdict
        : (decided ? (Number(catNet) > 0 ? "AVOIDED_RISK" : Number(catNet) < 0 ? "MISSED_PROFIT" : "NEUTRAL") : null);
      const allHold = catRulesNonDiag.length > 0 && catRulesNonDiag.every(r => r.mechanism === "EXIT_HOLD");
      const verdictNode = restrictionVerdictPill({mechanism: allHold ? "EXIT_HOLD" : "ENTRY_BLOCK"}, triggers, decided, verdict);
      const cardEl = elt("div",undefined,"restriction-cat-card"+(validationUI.restrictionCat === cat.id ? " restriction-cat-active" : ""));
      cardEl.setAttribute("role","button");
      cardEl.setAttribute("tabindex","0");
      cardEl.setAttribute("aria-pressed", String(validationUI.restrictionCat === cat.id));
      const toggleCat = () => {
        validationUI.restrictionCat = validationUI.restrictionCat === cat.id ? "ALL" : cat.id;
        validationUI.restrictionRule = "";
        validationUI.showAllEvents = false;
        paint();
      };
      cardEl.addEventListener("click", toggleCat);
      cardEl.addEventListener("keydown", ev => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggleCat(); }
      });
      const head = elt("div",undefined,"restriction-cat-head");
      head.append(elt("strong", cat.label), verdictNode);
      const val = elt("strong", fmtSignedDecimal(catNet)+" 元", "restriction-cat-value numeric "+toneOf(catNet));
      const meta = elt("small",
        activeRules+"/"+catalogRules+" 项触发 · 正 "+pos+" / 负 "+neg+(decided ? "（"+pct(pos / decided, 100)+"）" : ""),
        "muted");
      const triggered = catRulesNonDiag
        .filter(r => r.triggers > 0)
        .sort((a, b) => Math.abs(Number(b.net_impact_cny || 0)) - Math.abs(Number(a.net_impact_cny || 0)));
      let subText = triggered.length
        ? triggered.map(r => r.name+" "+fmtSignedDecimal(r.net_impact_cny)).join(" · ")
        : "区间未触发";
      if (cat.attributed_net_impact_cny != null && cat.attributed_net_impact_cny !== cat.net_impact_cny) {
        subText += "（跨类去重计入总账 "+fmtSignedDecimal(cat.attributed_net_impact_cny)+"）";
      }
      const sub = elt("small", subText, "muted restriction-cat-rules");
      cardEl.append(head, val, meta, sub);
      catGrid.append(cardEl);
    }
    catSection.append(catGrid);

    const bar = elt("div",undefined,"filter-bar");
    const tabs = elt("div",undefined,"tabs compact-tabs");
    tabs.setAttribute("role","group");
    for (const [id, label] of [["ALL","全部"], ...(impacts.categories || []).map(c => [c.id, c.label])]) {
      const btn = button(label, () => {
        validationUI.restrictionCat = id;
        validationUI.restrictionRule = "";
        validationUI.showAllEvents = false;
        paint();
      });
      btn.setAttribute("aria-pressed", String(validationUI.restrictionCat === id));
      tabs.append(btn);
    }
    const right = elt("div",undefined,"filter-controls");
    right.append(button(validationUI.showZeroRules ? "隐藏未触发规则" : "显示全部 "+(t.catalog_rules ?? 21)+" 项规则", () => {
      validationUI.showZeroRules = !validationUI.showZeroRules;
      paint();
    }));
    if (validationUI.restrictionRule) {
      right.append(button("查看全部明细", () => {
        validationUI.restrictionRule = "";
        validationUI.showAllEvents = false;
        paint();
      }));
    }
    bar.append(tabs, right);

    const visibleRules = (impacts.rules || []).filter(r =>
      (validationUI.restrictionCat === "ALL" || r.category === validationUI.restrictionCat)
      && (validationUI.showZeroRules || r.triggers > 0));
    const ruleRows = visibleRules.map(r => {
      const selected = validationUI.restrictionRule === r.rule_id;
      const ratioText = r.decided ? " · 正向 "+pct(r.positive_rate, 100) : "";
      const countText = r.mechanism === "EXIT_HOLD"
        ? "保利 "+r.positive_count+" / 回撤 "+r.negative_count
        : "避险 "+r.positive_count+" / 少赚 "+r.negative_count;
      const netNode = r.diagnostic
        ? cellStack(fmtSignedDecimal(r.net_impact_cny), "不重复计入合计", {mainTone: toneOf(r.net_impact_cny)})
        : signed(r.net_impact_cny, fmtSignedDecimal(r.net_impact_cny));
      const detailCell = r.triggers > 0
        ? button(selected ? "收起" : "查看 ("+r.triggers+")", () => {
            validationUI.restrictionRule = selected ? "" : r.rule_id;
            validationUI.showAllEvents = false;
            paint();
          })
        : "—";
      return [
        cellStack(elt("strong", r.name), r.condition),
        r.category_label,
        r.triggers ? r.triggers+" 次（"+r.unique_targets+"）" : "0 次",
        cellStack(countText, (r.decided ? "已判定 "+r.decided+" 次"+ratioText : "待行情 "+r.pending_count+" 次")
          + (r.neutral_count ? " · 持平 "+r.neutral_count : "")),
        signed(r.mean_t1_return, signedPct(r.mean_t1_return)),
        signed(r.mean_eval_return, signedPct(r.mean_eval_return)),
        netNode,
        restrictionVerdictPill(r, r.triggers, r.decided, r.verdict),
        detailCell,
      ];
    });
    const ruleTable = table(
      ["限制规则与触发条件","分类","触发（去重）","正向 vs 负向","T+1 均值","评估期均值","去重净贡献（元）","评估结论","明细"],
      ruleRows,
      "当前筛选条件下没有限制规则",
      (row, index) => {
        if (visibleRules[index]?.rule_id === validationUI.restrictionRule) row.classList.add("restriction-active-row");
      }
    );

    const activeRule = validationUI.restrictionRule ? ruleMap[validationUI.restrictionRule] : null;
    const filteredEvents = (impacts.events || []).filter(e =>
      activeRule ? e.rule_id === activeRule.rule_id
        : (validationUI.restrictionCat === "ALL" || e.category === validationUI.restrictionCat));
    const shownEvents = validationUI.showAllEvents ? filteredEvents : filteredEvents.slice(0, RESTRICTION_EVENT_LIMIT);
    const detailHeading = elt("div",undefined,"card-head-row restriction-detail-head");
    detailHeading.append(
      elt("h3", activeRule
        ? "逐笔明细 · "+activeRule.name+"（"+filteredEvents.length+" 条）"
        : "逐笔限制触发与事后表现明细（"+filteredEvents.length+" 条）")
    );
    if (filteredEvents.length > RESTRICTION_EVENT_LIMIT) {
      detailHeading.append(button(
        validationUI.showAllEvents ? "收起到前 "+RESTRICTION_EVENT_LIMIT+" 条" : "展开全部 "+filteredEvents.length+" 条",
        () => { validationUI.showAllEvents = !validationUI.showAllEvents; paint(); }
      ));
    }
    const eventRows = shownEvents.map(e => {
      const rule = ruleMap[e.rule_id];
      const baseEvalSub = TOUCH_LABELS[e.touch_first] || (e.compare_price != null ? "对比价 "+decimalText(e.compare_price,3) : null);
      const tl = e.threshold_lines;
      const lineSub = tl ? "止损−"+(Number(tl.stop)*100).toFixed(2)+"%/目标+"+(Number(tl.target)*100).toFixed(2)+"%/"+tl.max_days+"日" : null;
      const evalSub = [baseEvalSub, lineSub].filter(Boolean).join(" · ") || null;
      const stageSub = e.parameters_version != null ? e.stage+" · 门限v"+e.parameters_version : e.stage;
      const dedupNote = e.touch_first === "CAPACITY_FULL" ? "满额换仓·未累加" : "同日重复·未累加";
      const impactNode = e.dedup_primary === false
        ? cellStack(fmtSignedDecimal(e.rule_impact_cny), dedupNote, {mainTone: toneOf(e.rule_impact_cny)})
        : cellStack(fmtSignedDecimal(e.rule_impact_cny), e.budget_or_amount_cny != null ? "基准 "+decimalText(e.budget_or_amount_cny)+" 元" : null, {mainTone: toneOf(e.rule_impact_cny)});
      return [
        cellStack(String(e.at).slice(5,16).replace("T"," "), e.slot ? e.slot+" 轮" : e.trade_date),
        cellStack(elt("strong", rule?.name || e.rule_id), e.reason),
        cellStack(e.etf+(e.name ? " "+e.name : ""), sectorText(e.sector_id)),
        cellStack(restrictionRegimeLabel(e.regime), stageSub),
        e.detail,
        decimalText(e.ref_price, 3),
        signed(e.t1_return, signedPct(e.t1_return)),
        cellStack(signed(e.eval_return, signedPct(e.eval_return)), evalSub),
        impactNode,
        restrictionEventPill(e.mechanism, e.verdict),
      ];
    });
    const detailTable = table(
      ["时间 / 轮次","限制规则","ETF / 板块","档位 / 环节","触发详情","参考价","T+1 涨跌","评估涨跌 / 触线","单笔影响（元）","单笔结论"],
      eventRows,
      "当前筛选条件下暂无触发记录"
    );
    const scopeNote = elt("p","前置板块保留（strength-retention-v1，每轮最多保留 30 个方向）与深度研判名单（最多 10 个板块）属于板块级研究范围筛选，上表覆盖全部落到具体 ETF 或持仓周期的 21 项交易限制。","muted validation-note");
    bodyWrap.replaceChildren(catSection, bar, ruleTable, detailHeading, detailTable, scopeNote);
  };
  paint();
  node.append(strip, bodyWrap);
  return node;
}
async function renderValidation() {
  const suffix = validationQuery();
  const [data, news, impacts] = await Promise.all([api(apiRoot+"/candidate-validation"+suffix),
    api(apiRoot+"/news-windows"+suffix).catch(() => null),
    api(apiRoot+"/restriction-impacts"+suffix).catch(() => null)]);
  if (!state.token || state.page!=="validation") return;
  const start = input("date","start",false), end = input("date","end",false);
  start.value = data.range.start; end.value = data.range.end;
  const controls = elt("div",undefined,"actions validation-controls");
  controls.append(start, end, button("查询", async () => {
    validationUI.start = start.value; validationUI.end = end.value; await renderValidation();
  }, "primary"), button("导出候选明细", () => exportValidation("candidates")),
    button("导出轮次对照", () => exportValidation("rounds")),
    button("导出限制影响", () => exportRestrictionImpacts(impacts)));
  const rule = data.label;
  const note = elt("p","以报告发布时的 ETF 报价为参考价，T+1 起看 "+rule.sessions+" 个交易日：先触达 +"+pct(rule.target,100)+
    " 记止盈，先触达 "+pct(rule.stop,100)+" 记止损。新规则在收盘后用旧规则当轮的同一份冻结数据补算，不参与买卖。标签版本 "+
    data.label_version+"，规则版本 "+(data.rule_params?.version || "")+"。","muted validation-note");
  $("screen").replaceChildren(title("研判对比","旧规则（AI 研判，现行下单）与新规则（规则打分 + 新闻，影子）的收益对比",controls),
    validationMetrics(data), ruleDefinitions(), validationChart(data), engineTable(data), newsCompareTable(news), note,
    restrictionImpactsCard(impacts));
}

// News plan P2: news window operations, shown on the runtime status page.
const NEWS_STATES = {QUEUED:"排队", COLLECTING:"采集中", READY:"待打分", PUBLISHED:"已发布", FAILED:"失败"};
const NEWS_SCORING = {MODEL:"模型打分", PROGRAM_ONLY:"未打分（程序发布）", EMPTY:"无新条目"};
function newsOpsCards(news, sector) {
  if (!news) { const down = card("新闻窗口"); down.append(elt("p","新闻接口暂不可用。","muted")); return [down]; }
  const usage = news.mx_usage;
  const windows = card("新闻窗口 "+(news.day || "—"));
  windows.append(elt("p","妙想（系统自用）："+(usage ? usage.requests+" 次请求，成功 "+usage.ok+"，失败 "+usage.failures+
    (usage.disabled_reason ? "，已停用（"+usage.disabled_reason+"）" : "") : "0 次")+"；每日上限 "+news.mx_daily_cap+" 次。","muted"),
    table(["窗口","状态","打分","抓取","入选","已打分","未打分","驳回","能对应板块","096 页数","最新一条距抓取","妙想","异常"],
      news.windows.map(w => [w.window, NEWS_STATES[w.state] || w.state, NEWS_SCORING[w.scoring] || w.scoring || "—",
        w.fetched ?? "—", w.kept ?? "—", w.scored ?? "—", w.unscored ?? "—", w.rejected ?? "—",
        w.mapped_ratio == null ? "—" : pct(w.mapped_ratio,100), w.pages ?? "—",
        w.newest_age_seconds == null ? "—" : Math.round(w.newest_age_seconds/60)+" 分钟",
        w.mx ? w.mx.ok+"/"+w.mx.calls+(w.mx.skipped ? "（"+w.mx.skipped+"）" : "") : "—",
        [w.error, ...(w.errors || []), w.source_down ? "NEWS_SOURCE_DOWN" : ""].filter(Boolean).join("、") || "—"]),
      "当日还没有新闻窗口"));
  const timely = card("新闻时效（近 30 天）");
  const lead = news.timeliness?.lead || {}, n0 = news.timeliness?.n0 || {};
  timely.append(table(["指标","结果","说明"], [
    ["新闻领先价格", lead.ratio == null ? "—" : pct(lead.ratio,100),
     "领先 "+(lead.NEWS_LED ?? 0)+"，价格先动 "+(lead.PRICE_FIRST ?? 0)+"，未跟涨 "+(lead.NO_FOLLOW ?? 0)+"，无行情 "+(lead.UNOBSERVED ?? 0)+"；低于 30% 时新闻分权重降到 0.10"],
    ["盘前批热度前 10 板块", n0.mean_percentile == null ? "—" : pct(n0.mean_percentile,100),
     "当日最后一轮涨幅分位；"+(n0.days ?? 0)+" 天 "+(n0.samples ?? 0)+" 个，收涨占比 "+(n0.up_share == null ? "—" : pct(n0.up_share,100))],
    ["新闻发现的板块", (news.news_led?.with_candidates ?? 0)+" / "+(news.news_led?.rounds ?? 0)+" 轮", "默认只记录，不加入研判"]], "暂无"));
  const heat = card("板块新闻热度"+(news.heat_window ? "（"+news.heat_window+"）" : ""));
  heat.append(table(["排名","板块","正向热度","负向热度","较上一窗口","条目","主要新闻"],
    news.heat.slice(0,15).map(h => [h.heat_rank ?? "—", h.name || sector(h.sector_id), h.heat_pos, h.heat_neg, h.heat_change ?? "—",
      h.items, (h.refs || []).slice(0,2).map(r => r.p+r.s+" "+r.title).join("；")]), "暂无"));
  return [windows, timely, heat];
}

const marketStream = {socket:null, timer:null, updateTimer:null, cursor:"0-0", retry:2000, generation:0};
function stopMarketStream() {
  marketStream.generation++;
  clearTimeout(marketStream.timer);
  clearTimeout(marketStream.updateTimer);
  marketStream.socket?.close();
  Object.assign(marketStream,{socket:null,timer:null,updateTimer:null,cursor:"0-0",retry:2000});
}
function refreshFromStream() {
  if (marketStream.updateTimer) return;
  marketStream.updateTimer = setTimeout(()=>{
    marketStream.updateTimer = null;
    const page = state.page;
    if(page==="sector-etf"){
      action(()=>sectorEtfUI.reload?.());
      return;
    }
    if(page==="hot-sectors"){
      action(()=>hotUI.reload?.());
      return;
    }
    if (page==="market") {
      action(()=>panoramaUI.reload?.());
      return;
    }
    if (page==="overview") {
      action(async()=>{
        if (!await refresh() || state.page!==page) return;
        $("freshness").textContent += " · 可刷新查看";
      });
    }
  },750);
}
async function connectMarketStream(generation = marketStream.generation) {
  const token = state.token;
  if (!token || generation!==marketStream.generation) return;
  const retry = () => {
    if (!state.token || generation!==marketStream.generation) return;
    clearTimeout(marketStream.timer);
    marketStream.timer = setTimeout(()=>connectMarketStream(generation),marketStream.retry);
    marketStream.retry = Math.min(30000,marketStream.retry*2);
  };
  try {
    const result = await api("/api/v2/market/ws-ticket","POST");
    if (token!==state.token || generation!==marketStream.generation) return;
    const url = new URL("/api/v2/market/ws",location.href);
    url.protocol = location.protocol==="https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    marketStream.socket = socket;
    socket.addEventListener("open",()=>{
      if (generation!==marketStream.generation) return;
      socket.send(JSON.stringify({ticket:result.ticket,after_cursor:marketStream.cursor,topics:["market","report"]}));
    });
    socket.addEventListener("message",event=>{
      if (generation!==marketStream.generation) return;
      let value;
      try { value=JSON.parse(event.data); } catch { return; }
      if (!["snapshot","heartbeat","update"].includes(value?.type)) return;
      marketStream.retry=2000;
      const prevCursor = marketStream.cursor;
      if (typeof value.cursor==="string") marketStream.cursor=value.cursor;
      const shouldRefresh = value.type==="update"
        || (value.type==="snapshot" && (Boolean(value.reset) || (prevCursor!=="0-0" && value.cursor!==prevCursor)));
      if (shouldRefresh) refreshFromStream();
    });
    socket.addEventListener("close",()=>{
      if (marketStream.socket!==socket) return;
      marketStream.socket=null;
      retry();
    });
  } catch { retry(); }
}

$("login-form").addEventListener("submit",async e=>{
  e.preventDefault();
  const form=e.currentTarget, submit=form.querySelector("button");
  state.token=form.elements.token.value.trim();
  submit.disabled=true;
  $("login-status").textContent="正在验证…";
  try {
    if(!await refresh())return;
    form.reset(); $("login").hidden=true; $("workspace").hidden=false; $("logout").hidden=false;
    await navigate("overview", {reuseView: true});
    connectMarketStream();
  } catch(error) {
    state.token=""; $("login-status").textContent=error.message;
  } finally { submit.disabled=false; }
});
$("logout").addEventListener("click",logout);
document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>action(()=>navigate(b.dataset.page))));
