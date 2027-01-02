"use strict";

const apiRoot = "/api/v2/workspace";
const OVERVIEW_REUSE_MS = 15000;
const state = {token: "", page: "overview", view: null, viewFetchedAt: 0, draft: null, editor: null, parent: null, mode: "auto", timer: null, compareDraftIds: [], autoPeriod: "recent"};
const tradesUI = {tab: "positions", fillQ: "", fillSource: "ALL", fillFee: "UNCONFIRMED", fillPage: 1, fillPageSize: 20, syncState: null, closedPeriod: "all"};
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
const time = x => x ? String(x).replace("T"," ").replace(/\.\d+/,"").replace("+08:00","") : "—";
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
// 轻量统一格式化：千分位、去微秒、日期归一。样板页与新代码优先复用，避免各处自造格式。
const fmt = {
  num(x, digits = 2){
    if (x === null || x === undefined || x === "" || !Number.isFinite(Number(x))) return "—";
    return Number(x).toLocaleString("zh-CN",{minimumFractionDigits:digits,maximumFractionDigits:digits});
  },
  int(x){
    if (x === null || x === undefined || x === "" || !Number.isFinite(Number(x))) return "—";
    return Math.round(Number(x)).toLocaleString("zh-CN");
  },
  date(x){ return x ? String(x).slice(0,10) : "—"; },
  time,
};
// 长报告/哈希标识截断展示，完整值留在 title，可一键复制。
function shortId(value){
  const s = String(value ?? "");
  return s.length <= 14 ? s : s.slice(0,8) + "…" + s.slice(-4);
}
function idNode(value){
  const s = String(value ?? "");
  if (!s) return elt("span","—","muted");
  const wrap = elt("span",undefined,"id-chip");
  const label = elt("span",shortId(s),"numeric id-text");
  label.title = s;
  wrap.append(label);
  if (s.length > 14){
    const copy = elt("button","复制","id-copy");
    copy.type = "button";
    copy.title = "复制完整标识";
    copy.addEventListener("click",()=>action(async()=>{
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(s);
      note("已复制完整标识");
    }));
    wrap.append(copy);
  }
  return wrap;
}
// 状态用颜色 + 短词：就绪/待核验/异常/中性各自成色，不与灰字口径混排。
function statusDot(word, tone = "off") {
  const node = elt("span", undefined, "state state-" + tone);
  node.append(elt("i"), elt("span", word));
  return node;
}
function pill(text, tone = "muted") {
  return elt("span", text, "pill pill-" + tone);
}
// 折叠的「口径与技术字段」：方法学、版本号、长标识统一下沉到这里，卡片内不放长段。
function techFold(summaryText = "口径与技术字段", testid) {
  const fold = elt("details", undefined, "tech-fold");
  if (testid) fold.dataset.testid = testid;
  const body = elt("div", undefined, "fold-body");
  fold.append(elt("summary", summaryText), body);
  return {fold, body};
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
function note(text="", bad=false, retry) {
  const box=$("message"); box.textContent=text;
  if (text && bad && retry) box.append(button("重试",()=>action(retry),"retry-btn"));
  box.hidden=!text; box.classList.toggle("error",bad);
}
async function action(fn) {
  try { await fn(); } catch (error) { note(error.message || "请求失败",true,fn); }
}
// 路由切换时取消过期请求；浏览器有 AbortController 时启用，测试桩缺失时自动降级。
const AbortCtor = typeof AbortController === "function" ? AbortController : null;
let requestController = AbortCtor ? new AbortCtor() : null;
function resetRequests(){
  requestController?.abort();
  requestController = AbortCtor ? new AbortCtor() : null;
}
async function api(path, method="GET", body, responseType) {
  const headers = {Authorization:"Bearer "+state.token};
  if (body !== undefined) headers["Content-Type"]="application/json";
  const response=await fetch(path,{method,headers,body:body===undefined?undefined:JSON.stringify(body),cache:"no-store",signal:requestController?.signal});
  if(response.ok&&responseType==="blob")return response.blob();
  let data;
  try { data=await response.json(); }
  catch { throw new Error("服务返回了无法解析的响应，请稍后重试"); }
  if (!response.ok) {
    const errors={SNAPSHOT_CHANGED:"数据已更新，请刷新后重新导出",LOW_DISK_EXPORT_PAUSED:"磁盘空间不足，导出已暂停",
      INVALID_STOCK_PEN_QUERY:"请核对筛选条件，区间最多 400 天",AUTH_REQUIRED:"访问令牌无效",QUEUE_FULL:"回测队列已满",FILL_REQUEST_CONFLICT:"此请求编号对应另一笔成交",
      INVALID_STOCK_PARAMETERS:"请完整填写九组门限。各项须大于 0、低于 100%，二级启动须高于一级。",
      STALE_STOCK_PREVIEW:"版本或生效日期已变化，请重新预览",STALE_STOCK_VERSION:"待生效版本已变化，请刷新页面",
      TRADING_CALENDAR_EXHAUSTED:"缺少后续交易日历，暂时无法预约",INVALID_REASON:"请填写 1 至 300 字的调整原因",
      INVALID_REQUEST:"请核对字段、时间与数值格式",WORKSPACE_UNAVAILABLE:"调测数据库暂不可用",
      NO_LOCAL_HISTORY:"所选区间暂无已保存的可用报价",HISTORY_RANGE_TOO_LARGE:"请缩短查询区间",
      FILL_NOT_FOUND:"未找到对应的成交记录",
      SCREEN_BUSY:"形态筛选正在计算中，请稍候片刻再试",
      SCREEN_UNAVAILABLE:"形态筛选服务暂时繁忙，请稍候重试",
      DUAL_DRAIN_REQUIRED:"请先清退持仓与委托",DUAL_REQUIRES_P1_P2:"双账户需要同时开启 P1 和 P2",
      MODULE_SWITCH_IN_PROGRESS:"正在切换，请等待回执",DUAL_FRAME_IN_FLIGHT:"当前有在途采集，请稍后重试",
      CANCEL_SCHEDULE_FIRST:"请先撤销冲突预约",INVALID_EXPERIMENT:"批次名称限 1 至 40 位字母、数字、点、横线或下划线",
      MODULE_NOT_INITIALIZED:"等待 Worker 初始化配置",NO_CHANGE:"配置与当前一致",INFRA_UNAVAILABLE:"运行依赖未就绪",
      POLICY_READ_ONLY:"新预约已关闭，已生效策略继续执行",SIMULATIONS_DISABLED:"组合试算尚未开放",
      INVALID_STRATEGY_POLICY:"请检查仓位、席位、偏离倍数和涨幅范围",
      POLICY_CUTOFF:"当日预约已过 08:55 截点，请等待盘前应用",PREVIEW_EXPIRED:"版本或生效日已变化，请重新预览",
      SIMULATION_QUEUE_FULL:"已有三项试算，请稍后重试",STALE_POLICY_VERSION:"预约版本已变化，请刷新",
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
  window.RuleConfiguration?.reset();
  stopMarketStream();
  stopPoll();
  Object.assign(panoramaUI,{reload:null,token:"",data:null,slot:null});
  clearTimeout(sectorEtfUI.timer);
  Object.assign(sectorEtfUI,{request:sectorEtfUI.request+1,timer:null,reload:null,kind:"sectors",q:"",sort:"return_desc",page:1});
  clearTimeout(lrUI.timer);clearTimeout(hotUI.timer);
  Object.assign(lrUI,{request:lrUI.request+1,timer:null,family:"RIGHT",trade_date:"",q:"",page:1,structure_mode:"ALL",parameters:lrDefaults()});
  Object.assign(hotUI,{request:hotUI.request+1,timer:null,days:"5",limit:"10",q:"",selected:"",selectedDay:"",metric:"strength_raw",data:null,reload:null});
  Object.assign(state,{token:"",page:"overview",view:null,viewFetchedAt:0,draft:null,editor:null,parent:null,mode:"auto",compareDraftIds:[],autoPeriod:"recent"});
  resetOverviewUI();
  Object.assign(tradesUI,{tab:"positions",fillQ:"",fillSource:"ALL",fillFee:"UNCONFIRMED",fillPage:1,fillPageSize:20,syncState:null,closedPeriod:"all"});
  $("workspace").hidden=true; $("screen").replaceChildren(); $("login").hidden=false; $("logout").hidden=true;
  document.body?.classList.add("page-login");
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
function policyLink(stock){
  if(!window.StrategyPolicy?.modules)return;
  const row=elt("div",undefined,"actions policy-link"),text=elt("span","生效配置","muted");
  row.append(text,button("前往策略配置 →",()=>navigate(stock?"stock-policy":"strategy-policy")));
  $("screen").prepend(row);
  api(apiRoot+(stock?"/module-policies":"/strategy-policy")).then(r=>{
    text.textContent=stock?"穿透 v"+r.modules.stock_penetration.version+" · 双账户 "+r.modules.stock_dual.current.mode:
      r.revision+" · 策略 P"+r.version+(r.scheduled?" · 已预约 P"+r.scheduled.version:"");
  }).catch(()=>{text.textContent="策略状态待核验";});
}
async function navigate(page, {reuseView = false, ruleId = null, fromRule = false} = {}) {
  if (!state.token) return;
  stopPoll(); note(); resetRequests();
  window.scrollTo?.(0,0);
  $("screen").replaceChildren();
  if (page!=="market") panoramaUI.reload=null;
  clearTimeout(sectorEtfUI.timer);sectorEtfUI.request++;sectorEtfUI.reload=null;
  clearTimeout(lrUI.timer);clearTimeout(hotUI.timer);lrUI.request++;hotUI.request++;hotUI.reload=null;
  document.querySelector(".lr-dialog[open]")?.close();
  state.page=page;
  state.navigationId=(state.navigationId||0)+1;
  const navigationId=state.navigationId,loginToken=state.token;
  if(!fromRule&&page!=="validation"&&page!=="stock-rule-tracking")window.RuleConfiguration?.reset();
  if(!fromRule&&window.RuleConfiguration?.route(location.hash))history.replaceState(null,"",location.pathname+location.search);
  // 「轮动与机会」独占纸感研报视觉；离开即恢复其余页面的默认外观。
  document.body?.classList.toggle("page-overview",page==="overview");
  document.body?.classList.toggle("page-trades",page==="trades");
  document.body?.classList.toggle("page-status",page==="status");
  document.body?.classList.toggle("page-panorama",page==="market");
  document.body?.classList.toggle("page-sectors",page==="sector-etf");
  document.body?.classList.toggle("page-leftright",page==="left-right");
  document.body?.classList.toggle("page-hot",page==="hot-sectors");
  document.body?.classList.toggle("page-validation",page==="validation");
  document.body?.classList.toggle("page-data-updates",page==="data-updates"||page==="collections");
  document.body?.classList.toggle("page-etf-collection",page==="etf-collection"||page==="market-collection");
  document.body?.classList.toggle("page-exit-thresholds",(page==="exit-thresholds" || page==="stock-exit-thresholds"));
  document.body?.classList.toggle("page-etf-mapping",page==="etf-mapping");
  document.body?.classList.toggle("page-stock-penetration",page==="stock-penetration");
  document.body?.classList.toggle("page-stock-rule-tracking",page==="stock-rule-tracking");
  document.body?.classList.toggle("page-strategy-policy",page==="strategy-policy");
  document.body?.classList.toggle("page-stock-policy",page==="stock-policy");
  document.body?.classList.toggle("page-login",false);
  for (const node of document.querySelectorAll("[data-page]")) {
    if (node.dataset.page===page) node.setAttribute("aria-current","page"); else node.removeAttribute("aria-current");
  }
  if (page==="trades") await renderTrades();
  else if (page==="status") await renderRuntimeStatus();
  else if (page==="strategy-policy" || page==="stock-policy"){
    // 纸感研报四层结构：页头一行结论 + 短徽标 + ≤4 KPI → 规则目录主表 → 行内编辑器 → 折叠口径与技术字段。
    const stock=page==="stock-policy";
    const root=elt("div",undefined,"admin-page data-updates-page rule-config-page");
    const head=elt("header",undefined,"admin-page__header"),intro=elt("div"),actions=elt("div",undefined,"admin-page__actions");
    const concl=elt("p",undefined,"page-conclusion"),conclText=elt("span","正在读取策略状态"),badge=elt("span","待核验","status-badge badge-pending");
    conclText.dataset.testid=stock?"stock-policy-conclusion":"policy-conclusion";
    badge.dataset.testid=stock?"stock-policy-badge":"policy-badge";
    concl.append(conclText,badge);
    intro.append(elt("p","系统管理 · "+(stock?"个股":"ETF")+"策略管理","admin-page__eyebrow"),
      elt("h1",stock?"个股策略与模块开关":"ETF 交易规则与风控"),concl);
    actions.append(button("返回规则追踪",()=>navigate(stock?"stock-rule-tracking":"validation")),
      button("查看止盈止损门限",()=>navigate(stock?"stock-exit-thresholds":"exit-thresholds")));
    head.append(intro,actions);
    const kpis=elt("div",undefined,"admin-metrics du-kpis");kpis.dataset.testid=stock?"stock-policy-kpis":"policy-kpis";
    root.append(head,kpis);
    $("screen").append(root);
    await window.RuleConfiguration.directory({screen:root,api,apiRoot,scope:stock?"stock":"etf",ruleId,navigate,
      head:{conclText,badge,kpis,stock},
      isCurrent:()=>state.navigationId===navigationId&&state.token===loginToken});
  }
  else if (page==="exit-thresholds" || page==="stock-exit-thresholds") {
    const token=state.token;
    const renderThresholds=page==="stock-exit-thresholds"?window.renderStockExitThresholds:window.renderExitThresholds;
    await renderThresholds({screen:$("screen"),api,apiRoot,isCurrent:()=>state.token===token&&state.page===page});
    if(state.page===page&&state.token===token)policyLink(page==="stock-exit-thresholds");
  }
  else if (page==="validation") {
    await renderValidation();
    if(state.navigationId===navigationId)window.RuleConfiguration?.restore("etf",$("screen"));
  }
  else if (page==="research-validation") {
    await window.renderResearchValidation({screen:$("screen"),api,apiRoot,
      isCurrent:()=>state.navigationId===navigationId && state.token===loginToken});
  }
  else if (page==="stock-penetration") {
    const token=state.token;
    const boardRoot=elt("div");
    $("screen").replaceChildren(boardRoot);
    await window.renderStockPenetration({openTracking:()=>navigate("stock-rule-tracking"),screen:boardRoot,api,apiRoot,isCurrent:()=>state.token===token&&state.page==="stock-penetration"});
    if(state.page===page&&state.token===token){policyLink(true);if(window.RuleConfiguration)$("screen").prepend(window.RuleConfiguration.strategies("stock"));}
  }
  else if (page==="stock-rule-tracking") {
    const token=state.token;
    await window.renderStockRuleTracking({screen:$("screen"),api,apiRoot,isCurrent:()=>state.token===token&&state.navigationId===navigationId,onRender:()=>policyLink(true)});
    if(state.navigationId===navigationId)window.RuleConfiguration?.restore("stock",$("screen"));
  }
  else if (page==="data-updates" || page==="collections") {
    const token=state.token;
    await (page==="data-updates"?window.renderDataUpdates:window.renderDataUpdateJobs)({screen:$("screen"),api,apiRoot,newRequestId,navigate,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="etf-mapping") {
    const token=state.token;
    await window.renderEtfMapping({screen:$("screen"),api,apiRoot,isCurrent:()=>state.token===token&&state.page===page});
  }
  else if (page==="market-collection" || page==="etf-collection") {
    // 旧 etf-collection 路由与深链接兼容：升级后渲染「行情与数据采集」，深链接默认选中 ETF 视图。
    const token=state.token;
    await window.renderMarketCollection({screen:$("screen"),api,apiRoot,newRequestId,navigate,
      initial:page==="etf-collection"?{asset_type:"etf"}:{},
      isCurrent:()=>state.token===token&&(state.page==="market-collection"||state.page==="etf-collection")});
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
// 相位印章：实底白字（加强红/减弱绿/新增蓝/维持板岩/退潮梅紫），矩阵、活动方向、弹层共用。
function phaseChip(shape) {
  const chip=elt("span",undefined,"rm-chip rm-"+shape.kind+(shape.carried ? " rm-carried" : ""));
  chip.dataset.testid="round-chip";
  chip.dataset.kind=shape.kind;
  if (shape.carried) chip.dataset.carried="true";
  chip.append(elt("span",shape.mark[1]));
  if (shape.count) chip.append(elt("span","×"+shape.count,"rm-count numeric"));
  return chip;
}
// 1.5 日轨迹（方向一）：赭石折线按每轮真实涨跌幅绘制（值越高越靠上），圆点清晰不拉伸；
// 区间带＝当日活动板块各轮 min–max（离散度参照，非个券不确定度）；每个轮次点下方独立标注区
// 标出该时点涨跌幅（红涨绿跌），虚线引导对齐，不压线。
function sparkline(points, {tone = "accent", band = null} = {}) {
  const wrap = elt("div", undefined, "spark-wrap");
  const finite = points.filter(point => Number.isFinite(point.value));
  if (finite.length < 2) {
    wrap.append(elt("p", "暂无足够轨迹数据", "muted"));
    return wrap;
  }
  const W = 240, H = 118, padX = 10, top = 10, bottom = 74, lane = 88;
  const bandOf = label => {
    const b = band?.[label];
    return b && Number.isFinite(b.min) && Number.isFinite(b.max) ? b : null;
  };
  const values = finite.map(point => point.value);
  const all = [...values];
  finite.forEach(point => { const b = bandOf(point.label); if (b) all.push(b.min, b.max); });
  let min = Math.min(...all), max = Math.max(...all), span = (max - min) || 1;
  min -= span * .08; max += span * .08; span = max - min;
  const x = index => padX + (W - 2 * padX) * (index / (finite.length - 1));
  const y = value => bottom - ((value - min) / span) * (bottom - top);
  const coords = finite.map((point, index) => [x(index), y(point.value)]);
  const chart = elt("div", undefined, "spark-chart");
  const svg = svgElt("svg", {viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", "aria-hidden": "true", class: "spark"});
  svg.dataset.tone = tone;
  // 区间带：上沿各轮 max、下沿各轮 min，闭合成带；仅统计有 band 的轮次。
  const up = [], lo = [];
  finite.forEach((point, index) => {
    const b = bandOf(point.label);
    if (b) { up.push(x(index) + " " + y(b.max)); lo.push(x(index) + " " + y(b.min)); }
  });
  if (up.length > 1) {
    const bandPath = svgElt("path", {d: "M" + up.join(" L") + " L" + lo.reverse().join(" L") + " Z", class: "spark-band"});
    bandPath.dataset.testid = "spark-band";
    svg.append(bandPath);
  }
  if (min < 0 && max > 0) {
    const zero = svgElt("line", {x1: padX, y1: y(0), x2: W - padX, y2: y(0), class: "spark-zero"});
    zero.dataset.testid = "spark-zero";
    svg.append(zero);
  }
  const line = svgElt("polyline", {points: coords.map(([cx, cy]) => cx + "," + cy).join(" "), fill: "none", class: "spark-line", "vector-effect": "non-scaling-stroke"});
  line.dataset.testid = "spark-line";
  svg.append(line);
  coords.forEach(([cx, cy]) => svg.append(svgElt("line", {x1: cx, y1: cy + 5, x2: cx, y2: lane - 3, class: "spark-leader", "vector-effect": "non-scaling-stroke"})));
  chart.append(svg);
  finite.forEach((point, index) => {
    const [cx, cy] = coords[index];
    const left = (cx / W * 100) + "%";
    const dot = elt("span", undefined, "spark-dot" + (index === finite.length - 1 ? " spark-end" : ""));
    dot.dataset.testid = "spark-point";
    dot.dataset.label = point.label;
    dot.dataset.value = String(point.value);
    dot.style.left = left;
    dot.style.top = cy + "px";
    chart.append(dot);
    const callout = elt("span", undefined, "spark-callout");
    callout.style.left = left;
    callout.style.top = lane + "px";
    const value = elt("span", (point.value > 0 ? "+" : "") + (point.value * 100).toFixed(2) + "%",
      "spark-value numeric " + (point.value > 0 ? "up" : point.value < 0 ? "down" : ""));
    value.dataset.testid = "spark-value";
    callout.append(value, elt("span", point.label, "spark-time"));
    chart.append(callout);
  });
  wrap.append(chart);
  if (up.length > 1) {
    const cap = elt("p", undefined, "spark-cap");
    cap.dataset.testid = "spark-band-cap";
    const key = elt("span", undefined, "spark-bandkey");
    key.append(elt("i"), elt("span", "区间带＝当日活动板块各轮涨跌幅 min–max（离散度参照，非个券不确定度）"));
    cap.append(key);
    wrap.append(cap);
  }
  return wrap;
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
  trigger.dataset.testid="review-trigger";
  const review=elt("section",undefined,"card"), head=elt("div",undefined,"head");
  review.dataset.testid="review-report";
  head.append(elt("h2","复核报告"),trigger);
  review.append(head,elt("p","报告目录 "+saved.directory),elt("p","文件 "+saved.filename));
  if (saved.report_at) {
    const reportAt=elt("span",time(saved.report_at),"numeric"); reportAt.dataset.testid="review-report-at";
    const savedAt=elt("span",time(saved.saved_at),"numeric"); savedAt.dataset.testid="review-saved-at";
    const p1=elt("p","最新留存报告 "); p1.append(reportAt);
    const p2=elt("p","文件更新时间 "); p2.append(savedAt);
    review.append(p1,p2);
  } else {
    review.append(elt("p",saved.error ? "暂时无法读取留存信息" : "尚未生成","muted"));
  }
  if (request) {
    const at=request.finished_at || request.started_at || request.requested_at;
    const error=request.status==="FAILED" ? "（"+(reviewRequestErrors[request.error] || request.error || "未知原因")+"）" : "";
    const state=elt("span",(reviewRequestStates[request.status] || request.status)+error); state.dataset.testid="review-request-state";
    const line=elt("p","最近一次手动生成：",request.status==="FAILED"?"muted error":"muted");
    line.append(state);
    if (at) line.append(" · "+time(at));
    review.append(line);
  }
  review.append(elt("p","手动触发：点击「生成报告」留存当前最新一份已发布报告","muted"));
  return review;
}
/* 轮动与机会：1天/3天/5天跨日多轮矩阵（默认 5 天）+ 三态弹性多持仓守卫舱 + C 板块全周期穿透详情 */
const overviewUI = {
  days: 5,
  heldLayout: "auto",
  heldAlertOnly: false,
  heldFoldNormal: false,
  showClosedPreview: false,
  oppFilter: "persistent",
  detailSectorId: null,
  detailData: null,
  detailDay: null,
  detailLoading: false,
  detailError: null,
};

function resetOverviewUI() {
  Object.assign(overviewUI, {
    days: 5, heldLayout: "auto", heldAlertOnly: false, heldFoldNormal: false,
    showClosedPreview: false, oppFilter: "persistent",
    detailSectorId: null, detailData: null, detailDay: null, detailLoading: false, detailError: null,
  });
}

const rotPhaseChar = {new:"新",strengthen:"强",maintain:"维",weaken:"弱",retreat:"退",idle:"·",missing:"缺",pending:"待"};
const rotPhaseWord = {new:"新增",strengthen:"加强",maintain:"维持",weaken:"减弱",retreat:"退潮",idle:"未进场",missing:"缺轮",pending:"待报告"};
const rotRegimeWord = {BEAR_DEFENSE:"弱势防守",RANGE_ROTATION:"震荡轮动",BULL_OFFENSE:"强势进攻"};
const rotRiskWord = {NORMAL:"绿灯正常",RED:"红灯禁买",DATA_STALE_SILENT:"数据延迟",UNAVAILABLE:"待接入"};
const rotGateMap = {
  SECTOR_OCCUPIED:["同板块已占席","muted"],
  SYS_RISK_RED:["红灯禁买","alert"],
  SKIP_CHASE:["禁追高拦截","alert"],
  SKIP_CHASE_DAY_GAIN:["禁追高拦截","alert"],
  SKIP_CHASE_DAY_HIGH:["日内高点拦截","alert"],
  READY_CHECK:["符合禁追高","info"],
  PASS:["通过·待盘口","info"],
  BLOCK:["规则拦截","alert"],
  WAIT_ENTRY:["待盘口入场","warn"],
  UNEVALUATED:["待本轮核验","muted"],
};

function rotShortDay(day) {
  return day ? String(day).slice(5) : "—";
}

function rotCountActiveInWindow(item, days) {
  const set = new Set(item.active_days || []);
  return days.filter(d => set.has(d)).length;
}

function rotLastChangeInWindow(item, days) {
  const matrix = item.matrix || {};
  for (let i = days.length - 1; i >= 0; i--) {
    const row = matrix[days[i]] || {};
    for (const slot of ["14:30","14:05","13:05","10:35","09:35"]) {
      const cell = row[slot];
      if (cell && cell.ch != null && cell.ch !== "") return cell.ch;
    }
  }
  return item.latest_change;
}

function rotFallbackBoard(view) {
  const slots = view.slots || ["09:35","10:35","13:05","14:05","14:30"];
  const latestDay = view.reports?.[0]?.at ? String(view.reports[0].at).slice(0,10) : null;
  const days = latestDay ? [latestDay] : [];
  const reportBySlot = Object.fromEntries((view.reports || []).filter(r => latestDay && String(r.at).slice(0,10) === latestDay).map(r => [r.slot, r]));
  const daySlots = slots.map(slot => {
    const rep = reportBySlot[slot];
    return {slot, status: rep ? "PUBLISHED" : "MISSING", report_id: rep?.id || null, at: rep?.at || null, candidates: 0};
  });
  const rotation = view.rotation || {};
  const opps = (view.round_sectors || []).map(sec => {
    const matrix = {};
    let active = false, latestChange = null;
    if (latestDay) {
      matrix[latestDay] = {};
      for (const slot of slots) {
        const c = sec.rounds?.[slot];
        if (!c) {
          matrix[latestDay][slot] = {c: reportBySlot[slot] ? "·" : "缺", k: reportBySlot[slot] ? "idle" : "missing", n: 0, carried: false, ch: null, reasons: []};
          continue;
        }
        const shape = roundCell(c);
        const k = shape?.kind === "held" ? "maintain" : (shape?.kind || "idle");
        if (k !== "idle") active = true;
        if (c.change != null && c.change !== "") latestChange = c.change;
        matrix[latestDay][slot] = {c: rotPhaseChar[k] || "·", k, n: shape?.count || 0, carried: !!shape?.carried, ch: c.change ?? null, reasons: c.reasons || []};
      }
    }
    if (!active && rotation[sec.id]) active = true;
    return {
      sector_id: sec.id, name: sec.name || sec.id, active_days: active && latestDay ? [latestDay] : [],
      latest_change: latestChange, slope: {"1m":null,"3m":null,"5m":null}, scan_category: null,
      matrix, trend: latestChange != null ? [{day:latestDay,slot:"14:30",v:Number(latestChange)}] : [],
      carrier: null, gate: {state:"UNEVALUATED", reason:null}, light_notes: [],
    };
  }).filter(o => o.active_days.length);
  const qs = view.qmt_summary;
  const heldItems = (qs?.top_positions || []).map(p => ({
    sector_id: null, name: p.name || p.etf, etf: p.etf, etf_name: p.name, status: "OPEN",
    tier: "NORMAL", action: null, block: p.status, weight_pct: p.weight_pct, return_pct: null,
    qmt_float_profit: p.qmt_float_profit, elapsed_days: null, max_days: null, stop_gap_pct: null,
    trail_gap_pct: null, weak_days: 0, slope_3m: null, latest_change: null, matrix: {}, active_days: [],
    t1_locked: p.status === "T1_LOCKED",
  }));
  const regime = view.v22_account?.regime || null;
  const slotCap = {BEAR_DEFENSE:2,RANGE_ROTATION:3,BULL_OFFENSE:5}[regime] || null;
  const published = daySlots.filter(s => s.status === "PUBLISHED").length;
  return {
    window_days: 5, default_window: 5, all_trade_dates: days, trade_dates: days, slots, light_slots: ["10:05","11:05","13:35","14:50"],
    cadence: {
      regime, slot_cap: slotCap,
      risk: {state:"UNAVAILABLE", metrics:{}},
      depth: {fast_depth:false, etf_quote_count: view.market?.quality?.etf_quote_count ?? null, observed_at: view.market?.observed_at ?? null, sync_state: qs?.sync_state ?? null, sync_age_seconds: qs?.age_seconds ?? null},
      scan: {status:"NONE", source_minute:null, slope_watch_count:null, diff:{}},
      rounds: {published, expected: slots.length, missing: daySlots.filter(s=>s.status!=="PUBLISHED").map(s=>({day:latestDay,slot:s.slot,status:s.status})), light_recorded:0, light_total:4, news_published:0, news_total:6},
      active_sectors: opps.length, persistent_sectors: 0,
    },
    timelines: {days: latestDay ? [{day: latestDay, slots: daySlots}] : [], lights: [], news: [], intraday_timeline: [], latest: latestDay},
    held: {
      items: heldItems, count: heldItems.length, holding_count: heldItems.length, pending_count: 0,
      alert_count: 0, inflight_count: 0, normal_count: heldItems.length, slot_cap: slotCap,
      ratio_pct: qs?.strategy_position_ratio_pct ?? null, recent_closed_count: 0, recent_closed: [],
      regime, recommended_layout: !heldItems.length ? "empty" : heldItems.length <= 2 ? "cards" : "table",
    },
    opportunities: opps, opportunity_total: opps.length,
  };
}

function rotBadge(text, tone = "muted") {
  return elt("span", text, "rot-badge rot-badge-" + tone);
}

function rotCellNode(cell, mode) {
  const k = cell?.k || "idle";
  let text = cell?.c || "·";
  if (mode === 3 && ["new","strengthen","maintain","weaken","retreat"].includes(k)) {
    text = (rotPhaseChar[k] || "·") + (cell?.n > 1 ? String(cell.n) : "");
  } else if (mode === 1) {
    text = (rotPhaseWord[k] || "未进场") + (cell?.n > 1 ? "×" + cell.n : "");
  }
  const cls = "rot-cell rot-cell-" + k + (mode === 3 ? " is-3d" : mode === 1 ? " is-1d" : "") + (cell?.carried ? " is-carried" : "");
  const node = elt("span", text, cls);
  node.dataset.testid = "rot-cell";
  node.dataset.kind = k;
  const parts = [rotPhaseWord[k] || k];
  if (cell?.n > 1) parts.push("连击×" + cell.n);
  if (cell?.carried) parts.push("状态沿用");
  if (cell?.ch != null && cell.ch !== "") parts.push("涨跌 " + fmtSignedPct(cell.ch, 100));
  if (cell?.reasons?.length) parts.push(cell.reasons.join("；"));
  node.title = parts.join(" · ");
  return node;
}

function rotMatrixRow(item, days, slots, mode) {
  const wrap = elt("div", undefined, "rot-matrix-groups");
  const latest = days[days.length - 1];
  for (const day of days) {
    const group = elt("span", undefined, "rot-day-group" + (day === latest && days.length > 1 ? " is-latest" : ""));
    const row = item.matrix?.[day] || {};
    for (const slot of slots) {
      const node = rotCellNode(row[slot], mode);
      node.title = day + " " + slot + " · " + node.title;
      group.append(node);
    }
    wrap.append(group);
  }
  return wrap;
}

function rotMatrixHeader(days, mode) {
  const wrap = elt("div", undefined, "rot-matrix-head-days");
  const latest = days[days.length - 1];
  const wCls = mode === 5 ? "w-5d" : mode === 3 ? "w-3d" : "w-1d";
  for (const day of days) {
    const lbl = elt("span", rotShortDay(day) + (day === latest && days.length > 1 ? " 今日" : ""), "rot-matrix-head-day " + wCls + (day === latest ? " is-latest" : ""));
    wrap.append(lbl);
  }
  return wrap;
}

function rotSlopeBars(slope) {
  const wrap = elt("span", undefined, "rot-slope-bars");
  const vals = ["1m","3m","5m"].map(k => slope?.[k] != null && Number.isFinite(Number(slope[k])) ? Number(slope[k]) : null);
  const maxAbs = Math.max(0.002, ...vals.filter(v => v != null).map(v => Math.abs(v)));
  for (const v of vals) {
    const bar = elt("i");
    if (v != null) {
      bar.style.height = Math.max(3, Math.round(Math.abs(v) / maxAbs * 15)) + "px";
      bar.className = v > 0 ? "up" : v < 0 ? "down" : "";
    } else {
      bar.style.height = "3px";
    }
    wrap.append(bar);
  }
  wrap.title = "1m/3m/5m 斜率：" + ["1m","3m","5m"].map((k,i) => k + " " + (vals[i] == null ? "—" : fmtSignedPct(vals[i], 100))).join(" / ");
  return wrap;
}

function rotMiniSpark(points) {
  const valid = (points || []).filter(p => Number.isFinite(Number(p.v)));
  if (valid.length < 2) return elt("span", "—", "muted");
  const W = 48, H = 20, pad = 2;
  const vals = valid.map(p => Number(p.v));
  let min = Math.min(...vals), max = Math.max(...vals);
  if (max === min) { max += 0.01; min -= 0.01; }
  const x = i => pad + (W - pad * 2) * (i / (valid.length - 1));
  const y = v => H - pad - ((v - min) / (max - min)) * (H - pad * 2);
  const svg = svgElt("svg", {viewBox:`0 0 ${W} ${H}`, class:"rot-spark-mini", "aria-hidden":"true"});
  const color = vals[vals.length - 1] >= vals[0] ? "#7a4e22" : "#2f7d4f";
  svg.append(svgElt("polyline", {
    points: vals.map((v, i) => x(i).toFixed(1) + "," + y(v).toFixed(1)).join(" "),
    fill: "none", stroke: color, "stroke-width": 1.6, "stroke-linejoin": "round", "stroke-linecap": "round",
  }));
  return svg;
}

function rotGateBadge(gate) {
  const st = gate?.state || "UNEVALUATED";
  const [label, tone] = rotGateMap[st] || [gate?.reason || st, "muted"];
  return rotBadge(gate?.reason && st === "BLOCK" ? gate.reason : label, tone);
}

function rotDetailLink(sectorId, label = "详情") {
  const btn = button(label, () => openRotationDetail(sectorId), "rot-detail-link");
  btn.dataset.testid = "rot-open-detail";
  if (!sectorId) { btn.disabled = true; btn.title = "缺少板块归属"; }
  return btn;
}

async function openRotationDetail(sectorId, daysOverride) {
  if (!sectorId) return;
  const days = daysOverride || overviewUI.days || 5;
  overviewUI.detailSectorId = sectorId;
  overviewUI.detailLoading = true;
  overviewUI.detailError = null;
  overviewUI.days = days;
  renderOverview();
  try {
    const data = await api(apiRoot + "/rotation-sector?sector_id=" + encodeURIComponent(sectorId) + "&days=" + days);
    if (state.page !== "overview" || overviewUI.detailSectorId !== sectorId) return;
    overviewUI.detailData = data;
    overviewUI.detailDay = data.trade_dates?.[data.trade_dates.length - 1] || null;
    overviewUI.detailLoading = false;
  } catch (error) {
    if (state.page !== "overview" || overviewUI.detailSectorId !== sectorId) return;
    overviewUI.detailError = error.message || "无法加载板块穿透详情";
    overviewUI.detailLoading = false;
  }
  renderOverview();
}

function closeRotationDetail() {
  overviewUI.detailSectorId = null;
  overviewUI.detailData = null;
  overviewUI.detailDay = null;
  overviewUI.detailError = null;
  overviewUI.detailLoading = false;
  renderOverview();
}

function rotCadenceStrip(board, days) {
  const c = board.cadence || {};
  const risk = c.risk || {};
  const regimeName = rotRegimeWord[c.regime] || c.regime || "档位待定";
  const riskTone = risk.state === "NORMAL" ? "ok" : risk.state === "RED" ? "alert" : "muted";
  const upRatio = risk.metrics?.up_ratio != null ? pct(risk.metrics.up_ratio, 100) : "—";
  const boardUp = risk.metrics?.board_up_ratio != null ? pct(risk.metrics.board_up_ratio, 100) : "—";
  const c1 = elt("section", undefined, "card rot-kpi-cell");
  const m1 = elt("div", undefined, "rot-kpi-main");
  m1.append(elt("span", regimeName, "rot-kpi-value"), rotBadge(rotRiskWord[risk.state] || risk.state || "待接入", riskTone));
  c1.append(elt("span", "市场档位与风控灯", "rot-kpi-label"), m1, elt("span", "全市场上涨比 " + upRatio + " · 板块 " + boardUp, "rot-kpi-sub"));

  const d = c.depth || {};
  const c2 = elt("section", undefined, "card rot-kpi-cell");
  const m2 = elt("div", undefined, "rot-kpi-main");
  m2.append(elt("span", d.fast_depth ? "2.0s / 5.0s" : "5.0s 常规", "rot-kpi-value"));
  c2.append(elt("span", "秒级盘口预热 (2s/5s)", "rot-kpi-label"), m2,
    elt("span", "ETF 报价 " + fmt.int(d.etf_quote_count) + " 只 · " + (d.sync_state === "LIVE_ONLINE" ? "QMT 在线" : d.sync_state === "MARKET_CLOSED" ? "休市留存" : "QMT 待同步"), "rot-kpi-sub"));

  const s = c.scan || {};
  const scanTitle = s.status === "READY" ? (s.source_minute || "已更新") : s.status === "HISTORY_BOARDS_ONLY" ? (s.source_minute || "历史批次") : "待扫描";
  const scanSub = s.status === "READY"
    ? ("018+041 斜率 · 升温聚焦 " + fmt.int(s.slope_watch_count) + " 板块")
    : s.status === "HISTORY_BOARDS_ONLY" ? "已采 041 分钟批次 · 扫描启用后逐分更新" : "盘中每分钟采集开盘啦 018+041";
  const c3 = elt("section", undefined, "card rot-kpi-cell");
  c3.append(elt("span", "分钟机会扫描 (1m)", "rot-kpi-label"), elt("span", scanTitle, "rot-kpi-value"), elt("span", scanSub, "rot-kpi-sub"));

  const r = c.rounds || {};
  const winPublished = (board.timelines?.days || []).filter(x => days.includes(x.day)).reduce((a, x) => a + x.slots.filter(n => n.status === "PUBLISHED").length, 0);
  const winExpected = (board.timelines?.days || []).filter(x => days.includes(x.day)).reduce((a, x) => a + x.slots.filter(n => n.status !== "PENDING").length, 0);
  const missCount = (r.missing || []).filter(m => days.includes(m.day)).length;
  const c4 = elt("section", undefined, "card rot-kpi-cell");
  c4.append(elt("span", days.length + " 日窗口与轻轮", "rot-kpi-label"),
    elt("span", winPublished + "/" + winExpected + " 轮", "rot-kpi-value"),
    elt("span", (missCount ? "缺 " + missCount + " 轮 · " : "") + "轻轮 " + (r.light_recorded || 0) + "/" + (r.light_total || 4) + " · 新闻 " + (r.news_published || 0) + "/" + (r.news_total || 6), "rot-kpi-sub"));

  const strip = elt("div", undefined, "kpi-strip rot-kpis");
  strip.dataset.testid = "overview-kpis";
  strip.append(c1, c2, c3, c4);
  return strip;
}

function rotTimelineCard(board, days) {
  const cardEl = elt("section", undefined, "card rot-timeline-card");
  cardEl.dataset.testid = "rot-timeline";
  const head = elt("div", undefined, "rot-timeline-head");
  const titleText = days.length === 1 ? "盘中 9 节点交错时间轴（09:25 → 15:00）" : ("跨日 " + days.length + " 天 × 5 轮脉冲时间轴");
  const rightMeta = (board.cadence?.rounds?.missing || []).filter(m => days.includes(m.day)).map(m => rotShortDay(m.day) + " " + m.slot + " 缺").join(" · ") || "所选窗口轮次齐全";
  head.append(elt("strong", titleText), elt("span", rightMeta));
  cardEl.append(head);

  if (days.length === 1 && board.timelines?.intraday_timeline?.length) {
    const rail = elt("div", undefined, "rot-intraday-rail");
    for (const node of board.timelines.intraday_timeline) {
      const cls = "rot-node " + (node.type === "FORMAL" ? "is-formal" : node.type === "LIGHT" ? "is-light" : node.type === "RELEASE" ? "is-release" : "is-lunch")
        + (node.status === "PUBLISHED" ? " is-published" : node.status === "MISSING" ? " is-missing" : node.status === "FAILED" ? " is-failed" : "");
      const box = elt("div", undefined, cls);
      box.append(elt("strong", node.slot + (node.type === "FORMAL" ? " " + node.label : "")));
      box.append(elt("span", node.type === "LUNCH" ? node.range : node.type === "RELEASE" ? "早盘放行" : node.type === "LIGHT" ? (node.label + "·" + (node.status === "RECORDED" ? "已记" : node.status === "SKIPPED" ? "跳过" : "待触发")) : (roundStates[node.status] || (node.status === "PUBLISHED" ? "已定稿" : "待报告"))));
      rail.append(box);
    }
    cardEl.append(rail);
    return cardEl;
  }

  const dayMap = Object.fromEntries((board.timelines?.days || []).map(d => [d.day, d]));
  const latest = days[days.length - 1];
  const rail = elt("div", undefined, "rot-day-rail");
  for (const day of days) {
    const info = dayMap[day] || {day, slots: []};
    const pub = info.slots.filter(s => s.status === "PUBLISHED").length;
    const block = elt("div", undefined, "rot-day-block" + (day === latest ? " is-latest" : ""));
    const bh = elt("div", undefined, "rot-day-block-head");
    bh.append(elt("strong", rotShortDay(day) + (day === latest ? " 最新" : "")), elt("span", pub + "/5 轮"));
    const dots = elt("div", undefined, "rot-day-block-dots");
    for (const s of info.slots) {
      const pip = elt("span", s.slot.slice(0,5) + (s.status === "MISSING" || s.status === "FAILED" ? "缺" : ""), "rot-slot-pip is-" + String(s.status || "").toLowerCase());
      dots.append(pip);
    }
    block.append(bh, dots);
    rail.append(block);
  }
  cardEl.append(rail);
  return cardEl;
}

function rotHeldCabin(board, days) {
  const held = board.held || {items: [], count: 0, recommended_layout: "empty", recent_closed: []};
  const slots = board.slots || ["09:35","10:35","13:05","14:05","14:30"];
  const mode = days.length >= 5 ? 5 : days.length >= 3 ? 3 : 1;

  // 0 只：单行 44px 自动收拢空仓条
  if (!held.count) {
    const box = elt("div");
    box.dataset.testid = "rot-held-cabin";
    box.dataset.layout = "empty";
    const bar = elt("div", undefined, "rot-held-empty");
    const left = elt("span");
    left.append(elt("strong", "实盘策略持仓：空仓 (0 只)"), " · 策略席位 0/" + (held.slot_cap ?? "—") + " 可用，首屏空间已全部让渡给机会板块");
    bar.append(left);
    if (held.recent_closed_count) {
      const toggle = button(overviewUI.showClosedPreview ? "收起近期已结清" : ("查看近期已结清 " + held.recent_closed_count + " 笔"), () => {
        overviewUI.showClosedPreview = !overviewUI.showClosedPreview;
        renderOverview();
      }, "rot-detail-link");
      bar.append(toggle);
    }
    box.append(bar);
    if (overviewUI.showClosedPreview && held.recent_closed?.length) {
      const panel = elt("div", undefined, "rot-held-closed-panel");
      panel.append(table(["ETF","名称","板块","平仓时间","收益率"], held.recent_closed.map(c => [
        c.etf, c.name || "—", c.sector_id || "—", time(c.closed_at), c.return_pct != null ? fmtSignedPct(c.return_pct) : "—",
      ]), "暂无已结清记录"));
      box.append(panel);
    }
    return box;
  }

  const effectiveLayout = overviewUI.heldLayout === "auto" ? (held.count <= 2 ? "cards" : "table") : overviewUI.heldLayout;
  let visible = held.items.slice();
  if (overviewUI.heldAlertOnly) visible = visible.filter(i => i.tier !== "NORMAL");
  if (overviewUI.heldFoldNormal) visible = visible.filter(i => i.tier !== "NORMAL");

  const cabin = elt("section", undefined, "rot-cabin");
  cabin.dataset.testid = "rot-held-cabin";
  cabin.dataset.layout = effectiveLayout;
  const head = elt("div", undefined, "rot-cabin-head");
  const titleWrap = elt("div", undefined, "rot-cabin-title");
  titleWrap.append(elt("h2", "实盘策略持仓与在途守卫舱"));
  const cap = elt("span", undefined, "rot-capacity");
  cap.append(elt("span", "策略席位 " + held.holding_count + "/" + (held.slot_cap ?? "—") + (held.pending_count ? " + " + held.pending_count + " 待买" : "") + (held.ratio_pct != null ? " · 仓位 " + decimalText(held.ratio_pct, 1) + "%" : "")));
  if (held.ratio_pct != null) {
    const bar = elt("span", undefined, "rot-cap-bar"), fill = elt("i");
    fill.style.width = Math.max(0, Math.min(100, Number(held.ratio_pct))) + "%";
    bar.append(fill);
    cap.append(bar);
  }
  titleWrap.append(cap);

  const controls = elt("div", undefined, "rot-cabin-controls");
  const alertBtn = button("仅看预警/在途 " + ((held.alert_count || 0) + (held.inflight_count || 0)), () => {
    overviewUI.heldAlertOnly = !overviewUI.heldAlertOnly;
    if (overviewUI.heldAlertOnly) overviewUI.heldFoldNormal = false;
    renderOverview();
  });
  alertBtn.setAttribute("aria-pressed", String(overviewUI.heldAlertOnly));
  const foldBtn = button((overviewUI.heldFoldNormal ? "展开平稳持仓 " : "折叠平稳持仓 ") + (held.normal_count || 0), () => {
    overviewUI.heldFoldNormal = !overviewUI.heldFoldNormal;
    if (overviewUI.heldFoldNormal) overviewUI.heldAlertOnly = false;
    renderOverview();
  });
  foldBtn.setAttribute("aria-pressed", String(overviewUI.heldFoldNormal));
  const tableBtn = button("紧凑表", () => { overviewUI.heldLayout = "table"; renderOverview(); });
  tableBtn.setAttribute("aria-pressed", String(effectiveLayout === "table"));
  const cardBtn = button("双列卡", () => { overviewUI.heldLayout = "cards"; renderOverview(); });
  cardBtn.setAttribute("aria-pressed", String(effectiveLayout === "cards"));
  controls.append(alertBtn, foldBtn, tableBtn, cardBtn);
  head.append(titleWrap, controls);
  cabin.append(head);

  if (!visible.length) {
    cabin.append(empty("当前筛选下无持仓或预警板块"));
    return cabin;
  }

  if (effectiveLayout === "cards") {
    const grid = elt("div", undefined, "rot-held-cards");
    for (const item of visible) {
      const cardEl = elt("article", undefined, "rot-held-card" + (item.tier === "ALERT" ? " tier-alert" : item.tier === "INFLIGHT" ? " tier-inflight" : ""));
      const top = elt("div", undefined, "rot-held-card-top");
      const ttl = elt("div", undefined, "rot-held-card-title");
      ttl.append(elt("strong", item.name || item.etf), rotBadge(item.etf + (item.etf_name ? " " + item.etf_name : ""), "muted"));
      if (item.action) ttl.append(rotBadge(item.action + " 在途", item.tier === "ALERT" ? "alert" : "warn"));
      else if (item.t1_locked) ttl.append(rotBadge("T+1 锁仓", "muted"));
      const nums = elt("div", undefined, "rot-held-card-nums");
      if (item.latest_change != null) nums.append(elt("span", fmtSignedPct(item.latest_change, 100), pnlTone(item.latest_change)));
      if (item.weight_pct != null) nums.append(elt("span", "仓位 " + decimalText(item.weight_pct, 1) + "%"));
      if (item.return_pct != null) nums.append(elt("span", fmtSignedPct(item.return_pct), pnlTone(item.return_pct)));
      else if (item.qmt_float_profit != null) nums.append(elt("span", "浮盈 " + fmt.num(item.qmt_float_profit), pnlTone(item.qmt_float_profit)));
      top.append(ttl, nums);

      const mx = elt("div", undefined, "rot-held-card-matrix");
      mx.append(item.sector_id && days.length ? rotMatrixRow(item, days, slots, mode) : elt("span", "暂无板块轮次归属", "muted"));
      if (item.slope_3m != null) mx.append(elt("span", "3m " + fmtSignedPct(item.slope_3m, 100), "numeric " + pnlTone(item.slope_3m)));

      const foot = elt("div", undefined, "rot-held-card-foot");
      const cushion = item.stop_gap_pct != null ? ("距止损 " + fmtSignedPct(item.stop_gap_pct)) : (item.status === "WAIT_BUY" ? ("待买预占 " + fmt.num(item.budget)) : "止损线待行情");
      const exitObs = item.light_notes?.find(n => n.slot === "14:50");
      foot.append(elt("span", cushion + (item.elapsed_days != null ? (" · 持有 " + item.elapsed_days + "/" + (item.max_days ?? "—") + " 天") : "") + (exitObs ? (" · 14:50 " + (exitObs.note || exitObs.risk)) : "")), rotDetailLink(item.sector_id));
      cardEl.append(top, mx, foot);
      grid.append(cardEl);
    }
    cabin.append(grid);
  } else {
    const scroll = elt("div", undefined, "table-scroll rot-held-scroll" + (visible.length > 6 ? " is-capped" : ""));
    scroll.dataset.testid = "rot-held-scroll";
    const tbl = elt("table", undefined, "rot-table");
    const trHead = tbl.createTHead().insertRow();
    trHead.append(elt("th","板块 / 在场"), elt("th","载体 ETF & 仓位"), elt("th","委托 / 锁仓"));
    const thMx = elt("th");
    thMx.append(days.length ? rotMatrixHeader(days, mode) : elt("span","跨日相位"));
    trHead.append(thMx, elt("th","涨幅 · 3m斜率"), elt("th","安全垫 / 观察"), elt("th","操作"));
    const tbody = tbl.createTBody();
    for (const item of visible) {
      const tr = tbody.insertRow();
      if (item.tier === "ALERT") tr.className = "tier-alert";
      else if (item.tier === "INFLIGHT") tr.className = "tier-inflight";
      const daysIn = rotCountActiveInWindow(item, days);
      const sCell = elt("div", undefined, "rot-sector-cell");
      const sTop = elt("span", undefined, "rot-sector-name");
      sTop.append(elt("span", item.name || item.etf));
      if (item.tier === "ALERT") sTop.append(rotBadge("预警", "alert"));
      else if (item.tier === "INFLIGHT") sTop.append(rotBadge("在途", "warn"));
      sCell.append(sTop, elt("span", days.length ? (daysIn + "/" + days.length + " 天") : "—", "rot-sector-meta"));
      tr.insertCell().append(sCell);

      const eCell = elt("div", undefined, "rot-sector-cell");
      eCell.append(elt("strong", item.etf || "—", "numeric"),
        elt("span", (item.weight_pct != null ? decimalText(item.weight_pct, 1) + "%" : "—") + (item.return_pct != null ? " (" + fmtSignedPct(item.return_pct) + ")" : item.budget ? " 待买 " + fmt.num(item.budget, 0) : ""), "rot-sector-meta"));
      tr.insertCell().append(eCell);

      const stCell = elt("div", undefined, "rot-sector-cell");
      stCell.append(item.action ? rotBadge(item.action + " 在途", item.tier === "ALERT" ? "alert" : "warn") : item.t1_locked ? rotBadge("T+1 锁仓", "muted") : rotBadge("正常", "ok"),
        elt("span", item.elapsed_days != null ? ("持有 " + item.elapsed_days + "/" + (item.max_days ?? "—") + " 天") : "—", "rot-sector-meta"));
      tr.insertCell().append(stCell);

      tr.insertCell().append(item.sector_id && days.length ? rotMatrixRow(item, days, slots, mode) : elt("span","—","muted"));

      const mCell = elt("div", undefined, "rot-sector-cell");
      const ch = rotLastChangeInWindow(item, days);
      mCell.append(elt("span", ch != null ? fmtSignedPct(ch, 100) : "—", "numeric " + pnlTone(ch)),
        elt("span", item.slope_3m != null ? ("3m " + fmtSignedPct(item.slope_3m, 100)) : "3m —", "rot-sector-meta " + pnlTone(item.slope_3m)));
      tr.insertCell().append(mCell);

      const cushion = item.stop_gap_pct != null ? ("距止损 " + fmtSignedPct(item.stop_gap_pct)) : item.trail_gap_pct != null ? ("距移动 " + fmtSignedPct(item.trail_gap_pct)) : item.status === "WAIT_BUY" ? "2.0s 盯盘待入" : "平稳";
      tr.insertCell().append(elt("span", cushion, "rot-sector-meta"));
      const opTd = tr.insertCell();
      opTd.className = "rot-op-col";
      opTd.append(rotDetailLink(item.sector_id));
    }
    scroll.append(tbl);
    cabin.append(scroll);
  }
  const foot = elt("div", undefined, "rot-cabin-foot");
  foot.append(elt("span", "超过 6 只持仓/在途时自动限高滚动；预警与在途单自动置顶"), elt("span", "点击任意行「详情」进入全周期穿透视图"));
  cabin.append(foot);
  return cabin;
}

function rotOpportunityCabin(board, days) {
  const slots = board.slots || ["09:35","10:35","13:05","14:05","14:30"];
  const mode = days.length >= 5 ? 5 : days.length >= 3 ? 3 : 1;
  const allOpps = (board.opportunities || []).map(o => ({
    ...o,
    winActive: rotCountActiveInWindow(o, days),
    winChange: rotLastChangeInWindow(o, days),
  }));
  const countPersistent = allOpps.filter(o => o.winActive >= Math.min(3, days.length)).length;
  const countNew = allOpps.filter(o => {
    const todayRow = o.matrix?.[days[days.length - 1]] || {};
    return Object.values(todayRow).some(c => c.k === "new" || c.k === "strengthen");
  }).length;
  const countSlope = allOpps.filter(o => o.scan_category === "SLOPE_WATCH" || (o.slope?.["3m"] != null && Number(o.slope["3m"]) > 0)).length;
  const countCarrier = allOpps.filter(o => !!o.carrier).length;

  let activeFilter = overviewUI.oppFilter;
  if (activeFilter === "persistent" && !countPersistent) activeFilter = "all";
  let shown = allOpps.slice();
  if (activeFilter === "persistent") shown = shown.filter(o => o.winActive >= Math.min(3, days.length));
  else if (activeFilter === "new") shown = shown.filter(o => Object.values(o.matrix?.[days[days.length - 1]] || {}).some(c => c.k === "new" || c.k === "strengthen"));
  else if (activeFilter === "slope") shown = shown.filter(o => o.scan_category === "SLOPE_WATCH" || (o.slope?.["3m"] != null && Number(o.slope["3m"]) > 0));
  else if (activeFilter === "carrier") shown = shown.filter(o => !!o.carrier);
  shown.sort((a, b) => (b.winActive - a.winActive) || ((Number(b.winChange) || -9) - (Number(a.winChange) || -9)));

  const cabin = elt("section", undefined, "rot-cabin");
  cabin.dataset.testid = "rot-opportunity-cabin";
  const head = elt("div", undefined, "rot-cabin-head");
  const titleWrap = elt("div", undefined, "rot-cabin-title");
  titleWrap.append(elt("h2", days.length === 1 ? "机会板块晋级与今日 5 轮盘中矩阵" : ("机会板块晋级与 " + days.length + " 天 " + (days.length * 5) + " 轮跨日矩阵")));
  const filters = elt("div", undefined, "rot-cabin-controls");
  const tabs = [
    ["all", "全部活跃 " + allOpps.length],
    ["persistent", (days.length >= 3 ? "连续 ≥3天在场 " : "窗口活跃 ") + countPersistent],
    ["new", "今日新晋加强 " + countNew],
    ["slope", "3m 斜率升温 " + countSlope],
    ["carrier", "有载体候选 " + countCarrier],
  ];
  for (const [key, label] of tabs) {
    const b = button(label, () => { overviewUI.oppFilter = key; renderOverview(); });
    b.setAttribute("aria-pressed", String(activeFilter === key));
    b.dataset.testid = "opp-filter-" + key;
    filters.append(b);
  }
  titleWrap.append(filters);

  const legend = elt("div", undefined, "rot-legend");
  for (const k of ["new","strengthen","maintain","weaken","retreat","missing"]) {
    const item = elt("span", undefined, "rot-legend-item");
    item.append(elt("span", rotPhaseChar[k], "rot-cell rot-cell-" + k), elt("span", rotPhaseWord[k]));
    legend.append(item);
  }
  head.append(titleWrap, legend);
  cabin.append(head);

  if (!shown.length) {
    cabin.append(empty("当前筛选条件下暂无机会板块"));
    return cabin;
  }

  const scroll = elt("div", undefined, "table-scroll");
  const tbl = elt("table", undefined, "rot-table");
  const trHead = tbl.createTHead().insertRow();
  trHead.append(elt("th", "板块 / 在场度 · 斜率微柱"));
  const thMx = elt("th");
  thMx.append(days.length ? rotMatrixHeader(days, mode) : elt("span", "轮次"));
  trHead.append(thMx, elt("th", "首选载体 ETF"), elt("th", "门控结论"), elt("th", "操作"));
  const tbody = tbl.createTBody();
  for (const o of shown) {
    const tr = tbody.insertRow();
    const sCell = elt("div", undefined, "rot-sector-cell");
    const sTop = elt("span", undefined, "rot-sector-name");
    sTop.append(elt("span", o.name), elt("span", o.winActive + "/" + days.length + "天", "muted"));
    if (o.scan_category === "SLOPE_WATCH") sTop.append(rotBadge("升温", "accent"));
    const meta = elt("span", undefined, "rot-sector-meta");
    meta.append(elt("span", o.winChange != null ? fmtSignedPct(o.winChange, 100) : "—", pnlTone(o.winChange)));
    if (o.slope?.["3m"] != null) meta.append(elt("span", "3m " + fmtSignedPct(o.slope["3m"], 100), pnlTone(o.slope["3m"])));
    meta.append(rotSlopeBars(o.slope));
    sCell.append(sTop, meta);
    tr.insertCell().append(sCell);

    const mxCombo = elt("div", undefined, "rot-matrix-combo");
    mxCombo.append(days.length ? rotMatrixRow(o, days, slots, mode) : elt("span","—","muted"));
    if (days.length > 1) mxCombo.append(rotMiniSpark(o.trend));
    tr.insertCell().append(mxCombo);

    const cTd = tr.insertCell();
    if (o.carrier) {
      const cc = elt("span", undefined, "rot-carrier-cell");
      cc.title = o.carrier.etf + (o.carrier.name ? " " + o.carrier.name : "");
      const nameNode = o.carrier.name ? elt("span", o.carrier.name, "muted rot-carrier-name") : "";
      if (nameNode) nameNode.title = o.carrier.name;
      cc.append(elt("span", "#" + (o.carrier.rank || 1), "rot-rank" + ((o.carrier.rank || 1) > 1 ? " is-muted" : "")),
        elt("span", o.carrier.etf, "numeric"), nameNode);
      cTd.append(cc);
    } else {
      cTd.append(elt("span", "无候选载体", "muted"));
    }

    tr.insertCell().append(rotGateBadge(o.gate));
    const opTd = tr.insertCell();
    opTd.className = "rot-op-col";
    opTd.append(rotDetailLink(o.sector_id));
  }
  scroll.append(tbl);
  cabin.append(scroll);
  return cabin;
}

function rotWindowSwitch(onPick) {
  const sw = elt("div", undefined, "rot-window-switch");
  sw.dataset.testid = "rot-window-switch";
  for (const [d, label] of [[1,"1天 (9节点)"],[3,"3天 (15轮)"],[5,"5天 (25轮)"]]) {
    const b = button(label, () => onPick(d));
    b.setAttribute("aria-pressed", String(overviewUI.days === d));
    b.dataset.testid = "rot-window-" + d;
    sw.append(b);
  }
  return sw;
}

function rotDetailChart(detail) {
  const cardEl = elt("section", undefined, "rot-cabin rot-chart-card");
  const head = elt("div", undefined, "rot-chart-head");
  const latestPt = (detail.series || []).filter(p => p.change != null).at(-1);
  head.append(elt("h2", detail.name + " · " + detail.window_days + " 天连续涨幅与超额斜率双线图"));
  const legend = elt("div", undefined, "rot-chart-legend");
  legend.append(
    elt("span", "涨幅 " + (latestPt ? fmtSignedPct(latestPt.change, 100) : "—"), "up numeric"),
    elt("span", "超额 " + (latestPt?.excess != null ? fmtSignedPct(latestPt.excess, 100) : "—"), "numeric"),
    elt("span", "底色带：市场中位数 min–max"),
  );
  head.append(legend);
  cardEl.append(head);

  const pts = detail.series || [];
  if (!pts.some(p => p.change != null)) {
    cardEl.append(empty("该板块在所选窗口内暂无连续涨跌幅数据"));
    return cardEl;
  }
  const W = 980, H = 175, padL = 44, padR = 16, padT = 16, padB = 26;
  const allVals = [];
  for (const p of pts) {
    if (p.change != null) allVals.push(p.change);
    if (p.excess != null) allVals.push(p.excess);
    if (p.low != null) allVals.push(p.low);
    if (p.high != null) allVals.push(p.high);
  }
  let min = Math.min(...allVals, 0), max = Math.max(...allVals, 0.01);
  const span = (max - min) || 0.02;
  min -= span * 0.1; max += span * 0.1;
  const x = i => padL + (W - padL - padR) * (pts.length > 1 ? i / (pts.length - 1) : 0.5);
  const y = v => H - padB - ((v - min) / (max - min)) * (H - padT - padB);
  const svg = svgElt("svg", {viewBox:`0 0 ${W} ${H}`, class:"rot-chart-svg", "aria-hidden":"true"});
  // Day stripes
  const days = detail.trade_dates || [];
  const perDay = (detail.slots || []).length || 5;
  days.forEach((d, idx) => {
    const startIdx = idx * perDay;
    const x1 = startIdx === 0 ? padL : (x(startIdx - 1) + x(startIdx)) / 2;
    const endIdx = Math.min(pts.length - 1, (idx + 1) * perDay - 1);
    const x2 = idx === days.length - 1 ? W - padR : (x(endIdx) + x(endIdx + 1)) / 2;
    if (idx % 2 === 1) svg.append(svgElt("rect", {x:x1,y:padT,width:Math.max(1,x2-x1),height:H-padT-padB,fill:"rgba(156,91,33,0.05)"}));
    const lbl = svgElt("text", {x:(x1+x2)/2,y:H-8,"text-anchor":"middle","font-size":"10.5",fill:"#6b6252"});
    lbl.textContent = rotShortDay(d) + (idx === days.length - 1 ? " 最新" : "");
    svg.append(lbl);
  });
  // Zero line
  const y0 = y(0);
  svg.append(svgElt("line", {x1:padL,y1:y0,x2:W-padR,y2:y0,stroke:"#c9bda6","stroke-dasharray":"3 3"}));
  const yZeroLbl = svgElt("text", {x:padL-6,y:y0+3,"text-anchor":"end","font-size":"10",fill:"#6b6252"});
  yZeroLbl.textContent = "0%";
  svg.append(yZeroLbl);
  // Market band
  const upper = [], lower = [];
  pts.forEach((p, i) => {
    if (p.high != null && p.low != null) { upper.push(`${x(i).toFixed(1)} ${y(p.high).toFixed(1)}`); lower.push(`${x(i).toFixed(1)} ${y(p.low).toFixed(1)}`); }
  });
  if (upper.length > 1) svg.append(svgElt("path", {d:"M" + upper.join(" L") + " L" + lower.reverse().join(" L") + " Z", fill:"rgba(156,91,33,0.10)"}));
  // Change line & excess line
  const chPts = pts.map((p, i) => p.change != null ? `${x(i).toFixed(1)},${y(p.change).toFixed(1)}` : null).filter(Boolean);
  const exPts = pts.map((p, i) => p.excess != null ? `${x(i).toFixed(1)},${y(p.excess).toFixed(1)}` : null).filter(Boolean);
  if (exPts.length > 1) svg.append(svgElt("polyline", {points:exPts.join(" "),fill:"none",stroke:"#7a4e22","stroke-width":1.6,"stroke-dasharray":"4 3"}));
  if (chPts.length > 1) svg.append(svgElt("polyline", {points:chPts.join(" "),fill:"none",stroke:"#b3341f","stroke-width":2.2,"stroke-linejoin":"round"}));
  pts.forEach((p, i) => {
    if (p.change == null) return;
    svg.append(svgElt("circle", {cx:x(i).toFixed(1),cy:y(p.change).toFixed(1),r:p.kind==="new"||p.kind==="retreat"?4:2.5,fill:p.kind==="new"?"#2f6fdb":p.kind==="retreat"?"#8e3b62":"#b3341f"}));
  });
  cardEl.append(svg);
  return cardEl;
}

function renderRotationDetail(screen) {
  const wrap = elt("div", undefined, "rot-board");
  wrap.dataset.testid = "rot-detail-view";
  const data = overviewUI.detailData;

  const bar = elt("div", undefined, "rot-detail-bar");
  const nav = elt("div", undefined, "rot-detail-nav");
  nav.append(button("← 返回轮动与机会主页", closeRotationDetail, "rot-detail-link"));
  if (data) {
    if (data.held_shortcuts?.length) {
      const hg = elt("div", undefined, "rot-shortcut-group");
      hg.append(elt("span", "持仓："));
      for (const h of data.held_shortcuts) {
        const b = button("★ " + h.name, () => openRotationDetail(h.sector_id, overviewUI.days), "rot-shortcut is-held");
        b.setAttribute("aria-pressed", String(h.sector_id === data.sector_id));
        hg.append(b);
      }
      nav.append(hg);
    }
    if (data.opportunity_shortcuts?.length) {
      const og = elt("div", undefined, "rot-shortcut-group");
      og.append(elt("span", "机会："));
      for (const o of data.opportunity_shortcuts) {
        const b = button(o.name, () => openRotationDetail(o.sector_id, overviewUI.days), "rot-shortcut");
        b.setAttribute("aria-pressed", String(o.sector_id === data.sector_id));
        og.append(b);
      }
      nav.append(og);
    }
  }
  bar.append(nav, rotWindowSwitch(d => openRotationDetail(overviewUI.detailSectorId, d)));
  wrap.append(bar);

  if (overviewUI.detailLoading) {
    const c = elt("section", undefined, "rot-cabin"); c.append(empty("正在加载板块全周期穿透数据…")); wrap.append(c);
    screen.replaceChildren(wrap);
    return;
  }
  if (overviewUI.detailError || !data) {
    const c = elt("section", undefined, "rot-cabin"); c.append(empty(overviewUI.detailError || "未取得板块详情")); wrap.append(c);
    screen.replaceChildren(wrap);
    return;
  }

  wrap.append(rotDetailChart(data));

  // 中部：左 N日×5轮 二维穿透表 + 右 选中日 AI 定性依据
  const mid = elt("div", undefined, "rot-detail-mid");
  const mCard = elt("section", undefined, "rot-cabin");
  const mh = elt("div", undefined, "rot-cabin-head");
  mh.append(elt("h2", data.trade_dates.length + " 日 × 5 轮二维穿透表"), elt("span", "点击任意交易日切换右侧定性依据", "muted"));
  mCard.append(mh);
  const mScroll = elt("div", undefined, "table-scroll");
  const mTbl = elt("table", undefined, "rot-table rot-matrix2d");
  const mHead = mTbl.createTHead().insertRow();
  mHead.append(elt("th","交易日"));
  for (const s of data.slots || []) mHead.append(elt("th", s));
  const mBody = mTbl.createTBody();
  const selDay = overviewUI.detailDay || data.trade_dates[data.trade_dates.length - 1];
  for (const day of [...data.trade_dates].reverse()) {
    const tr = mBody.insertRow();
    if (day === selDay) tr.className = "is-selected";
    tr.addEventListener("click", () => { overviewUI.detailDay = day; renderOverview(); });
    const th = elt("th", rotShortDay(day) + (day === data.trade_dates[data.trade_dates.length - 1] ? " 今日" : ""));
    th.scope = "row";
    tr.append(th);
    for (const slot of data.slots || []) {
      const cell = data.matrix?.[day]?.[slot];
      const box = elt("div", undefined, "rot-m2d-cell");
      box.append(rotCellNode(cell, 1), elt("span", cell?.ch != null ? fmtSignedPct(cell.ch, 100) : "—", pnlTone(cell?.ch)));
      tr.insertCell().append(box);
    }
  }
  mScroll.append(mTbl);
  mCard.append(mScroll);

  const nCard = elt("section", undefined, "rot-cabin");
  const nh = elt("div", undefined, "rot-cabin-head");
  nh.append(elt("h2", "选中日 · " + rotShortDay(selDay) + " 定性依据"), elt("span", "含正式轮与轻轮", "muted"));
  nCard.append(nh);
  const nList = elt("div", undefined, "rot-notes-list");
  for (const item of data.notes?.[selDay] || []) {
    const row = elt("div", undefined, "rot-note-item");
    row.append(elt("span", item.slot, "rot-note-slot"));
    row.append(item.type === "LIGHT"
      ? rotBadge(item.slot === "14:50" ? "退出轻" : "轻观察", "accent")
      : rotCellNode({c:item.char, k:item.kind, n:item.count}, 1));
    const text = item.type === "LIGHT"
      ? (item.note || (item.status === "RECORDED" ? "已记录" : "待触发"))
      : ((item.reasons || []).join("；") || (item.status === "MISSING" ? "本轮缺轮" : "状态沿用上一轮"));
    row.append(elt("span", text));
    nList.append(row);
  }
  nCard.append(nList);
  mid.append(mCard, nCard);
  wrap.append(mid);

  // 下部：左载体 ETF 穿透 + 右门控逐条核验（顶部自然流紧凑排布）
  const bottom = elt("div", undefined, "rot-detail-bottom");
  const etf = data.carrier || {};
  const eCard = elt("section", undefined, "rot-cabin");
  const eh = elt("div", undefined, "rot-cabin-head");
  eh.append(elt("h2", (etf.code ? etf.code + " " + (etf.name || "") : "载体 ETF 待绑定")),
    rotBadge(etf.role === "HELD" ? "当前持仓" : etf.role === "CANDIDATE" ? "候选载体" : "未关联", etf.role === "HELD" ? "warn" : "muted"));
  eCard.append(eh);
  const stats = elt("div", undefined, "rot-etf-stats");
  const daily = etf.daily || {};
  for (const [k, v, cls] of [
    ["最新价 / 涨幅", etf.price != null ? (fmt.num(etf.price, 3) + (etf.day_gain != null ? " (" + fmtSignedPct(etf.day_gain, 100) + ")" : "")) : "—", pnlTone(etf.day_gain)],
    ["MA20 偏离", daily.ma20_gap_pct != null ? fmtSignedPct(daily.ma20_gap_pct) : ("覆盖 " + (daily.coverage || 0) + "/20"), pnlTone(daily.ma20_gap_pct)],
    ["ATR20 波动", daily.atr20_pct != null ? daily.atr20_pct.toFixed(2) + "%" : "—", ""],
    ["盘口价差", etf.spread_pct != null ? etf.spread_pct.toFixed(3) + "%" : "—", ""],
  ]) {
    const st = elt("div", undefined, "rot-etf-stat");
    st.append(elt("span", k), elt("strong", v, cls));
    stats.append(st);
  }
  eCard.append(stats);
  const vw = elt("div", undefined, "rot-vwap-wrap");
  if ((etf.vwap_series || []).length >= 2) {
    const vs = etf.vwap_series;
    const W = 520, H = 92, pad = 8;
    const vals = vs.flatMap(p => [p.price, p.vwap]);
    let min = Math.min(...vals), max = Math.max(...vals);
    if (max === min) { max += 0.01; min -= 0.01; }
    const x = i => pad + (W - pad * 2) * (i / (vs.length - 1));
    const y = v => H - pad - ((v - min) / (max - min)) * (H - pad * 2);
    const svg = svgElt("svg", {viewBox:`0 0 ${W} ${H}`, class:"rot-chart-svg", style:"height:92px", "aria-hidden":"true"});
    svg.append(svgElt("polyline", {points:vs.map((p,i)=>x(i).toFixed(1)+","+y(p.vwap).toFixed(1)).join(" "),fill:"none",stroke:"#7a4e22","stroke-width":1.4,"stroke-dasharray":"4 3"}));
    svg.append(svgElt("polyline", {points:vs.map((p,i)=>x(i).toFixed(1)+","+y(p.price).toFixed(1)).join(" "),fill:"none",stroke:"#b3341f","stroke-width":1.8}));
    vw.append(elt("p", "日内分时 vs VWAP（最新 VWAP " + fmt.num(etf.latest_vwap, 3) + "）", "muted"), svg);
  } else {
    vw.append(elt("p", "暂无当日连续报价序列（休市或未采到 v22_quotes）", "muted"));
  }
  eCard.append(vw);
  const book = elt("div", undefined, "rot-book-grid");
  const bidRow = elt("div", undefined, "rot-book-row is-bid");
  bidRow.append(elt("span", "买一 " + (etf.bid1 ?? "—")), elt("span", etf.bid1_depth != null ? fmt.num(etf.bid1_depth, 0) + " 元" : "—"));
  const askRow = elt("div", undefined, "rot-book-row is-ask");
  askRow.append(elt("span", "卖一 " + (etf.ask1 ?? "—")), elt("span", etf.ask1_depth != null ? fmt.num(etf.ask1_depth, 0) + " 元" : "—"));
  book.append(bidRow, askRow);
  eCard.append(book);

  const gCard = elt("section", undefined, "rot-cabin");
  const gh = elt("div", undefined, "rot-cabin-head");
  const blocked = (data.checks || []).some(c => c.verdict === "BLOCK");
  gh.append(elt("h2", data.held ? "持仓退出与风控逐条核验" : "首仓准入门控逐条核验"),
    rotBadge(blocked ? "存在 BLOCK 拦截" : "无硬拦截", blocked ? "alert" : "ok"));
  gCard.append(gh);
  const gList = elt("div", undefined, "rot-gates-list");
  for (const ch of data.checks || []) {
    const row = elt("div", undefined, "rot-gate-row");
    const copy = elt("div", undefined, "rot-gate-copy");
    copy.append(elt("strong", ch.rule), elt("small", "阈值：" + ch.threshold + " ｜ 当前：" + ch.actual));
    const tone = ch.verdict === "PASS" ? "ok" : ch.verdict === "BLOCK" ? "alert" : "warn";
    row.append(copy, rotBadge(ch.verdict, tone));
    gList.append(row);
  }
  gCard.append(gList);
  bottom.append(eCard, gCard);
  wrap.append(bottom);

  screen.replaceChildren(wrap);
}

function renderOverview() {
  const view = state.view || {}, screen = $("screen");
  if (overviewUI.detailSectorId) {
    renderRotationDetail(screen);
    return;
  }
  const board = (view.rotation_board && !view.rotation_board.error) ? view.rotation_board : rotFallbackBoard(view);
  const allDays = board.all_trade_dates || board.trade_dates || [];
  const days = allDays.slice(-overviewUI.days);
  const dayReports = view.reports?.length ? view.reports[0].at.slice(0,10) : (allDays[allDays.length - 1] || null);
  const qs = view.qmt_summary;
  const held = board.held || {items:[], count:0};
  const persistentCount = (board.opportunities || []).filter(o => rotCountActiveInWindow(o, days) >= Math.min(3, days.length)).length;
  const conclText = !held.count && !board.opportunities?.length
    ? "暂无持仓与活跃机会方向"
    : ((rotRegimeWord[board.cadence?.regime] || "实盘观察") + " · " + held.holding_count + " 席在仓"
      + (held.pending_count ? " " + held.pending_count + " 席待买" : "")
      + " · 近 " + (days.length || overviewUI.days) + " 日 " + (board.opportunities?.length || 0) + " 活跃 / " + persistentCount + " 持续");

  const head = elt("div", undefined, "head rot-head"), copy = elt("div", undefined, "rot-head-copy");
  copy.append(elt("p", "基础信息 · 跨日五轮研判与盘中脉搏", "eyebrow"), elt("h1", "轮动与机会"));
  const concl = elt("p", undefined, "page-conclusion");
  concl.dataset.testid = "overview-conclusion";
  const badge = elt("span", dayReports ? "报告已保存" : "待报告", "status-badge");
  badge.dataset.testid = "overview-badge";
  concl.append(elt("span", conclText), badge);
  copy.append(concl);

  const actions = elt("div", undefined, "rot-head-actions");
  actions.append(rotWindowSwitch(d => { overviewUI.days = d; renderOverview(); }),
    button("刷新", async () => { if (await refresh()) renderOverview(); }, "rot-refresh-btn"));
  head.append(copy, actions);

  const alerts = [];
  if (qs?.incomplete_count) alerts.push("有 " + qs.incomplete_count + " 个标的缺少历史买入成本，请前往ETF穿透实盘记账补录");
  if (qs?.unconfirmed_fee_count) alerts.push("有 " + qs.unconfirmed_fee_count + " 笔成交费用为规则估算或未填，可核销确认");
  let alertBanner = null;
  if (alerts.length) {
    alertBanner = elt("div", undefined, "alert-banner");
    alertBanner.dataset.testid = "overview-alerts";
    const list = elt("div", undefined, "alert-banner-list");
    list.append(elt("strong", "实盘数据待补"), ...alerts.map(text => elt("span", text)));
    alertBanner.append(list);
  }

  const root = elt("div", undefined, "rot-board");
  root.append(head, rotCadenceStrip(board, days));
  if (alertBanner) root.append(alertBanner);
  root.append(rotTimelineCard(board, days));
  root.append(rotHeldCabin(board, days));
  root.append(rotOpportunityCabin(board, days));

  const fold = elt("details", undefined, "tech-fold");
  fold.dataset.testid = "overview-tech-fold";
  const foldBody = elt("div", undefined, "fold-body");
  const liveCard = qmtOverviewCard(qs);
  if (liveCard) foldBody.append(liveCard);
  foldBody.append(reviewReportCard(view.review_report), archiveSearch("reports"));
  fold.append(elt("summary", "实盘账户摘要、复核报告与历史检索"), foldBody);
  root.append(fold);

  screen.replaceChildren(root);
  if (reviewReportBusy(view.review_report) && !state.timer) state.timer = setTimeout(() => action(pollReviewReport), 3000);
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
  const box=elt("section",undefined,"card qmt-card");
  box.dataset.testid="qmt-card";
  const head=elt("div",undefined,"head");
  const copy=elt("div");
  copy.append(elt("h2","实盘账户与持仓摘要"),elt("p",
    qs.snapshot_at
      ? (qs.account_alias || "hermes-auto")+(qs.account_tail?"（尾号 "+qs.account_tail+"）":"")+" · "+syncStateText(qs)
      : "尚未接入 QMT 实盘只读快照","muted"));
  head.append(copy,button("进入ETF穿透实盘记账",()=>navigate("trades"),"primary"));
  box.append(head);
  if (!qs.snapshot_at && !qs.incomplete_count) {
    box.append(empty("暂无 QMT 实盘快照"));
    return box;
  }
  // 紧凑四卡 KPI：单值 16px、三值卡 14px 加宽列，单行不溢出；盈亏按 A 股红涨绿跌，费用保持墨色。
  const kpis=elt("div",undefined,"qmt-kpis");
  kpis.dataset.testid="qmt-kpis";
  const kpi=(testid,label,valueNode)=>{
    const block=elt("section",undefined,"qmt-kpi");
    block.dataset.testid=testid;
    block.append(elt("span",label,"qmt-kpi-label"),valueNode);
    return block;
  };
  const withPct=(value,ratio)=>{
    const node=elt("strong",undefined,"qmt-kpi-value numeric");
    node.append(fmt.num(value));
    if (value!=null && value!=="" && ratio!=null) node.append(elt("span","（"+pct(ratio)+"）","qmt-kpi-pct"));
    return node;
  };
  const triple=elt("strong",undefined,"qmt-kpi-value qmt-kpi-triple numeric");
  triple.append(
    elt("span",fmt.num(qs.qmt_float_profit_cny),pnlTone(qs.qmt_float_profit_cny)),
    elt("span","/","qmt-kpi-sep"),
    elt("span",fmt.num(qs.ledger_realized_pnl_cny),pnlTone(qs.ledger_realized_pnl_cny)),
    elt("span","/","qmt-kpi-sep"),
    elt("span",fmt.num(qs.total_fees_cny)));
  kpis.append(
    kpi("qmt-kpi-base","策略可用基数（元）",elt("strong",fmt.num(qs.strategy_asset_base),"qmt-kpi-value numeric")),
    kpi("qmt-kpi-position","策略持仓 / 仓位%",withPct(qs.strategy_market_value,qs.strategy_position_ratio_pct)),
    kpi("qmt-kpi-cash","可用资金 / 占比",withPct(qs.cash_available,qs.cash_ratio_pct)),
    kpi("qmt-kpi-pnl","实盘浮盈 / 已实现 / 费用（元）",triple));
  box.append(kpis);
  if (qs.top_positions?.length) {
    const reconLabels={MATCHED:"一致",TARGET_UNKNOWN:"目标待核对",RED_LIGHT_SKIPPED:"红灯未跟",TARGET_DIFF:"目标偏差",LEDGER_DIFF:"账本偏差",T1_LOCKED:"暂无可卖",NO_SNAPSHOT:"无快照"};
    const reconTones={MATCHED:"ready",TARGET_UNKNOWN:"pending",RED_LIGHT_SKIPPED:"off",TARGET_DIFF:"abnormal",LEDGER_DIFF:"abnormal",T1_LOCKED:"pending",NO_SNAPSHOT:"off"};
    const positions=table(["ETF","名称","QMT 实盘份额","市值（元）","仓位占比","浮盈（元）","状态"],qs.top_positions.map(p=>[
      p.etf,p.name ?? "—",fmt.int(p.qmt_shares),fmt.num(p.qmt_market_value),pct(p.weight_pct),
      elt("span",fmt.num(p.qmt_float_profit),"numeric "+pnlTone(p.qmt_float_profit)),
      statusDot(reconLabels[p.status] ?? p.status,reconTones[p.status] ?? "off"),
    ]),"暂无策略实盘持仓");
    positions.classList.add("qmt-positions");
    box.append(positions);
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
    panel.append(elt("p",directionFirst ? "AI依据板块方向和关联证据选择ETF。策略指标用于参考，交易条件决定是否生成入场候选。" : "推荐评价依据当轮已保存的证据；交易节点按策略周期记录。","muted"));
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
// 每个面板「结论徽标 + 3 个指标 + 口径折叠」中的三指标行：细线分栏，数值不折行。
function panoramaTrio(items) {
  const trio=elt("div",undefined,"panorama-trio");
  for (const [label,value,sub] of items) {
    const cell=elt("div",undefined,"panorama-trio-item");
    cell.append(elt("span",label,"muted"));
    cell.append(value instanceof Node ? value : elt("strong",display(value),"numeric"));
    if (sub) cell.append(elt("small",sub,"muted"));
    trio.append(cell);
  }
  return trio;
}
// 页头 KPI 条的一格：与轮动与机会的 kpi-strip 同构（衬线大数字 + 细线分栏）。
function panoramaKpi(label, valueText, tone="") {
  const block=elt("section",undefined,"card");
  block.append(elt("span",label,"muted"),elt("strong",display(valueText),"metric"+(tone?" "+tone:"")));
  return block;
}
// OCTOP v2.2.1 intraday systemic-risk light, read from the saved snapshot (no provider call).
const SYS_RISK_LABELS={NORMAL:"正常",RED:"红灯",DATA_STALE_SILENT:"数据静默"};
function renderIntradayRisk(data) {
  const {section,heading}=panoramaSection("盘中系统性风险");
  section.dataset.testid="intraday-risk";
  const state=data?.state, badge=elt("span",undefined,"panorama-badge sys-risk-"+String(state||"unknown").toLowerCase());
  badge.append(elt("span","状态"),elt("b",SYS_RISK_LABELS[state]||"暂无快照"));
  badge.dataset.testid="intraday-risk-badge";
  heading.append(badge);
  // 7 行收敛到 4 项：状态（徽标）+ 涨股占比 / 跌停 / 点亮时间（三指标）。
  const m=data?.metrics||{};
  const trio=panoramaTrio([
    ["涨股占比",panoramaRatio(m.up_ratio)],
    ["跌停家数",m.limit_down_count==null?"—":String(m.limit_down_count)],
    ["点亮时间",data?.lit_at?time(data.lit_at):"—"],
  ]);
  trio.dataset.testid="intraday-risk-trio";
  section.append(trio);
  const {fold,body}=techFold("口径与技术字段","intraday-risk-caliber");
  const list=elt("dl",undefined,"sys-risk-facts");
  const rows=[["触发条件",state==="RED"?(data.trigger||"—"):"—"],
    ["上涨板块占比",panoramaRatio(m.board_up_ratio)],["当日峰值",panoramaRatio(m.peak_up_ratio)],
    ["评估时间",data?.evaluated_at?time(data.evaluated_at):"—"]];
  if (state==="DATA_STALE_SILENT" && Array.isArray(data.stale_reasons)) rows.push(["静默原因",data.stale_reasons.join("、")||"—"]);
  for (const [k,v] of rows) list.append(elt("dt",k),elt("dd",v,"numeric"));
  body.append(list,elt("p","涨股占比与板块涨跌每分钟评估一次，读取已保存快照，不额外请求供应商。","muted"),
    panoramaSource(data ? {source:"开盘啦 018/041 · 分钟采样",observed_at:data.data_at} : null));
  section.append(fold);
  return section;
}
function renderMarketBackground(data, previous) {
  const {section,heading}=panoramaSection("市场背景");
  section.dataset.testid="market-background";
  const badge=elt("span",undefined,"panorama-badge");
  badge.append(elt("span","涨股占涨跌股"),elt("b",panoramaRatio(data?.up_ratio),"numeric"));
  badge.dataset.testid="background-badge";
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
  // 4 行图例收敛为 3 个指标：上涨 / 下跌 / 平盘；涨停、跌停作为子集小字随行。
  const trio=panoramaTrio([
    ["上涨家数",elt("strong",panoramaCount(up),"numeric up"),"涨停 "+panoramaCount(data?.limit_up_count)],
    ["下跌家数",elt("strong",panoramaCount(down),"numeric down"),"跌停 "+panoramaCount(data?.limit_down_count)],
    ["平盘家数",panoramaCount(data?.flat_count)],
  ]);
  trio.dataset.testid="background-trio";
  body.append(figure,trio); section.append(body);
  const definition=elt("details",undefined,"panorama-definition");
  definition.open=Boolean(previous?.querySelector("details")?.open);
  const summary=elt("summary","口径与来源");
  summary.dataset.control="definition";
  definition.append(summary,
    elt("p","圆环仅包含上涨和下跌家数，以两者之和为分母；涨停、跌停分别属于上涨、下跌子集，平盘单列。"),
    elt("p","交易日 "+(data?.trade_date || "—"),"numeric"),
    panoramaSource(data));
  section.append(definition);
  return section;
}
function renderMarketRegime(data) {
  const names=(data?.indexes || []).map(item=>item.name).join(" + ");
  const {section,heading}=panoramaSection("大盘三档");
  section.dataset.testid="market-regime";
  const days=Array.isArray(data?.days)?data.days:[];
  const {fold,body:caliberBody}=techFold("口径与技术字段","regime-caliber");
  if (!days.length) {
    section.append(empty("暂无已保存的指数日K线，收盘后采集到数据即显示"));
    caliberBody.append(panoramaSource(data,true));
    section.append(fold);
    return section;
  }
  const latest=days[days.length-1],[latestName,latestTone]=regimes[latest.market_regime] || ["数据不足","missing"];
  const badge=elt("span",undefined,"panorama-badge");
  badge.append(elt("span",latest.trade_date+" 收盘"),elt("b",latestName,"regime-text-"+latestTone));heading.append(badge);
  const indexes=latest.indexes||[],above=indexes.filter(item=>item.above_ma20===true).length;
  const trio=panoramaTrio([
    ["最新档位",elt("strong",latestName,"regime-text-"+latestTone)],
    ["量能比",latest.volume_ratio==null?"—":Number(latest.volume_ratio).toFixed(2)],
    ["MA20上方",indexes.length?above+" / "+indexes.length:"—"],
  ]);
  trio.dataset.testid="regime-trio";
  section.append(trio);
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
  section.append(chart);
  caliberBody.append(
    elt("p","每个交易日收盘后判定一次，用于下一交易日买入成交的 v2 周期。量能比为近5日均额除以近20日均额；↗ / ↘ 表示 MA20 较5个交易日前上升 / 未上升。数据不足的交易日不判档。"),
    elt("p","判定指数："+(names || "指数日K线")+" · 近5个交易日收盘。","muted"),
    panoramaSource(data,true));
  section.append(fold);
  return section;
}
function renderMarketTurnover(data, previous) {
  const {section,heading}=panoramaSection("市场成交");
  section.dataset.testid="market-turnover";
  if (data?.trade_date) heading.append(elt("span",data.trade_date+" · 北京时间","panorama-badge numeric"));
  const slotTimes=["09:35","10:35","11:35","13:05","14:05","15:00"];
  const slots=Array.isArray(data?.slots)?data.slots:[];
  const current=slotTimes.includes(panoramaUI.slot) ? panoramaUI.slot : slotTimes.includes(data?.default_slot)?data.default_slot:"15:00";
  const selected=slots.find(s=>s.time===current);
  const controls=elt("div",undefined,"toolbar panorama-slots"); controls.setAttribute("role","group"); controls.setAttribute("aria-label","累计成交额采样时段（北京时间）");
  for (const value of slotTimes) {
    const control=button(value,()=>{
      panoramaUI.slot=value;
      const replacement=renderMarketTurnover(data,section); section.replaceWith(replacement);
      replacement.querySelector('[data-slot="'+value+'"]').focus({preventScroll:true});
    });
    control.dataset.slot=value;control.dataset.control=value;
    control.setAttribute("aria-pressed",String(current===value));controls.append(control);
  }
  section.append(controls);
  const strip=elt("div",undefined,"turnover-metrics");
  strip.dataset.testid="turnover-trio";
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
  const {fold,body}=techFold("口径与技术字段","turnover-caliber");
  fold.open=Boolean(previous?.querySelector(".tech-fold")?.open);
  body.append(
    elt("p",(data?.scope || "沪深A股")+"：上证A股指数与深证A股指数成交额合计；按同一时点比较累计成交额。"),
    elt("p","采样时段为北京时间 "+slotTimes.join(" / ")+"；15:00 为收盘成交额，11:35 为上午收盘累计。","muted"),
    panoramaSource({...data,observed_at:currentPoint?.observed_at || null,collected_at:currentPoint?.collected_at || null},current==="15:00"));
  section.append(fold);
  return section;
}
function renderGlobalIndices(data, previous) {
  const {section,heading}=panoramaSection("全球指数");
  section.dataset.testid="global-indices";
  const items=Array.isArray(data?.items)?data.items:[];
  const upN=items.filter(item=>panoramaTone(item.return_ratio)==="up").length;
  const downN=items.filter(item=>panoramaTone(item.return_ratio)==="down").length;
  const badge=elt("span",undefined,"panorama-badge");
  badge.append(elt("span","行情"),elt("b",items.length+" 项","numeric"));
  heading.append(badge);
  const trio=panoramaTrio([["上涨",upN],["下跌",downN],["平 / 缺失",items.length-upN-downN]]);
  trio.dataset.testid="global-trio";
  section.append(trio);
  const groups=elt("div",undefined,"global-sections");
  const expanded=new Set(Array.from(previous?.querySelectorAll('[aria-expanded="true"]') || [],node=>node.dataset.control));
  // 4 组默认只展开第一组；重绘时沿用上一次展开的组。
  const openGroups=new Set(Array.from(previous?.querySelectorAll("[data-group]") || []).filter(node=>node.open).map(node=>node.dataset.group));
  let groupIndex=0;
  for (const [group,label] of [["全球股指","全球大盘指数"],["股指期货","股指期货"],["全球商品","全球商品"],["汇率","汇率与美元指数"]]) {
    const part=elt("details",undefined,"global-section global-group"),rows=items.filter(item=>item.group===group);
    part.dataset.group=group;
    part.open=openGroups.size?openGroups.has(group):groupIndex===0;
    const groupHeading=elt("summary",undefined,"global-heading");groupHeading.append(elt("h3",label),elt("span",rows.length+" 项","muted"));part.append(groupHeading);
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
    groups.append(part);groupIndex++;
  }
  section.append(groups);
  const {fold,body}=techFold("口径与技术字段","global-caliber");
  body.append(elt("p","红涨 · 绿跌 · 灰平/缺失。点击指数卡片查看报价与数据时间。"),panoramaSource(data));
  section.append(fold);
  return section;
}
async function renderMarket() {
  if (panoramaUI.reload) return panoramaUI.reload();
  const token=state.token, refreshButton=button("刷新行情",()=>load(true),"primary");
  // 第一层：页头一行结论 + 短状态徽标 + ≤4 个 KPI，随快照刷新。
  const head=elt("div",undefined,"head"),copy=elt("div");
  copy.append(elt("p","市场与板块 · 大盘全景","eyebrow"),elt("h1","大盘全景"));
  const concl=elt("p",undefined,"page-conclusion");concl.dataset.testid="panorama-conclusion";
  const conclText=elt("span","行情快照读取中");
  const badge=elt("span","待核验","status-badge badge-pending");badge.dataset.testid="panorama-badge";
  concl.append(conclText,badge);copy.append(concl);
  head.append(copy,refreshButton);
  const kpiStrip=elt("div",undefined,"kpi-strip");kpiStrip.dataset.testid="panorama-kpis";
  const body=elt("div",undefined,"panorama");
  const notice=elt("p","","panorama-notice");notice.hidden=true;notice.setAttribute("role","status");
  const panels=[
    ["background","市场背景",renderMarketBackground],["intraday_risk","盘中系统性风险",renderIntradayRisk],
    ["regime","大盘三档",renderMarketRegime],
    ["turnover","市场成交",renderMarketTurnover],["global_indices","全球指数",renderGlobalIndices],
  ];
  const signatures=[];
  function paintHead(data) {
    const risk=data?.intraday_risk, bg=data?.background;
    const regimeDays=Array.isArray(data?.regime?.days)?data.regime.days:[];
    const latest=regimeDays.length?regimeDays[regimeDays.length-1]:null;
    const regimeName=latest?(regimes[latest.market_regime]?.[0]||"数据不足"):null;
    const upRatio=panoramaRatio(bg?.up_ratio);
    let text,tone;
    if (risk?.state==="RED"){text="盘中红灯点亮，防范系统性风险";tone="abnormal";}
    else if (risk?.state==="DATA_STALE_SILENT"){text="盘中数据静默，风险灯待核验";tone="pending";}
    else if (!data){text="行情快照待更新";tone="pending";}
    else if (regimeName&&regimeName!=="数据不足"){text="大盘"+regimeName+"，涨股占比 "+upRatio;tone="ready";}
    else {text="涨股占比 "+upRatio+"，档位待收盘判定";tone="ready";}
    conclText.textContent=text;
    badge.textContent={abnormal:"异常",pending:"待核验",ready:"就绪"}[tone];
    badge.className="status-badge badge-"+tone;
    const limitDown=risk?.metrics?.limit_down_count ?? bg?.limit_down_count;
    const slots=Array.isArray(data?.turnover?.slots)?data.turnover.slots:[];
    const closeSlot=slots.find(s=>s.time==="15:00")||slots.find(s=>s.time===data?.turnover?.default_slot)||slots[slots.length-1];
    kpiStrip.replaceChildren(
      panoramaKpi("涨股占比",upRatio),
      panoramaKpi("跌停家数",limitDown==null?"—":String(limitDown),panoramaNumber(limitDown)>0?"abnormal":""),
      panoramaKpi("大盘档位",regimeName||"—"),
      panoramaKpi("两市成交（亿元）",panoramaAmount(closeSlot?.current_amount_cny)),
    );
  }
  function draw(data) {
    paintHead(data);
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
  else {
    paintHead(null);
    for (const [,name] of panels) {
      const {section}=panoramaSection(name);
      section.append(elt("div","正在读取已保存行情…","panorama-loading"));body.append(section);
    }
  }
  $("screen").replaceChildren(head,kpiStrip,notice,body);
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
  // 摘要 4 个指标收成一行状态条，不再占四张大卡。
  const bar=elt("div",undefined,"sector-status-bar");bar.dataset.testid="sectors-status-bar";
  const stat=(label,value)=>{const item=elt("span",undefined,"sector-status-item");item.append(elt("span",label),elt("b",display(value),"numeric"));return item;};
  bar.append(stat("交易日",market?.trade_date),stat("板块数",panoramaCount(market?.quality?.board_count)),
    stat("ETF 报价数",panoramaCount(market?.quality?.etf_quote_count)),stat("ETF 快照成交额（亿元）",panoramaAmount(market?.etf_amount_cny)));
  group.append(bar);
  const panes=elt("div",undefined,"split sector-etf-panels"),breadth=card("板块涨跌分布"),leaders=card("涨幅靠前板块");
  const counts=market?.counts || {},total=Object.values(counts).reduce((sum,value)=>sum+(panoramaNumber(value)||0),0);
  for(const key of ["up","down","flat","unknown"]){
    const value=panoramaNumber(counts[key]),row=elt("div",undefined,"bar-row");
    const barEl=elt("progress",undefined,"sector-breadth-"+key);barEl.max=total||1;barEl.value=value||0;
    barEl.setAttribute("aria-label",labels[key]+"板块");
    row.append(elt("span",labels[key]),barEl,elt("span",panoramaCount(value),"numeric"));breadth.append(row);
  }
  const rows=Array.isArray(market?.leaders)?market.leaders:[];
  leaders.append(table(["板块","涨跌幅"],rows.map(row=>[
    row.name || row.id,elt("span",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio))
  ]),"暂无已保存板块涨跌数据"));
  panes.append(breadth,leaders);group.append(panes);
  const {fold,body}=techFold("口径与来源","sectors-caliber");
  body.append(elt("p","ETF 成交额按当前快照中的 "+panoramaCount(market?.etf_amount_count)+" 只有效报价汇总；板块涨跌分布以已保存板块计数为准。"),
    elt("p","关联来自已保存报告，展开可查看报告时间。","muted"),panoramaSource(market));
  group.append(fold);
  return group;
}
function sectorEtfRows(items,kind) {
  const isEtf=kind==="etfs";
  // 表格 ≤5 列：来源与时间并入标识列行内折叠；ETF 成交量并入成交额单元格。
  const columns=isEtf?["ETF / 代码","报价（元）","涨跌幅","成交额（亿元）","已存报告关联"]:["板块 / 标识","涨跌幅","板块强度","已存报告关联"];
  const rows=items.map(row=>{
    const identity=elt("div",undefined,"sector-etf-identity"),code=row.code || row.id;
    identity.append(elt("strong",row.name || code || "—"),elt("span",row.name?(code || "—"):"名称待补",row.name?"numeric muted":"muted"));
    const provenance=elt("details",undefined,"sector-etf-provenance");
    provenance.dataset.code=code;
    provenance.append(elt("summary","来源与时间"),elt("p",row.source || "来源未提供"),
      elt("p",row.observed_at?"数据时间 "+time(row.observed_at):"数据时间未提供","numeric"));
    if(row.collected_at)provenance.append(elt("p","采集时间 "+time(row.collected_at),"numeric"));
    identity.append(provenance);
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
      values.push(cellStack(panoramaAmount(row.amount_cny),volume===null?"成交量待补":"量 "+(volume/1e4).toLocaleString("zh-CN",{maximumFractionDigits:2})+" 万份"));
    }else values.push(elt("span",display(row.strength),"numeric"));
    values.push(association);
    return values;
  });
  const content=table(columns,rows,"没有匹配的"+(isEtf?"ETF 报价":"板块")+"，可调整名称或代码重新搜索。");
  content.classList.add("sector-etf-results");
  content.dataset.testid="sectors-results";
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
  // 第一层：页头一行结论 + 短状态徽标（去掉套话副标题），随快照刷新。
  const head=elt("div",undefined,"head"),copy=elt("div");
  copy.append(elt("p","市场与板块 · 板块与 ETF","eyebrow"),elt("h1","板块与 ETF"));
  const concl=elt("p",undefined,"page-conclusion");concl.dataset.testid="sectors-conclusion";
  const conclText=elt("span","板块行情读取中");
  const badge=elt("span","待核验","status-badge badge-pending");badge.dataset.testid="sectors-badge";
  concl.append(conclText,badge);copy.append(concl);
  head.append(copy,reload);
  panel.append(tabs,form,notice,results,pagination);pageRoot.append(head,summary,panel);screen.replaceChildren(pageRoot);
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
      const counts=data.summary?.counts||{},up=panoramaNumber(counts.up),down=panoramaNumber(counts.down);
      conclText.textContent=up!==null?"上涨 "+panoramaCount(up)+" 个板块，下跌 "+panoramaCount(down)+" 个":"板块行情待更新";
      badge.textContent=data.summary?"就绪":"待核验";badge.className="status-badge"+(data.summary?"":" badge-pending");
      sectorEtfUI.page=data.page;
      const pages=Math.max(1,data.pages || Math.ceil(data.total/data.page_size));
      pageLabel.textContent="共 "+panoramaCount(data.total)+" 项 · 第 "+data.page+" / "+pages+" 页";
      notice.hidden=true;previous.disabled=data.page<=1;next.disabled=data.page>=pages;
      $("freshness").textContent=data.summary?.observed_at?"行情观测 "+time(data.summary.observed_at):"数据时间见各条目";
    }catch(error){
      if(request!==sectorEtfUI.request || state.page!=="sector-etf" || token!==state.token || !pageRoot.isConnected)return;
      results.replaceChildren();pageLabel.textContent="";
      conclText.textContent="板块行情读取失败";badge.textContent="待核验";badge.className="status-badge badge-pending";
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
    const detail=table(["盘后评分 / 行情",...model.days.map(day=>day.slice(5))],rows,"暂无历史明细");detail.classList.add("lr-history-table");
    const {fold,body:detailBody}=techFold("逐日明细","lr-history-detail");detailBody.append(detail);
    content.append(fold);scroll.append(content);chart.append(scroll);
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
  // 第一层：4 个 KPI。第二层：形态结论 + 30 日趋势 + 批次说明。第四层：分项/指标/板块表下沉折叠。
  body.append(metrics([["结构分",researchNumber(row.setup_score,1)],["批次收盘价（元）",researchNumber(row.close)],["日涨跌幅",panoramaRatio(row.return_ratio,true)],["评分状态",lrStatus(row.status)]]));
  if(row.structure){
    const structure=row.structure,pattern=card((structure.label || "转强形态")+" · "+(structure.stage_label || display(structure.stage)));
    pattern.append(metrics([["LEFT",researchNumber(structure.left_score,1)],["RIGHT",researchNumber(structure.right_score,1)],["RIGHT两日净增",researchNumber(structure.right_gain_2d,1)],["LEFT前5日峰值",researchNumber(structure.left_peak,1)]]));
    const confirmed=elt("ul");for(const reason of researchStrings(structure.reasons))confirmed.append(elt("li",reason));pattern.append(confirmed);
    if(structure.pending_confirmations?.length){const pending=elt("div",undefined,"lr-pending");pending.append(elt("strong","待确认条件"));const list=elt("ul");for(const reason of researchStrings(structure.pending_confirmations))list.append(elt("li",reason));pending.append(list);pattern.append(pending);}
    body.append(pattern);
  }
  const history=card("近期趋势"),historyNotice=elt("p","正在读取近30个交易日…","muted");historyNotice.setAttribute("role","status");history.append(historyNotice);body.append(history);
  const reason=card("批次说明"),reasons=[...new Set(researchStrings(row.reasons).map(lrReason))];
  if(row.note)reason.append(elt("p",researchStrings(row.note).join("\n"),"details"));
  if(reasons.length){const list=elt("ul");for(const line of reasons)list.append(elt("li",line));reason.append(list);}
  if(!row.note&&!reasons.length)reason.append(empty("该批次未保存文字说明"));
  body.append(reason);
  const {fold,body:caliberBody}=techFold("口径与技术字段","lr-detail-caliber");
  const parts=card("结构分构成"),source=row.subscores || {},values=source.parts || {},weights=source.weights || {};
  parts.append(table(["已保存分项","分项分","权重"],Object.entries(values).map(([key,value])=>[lrPartNames[key] || key,researchNumber(value,1),panoramaRatio(weights[key])]),"该批次未保存分项数值"));
  const evidence=card("指标与来源");
  evidence.append(table(["项目","已保存值"],[
    ["量比",researchNumber(row.volume_ratio)],["换手率",panoramaRatio(row.turnover_ratio)],
    ["评分状态",lrStatus(row.status)],["评分日期",row.trade_date],["策略版本",idNode(row.version_id)],
    ["日线条数",panoramaCount(row.quality?.daily_count)],["完整周线",panoramaCount(row.quality?.completed_weeks)],
    ["板块五日收益",typeof row.quality?.sector_return_available==="boolean"?(row.quality.sector_return_available?"已有资料":"资料待补"):"—"],
    ["数据时间",time(row.observed_at)],["发布时间",time(row.published_at)],["来源",row.source],["记录编号",idNode(row.assessment_id)],
  ],"暂无指标"));
  const sectors=card("已存板块关联");
  sectors.append(table(["板块","成员日期","来源 / 批次"],(row.sectors || []).map(item=>[item.name || item.id,item.membership_date,[item.source,item.source_batch].filter(Boolean).join(" · ") || "—"]),"该记录暂无已保存的板块关联"));
  caliberBody.append(parts,evidence,sectors);
  body.append(fold);dialog.append(head,body);parent.append(dialog);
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
  const structureMode=items.some(row=>row.structure),columns=["排名","股票 / 代码","批次收盘（元）","日涨跌幅",structureMode?"LEFT / RIGHT":"结构分",structureMode?"形态进展":"量比 / 换手率","详情"];
  const rows=items.map((row,index)=>{
    const identity=elt("div",undefined,"sector-etf-identity");identity.append(elt("strong",row.name || row.ts_code),elt("span",row.ts_code,"muted numeric"));
    // 评分日期与版本号并入 tooltip，不再单独成列。
    identity.title="评分日期 "+display(row.trade_date)+" · 版本 "+display(row.version_id);
    const activity=elt("div",undefined,"lr-cell-stack");activity.append(elt("span",researchNumber(row.volume_ratio)+" 倍"),elt("span",panoramaRatio(row.turnover_ratio),"muted"));
    const scores=structureMode?elt("div",undefined,"lr-dual-score"):lrScore(row),progress=structureMode?elt("div",undefined,"lr-cell-stack"):activity;
    if(structureMode){const structure=row.structure || {};scores.append(elt("span","L "+researchNumber(structure.left_score,1)+" · R "+researchNumber(structure.right_score,1),"numeric"),elt("small","RIGHT两日净增 "+researchNumber(structure.right_gain_2d,1),"muted"));progress.append(tag(structure.stage_label || (structure.stage==="CONFIRMED"?"条件齐备":"观察中")),elt("span",panoramaCount(structure.confirmed_count)+" / "+panoramaCount(structure.confirmation_total)+" 项确认","muted"));}
    return [elt("span",String((lrUI.page-1)*20+index+1),"numeric muted"),identity,elt("span",researchNumber(row.close),"numeric"),elt("span",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio)),scores,progress,button("详情与趋势",()=>showLrDetail(row,parent))];
  });
  const result=table(columns,rows,mode==="ALL"?"所选日期、家族和搜索条件下暂无已保存评分":"暂无匹配结果");
  result.dataset.testid="lr-results";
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
  const applied=elt("div",undefined,"pill-row lr-applied");
  parameters.append(parameterHeading,parameterForm,applied,parameterNotice,elt("p","LEFT峰值用于优先参考；RIGHT需近2日净增达标且最新一天回升。形态结果按RIGHT结构分降序排列。","lr-parameter-note muted"));
  parameterForm.addEventListener("submit",event=>{event.preventDefault();if(!parameterForm.reportValidity())return;lrUI.parameters={min_left:Number(parameterInputs.min_left.value),min_right_gain:Number(parameterInputs.min_right_gain.value),max_ma20_distance:Number(parameterInputs.max_ma20_distance.value)/100};lrUI.page=1;action(load);});
  for(const node of Object.values(parameterInputs))node.addEventListener("input",()=>{parameterNotice.textContent="参数尚未应用，榜单仍使用已应用条件。";});
  const tabs=elt("div",undefined,"toolbar tabs");tabs.setAttribute("role","group");tabs.setAttribute("aria-label","评分家族");
  for(const [family,label] of [["LEFT","LEFT 左侧结构"],["RIGHT","RIGHT 右侧启动"]]){
    const tab=button(label,()=>{lrUI.family=family;lrUI.structure_mode="ALL";mode.value="ALL";lrUI.page=1;return load();});
    tab.dataset.family=family;tab.setAttribute("aria-pressed",String(lrUI.family===family&&lrUI.structure_mode==="ALL"));tabs.append(tab);
  }
  const pager=elt("div",undefined,"sector-etf-pagination lr-pagination"),pageLabel=elt("span","","muted"),previous=button("上一页",()=>{lrUI.page=Math.max(1,lrUI.page-1);return load();}),next=button("下一页",()=>{lrUI.page++;return load();});pager.append(pageLabel,previous,next);
  const reload=button("刷新评分",()=>load());
  const coverage=elt("div",undefined,"lr-coverage");
  // 第一层：页头一行结论 + 短状态徽标（去掉套话副标题），随榜单刷新。
  const head=elt("div",undefined,"head"),copy=elt("div");
  copy.append(elt("p","基础信息 · LEFT / RIGHT","eyebrow"),elt("h1","LEFT / RIGHT"));
  const concl=elt("p",undefined,"page-conclusion");concl.dataset.testid="lr-conclusion";
  const conclText=elt("span","盘后评分读取中");
  const badge=elt("span","待核验","status-badge badge-pending");badge.dataset.testid="lr-badge";
  concl.append(conclText,badge);copy.append(concl);
  head.append(copy,reload);
  panel.append(tabs,form,parameters,batch,coverage,notice,issues,results,pager);root.append(head,summary,panel);$("screen").replaceChildren(root);
  function active(request){return request===lrUI.request&&token===state.token&&state.page==="left-right"&&root.isConnected;}
  async function load(){
    clearTimeout(lrUI.timer);if(!root.isConnected||token!==state.token)return;const request=++lrUI.request;
    parameters.hidden=lrUI.structure_mode==="ALL";for(const child of tabs.children)child.setAttribute("aria-pressed",String(child.dataset.family===lrUI.family&&lrUI.structure_mode==="ALL"));
    // 已应用阈值改用 3 个短 pill，去掉「已应用：LEFT峰值…」整句。
    applied.replaceChildren(pill("LEFT峰值 ≥ "+lrUI.parameters.min_left,"muted"),pill("RIGHT净增 ≥ "+lrUI.parameters.min_right_gain,"muted"),pill("MA20偏离 ≤ "+researchNumber(lrUI.parameters.max_ma20_distance*100,0)+"%","muted"));
    parameterNotice.textContent="";
    notice.textContent=lrUI.structure_mode==="ALL"?"正在读取已发布评分…":"正在全市场筛选形态（首次计算约需数秒）…";notice.hidden=false;notice.classList.remove("error");results.setAttribute("aria-busy","true");previous.disabled=next.disabled=reload.disabled=submit.disabled=true;
    try{
      const data=await api(apiRoot+"/left-right-info?"+new URLSearchParams({family:lrUI.structure_mode==="ALL"?lrUI.family:"RIGHT",structure_mode:lrUI.structure_mode,...lrUI.parameters,trade_date:lrUI.trade_date,q:lrUI.q,page:String(lrUI.page),page_size:"20"}));if(!active(request))return;
      const s=data.summary || {},upCount=panoramaNumber(s.up_count),returnCount=panoramaNumber(s.valid_return_count),ratio=returnCount>0&&upCount!==null?upCount/returnCount:null;
      const strip=metrics([["已保存候选",panoramaCount(s.total)],["最高结构分",researchNumber(s.max_score,1)],["上涨占比",panoramaRatio(ratio)],["涨幅 ≥ 9.5%",panoramaCount(s.high_return_count)]]);
      strip.classList.add("kpi-strip");strip.dataset.testid="lr-kpis";summary.replaceChildren(strip);
      conclText.textContent=lrUI.structure_mode==="ALL"?(lrUI.family+" 结构分榜 · "+panoramaCount(s.total)+" 个候选"):("转强形态匹配 "+panoramaCount(data.structure_counts?.matched)+" 只");
      badge.textContent="就绪";badge.className="status-badge";
      date.replaceChildren(...[["","最新已发布日期"],...(data.available_dates || []).map(day=>[day,day])].map(([value,label])=>{const item=elt("option",label);item.value=value;return item;}));date.value=lrUI.trade_date;
      // 批次行只留评分日期与有效评分；版本号与发布时间下沉到 tooltip。
      batch.textContent="评分日期 "+display(data.selected_trade_date)+" · 有效评分 "+panoramaCount(s.valid_score_count)+" / "+panoramaCount(s.total)+" · "+(lrUI.structure_mode==="ALL"?lrUI.family:"RIGHT")+"结构分降序";
      batch.title="版本 "+display(data.batch?.version_id)+" · 发布 "+time(data.batch?.published_at);
      // coverage 长串改 3 个 pill + 折叠口径。
      const counts=data.structure_counts;coverage.hidden=!counts;coverage.replaceChildren();
      if(counts){
        const pills=elt("div",undefined,"pill-row");
        pills.append(pill("底池 "+panoramaCount(counts.universe),"brand"),pill("匹配 "+panoramaCount(counts.matched),"info"),pill("条件齐备 "+panoramaCount(counts.confirmed),"muted"));
        const {fold,body}=techFold("覆盖口径","lr-coverage-fold");
        body.append(elt("p","可判定 "+panoramaCount(counts.evaluated)+" · 资料待补 "+panoramaCount(counts.insufficient)+" · 观察中 "+panoramaCount(counts.watch),"numeric"));
        coverage.append(pills,fold);
      }
      lrUI.page=data.page;results.replaceChildren(lrRows(data.items || [],root,lrUI.structure_mode));issues.replaceChildren(researchIssues([...(data.issues || []),...(data.insufficient_reasons || []).map(item=>lrReason(item.reason)+" · "+panoramaCount(item.count)+"只")]));
      const pages=Math.max(1,data.pages || 0);pageLabel.textContent="共 "+panoramaCount(data.total)+" 项 · 第 "+data.page+" / "+pages+" 页";previous.disabled=data.page<=1;next.disabled=data.page>=pages;notice.hidden=true;
      $("freshness").textContent="盘后评分 "+display(data.selected_trade_date);
    }catch(error){if(!active(request))return;results.replaceChildren();summary.replaceChildren();issues.replaceChildren();batch.textContent="";coverage.replaceChildren();coverage.hidden=true;pageLabel.textContent="";conclText.textContent="盘后评分读取失败";badge.textContent="待核验";badge.className="status-badge badge-pending";notice.textContent=error?.message || "评分读取失败，请重新搜索或刷新。";notice.classList.add("error");}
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
  // 重建前记住各列展开状态，切换板块/指标后不收起已展开的股票组与口径。
  const openFolds=new Set();
  for(const node of canvas.querySelectorAll(".hot-day-fold"))if(node.open)openFolds.add(node.dataset.fold+":"+node.dataset.day);
  const track=elt("div",undefined,"hot-track"),columns=elt("div",undefined,"hot-columns");
  track.append(hotSectorChart(days,hotUI.selected,hotUI.metric));
  for(const day of days){
    const column=elt("section",undefined,"hot-day-column"),header=elt("header",undefined,"hot-day-heading");
    const latest=day.trade_date===data.latest_trade_date,today=day.trade_date===data.today_shanghai,boardOnly=latest||today||day.stock_mode!=="HISTORICAL_LR";
    header.append(elt("h3",day.trade_date),tag(boardOnly?(latest?"最新 · 仅板块":"当日 · 仅板块"):"历史归档"));
    column.append(header);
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
    const sector=(day.top_sectors || []).find(item=>item.sector_id===hotUI.selected);
    // 第三层：历史归档列的 LEFT / RIGHT 股票组默认收起，点击展开。
    if(!boardOnly){
      const stockFold=elt("details",undefined,"hot-stock-fold hot-day-fold");
      stockFold.dataset.testid="hot-stock-fold";stockFold.dataset.fold="stocks";stockFold.dataset.day=day.trade_date;
      stockFold.open=openFolds.has("stocks:"+day.trade_date);
      stockFold.append(elt("summary","LEFT / RIGHT 股票组 · "+panoramaCount(sector?.group_totals?.LEFT)+" / "+panoramaCount(sector?.group_totals?.RIGHT)+" 只"));
      const stocks=elt("div",undefined,"hot-stocks");
      for(const [family,threshold] of [["LEFT",75],["RIGHT",70]]){
        const group=elt("section",undefined,"hot-stock-group"),items=sector?.stock_groups?.[family] || [];
        group.append(elt("h4",family+" ≥ "+threshold+" 分 · "+panoramaCount(sector?.group_totals?.[family])+" 只"));
        for(const row of items){const item=button("",()=>showLrDetail(row,root),"hot-stock-card"),copy=elt("span",undefined,"hot-stock-identity"),scores=elt("span",undefined,"hot-stock-values");const memberDate=(row.sectors || []).filter(link=>link.id===sector.sector_id&&link.membership_date&&link.membership_date<=row.trade_date).map(link=>link.membership_date).sort().at(-1);copy.append(elt("strong",row.name || row.ts_code),elt("small",row.ts_code,"numeric muted"));item.title="成员关系 "+display(memberDate);scores.append(elt("b",researchNumber(row.setup_score,1)+" 分","numeric"),elt("small",panoramaRatio(row.return_ratio,true),"numeric "+panoramaTone(row.return_ratio)));item.append(copy,scores);group.append(item);}
        if(!items.length)group.append(elt("p",!sector?"该板块未在当日展示范围内":!day.score_trade_date?"该日暂无已保存评分":"暂无有效关联且达标的评分记录","hot-stock-empty"));stocks.append(group);
      }
      stockFold.append(stocks);column.append(stockFold);
    }
    // 第四层：每列只留一个口径折叠，来源/采样/覆盖/评分日/成员关系口径/板块涨跌统一下沉。
    const {fold,body:caliber}=techFold("口径与技术字段","hot-day-caliber");
    fold.classList.add("hot-day-fold");fold.dataset.fold="caliber";fold.dataset.day=day.trade_date;
    fold.open=openFolds.has("caliber:"+day.trade_date);
    caliber.append(elt("p","采样 "+time(day.source_observed_at)+" · 来源 "+display(day.source)),
      elt("p","采集 "+time(day.collected_at)+" · 覆盖 "+panoramaCount(day.coverage?.loaded)+" / "+panoramaCount(day.coverage?.reported_total)));
    const batches=elt("p","源批次 ");
    if((day.source_batches || []).length)for(const batch of day.source_batches)batches.append(idNode(batch));else batches.append("—");
    caliber.append(batches);
    caliber.append(elt("p",boardOnly?"最新交易日与当天仅展示板块，不含历史 LEFT / RIGHT 股票。":"盘后评分 "+display(day.score_trade_date)+" · 按评分日及之前最新已存成员关系筛选，结构分降序，每组最多 5 只。"));
    if(sector)caliber.append(elt("p","板块涨跌 "+panoramaRatio(sector.return_ratio,true)+" · 数据时间 "+time(sector.observed_at)));
    column.append(fold);columns.append(column);
  }
  track.append(columns);canvas.replaceChildren(track);
}
async function renderHotSectors() {
  const token=state.token,root=elt("div",undefined,"hot-page"),panel=card("多日板块对照"),summary=elt("div",undefined,"research-batch"),issues=elt("div"),notice=elt("p","正在读取已保存板块…","sector-etf-notice");notice.setAttribute("role","status");
  const search=input("search","q");search.value=hotUI.q;search.maxLength=80;search.placeholder="搜索板块名称或代码";
  const days=select("days",[["5","近 5 个交易日"],["10","近 10 个交易日"],["20","近 20 个交易日"]]),limit=select("limit",[["10","每列前 10"],["20","每列前 20"],["50","每列前 50"]]);days.value=hotUI.days;limit.value=hotUI.limit;
  const form=elt("form",undefined,"hot-filters"),submit=elt("button","搜索","primary");submit.type="submit";form.append(field("板块名称或代码",search),field("历史范围",days),field("显示数量",limit),submit);
  const toolbar=elt("div",undefined,"toolbar tabs"),heading=elt("h3","","hot-selected-title"),canvas=elt("div",undefined,"hot-canvas");canvas.tabIndex=0;canvas.setAttribute("role","region");canvas.setAttribute("aria-label","热门板块多日对照，可横向滚动");
  for(const [key,label] of [["strength_raw","强度曲线"],["net_cny","净额曲线"]]){const tab=button(label,()=>{hotUI.metric=key;for(const child of toolbar.children)child.setAttribute("aria-pressed",String(child.dataset.metric===key));if(hotUI.data){const scroll=canvas.scrollLeft;renderHotBoard(hotUI.data,root,canvas,heading);canvas.scrollLeft=scroll;}});tab.dataset.metric=key;tab.setAttribute("aria-pressed",String(key===hotUI.metric));toolbar.append(tab);}
  const reload=button("刷新板块",()=>load());
  // 第一层：页头一行结论 + 短状态徽标 + ≤4 个 KPI，随快照刷新。
  const head=elt("div",undefined,"head"),copy=elt("div");
  copy.append(elt("p","基础信息 · 热门板块","eyebrow"),elt("h1","热门板块"));
  const concl=elt("p",undefined,"page-conclusion");concl.dataset.testid="hot-conclusion";
  const conclText=elt("span","板块快照读取中");
  const badge=elt("span","待核验","status-badge badge-pending");badge.dataset.testid="hot-badge";
  concl.append(conclText,badge);copy.append(concl);
  head.append(copy,reload);
  const kpiStrip=elt("div",undefined,"kpi-strip");kpiStrip.dataset.testid="hot-kpis";
  function paintHead(data){
    const saved=data?.days || [],latestDay=saved.find(day=>day.trade_date===data?.latest_trade_date)||saved[0];
    const top=(latestDay?.top_sectors || [])[0];
    conclText.textContent=data?(String(data.latest_trade_date).slice(5)+" 榜首 "+(top?.name || "—")):"板块快照待更新";
    badge.textContent=data?"就绪":"待核验";badge.className="status-badge"+(data?"":" badge-pending");
    kpiStrip.replaceChildren(
      panoramaKpi("最新交易日",display(data?.latest_trade_date)),
      panoramaKpi("已保存交易日",panoramaCount(saved.length)),
      panoramaKpi("榜首板块",top?.name || "—"),
      panoramaKpi("榜首强度",hotMetric(top?.strength_raw,"strength_raw")),
    );
  }
  paintHead(null);
  panel.append(form,summary,issues,notice,toolbar,heading,canvas);root.append(head,kpiStrip,panel);$("screen").replaceChildren(root);
  function active(request){return request===hotUI.request&&token===state.token&&state.page==="hot-sectors"&&root.isConnected;}
  async function load(){
    clearTimeout(hotUI.timer);if(!root.isConnected||token!==state.token)return;const request=++hotUI.request;notice.hidden=false;notice.textContent="正在读取已保存板块…";notice.classList.remove("error");canvas.setAttribute("aria-busy","true");reload.disabled=submit.disabled=true;
    try{
      const data=await api(apiRoot+"/hot-sectors-info?"+new URLSearchParams({days:hotUI.days,limit:hotUI.limit,q:hotUI.q}));if(!active(request))return;
      hotUI.data=data;const scroll=canvas.scrollLeft;renderHotBoard(data,root,canvas,heading);canvas.scrollLeft=scroll;issues.replaceChildren(researchIssues(data.issues));
      paintHead(data);summary.textContent=hotUI.q?"搜索「"+hotUI.q+"」· 保留原始排名":"搜索保留原始排名";notice.hidden=true;$("freshness").textContent="板块数据时间见各日期";
    }catch(error){if(!active(request))return;hotUI.data=null;canvas.replaceChildren();paintHead(null);summary.textContent="";heading.textContent="";issues.replaceChildren();notice.textContent="板块读取失败，请重新搜索或刷新。";notice.classList.add("error");}
    finally{if(active(request)){reload.disabled=submit.disabled=false;canvas.setAttribute("aria-busy","false");}}
  }
  const composing=researchSearch(search,form,hotUI,load);for(const control of [days,limit])control.addEventListener("change",()=>{hotUI[control.name]=control.value;action(load);});hotUI.reload=()=>composing()?undefined:load();await load();
}
const regimeLabel=value=>regimes[value]?.[0] ?? value;
const fractionPct=value=>pct(value,100);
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
    try {
      const data=await api(apiRoot+"/archive?"+params);
      cursor=data.next_cursor;
      const headings=open ? ["时间","标识",""] : ["时间","标识"];
      results.replaceChildren(table(headings,data.items.map(r=>open
        ? [time(r.at),idNode(r.id),button("打开",()=>open(r.id))] : [time(r.at),idNode(r.id)]),"没有匹配记录"));
      next.disabled=!cursor;
      next.hidden=!cursor || !data.items.length;
    } catch (error) {
      results.replaceChildren(empty("检索失败，请稍后重试"));
      next.hidden=true;
      throw error;
    }
  };
  const next=button("下一页",()=>load(false));next.disabled=true;next.hidden=true;
  const form=elt("div",undefined,"fields archive-form");
  if(kind==="cycles") form.append(field("ETF（如 512800.SH）",etf));
  form.append(field("日期（可空）",day),field(kind==="cycles"?"周期标识（可空）":"完整报告 / 修订标识（可空）",identifier),button("检索",()=>load(true)),next);
  panel.append(form,results);
  return panel;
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

// 状态用颜色 + 短词（就绪/待核验/异常/中性各自成色），与灰字口径分开。
const RECON_META = {
  MATCHED:["一致","ready"],
  TARGET_UNKNOWN:["待核对","pending"],
  RED_LIGHT_SKIPPED:["红灯未跟","off"],
  TARGET_DIFF:["目标偏差","abnormal"],
  LEDGER_DIFF:["账本偏差","abnormal"],
  T1_LOCKED:["暂无可卖","pending"],
  NO_SNAPSHOT:["无快照","off"],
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
    exitSummary(r,sync),lines,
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
  feeModal.body.append(elt("p","只用于同步自动记账估算与录入预填，已核实的历史成交不受影响。","muted"),feeForm);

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

  // 1. 页头：一行结论 + 短状态徽标 + 操作按钮。运维信息（冻结资金/费率/自动刷新/更新时间/账户尾号）下沉到「运行信息」折叠。
  const floatVal=ps.qmt_float_profit_cny;
  const realizedVal=ps.ledger_realized_pnl_cny ?? data.summary?.realized_pnl_cny;
  const totalPnlVal=ps.total_pnl_cny ?? (floatVal!=null && realizedVal!=null ? (Number(floatVal)+Number(realizedVal)).toFixed(2) : (floatVal ?? realizedVal));
  const posPct=ps.strategy_position_ratio_pct;
  const cp=ps.closed_performance || data.summary?.closed_performance || null;
  const totalFeesVal=ps.total_fees_cny ?? data.summary?.total_fees_cny ?? "0";
  const diffRows=reconList.filter(r=>r.status==="TARGET_DIFF" || r.status==="LEDGER_DIFF" || r.ledger_issue);
  const targetDiffCount=ps.target_diff_count ?? reconList.filter(r=>r.status==="TARGET_DIFF").length;
  const ledgerIssueCount=data.summary?.incomplete_count ?? reconList.filter(r=>r.ledger_issue).length;
  const ledgerDiffCount=ps.ledger_diff_count ?? reconList.filter(r=>r.status==="LEDGER_DIFF").length;
  const unconfirmedCount=ps.unconfirmed_fee_count ?? data.summary?.unconfirmed_fee_count ?? 0;
  const firstBackfill=reconList.find(r=>r.suggested_backfill)?.suggested_backfill;
  const totalAlerts=targetDiffCount+ledgerDiffCount+ledgerIssueCount+unconfirmedCount;
  const loadedAt=new Intl.DateTimeFormat("zh-CN",{timeZone:"Asia/Shanghai",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}).format(new Date());

  const headActions=elt("div",undefined,"toolbar");
  headActions.append(
    button("+ 录入成交",()=>{requestId=null;openDialog(entryModal.dialog);code.focus();},"primary"),
    button("费率设置",()=>openDialog(feeModal.dialog)),
    button("刷新",()=>renderTrades()),
  );
  const conclusion=totalPnlVal!=null
    ? "实盘总盈亏 "+fmtSignedDecimal(totalPnlVal)+" 元"+(totalAlerts?"，"+totalAlerts+" 项待处理":"，账实一致")
    : (totalAlerts?totalAlerts+" 项待处理":"暂无实盘持仓");
  const badgeText={LIVE_ONLINE:"在线",LIVE_STALE:"盘中延时",MARKET_CLOSED:"休市"}[qmtSync?.sync_state] || "未同步";
  const pageHeader=elt("div",undefined,"head"), headCopy=elt("div");
  headCopy.append(elt("p","ETF穿透 · 三方对账","eyebrow"),elt("h1","ETF穿透实盘记账"));
  const concl=elt("p",undefined,"page-conclusion"); concl.dataset.testid="trades-conclusion";
  const badge=elt("span",badgeText,"status-badge"); badge.dataset.testid="trades-badge";
  concl.append(elt("span",conclusion),badge);
  headCopy.append(concl);
  pageHeader.append(headCopy,headActions);

  // Predeclare tabs/filters switchers referenced by banner quick actions
  let switchReconTab=()=>{};
  let focusUnconfirmedFills=()=>{};
  let filterFillsByEtf=()=>{};

  // 2. 四张 KPI：费用并入盈亏卡副行（费用保持中性墨色）；方法学长段移入「口径与技术字段」折叠。
  const closedSwitch=elt("div",undefined,"kpi-switch");
  closedSwitch.setAttribute("role","group");
  const closedVal=elt("strong","—","kpi-value"), closedSub=elt("div",undefined,"kpi-sub");
  const closedStatCard=elt("section",undefined,"card kpi-card"); closedStatCard.dataset.testid="trades-kpi-closed";
  const closedHead=elt("div",undefined,"kpi-head");
  closedHead.append(elt("span","闭合胜率与盈亏比","kpi-label"),closedSwitch);
  closedStatCard.append(closedHead,closedVal,closedSub);
  const paintClosedStat=()=>{
    const useRecent=tradesUI.closedPeriod==="recent";
    const b=(useRecent?cp?.recent_20d:cp?.all) || {};
    closedVal.textContent=b.win_pct!=null?pct(b.win_pct):"—";
    closedVal.className="kpi-value"+(b.win_pct!=null&&Number(b.win_pct)>=50?" up":"");
    const openCount=cp?.open_cycles ?? reconList.filter(r=>r.qmt_shares>0).length;
    closedSub.replaceChildren(
      elt("span","盈利 "+String(b.wins??0)+" / "+String(b.closed??0)+" 闭合周期 · 盈亏比 "+(b.payoff_ratio!=null?decimalText(b.payoff_ratio,2):"—")),
      elt("div","均盈 "+fmtSignedDecimal(b.average_profit_cny)+" · 均亏 "+(b.average_loss_cny!=null?"-"+decimalText(b.average_loss_cny):"—")+" 元"),
      elt("div","在途持仓 "+String(openCount)+" 只 · 净收益口径"),
    );
    for (const btn of closedSwitch.children) btn.setAttribute("aria-pressed",String(btn.dataset.period===(useRecent?"recent":"all")));
  };
  for (const [key,label] of [["recent","近20日"],["all","全部"]]) {
    const b=button(label,()=>{tradesUI.closedPeriod=key;paintClosedStat();});
    b.dataset.period=key;
    closedSwitch.append(b);
  }
  paintClosedStat();
  const feeSub=elt("div",undefined,"kpi-fee-line");
  feeSub.append(elt("span","累计费用 "+decimalText(totalFeesVal)+" 元"));
  feeSub.append(unconfirmedCount?elt("span"," · 待核销 "+unconfirmedCount+" 笔","warn"):elt("span"," · 费用已核实"));
  const baseCard=kpiCard("策略可用基数（元）",decimalText(ps.strategy_asset_base ?? snap?.strategy_asset_base),{
    subNodes:[elt("span","总资产 "+decimalText(ps.total_asset ?? snap?.total_asset)+" · 非策略隔离 "+decimalText(ps.non_strategy_market_value ?? snap?.non_strategy_market_value ?? "0"))],
  });
  baseCard.dataset.testid="trades-kpi-base";
  const posCard=kpiCard("策略仓位占比",posPct!=null?pct(posPct):"—",{
    progressPct:posPct,
    subNodes:[
      elt("span","持仓市值 "+decimalText(ps.strategy_market_value)),
      elt("div","可用资金 "+decimalText(ps.cash_available)+(ps.cash_ratio_pct!=null?"（"+pct(ps.cash_ratio_pct)+"）":"")),
    ],
  });
  posCard.dataset.testid="trades-kpi-position";
  const pnlCard=kpiCard("实盘总盈亏（元）",fmtSignedDecimal(totalPnlVal),{
    tone:pnlTone(totalPnlVal),
    subNodes:[
      elt("span","浮盈 "),elt("span",fmtSignedDecimal(floatVal),pnlTone(floatVal)),
      elt("span"," · 已实现 "),elt("span",fmtSignedDecimal(realizedVal),pnlTone(realizedVal)),
      feeSub,
    ],
  });
  pnlCard.dataset.testid="trades-kpi-pnl";
  const kpiGrid=elt("div",undefined,"kpi-grid"); kpiGrid.dataset.testid="trades-kpis";
  kpiGrid.append(baseCard,posCard,pnlCard,closedStatCard);

  // 3. 告警条：数量 + 一键过滤（异常独立成色，不与灰字口径混排）。
  let alertBanner=null;
  if (totalAlerts) {
    alertBanner=elt("div",undefined,"alert-banner"); alertBanner.dataset.testid="trades-alerts";
    const list=elt("div",undefined,"alert-banner-list");
    const parts=[];
    if (targetDiffCount) parts.push("目标偏差 "+targetDiffCount);
    if (ledgerDiffCount) parts.push("账本偏差 "+ledgerDiffCount);
    if (ledgerIssueCount) parts.push("缺买入成本 "+ledgerIssueCount);
    if (unconfirmedCount) parts.push("待核销费用 "+unconfirmedCount);
    list.append(pill("待处理","warn"),elt("strong",totalAlerts+" 项待处理"),elt("span",parts.join(" · "),"muted"));
    const quick=elt("div",undefined,"alert-banner-actions");
    if (diffRows.length) quick.append(button("仅看偏差 ("+diffRows.length+")",()=>switchReconTab("diff")));
    if (firstBackfill) quick.append(button("补录 "+firstBackfill.etf,()=>jumpToBackfill(firstBackfill),"primary"));
    if (unconfirmedCount) quick.append(button("仅看待核销 ("+unconfirmedCount+")",()=>focusUnconfirmedFills()));
    alertBanner.append(list,quick);
  }
  const blocks=[pageHeader,kpiGrid];
  if (alertBanner) blocks.push(alertBanner);

  // 4. Unified Strategy Positions & Three-Way Reconciliation Card (with Tabs)
  const reconCard=card("策略实盘持仓与三方对账");
  const reconBar=elt("div",undefined,"filter-bar");
  const reconTabs=elt("div",undefined,"toolbar tabs compact-tabs");
  // 7 列：策略基础线并入「指标详情」弹层；风控警告以独立成色短签留在状态列；市值与浮盈合并一列。
  const buildReconTable=(items, emptyMsg)=>{
    const t=table(
      ["ETF / 名称","状态","实盘 vs 跟单目标","现价 / 成本","市值 / 浮盈","账本核对","操作"],
      items.map(r=>{
        const [statusText,statusTone]=RECON_META[r.status] || [r.status,"off"];
        const nameNode=cellStack(r.etf,r.name ?? "—");
        nameNode.className+=" recon-symbol";
        if (r.exit_indicators) {
          const detail=button("指标详情",()=>showExitDetail(exitModal,r,qmtSync),"exit-detail");
          detail.setAttribute("aria-label",r.etf+" 指标详情");
          nameNode.append(detail);
        }
        const riskBadges=r.exit_indicators ? exitBadges(r,qmtSync) : null;
        const stNode=cellStack(statusDot(statusText,statusTone), riskBadges && riskBadges.children.length ? riskBadges : null);

        const diffTarget=r.target_minus_qmt;
        const diffParts=[];
        if (diffTarget!=null && diffTarget!==0) diffParts.push("差 "+(diffTarget>0?"+":"")+diffTarget+" 份");
        diffParts.push("可卖 "+String(r.qmt_sellable ?? 0));
        const shareNode=cellStack(
          "实盘 "+r.qmt_shares+" / 跟单目标 "+(r.status==="RED_LIGHT_SKIPPED" ? "不跟（红灯期间入场）" : r.target_shares ?? "待核对"),
          diffParts.join(" · "),
          {subTone:(diffTarget!=null && diffTarget!==0)?"warn":""},
        );
        if (r.follow_ratio!=null) {
          shareNode.append(elt("small","跟单系数 "+Number(r.follow_ratio).toFixed(4)));
        }

        const priceNode=cellStack(decimalText(r.qmt_current_price,4),"成本 "+decimalText(r.qmt_unit_cost,4));
        const mvPnlNode=elt("div",undefined,"cell-stack");
        mvPnlNode.append(elt("strong",decimalText(r.qmt_market_value ?? "0"),"numeric"));
        mvPnlNode.append(elt("small","占比 "+pct(r.weight_pct)));
        mvPnlNode.append(elt("small",fmtSignedDecimal(r.qmt_float_profit)+" · "+(r.qmt_return_pct!=null?fmtSignedPct(r.qmt_return_pct):"—"),pnlTone(r.qmt_float_profit)));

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
        ops.append(button("看成交",()=>filterFillsByEtf(r.etf)));
        return [nameNode,stNode,shareNode,priceNode,mvPnlNode,ledgerCell,ops];
      }),emptyMsg,(row,idx)=>{row.dataset.testid="recon-row";row.dataset.status=items[idx].status;});
    t.classList.add("recon-table");
    return t;
  };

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
  const applyReconTab=()=>{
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
  reconCard.dataset.testid="trades-recon";
  reconCard.append(reconBar,allReconWrap,diffReconWrap,closedWrap);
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
  // 默认只显示待核销；已核实/全部可切换。
  const fillFeeSel=select("fill_fee",[["UNCONFIRMED","待核销"],["CONFIRMED","已核实"],["ALL","全部"]]);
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

    // 7 列：ETF 与方向、价格与份额各并一列；费用保持中性墨色。
    const fillsTable=table(
      ["时间 / 来源","ETF / 方向","价格 / 份额","成交额（元）","费用（元）","费用状态 / 备注","操作"],
      pageItems.map(r=>{
        const isUnconfirmed=["ESTIMATED","NONE"].includes(r.fee_source);
        const srcCell=cellStack(time(r.executed_at),fillSourceLabels[r.source] || r.source);
        const etfSide=elt("div",undefined,"cell-stack");
        etfSide.append(elt("strong",r.etf,"numeric"));
        etfSide.append(elt("small",actions[r.side] || r.side,r.side==="BUY"?"up":"down"));
        const priceQty=cellStack(decimalText(r.price_cny),(r.quantity ?? "—")+" 份");
        const feeCell=elt("div",undefined,"cell-stack");
        feeCell.append(pill(feeSourceLabels[r.fee_source] || r.fee_source, isUnconfirmed?"warn":"ok"));
        if (r.fee_note) feeCell.append(elt("small",r.fee_note));
        return [
          srcCell,
          etfSide,
          priceQty,
          elt("strong",decimalText(r.amount_cny),"numeric"),
          elt("strong",decimalText(r.fees_cny),"numeric"),
          feeCell,
          button(r.fee_source==="MANUAL_CONFIRMED"?"修改费用":"核销费用",()=>openAdjust(r),isUnconfirmed?"primary":undefined),
        ];
      }),"暂无匹配的成交记录",(row,idx)=>{row.dataset.testid="fill-row";row.dataset.feeSource=pageItems[idx].fee_source;});
    fillsTable.classList.add("fills-table");
    fillTableWrap.replaceChildren(fillsTable);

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
    tradesUI.fillQ=""; tradesUI.fillSource="ALL"; tradesUI.fillFee="UNCONFIRMED"; tradesUI.fillPage=1;
    fillSearch.value=""; fillSourceSel.value="ALL"; fillFeeSel.value="UNCONFIRMED";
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
    tradesUI.fillQ=etfCode; tradesUI.fillFee="ALL"; tradesUI.fillPage=1;
    fillSearch.value=etfCode; fillFeeSel.value="ALL";
    renderFillsTable();
    fillsCard.scrollIntoView?.({behavior:"smooth",block:"start"});
  };

  fillFilters.append(fillSearch,fillSourceSel,fillFeeSel,fillPageSizeSel,button("重置",resetFills));
  fillBar.append(fillFilters);
  fillsCard.dataset.testid="trades-fills";
  fillsCard.append(fillBar,fillTableWrap,fillPager);
  renderFillsTable();
  blocks.push(fillsCard);

  // 7. 第四层：折叠的「运行信息」与「口径与技术字段」。运维/脱敏信息与方法学长段都收进折叠，不铺在正文。
  const runInfo=elt("details",undefined,"tech-fold"); runInfo.dataset.testid="trades-runinfo";
  const runBody=elt("div",undefined,"fold-body");
  runBody.append(table(["项目","当前值"],[
    ["同步状态",syncStateText(qmtSync)],
    ["账户",snap ? (snap.account_alias+(snap.account_tail?"（尾号 "+snap.account_tail+"）":"")) : "未连接"],
    ["快照时间",snap ? time(snap.snapshot_at) : "—"],
    ["冻结资金",decimalText(snap?.cash_frozen ?? "0")+" 元"],
    ["费率",formatFeeSummary(rules)],
    ["自动刷新",tradesRefreshDelay()/1000+" 秒"],
    ["更新时间",loadedAt],
  ],"暂无运行信息"));
  runInfo.append(elt("summary","运行信息"),runBody);

  const caliber=elt("details",undefined,"tech-fold"); caliber.dataset.testid="trades-caliber";
  const caliberBody=elt("div",undefined,"fold-body");
  caliberBody.append(
    elt("p","【闭合胜率与盈亏比】按实盘账本 FIFO 完整闭合周期（标的持仓由 0 建仓至清仓归零，且买卖成本与费用完备）净收益统计：闭合胜率 = 盈利周期数 ÷ 已闭合周期数，盈亏比 = 平均单周期净盈利 ÷ 平均单周期净亏损；在途未平仓浮盈亏与缺历史买入成本标的在闭合前不计入。","muted"),
    elt("p","基础线按策略成本计算，距离以刷新时的策略采样价为准。保护线取已启用的最高保护价。点击「指标详情」查看采样时间和价差。","muted"),
    elt("p","费用口径：佣金 "+formatFeeSummary(rules)+" · 过户费率 "+decimalText(rules.transfer_fee_rate,5)+" · 卖出印花 "+decimalText(rules.stamp_duty_sell_rate,5)+"；规则更新时间 "+(rules.updated_at ? time(rules.updated_at) : "默认实盘口径")+"。只用于同步自动记账估算与录入预填，已核实的历史成交不受影响。","muted"),
  );
  caliber.append(elt("summary","口径与技术字段"),caliberBody);
  blocks.push(runInfo,caliber,entryModal.dialog,feeModal.dialog,adjustModal.dialog,exitModal.dialog);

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
  const news = await api(apiRoot+"/news-windows").catch(() => null);
  if (!state.token || state.page!=="status") return;
  const disk = data.temporary, worker = data.worker, latest = data.octop;
  const rounds = data.rounds || [], deliveries = data.deliveries || [], notifications = data.notifications || [];
  const gib = n => n == null ? "—" : (n / (1024**3)).toFixed(2)+" GiB";
  const switchWord = value => value == null ? "待核验" : value ? "启用" : "关闭";
  const switchTone = value => value == null ? "pending" : value ? "ready" : "off";

  // 第一层：一行结论 + 短状态徽标。异常（暂停/失败/磁盘不足）独立成色，worker 缺失为待核验，其余就绪。
  const failedRounds = rounds.filter(r=>r.state==="FAILED");
  const failedDeliveries = deliveries.filter(r=>r.state==="FAILED");
  const failedNotifications = notifications.filter(r=>r.state==="FAILED");
  const lowDisk = disk?.filesystem_free_bytes != null && disk?.minimum_free_bytes != null
    && disk.filesystem_free_bytes < disk.minimum_free_bytes;
  const paused = !!data.paused;
  const abnormal = paused || lowDisk || failedRounds.length || failedDeliveries.length || failedNotifications.length;
  const badgeText = abnormal ? "异常" : !worker ? "待核验" : "就绪";
  const badgeTone = abnormal ? "abnormal" : !worker ? "pending" : "ready";
  const conclusion = paused ? "维护已暂停，调度与投递停止"
    : lowDisk ? "临时盘空间不足，导出已受限"
    : failedRounds.length || failedDeliveries.length || failedNotifications.length ? "有轮次或投递失败，请展开排障"
    : !worker ? "未收到 worker 状态，开关待核验"
    : "五轮调度就绪，行情与投递正常";
  const head = elt("div",undefined,"head"), copy = elt("div");
  copy.append(elt("p","系统管理 · 运行状态","eyebrow"),elt("h1","运行状态"));
  const concl = elt("p",undefined,"page-conclusion"); concl.dataset.testid="status-conclusion";
  const badge = elt("span",badgeText,"status-badge badge-"+badgeTone); badge.dataset.testid="status-badge";
  concl.append(elt("span",conclusion),badge);
  copy.append(concl);
  head.append(copy,button("刷新",renderRuntimeStatus));

  // 9 项指标收成 4 项核心 KPI；其余 5 项下沉到「其余开关」折叠。
  const maintenanceCard = kpiCard("维护状态",paused?"已暂停":"正常",{tone:paused?"abnormal":"",
    subNodes:[elt("span",paused?"调度与投递已停止":"调度与投递运行中")]});
  maintenanceCard.dataset.testid="status-kpi-maintenance";
  const hermesCard = kpiCard("Hermes 五轮",switchWord(worker?.hermes_schedule),{tone:!worker?"pending":"",
    subNodes:[elt("span",worker?"worker 观测 "+time(worker.observed_at):"未收到 worker 状态")]});
  hermesCard.dataset.testid="status-kpi-hermes";
  const collectionCard = kpiCard("共享行情采集",switchWord(worker?.official_collection),{tone:!worker?"pending":""});
  collectionCard.dataset.testid="status-kpi-collection";
  const diskCard = kpiCard("临时盘可用",gib(disk?.filesystem_free_bytes),{tone:lowDisk?"abnormal":"",
    subNodes:[elt("span","总容量 "+gib(disk?.filesystem_total_bytes))]});
  diskCard.dataset.testid="status-kpi-disk";
  const kpiGrid = elt("div",undefined,"kpi-grid"); kpiGrid.dataset.testid="status-kpis";
  kpiGrid.append(maintenanceCard,hermesCard,collectionCard,diskCard);
  const blocks = [head,kpiGrid];
  if(window.StrategyPolicy?.modules)blocks.push(window.StrategyPolicy.modules(api,apiRoot,"status",navigate));

  // 异常/风控横幅独立成色（梅紫），不与灰字口径混排。
  const alerts = [];
  if (paused) alerts.push("维护已暂停");
  if (failedRounds.length) alerts.push("轮次失败 "+failedRounds.length);
  if (failedDeliveries.length) alerts.push("投递失败 "+failedDeliveries.length);
  if (failedNotifications.length) alerts.push("待投递失败 "+failedNotifications.length);
  if (lowDisk) alerts.push("临时盘低于最低保留");
  if (!worker) alerts.push("未收到 worker 状态");
  if (alerts.length) {
    const banner = elt("div",undefined,"alert-banner"); banner.dataset.testid="status-alerts";
    const list = elt("div",undefined,"alert-banner-list");
    list.append(pill("待排障","warn"),elt("strong",alerts.length+" 项异常"),elt("span",alerts.join(" · "),"muted"));
    banner.append(list);
    blocks.push(banner);
  }

  const roundTones = {PUBLISHED:"ready",RUNNING:"pending",FAILED:"abnormal",MISSING:"off"};
  const deliveryTones = {SENT:"ready",NOT_QUEUED:"off",PENDING:"pending",SENDING:"pending",FAILED:"abnormal"};
  const fold = (testid,summaryText,open=false) => {
    const node = elt("details",undefined,"tech-fold"); node.dataset.testid=testid; node.open=open;
    const body = elt("div",undefined,"fold-body");
    node.append(elt("summary",summaryText),body);
    return {node,body};
  };

  // 第二层 · 调度（默认展开）：常规轮次 + 近期轮次 + 后续轮次 + OCTOP 排障。
  const schedule = fold("status-fold-schedule","调度与轮次",true);
  schedule.body.append(elt("p","常规轮次 "+(data.schedule?.slots || []).join(" · ")+"（北京时间）","muted"));
  const roundsTable = table(["交易日","轮次","状态","错误"],rounds.map(r=>[
    fmt.date(r.trade_date),r.slot,statusDot(roundStates[r.state] || statusName(r.state),roundTones[r.state] ?? "off"),r.error
  ]),"暂无轮次记录");
  roundsTable.classList.add("status-table"); roundsTable.dataset.testid="status-rounds-table";
  schedule.body.append(roundsTable);
  schedule.body.append(table(["交易日","轮次","计划时间"],(data.schedule?.upcoming || []).map(r=>[
    fmt.date(r.trade_date),r.slot,time(r.planned_at)
  ]),"日历尚无后续轮次"));
  schedule.body.append(table(["项目","当前记录"],[
    ["报告发布时间",time(latest?.published_at)],
    ["报告编号",idNode(latest?.report_id)],
    ["最近轮次失败",latest?.last_failure
      ? [latest.last_failure.trade_date,latest.last_failure.slot,latest.last_failure.error].join(" · ") : "暂无"],
  ],"暂无 OCTOP 记录"));

  // 投递折叠（默认收起）：最近报告投递 + 待处理通知。
  const delivery = fold("status-fold-delivery","报告投递");
  const deliveriesTable = table(["目标","最近报告","排版","本次投递","本次接收","最近一次接收","错误"],deliveries.map(r=>{
    const qq = r.target==="octop";
    return [qq?"QQ":r.target==="redis"?"Redis":r.target,idNode(r.report_id),
      qq && r.state!=="NOT_QUEUED" ? qqFormatStates[r.format_state] : null,
      r.report_id ? statusDot(qqDeliveryLabel(r),deliveryTones[r.state] ?? "off") : "暂无报告",
      time(r.delivered_at),time(r.last_sent_at),deliveryErrors[r.error] || r.error];
  }),"暂无报告投递记录");
  deliveriesTable.classList.add("status-table");
  delivery.body.append(deliveriesTable);
  delivery.body.append(table(["待处理目标","状态","条数"],notifications.map(r=>[
    r.target==="octop"?"QQ":r.target,statusDot(deliveryStates[r.state] || statusName(r.state),deliveryTones[r.state] ?? "off"),r.count
  ]),"暂无待投递或失败记录"));

  // 磁盘折叠（默认收起）：临时目录受管用量与服务占用。
  const storage = fold("status-fold-disk","临时目录与磁盘");
  storage.body.append(table(["范围","受管用量","条目","上次回收","回收条目","失败"],[["应用全局",disk]].map(([name,info])=>[
    name,info?.managed_bytes==null?null:(info.managed_bytes/(1024**2)).toFixed(2)+" MiB",
    info?.managed_entries,time(info?.last_cleanup?.at),info?.last_cleanup?.removed,
    info?.last_cleanup?.error || info?.usage_error || info?.last_cleanup?.failed,
  ])));
  storage.body.append(table(["服务","占用（MiB）","条目"],Object.entries(disk?.services??{}).map(([role,info])=>[
    role,(info.bytes/(1024**2)).toFixed(2),info.entries,
  ])));

  // 新闻折叠（默认收起）：窗口 / 时效 / 热度三卡。
  const names = Object.fromEntries((state.view?.sectors || []).map(s=>["kaipanla:"+s.kaipanla_plate_id,s.sector_name]));
  const newsFold = fold("status-fold-news","新闻窗口与热度");
  newsFold.body.append(...newsOpsCards(news, sid => names[sid] || String(sid).replace("kaipanla:","")));
  blocks.push(schedule.node,delivery.node,storage.node,newsFold.node);

  // 第四层：口径与技术字段（其余开关 + 模型/版本技术字段 + 方法学说明），长 ID 截断可复制。
  const caliber = elt("details",undefined,"tech-fold"); caliber.dataset.testid="status-caliber";
  const caliberBody = elt("div",undefined,"fold-body");
  const other = elt("details",undefined,"tech-fold"); other.dataset.testid="status-other-switches";
  const otherBody = elt("div",undefined,"fold-body");
  otherBody.append(table(["开关","状态"],[
    ["个股研究报价",statusDot(switchWord(worker?.stock_research),switchTone(worker?.stock_research))],
    ["QQ 项目通知",statusDot(switchWord(worker?.qq_push),switchTone(worker?.qq_push))],
    ["Findesk IOPV",statusDot(switchWord(worker?.findesk_iopv),switchTone(worker?.findesk_iopv))],
    ["应用临时预算",gib(disk?.budget_bytes)],
    ["文件系统硬配额",disk?disk.hard_limit?"已确认":"按应用预算":"—"],
  ]));
  other.append(elt("summary","其余开关"),otherBody);
  caliberBody.append(other);
  caliberBody.append(table(["项目","当前值"],[
    ["模型配置来源",latest?.model_expert ?? "最近报告未记录专家"],
    ["最近研判模型",latest?.configured_model ?? "—"],
    ["QQ 通道","my-stock 私聊"],
  ]));
  caliberBody.append(
    elt("p","Stock V4 worker 调度五轮，调用 OCTOP 研判并保存报告。","muted"),
    elt("p","默认模型在 OCTOP 的 my-stock 专家设置中修改。工作台显示最近实际用于研判的模型。","muted"),
  );
  caliber.append(elt("summary","口径与技术字段"),caliberBody);
  blocks.push(caliber);
  $("screen").replaceChildren(...blocks);
}

// News plan P1-P3: what the AI queue and the shadow rule draft earned over the following sessions.
const validationUI = {start:"", end:"", series:"top", restrictionCat:"ALL", restrictionRule:"", showZeroRules:false, eventPage: 1, eventSize: 20};
const VALIDATION_GROUPS = {Q1:"队列第 1", Q2:"队列第 2", Q3:"队列第 3", "Q4+":"队列第 4 及以后"};
const NEWS_GROUPS = {HEAT_TOP10:"板块新闻热度前 10", HEAT_OTHER:"有正向热度（10 名以后）", NO_HEAT:"无正向热度",
  NO_SNAPSHOT:"当时还没有已发布的新闻窗口"};
// Old rule: the live OCTOP AI queue, market data only. New rule: program scoring with news heat, shadow only.
const ENGINE_NAMES = {AI:"旧规则 · AI 研判（实盘现行）", RULE:"新规则 · 规则打分（影子）"};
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
    ["实盘执行状态",r=>r.account_status]], data.candidates);
}
const TOUCH_LABELS = {TARGET:"先触达止盈", STOP:"先触达止损", BOTH:"同日双触", TIMEOUT:"持仓期满未触及",
  BREAKEVEN:"触保本平仓", STAGNANT:"滞涨退出",
  UNFILLABLE:"不可成交", SAME_DAY_BOUGHT:"同日已买·计价差", CAPACITY_FULL:"满额·换仓对照"};
function validationRow(label, stats) {
  // 7 列：样本/已判定同格，3日最高/最低同格。
  return [label, cellStack(stats.samples, "已判定 "+stats.decided), pct(stats.target_first,100), pct(stats.stop_first,100),
    pct(stats.t1_up,100), signedPct(stats.mean_t1_close),
    cellStack(signedPct(stats.mean_3d_max), "最低 "+signedPct(stats.mean_3d_min), {mainTone: toneOf(stats.mean_3d_max)})];
}
const VALIDATION_COLUMNS = ["分组","样本 / 已判定","先止盈","先止损","T+1 收涨","T+1 均值","3日最高 / 最低"];
// 结论 2 指标：旧/新规则先止盈率；顺位重合与实盘成交细节下沉到口径折叠。
function validationMetrics(data) {
  const strip = elt("div",undefined,"kpi-strip validation-kpis");
  strip.dataset.testid = "validation-kpis";
  const ai = data.engines.AI.queued, rule = data.engines.RULE.queued;
  const liveFilled = data.engines.AI.by_account?.FILLED;
  const aiDetail = ai.decided+" 个已判定 · T+1 均值 "+signedPct(ai.mean_t1_close)
    + (liveFilled ? " · 实盘成交 "+(liveFilled.samples ?? 0)+" 笔" : "");
  for (const [label, value, detail] of [
    ["旧规则 · 先止盈率", pct(ai.target_first,100), aiDetail],
    ["新规则 · 先止盈率", pct(rule.target_first,100), rule.decided+" 个已判定 · T+1 均值 "+signedPct(rule.mean_t1_close)]]) {
    const item = elt("section",undefined,"card");
    item.append(elt("span",label,"muted"),elt("strong",value,"metric"),elt("small",detail,"muted"));
    strip.append(item);
  }
  return strip;
}
function ruleDefinitions() {
  const node = elt("div",undefined,"validation-rule-defs");
  node.append(table(["","旧规则（现行）","新规则（影子）"], [
    ["谁来排买入顺位","OCTOP AI 专家逐板块研判后给顺位","程序按固定公式打分排序（rule-engine-v1）"],
    ["用到的数据","行情、板块成分、ETF 资料（纯数据，不读新闻）","同一份冻结数据 + 板块新闻热度（新闻分占 20%）"],
    ["新闻数据","不读","12-07 起每天 6 个新闻窗口提供；此前新闻分为 0，等同纯数据打分"],
    ["是否下单","是，实盘按它执行（受盘中风控与档位仓位约束）","否，收盘后补算，只用来对照"]], ""));
  return node;
}
function validationChart(data) {
  const {section,heading} = panoramaSection("收益对比：旧规则 vs 新规则","按交易日累计 T+1 收盘涨跌（每天取当日各轮候选的平均值）");
  const controls = elt("div",undefined,"toolbar panorama-slots"); controls.setAttribute("role","group");
  for (const [key,label] of [["top","队列第 1"],["leader","每板块首选"],["queued","全部入队"]]) {
    const control = button(label,()=>{ validationUI.series = key; section.replaceWith(validationChart(data)); });
    control.setAttribute("aria-pressed",String(validationUI.series===key)); controls.append(control);
  }
  heading.append(controls);
  const field = validationUI.series === "top" ? "top_mean" : validationUI.series === "leader" ? "leader_mean" : "queued_mean";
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
  node.dataset.testid = "validation-queue-table";
  const ai = data.engines.AI.by_queue, rule = data.engines.RULE.by_queue;
  const content = table(["队列位置","旧规则 已判定","旧规则 先止盈","旧规则 T+1 均值","新规则 已判定","新规则 先止盈","新规则 T+1 均值"],
    ["Q1","Q2","Q3","Q4+"].map(key => [VALIDATION_GROUPS[key], ai[key]?.decided ?? 0, pct(ai[key]?.target_first,100),
      signedPct(ai[key]?.mean_t1_close), rule[key]?.decided ?? 0, pct(rule[key]?.target_first,100), signedPct(rule[key]?.mean_t1_close)]),
    "所选区间暂无候选记录");
  content.classList.add("validation-table");
  node.append(content);
  return node;
}
function newsCompareTable(news) {
  const node = card("新闻热度是否有用：旧规则队列按热度分组");
  node.dataset.testid = "validation-news-table";
  if (!news) { node.append(elt("p","新闻接口暂不可用。","muted")); return node; }
  node.append(elt("p","旧规则买入队列按板块新闻热度分组，比较后续结果。","muted"));
  const content = table(VALIDATION_COLUMNS, Object.keys(NEWS_GROUPS).filter(key => news.compare_queued[key]).map(key =>
    validationRow(NEWS_GROUPS[key], news.compare_queued[key])), "暂无");
  content.classList.add("validation-table");
  node.append(content);
  return node;
}
// Full restriction impact view: whether each trading gate avoided a loss or gave up a profit.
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
  const ruleMapExport = Object.fromEntries((data.rules || []).map(r => [r.rule_id, r]));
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
    ["实盘接入状态",r=>ruleMapExport[r.rule_id]?.live_status_label || ""],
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
  // 整块默认收起；summary 带净贡献短签，展开后才是分类卡 / 规则表 / 逐笔表三级。
  const fold = elt("details",undefined,"tech-fold restriction-fold");
  fold.dataset.testid = "restriction-fold";
  const summary = elt("summary","交易限制规则影响：规避风险 vs 丢失利润");
  const node = elt("div",undefined,"fold-body restriction-body");
  fold.append(summary,node);
  if (!impacts) { node.append(elt("p","限制规则影响接口暂不可用。","muted")); return fold; }
  const t = impacts.totals || {};
  summary.append(elt("b",fmtSignedDecimal(t.total_net_impact_cny)+" 元","numeric "+toneOf(t.total_net_impact_cny)));
  // 600 字方法学、门限底座与覆盖口径统一下沉到嵌套口径折叠。
  const {fold:caliberFold,body:caliberBody} = techFold("口径与技术字段","restriction-caliber");
  caliberBody.append(elt("p","覆盖盘中红灯、大盘档位容量、趋势与禁追高、选基准入与去重、盘口撤单、卖出确认及实盘跟单五大类限制。入场拦截取决策时刻的最新报价，因果同步「系统管理 → ETF止盈止损门限」（仅取事件当时及各持仓日 09:00 盘前已生效版本、入场前 20 日 ATR 及前收盘大盘档位，杜绝未来函数与过拟合），逐日模拟硬止损、保本止盈、目标减半、移动止盈、滞涨退出、持有上限（含强势豁免）及账户佣金滑点；同日稍后已买入同一标的时只计延迟入场价差；涨停无卖盘、停牌和陈旧盘口记不可成交（0 元），同日双触记持平（0 元）。档位持仓与仓位上限按 5 只 / 90% 本金封顶维护只读影子槽位池（排除 v225 前红灯未跟单旧仓位），仅将受档位压降留空的可用额度计入限仓净贡献，超出封顶容量的候选对比同期在持组合收益。红灯提前卖出优先对比同一周期随后基础线卖出价，无后续成交时对比 T+1 收盘价；转弱延迟卖出对比周期后续实际出场价。次数、均值与净贡献统一按同日同标的首次触发去重统计（正值表示少亏或保利，负值表示少赚或扩大回撤）。","muted"));
  const basisPanel = thresholdBasisPanel(impacts.thresholds);
  if (basisPanel) caliberBody.append(basisPanel);
  caliberBody.append(elt("p","前置板块保留（strength-retention-v1，每轮最多保留 30 个方向）与深度研判名单（最多 10 个板块）属于板块级研究范围筛选，上表覆盖全部落到具体 ETF 或持仓周期的 "+(impacts.rules?.length??t.catalog_rules)+" 项交易限制。","muted validation-note"));
  const strip = elt("div",undefined,"turnover-metrics validation-metrics");
  const posRate = t.decided ? pct(t.positive_count / t.decided, 100) : "—";
  for (const [label, value, detail, tone] of [
    ["启用限制规则", (t.active_rules ?? 0)+" / "+(t.catalog_rules ?? 0)+" 项触发",
     "区间共触发 "+(t.triggers ?? 0)+" 次 · 去重决策 "+(t.unique_triggers ?? t.triggers ?? 0)+" 次（已判定 "+(t.decided ?? 0)+" 次）", ""],
    ["正向生效（规避风险 / 保利）",
     t.avoided_risk_cny != null ? (t.positive_count ?? 0)+" 次 · "+fmtSignedDecimal(t.avoided_risk_cny)+" 元" : (t.positive_count ?? 0)+" 次",
     "占已判定 "+posRate, t.avoided_risk_cny != null ? toneOf(t.avoided_risk_cny) : ""],
    ["负向代价（丢失利润 / 回撤）",
     t.missed_profit_cny != null ? (t.negative_count ?? 0)+" 次 · "+fmtSignedDecimal(t.missed_profit_cny)+" 元" : (t.negative_count ?? 0)+" 次",
     "中性/双触 "+(t.neutral_count ?? 0)+" · 待行情 "+(t.pending_count ?? 0), t.missed_profit_cny != null ? toneOf(t.missed_profit_cny) : ""],
    ["去重估算净贡献（元）", fmtSignedDecimal(t.total_net_impact_cny),
     (t.avoided_risk_cny != null ? "规避 "+fmtSignedDecimal(t.avoided_risk_cny)+" / 丢失 "+fmtSignedDecimal(t.missed_profit_cny)+" · " : "")
     + (t.early_exit_net_impact_cny != null
       ? "入场 "+fmtSignedDecimal(t.entry_net_impact_cny)+" · 红灯早卖 "+fmtSignedDecimal(t.early_exit_net_impact_cny)+" · 转弱缓卖 "+fmtSignedDecimal(t.exit_hold_net_impact_cny)+" · 实盘未跟 "+fmtSignedDecimal(t.live_net_impact_cny)
       : "入场 "+fmtSignedDecimal(t.entry_net_impact_cny)+" · 卖出 "+fmtSignedDecimal(t.exit_net_impact_cny)+" · 实盘 "+fmtSignedDecimal(t.live_net_impact_cny)),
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
    catSection.append(elt("p","各风控机制计入总账与各风控机制独立收益（点击卡片筛选，再次点击恢复全部）","muted restriction-cat-title"));
    const catGrid = elt("div",undefined,"restriction-cat-grid");
    catGrid.dataset.testid = "restriction-cat-grid";
    for (const cat of (impacts.categories || [])) {
      const catRulesAll = (impacts.rules || []).filter(r => r.category === cat.id);
      const catRulesNonDiag = catRulesAll.filter(r => !r.diagnostic);
      const catNet = cat.net_impact_cny != null
        ? cat.net_impact_cny
        : catRulesNonDiag.reduce((s, r) => s + Number(r.net_impact_cny || 0), 0).toFixed(2);
      const hasAttr = cat.attributed_net_impact_cny != null;
      const mainNet = hasAttr ? cat.attributed_net_impact_cny : catNet;
      const mainAv = cat.attributed_avoided_risk_cny ?? cat.avoided_risk_cny;
      const mainMs = cat.attributed_missed_profit_cny ?? cat.missed_profit_cny;
      const activeRules = cat.active_rules ?? catRulesAll.filter(r => r.triggers > 0).length;
      const catalogRules = cat.catalog_rules ?? catRulesAll.length;
      const pos = cat.positive_count ?? catRulesNonDiag.reduce((s, r) => s + (r.positive_count || 0), 0);
      const neg = cat.negative_count ?? catRulesNonDiag.reduce((s, r) => s + (r.negative_count || 0), 0);
      const decided = cat.decided ?? catRulesNonDiag.reduce((s, r) => s + (r.decided || 0), 0);
      const triggers = cat.triggers ?? catRulesNonDiag.reduce((s, r) => s + (r.triggers || 0), 0);
      const verdict = (hasAttr && cat.attributed_net_impact_cny !== catNet)
        ? (decided ? (Number(mainNet) > 0 ? "AVOIDED_RISK" : Number(mainNet) < 0 ? "MISSED_PROFIT" : "NEUTRAL") : null)
        : (cat.verdict !== undefined
          ? cat.verdict
          : (decided ? (Number(catNet) > 0 ? "AVOIDED_RISK" : Number(catNet) < 0 ? "MISSED_PROFIT" : "NEUTRAL") : null));
      const allHold = catRulesNonDiag.length > 0 && catRulesNonDiag.every(r => r.mechanism === "EXIT_HOLD");
      const verdictNode = restrictionVerdictPill({mechanism: allHold ? "EXIT_HOLD" : "ENTRY_BLOCK"}, triggers, decided, verdict);
      const cardEl = elt("div",undefined,"restriction-cat-card"+(validationUI.restrictionCat === cat.id ? " restriction-cat-active" : ""));
      cardEl.setAttribute("role","button");
      cardEl.setAttribute("tabindex","0");
      cardEl.setAttribute("aria-pressed", String(validationUI.restrictionCat === cat.id));
      const toggleCat = () => {
        validationUI.restrictionCat = validationUI.restrictionCat === cat.id ? "ALL" : cat.id;
        validationUI.restrictionRule = "";
        validationUI.eventPage = 1;
        paint();
      };
      cardEl.addEventListener("click", toggleCat);
      cardEl.addEventListener("keydown", ev => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); toggleCat(); }
      });
      const head = elt("div",undefined,"restriction-cat-head");
      head.append(elt("strong", cat.label), verdictNode);
      const val = elt("strong", fmtSignedDecimal(mainNet)+" 元", "restriction-cat-value numeric "+toneOf(mainNet));
      const meta = elt("small",
        activeRules+"/"+catalogRules+" 项触发 · 正 "+pos+" / 负 "+neg+(decided ? "（"+pct(pos / decided, 100)+"）" : "")
        +(mainAv != null ? " · 规避 "+fmtSignedDecimal(mainAv)+" / 丢失 "+fmtSignedDecimal(mainMs) : ""),
        "muted");
      const liveRules = catRulesAll.filter(r => r.live_connected !== false);
      const shadowRules = catRulesAll.filter(r => r.live_connected === false);
      const statusRow = elt("div", undefined, "pill-row restriction-cat-status");
      statusRow.append(
        pill("实盘已接入 "+liveRules.length+" 项", "ok"),
        pill("尚未接入 "+shadowRules.length+" 项", shadowRules.length ? "warn" : "muted"),
      );
      const fmtRuleBrief = r => {
        if (!(r.triggers > 0)) return r.name+"（未触发）";
        const base = r.name+" "+fmtSignedDecimal(r.net_impact_cny);
        if (r.avoided_risk_cny == null || r.missed_profit_cny == null) return base;
        const p = r.mechanism === "EXIT_HOLD" ? "保 " : "避 ";
        const n = r.mechanism === "EXIT_HOLD" ? "撤 " : "失 ";
        return base+"（"+p+fmtSignedDecimal(r.avoided_risk_cny)+" / "+n+fmtSignedDecimal(r.missed_profit_cny)+"）";
      };
      const liveLine = elt("small", undefined, "restriction-cat-group");
      liveLine.append(elt("strong", "实盘已接入："), document.createTextNode(liveRules.length ? liveRules.map(fmtRuleBrief).join(" · ") : "无"));
      const shadowLine = elt("small", undefined, "restriction-cat-group"+(shadowRules.length ? " is-pending" : ""));
      shadowLine.append(elt("strong", "尚未接入："), document.createTextNode(shadowRules.length
        ? shadowRules.map(r => fmtRuleBrief(r)+(r.live_status_note ? " ["+r.live_status_note+"]" : "")).join(" · ")
        : "无"));
      cardEl.append(head, val, meta, statusRow, liveLine, shadowLine);
      if (hasAttr && cat.attributed_net_impact_cny !== catNet) {
        const subDual = cat.avoided_risk_cny != null
          ? "（避 "+fmtSignedDecimal(cat.avoided_risk_cny)+" / 失 "+fmtSignedDecimal(cat.missed_profit_cny)+"）"
          : "";
        cardEl.append(elt("small", "单类独立（未跨类去重）"+fmtSignedDecimal(catNet)+subDual, "muted restriction-cat-rules"));
      }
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
        validationUI.eventPage = 1;
        paint();
      });
      btn.setAttribute("aria-pressed", String(validationUI.restrictionCat === id));
      tabs.append(btn);
    }
    const right = elt("div",undefined,"filter-controls");
    right.append(button(validationUI.showZeroRules ? "隐藏未触发规则" : "显示全部 "+(t.catalog_rules ?? impacts.rules?.length ?? 0)+" 项规则", () => {
      validationUI.showZeroRules = !validationUI.showZeroRules;
      paint();
    }));
    if (validationUI.restrictionRule) {
      right.append(button("查看全部明细", () => {
        validationUI.restrictionRule = "";
        validationUI.eventPage = 1;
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
      const posLabel = r.mechanism === "EXIT_HOLD" ? "保利 " : "避险 ";
      const negLabel = r.mechanism === "EXIT_HOLD" ? "回撤 " : "少赚 ";
      const splitSub = r.avoided_risk_cny != null && r.missed_profit_cny != null
        ? posLabel+fmtSignedDecimal(r.avoided_risk_cny)+" / "+negLabel+fmtSignedDecimal(r.missed_profit_cny)
          +(r.diagnostic ? " · 不入合计" : "")
        : (r.diagnostic ? "不重复计入合计" : null);
      const netNode = splitSub
        ? cellStack(fmtSignedDecimal(r.net_impact_cny), splitSub, {mainTone: toneOf(r.net_impact_cny)})
        : signed(r.net_impact_cny, fmtSignedDecimal(r.net_impact_cny));
      const detailCell = r.triggers > 0
        ? button(selected ? "收起" : "查看 ("+r.triggers+")", () => {
            validationUI.restrictionRule = selected ? "" : r.rule_id;
            validationUI.eventPage = 1;
            paint();
          })
        : "—";
      const titleWrap = elt("div", undefined, "cell-stack");
      const titleRow = elt("div", undefined, "pill-row");
      const liveConnected = r.live_connected !== false;
      const livePill = pill(r.live_status_label || (liveConnected ? "实盘已接入" : "尚未接入"), liveConnected ? "ok" : "warn");
      if (r.live_status_note) livePill.title = r.live_status_note;
      titleRow.append(elt("strong", r.name), livePill);
      titleWrap.append(titleRow, elt("small", r.category_label+" · "+r.condition));
      if(window.RuleConfiguration)titleWrap.append(window.RuleConfiguration.link("etf",r,undefined,impacts.range));
      // 7 列：分类并入规则名格，T+1 与评估期均值同格。
      return [
        titleWrap,
        r.triggers ? r.triggers+" 次（"+r.unique_targets+"）" : "0 次",
        cellStack(countText, (r.decided ? "已判定 "+r.decided+" 次"+ratioText : "待行情 "+r.pending_count+" 次")
          + (r.neutral_count ? " · 持平 "+r.neutral_count : "")),
        cellStack(signedPct(r.mean_t1_return), elt("small","评估 "+signedPct(r.mean_eval_return),"numeric "+toneOf(r.mean_eval_return)), {mainTone: toneOf(r.mean_t1_return)}),
        netNode,
        restrictionVerdictPill(r, r.triggers, r.decided, r.verdict),
        detailCell,
      ];
    });
    const ruleTable = table(
      ["限制规则与触发条件","触发（去重）","正向 vs 负向","T+1 / 评估期均值","去重净贡献（元）","评估结论","明细"],
      ruleRows,
      "当前筛选条件下没有限制规则",
      (row, index) => {
        if (visibleRules[index]?.rule_id === validationUI.restrictionRule) row.classList.add("restriction-active-row");
      }
    );
    ruleTable.classList.add("validation-table");
    ruleTable.dataset.testid = "restriction-rule-table";

    const activeRule = validationUI.restrictionRule ? ruleMap[validationUI.restrictionRule] : null;
    const filteredEvents = (impacts.events || []).filter(e =>
      activeRule ? e.rule_id === activeRule.rule_id
        : (validationUI.restrictionCat === "ALL" || e.category === validationUI.restrictionCat));
    const detailHeading = elt("div",undefined,"card-head-row restriction-detail-head");
    detailHeading.append(
      elt("h3", activeRule
        ? "逐笔明细 · "+activeRule.name+"（"+filteredEvents.length+" 条）"
        : "逐笔限制触发与事后表现明细（"+filteredEvents.length+" 条）")
    );
    const shownEvents = window.ruleEventPage(filteredEvents, validationUI, paint, detailHeading);
    const eventRows = shownEvents.map(e => {
      const rule = ruleMap[e.rule_id];
      const baseEvalSub = TOUCH_LABELS[e.touch_first] || (e.compare_price != null ? "对比价 "+decimalText(e.compare_price,3) : null);
      const tl = e.threshold_lines;
      const lineSub = tl ? "止损−"+(Number(tl.stop)*100).toFixed(2)+"%/目标+"+(Number(tl.target)*100).toFixed(2)+"%/"+tl.max_days+"日" : null;
      const evalSub = [baseEvalSub, lineSub].filter(Boolean).join(" · ") || null;
      const stageSub = e.parameters_version != null ? e.stage+" · 门限v"+e.parameters_version : e.stage;
      const dedupNote = e.touch_first === "CAPACITY_FULL" ? "满额换仓·未累加" : "同日重复·未累加";
      // 单笔影响与结论同格：数值 + 基准/去重短签 + 结论印章。
      const impactCell = elt("div", undefined, "cell-stack");
      impactCell.append(elt("strong", fmtSignedDecimal(e.rule_impact_cny), "numeric "+toneOf(e.rule_impact_cny)));
      const impactSub = e.dedup_primary === false ? dedupNote : (e.budget_or_amount_cny != null ? "基准 "+decimalText(e.budget_or_amount_cny)+" 元" : null);
      if (impactSub) impactCell.append(elt("small", impactSub));
      impactCell.append(restrictionEventPill(e.mechanism, e.verdict));
      // 7 列：档位/环节并入触发详情，参考价并入 T+1，影响与结论同格。
      return [
        cellStack(String(e.at).slice(5,16).replace("T"," "), e.slot ? e.slot+" 轮" : e.trade_date),
        cellStack(elt("strong", rule?.name || e.rule_id), e.reason),
        cellStack(e.etf+(e.name ? " "+e.name : ""), sectorText(e.sector_id)),
        cellStack(e.detail, restrictionRegimeLabel(e.regime)+" · "+stageSub),
        cellStack(signedPct(e.t1_return), elt("small","参考 "+decimalText(e.ref_price,3),"numeric"), {mainTone: toneOf(e.t1_return)}),
        cellStack(signedPct(e.eval_return), evalSub, {mainTone: toneOf(e.eval_return)}),
        impactCell,
      ];
    });
    const detailTable = table(
      ["时间 / 轮次","限制规则","ETF / 板块","触发详情 / 档位","T+1 / 参考价","评估涨跌 / 触线","单笔影响 / 结论"],
      eventRows,
      "当前筛选条件下暂无触发记录"
    );
    detailTable.classList.add("validation-table");
    detailTable.dataset.testid = "restriction-event-table";
    bodyWrap.replaceChildren(catSection, bar, ruleTable, detailHeading, detailTable);
  };
  paint();
  node.append(strip, caliberFold, bodyWrap);
  return fold;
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
    validationUI.start = start.value; validationUI.end = end.value; validationUI.eventPage = 1; await renderValidation();
  }, "primary"), button("导出候选明细", () => exportValidation("candidates")),
    button("导出轮次对照", () => exportValidation("rounds")),
    button("导出限制影响", () => exportRestrictionImpacts(impacts)));
  const rule = data.label, agree = data.agreement;
  // 第一层：页头一行结论 + 短状态徽标；查询/导出控件留在页头右侧。
  const head=elt("div",undefined,"head"),copy=elt("div");
  copy.append(elt("p","规则追踪 · 旧规则 vs 新规则","eyebrow"),elt("h1","ETF交易规则追踪"));
  const concl=elt("p",undefined,"page-conclusion");concl.dataset.testid="validation-conclusion";
  const conclText=elt("span","第 1 顺位相同 "+(agree.same_top ?? 0)+" / "+(agree.rounds ?? 0)+" 轮");
  const badge=elt("span","就绪","status-badge");badge.dataset.testid="validation-badge";
  concl.append(conclText,badge);copy.append(concl);
  head.append(copy,controls);
  // 规则说明表 + 版本说明 + 重合/新闻口径统一下沉到「新旧规则口径」折叠。
  const {fold:ruleFold,body:ruleBody}=techFold("新旧规则口径","validation-rule-caliber");
  ruleBody.append(ruleDefinitions(),
    elt("p","以报告发布时的 ETF 报价为参考价，T+1 起看 "+rule.sessions+" 个交易日：先触达 +"+pct(rule.target,100)+
      " 记止盈，先触达 "+pct(rule.stop,100)+" 记止损。新规则在收盘后用旧规则当轮的同一份冻结数据补算，不参与买卖。标签版本 "+
      data.label_version+"，规则版本 "+(data.rule_params?.version || "")+"。","muted"),
    elt("p","进入队列的板块平均重合 "+(agree.mean_overlap == null ? "—" : pct(agree.mean_overlap,100))+"。新闻热度分组只看旧规则队列：热度高的组后续更好，说明新规则里的新闻分有效；12-07 之前没有新闻数据，全部落在无热度组。","muted"));
  // 区块顺序：结论 2 指标 → 收益曲线 → 队列表 → 新闻表 →（折叠）限制规则影响。
  $("screen").replaceChildren(head,validationMetrics(data),ruleFold,validationChart(data),engineTable(data),newsCompareTable(news),
    restrictionImpactsCard(impacts));
  if (window.StrategyPolicy) {
    $("screen").append(window.StrategyPolicy.dimensions(impacts,(from,to)=>{
      validationUI.start=from;validationUI.end=to;validationUI.eventPage=1;return renderValidation();
    }));
    policyLink(false);
    if(window.RuleConfiguration)$("screen").prepend(window.RuleConfiguration.strategies("etf"));
  }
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
    if (page==="stock-penetration") {
      action(()=>window.stockPenetrationReload?.());
      return;
    }
    if (page==="stock-rule-tracking") {
      action(()=>window.stockRuleTrackingReload?.());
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
      socket.send(JSON.stringify({ticket:result.ticket,after_cursor:marketStream.cursor,topics:["market","report","datasets"]}));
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
      if (value.type==="update" && ["stock-penetration","stock-rule-tracking"].includes(state.page)
          && (value.data?.topic!=="datasets" || value.data?.dataset!=="stock-penetration")) return;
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
    const target=window.RuleConfiguration?.route(location.hash);
    await navigate(target?(target.scope==="stock"?"stock-policy":"strategy-policy"):"overview",
      {reuseView:true,ruleId:target?.ruleId,fromRule:!!target});
    connectMarketStream();
  } catch(error) {
    state.token=""; $("login-status").textContent=error.message;
  } finally { submit.disabled=false; }
});
$("logout").addEventListener("click",logout);
document.querySelectorAll("[data-page]").forEach(b=>b.addEventListener("click",()=>action(()=>navigate(b.dataset.page))));
window.addEventListener?.("hashchange",()=>{
  const target=window.RuleConfiguration?.route(location.hash);
  if(target&&state.token)action(()=>navigate(target.scope==="stock"?"stock-policy":"strategy-policy",{ruleId:target.ruleId,fromRule:true}));
  else if(!location.hash&&state.token&&["strategy-policy","stock-policy"].includes(state.page))
    action(()=>navigate(state.page==="stock-policy"?"stock-rule-tracking":"validation"));
});
