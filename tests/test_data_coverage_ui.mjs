// Exercise the shipped page without a browser dependency or external requests.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag,document){this.tagName=tag;this.ownerDocument=document;this.children=[];this.attributes={};this.dataset={};this.style={};this.events={};this.className="";this.value="";this.hidden=false;this._text="";
    this.classList={add:(name)=>this.toggleClass(name,true),toggle:(name,value)=>this.toggleClass(name,value)};
  }
  toggleClass(name,value){const values=new Set(this.className.split(/\s+/).filter(Boolean));if(value??!values.has(name))values.add(name);else values.delete(name);this.className=[...values].join(" ");}
  append(...nodes){for(let node of nodes){if(typeof node==="string")node=this.ownerDocument.createTextNode(node);node.parent=this;this.children.push(node);if(this.tagName==="select"&&!this.value)this.value=node.value;}}
  prepend(...nodes){const existing=this.children;this.children=[];this.append(...nodes,...existing);}
  appendElement(tag){const node=this.ownerDocument.createElement(tag);this.append(node);return node;}
  createTHead(){return this.appendElement("thead");}
  createTBody(){return this.appendElement("tbody");}
  insertRow(){return this.appendElement("tr");}
  insertCell(){return this.appendElement("td");}
  replaceChildren(...nodes){for(const child of this.children)child.parent=null;this.children=[];this._text="";this.append(...nodes);}
  insertBefore(node,target){node.parent=this;this.children.splice(this.children.indexOf(target),0,node);}
  set textContent(value){this.replaceChildren();this._text=String(value);}
  get textContent(){return this._text+this.children.map(child=>child.textContent).join("");}
  get childElementCount(){return this.children.length;}
  get firstElementChild(){return this.children[0];}
  get rows(){return this.children;}
  get isConnected(){return this===this.ownerDocument.body||Boolean(this.parent?.isConnected);}
  setAttribute(name,value){this.attributes[name]=String(value);if(name==="class")this.className=String(value);}
  addEventListener(name,listener){(this.events[name]??=[]).push(listener);}
  checkValidity(){return this.type!=="month"||/^\d{4}-(0[1-9]|1[0-2])$/.test(this.value)&&this.value>=this.min&&this.value<=this.max;}
  reportValidity(){return true;}
  focus(){this.ownerDocument.activeElement=this;}
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(listener=>listener({preventDefault(){},...extra})));}
}

function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(child=>walk(child,predicate))];}
function css(root,name){return walk(root,node=>node.className.split(/\s+/).includes(name));}
function button(root,label){return walk(root,node=>node.tagName==="button"&&node.textContent===label)[0];}
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const pending=()=>{let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};};

function reportPage(entry){
  const nodes=new Map();
  const document={createElement(tag){return new Element(tag,this);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id))nodes.set(id,this.createElement("div"));return nodes.get(id);},
    querySelectorAll(){return [];}};
  document.body=document.createElement("body");
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  const panel=document.createElement("section");
  context.reportDetail(panel,entry,()=>{throw new Error("render must not request data");});
  return panel;
}

test("report shows one strategy weight gap and separates recovered facts from publication time",()=>{
  const gap={products:[],coverage_gaps:{weights:{reason:"WEIGHTS_UNVERIFIED",products:1351,scope_products:12,indexes:100}}};
  const entry={round_slot:"10:35",status:"PARTIAL",at:"2026-11-17T11:15:25+08:00",
    data_as_of:"2026-11-17T10:35:11+08:00",raw:JSON.stringify({summary:"已保存的研判",sectors:[]}),sectors:{},
    input_meta:{manual_recovery:{retry_of:"failed",source_cutoff:"2026-11-17T10:35:14+08:00",
      executed_at:"2026-11-17T11:15:25+08:00",decision_hash:"private-ledger-reference"},
      etf_recommendations:{sectors:{bank:gap,chip:gap}}}};
  const original=JSON.stringify(entry),text=reportPage(entry).textContent;
  assert.ok(text.includes("10:35轮·手动恢复"));
  assert.ok(text.includes("事实截止 2026-11-17 10:35:14 · 恢复发布 2026-11-17 11:15:25"));
  assert.equal(text.split("资料待补：策略范围内12只ETF缺可用成分权重").length-1,1);
  assert.ok(!text.includes("1351只ETF"));
  assert.ok(!text.includes("24只ETF"));
  assert.ok(!text.includes("private-ledger-reference"));
  assert.equal(JSON.stringify(entry),original);
  delete gap.coverage_gaps.weights.scope_products;
  assert.ok(!reportPage(entry).textContent.includes("缺可用成分权重"));
});

test("ordinary report retains its existing title and data clock",()=>{
  const entry={round_slot:"10:35",status:"PARTIAL",at:"2026-11-17T10:35:30+08:00",
    data_as_of:"2026-11-17T10:35:11+08:00",raw:JSON.stringify({sectors:[]}),sectors:{},input_meta:{}};
  const text=reportPage(entry).textContent;
  assert.ok(text.includes("10:35 轮报告"));
  assert.ok(text.includes("发布 2026-11-17 10:35:30 · 数据 2026-11-17 10:35:11"));
  assert.ok(!text.includes("手动恢复"));
});

test("direction report separates reference checks from selected ETF execution gaps",()=>{
  const entry={round_slot:"13:05",status:"PARTIAL",at:"2026-11-17T13:06:00+08:00",
    raw:JSON.stringify({sectors:[]}),sectors:{},input_meta:{etf_recommendations:{method:"etf-direction-first-v2",sectors:{chip:{products:[{
      etf:"588100.SH",ai_selected:true,recommendation_status:"PENDING",association_status:"VERIFIED",execution_eligibility:"PENDING",
      execution_reasons:["PRODUCT_RULE_UNVERIFIED","TRADE_UNIT_UNVERIFIED"],checks:{mainboard:{effect:"REFERENCE",required:false,result:"FAIL",value:0}}
    }]}}}}};
  const original=JSON.stringify(entry),text=reportPage(entry).textContent;
  assert.ok(text.includes("AI已选·执行资料待补 · 交易规则待核验 · 交易单位待核验"));
  assert.ok(text.includes("研判参考"));
  assert.ok(!text.includes("静态未通过"));
  assert.ok(!text.includes("PRODUCT_RULE_UNVERIFIED"));
  assert.equal(JSON.stringify(entry),original);
});

function coverage(month="2026-11",view="daily"){
  const days=Array.from({length:new Date(Number(month.slice(0,4)),Number(month.slice(5)),0).getDate()},(_,index)=>{
    const date=month+"-"+String(index+1).padStart(2,"0");
    const status=index===0?"CLOSED":index===2?"PARTIAL":index<13?"AVAILABLE":"PENDING";
    return {date,is_open:status!=="CLOSED",status,available_count:status==="AVAILABLE"?4:status==="PARTIAL"?2:0,expected_count:4,datasets:[
      {dataset:"daily",label:"日线行情",status:status==="AVAILABLE"?"AVAILABLE":"MISSING",row_count:status==="AVAILABLE"?5571:null,ready_count:null,source_at:null,updated_at:null},
      {dataset:"daily_assessment",label:"盘后策略评估",status:"AVAILABLE",row_count:11142,ready_count:0,source_at:"2026-11-13T15:00:00+08:00",updated_at:"2026-11-16T09:00:00+08:00"},
    ]};
  });
  return {month,view,latest_business_date:"2026-11-13",summary:{available:11,partial:1,missing:0},days};
}

async function page(updates){
  const document={createElement(tag){return new Element(tag,this);},createElementNS(_ns,tag){return this.createElement(tag);},createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;}};
  document.body=document.createElement("body");const screen=document.createElement("main");document.body.append(screen);
  const calls=[];let handler=null,current=true;
  const api=async(path,method="GET")=>{calls.push({path,method});if(path.endsWith("/data-updates"))return updates||{latest_business_date:"2026-11-13",datasets:[],recent_jobs:[]};
    const query=new URL(path,"http://fixtures.invalid").searchParams;
    return handler?handler(query.get("month"),query.get("view")):coverage(query.get("month"),query.get("view"));};
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams});
  vm.runInContext(readFileSync(new URL("../web/data-updates.js",import.meta.url),"utf8"),context);
  await context.window.renderDataUpdates({screen,api,apiRoot:"/api/v2/workspace",newRequestId:()=>"test",isCurrent:()=>current,navigate(){}});
  return {screen,document,calls,setHandler(value){handler=value;},leave(){current=false;}};
}

test("coverage dates show records and zero score readiness; inspecting dates only reads loaded data",async()=>{
  const app=await page(),{screen,calls}=app;
  assert.equal(css(screen,"update-option").length,5);
  assert.equal(css(screen,"coverage-day").length,30);
  assert.equal(css(screen,"coverage-blank").length,12); // November begins on Sunday.
  assert.ok(css(screen,"coverage-detail")[0].textContent.includes("归档 11,142 条 · 可评分 0 条"));
  const selected=css(screen,"coverage-day").find(node=>node.dataset.date==="2026-11-02");
  const before=calls.length;await selected.dispatch("click");
  assert.equal(calls.length,before);
  assert.equal(selected.attributes["aria-pressed"],"true");
  assert.ok(css(screen,"coverage-detail")[0].textContent.includes("2026 / 11 / 02"));
  await selected.dispatch("keydown",{key:"ArrowRight"});
  assert.equal(app.document.activeElement.dataset.date,"2026-11-03");
  assert.ok(css(screen,"coverage-detail")[0].textContent.includes("部分缺项"));
  assert.ok(calls.every(call=>call.method==="GET"));
});

test("month and view responses are fenced; retry restores the calendar after a failed read",async()=>{
  const app=await page(),{screen,calls}=app;
  const earlier=pending(),latest=pending();app.setHandler(month=>month==="2026-10"?earlier.promise:latest.promise);
  const previous=walk(screen,node=>node.attributes["aria-label"]==="上个月")[0];
  await previous.dispatch("click");await previous.dispatch("click");
  latest.resolve(coverage("2026-09"));await settle();
  earlier.resolve(coverage("2026-10"));await settle();
  assert.ok(css(screen,"coverage-day").every(node=>node.dataset.date.startsWith("2026-09")));
  app.setHandler(async()=>{throw new Error("读取失败示例");});await button(screen,"刷新日历").dispatch("click");await settle();
  assert.equal(css(screen,"coverage-layout")[0].hidden,true);
  assert.ok(screen.textContent.includes("读取失败示例"));
  app.setHandler((month,view)=>coverage(month,view));await button(screen,"重试").dispatch("click");await settle();
  assert.equal(css(screen,"coverage-layout")[0].hidden,false);
  const view=walk(screen,node=>node.tagName==="select")[0];view.value="assessment";await view.dispatch("change");await settle();
  assert.ok(css(screen,"coverage-day").some(node=>node.textContent.includes("已归档")));
  assert.ok(calls.at(-1).path.endsWith("month=2026-09&view=assessment"));
  const archived=css(screen,"coverage-day").find(node=>node.dataset.date.endsWith("-13"));
  assert.equal(css(archived,"coverage-day__count")[0].textContent,"1.1万");
  assert.equal(css(archived,"coverage-day__count")[0].title,"11,142 条归档");
  assert.ok(archived.attributes["aria-label"].includes("11,142 条归档"));
  const before=calls.length;await button(screen,"刷新状态").dispatch("click");
  assert.equal(calls.length,before+2);
  assert.ok(calls.every(call=>call.method==="GET"));
});

test("partially saved assessments show archived rows instead of a complete-looking dataset ratio",async()=>{
  const app=await page(),{screen}=app;
  app.setHandler((month,view)=>{
    const result=coverage(month,view),day=result.days.find(item=>item.date.endsWith("-13"));
    day.status="PARTIAL";day.available_count=day.expected_count=1;
    day.datasets.find(item=>item.dataset==="daily_assessment").row_count=5000;
    return result;
  });
  const view=walk(screen,node=>node.tagName==="select")[0];view.value="assessment";await view.dispatch("change");await settle();
  const day=css(screen,"coverage-day").find(node=>node.dataset.date==="2026-11-13");
  assert.ok(day.textContent.includes("归档未齐"));
  assert.ok(day.textContent.includes("5,000"));
  assert.ok(!day.textContent.includes("1 / 1"));
  assert.ok(day.attributes["aria-label"].includes("5,000 条归档"));
  assert.ok(css(screen,"coverage-detail")[0].textContent.includes("归档 5,000 条 · 可评分 0 条"));
  assert.ok(css(screen,"coverage-detail")[0].textContent.includes("应归档 11,142 条"));
  assert.equal(css(screen,"coverage-record__state--partial").length,1);
});

test("live accounting overview and trades view round QMT display numbers to 2 decimal places",async()=>{
  const nodes=new Map();
  const document={createElement(tag){return new Element(tag,this);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id))nodes.set(id,this.createElement("div"));return nodes.get(id);},
    querySelectorAll(){return [];}};
  const tradesResp={
    fee_rules:{etf_commission_rate:"0.00025",etf_min_fee_cny:"0",transfer_fee_rate:"0",stamp_duty_sell_rate:"0",updated_at:"2026-12-02T19:36:30+08:00"},
    summary:{open_cost_cny:"44.81",realized_pnl_cny:"-0.26",total_fees_cny:"0.07",unconfirmed_fee_count:0,incomplete_count:0},
    closed_summary:[{etf:"159805.SZ",name:"鹏华中证传媒ETF",buy_quantity:100,buy_amount_cny:"105.5",sell_quantity:100,sell_amount_cny:"105.3",total_fees_cny:"0.06",realized_pnl_cny:"-0.26"}],
    positions:[],
    fills:[{request_id:"qmt-1",etf:"515880.SH",side:"BUY",executed_at:"2026-12-02T11:15:17+08:00",price_cny:"0.448",quantity:100,amount_cny:"44.8",fees_cny:"0.01",source:"QMT_SYNC",fee_source:"MANUAL_CONFIRMED"}],
  };
  const qmtResp={
    sync_state:"LIVE_ONLINE",age_seconds:4.7,
    snapshot:{account_alias:"hermes-auto",account_tail:"9072",snapshot_at:"2026-12-02T14:00:00+08:00",cash_frozen:"0"},
    portfolio_summary:{total_asset:"78330.88",strategy_asset_base:"76839.88",strategy_market_value:"45.2",strategy_position_ratio_pct:"0.06",cash_available:"76793.68",cash_ratio_pct:"99.94",non_strategy_market_value:"1491",qmt_float_profit_cny:"0.4"},
    reconciliation:[{etf:"515880.SH",name:"通信ETF",target_shares:25700,qmt_shares:100,qmt_sellable:0,qmt_current_price:"0.452",qmt_unit_cost:"0.4480001",qmt_market_value:"45.2",weight_pct:"0.06",qmt_float_profit:"0.4",qmt_return_pct:"0.89",ledger_shares:100,ledger_basis_cny:"44.81",ledger_realized_pnl_cny:"0",qmt_minus_ledger:0,status:"TARGET_DIFF"}],
    non_strategy_positions:[{symbol:"000833.SZ",total_shares:100,sellable_shares:100,market_value:"1491",total_asset_weight_pct:"1.9",unit_cost:"38.9250001"}],
    closed_summary:tradesResp.closed_summary,
  };
  const fetch=async(url)=>({ok:true,json:async()=>url.endsWith("/trades")?tradesResp:url.endsWith("/qmt-sync")?qmtResp:{reference:null}});
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams,fetch,setTimeout,clearTimeout});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  const ov=context.qmtOverviewCard({
    sync_state:"MARKET_CLOSED",snapshot_at:"2026-12-02T16:22:36+08:00",account_alias:"hermes-auto",account_tail:"9072",
    strategy_asset_base:"76839.88",strategy_market_value:"45.2",strategy_position_ratio_pct:"0.06",
    cash_available:"76793.68",cash_ratio_pct:"99.94",qmt_float_profit_cny:"0.4",ledger_realized_pnl_cny:"-0.26",total_fees_cny:"0.07",
    top_positions:[{etf:"515880.SH",name:"通信ETF",qmt_shares:100,qmt_market_value:"45.2",weight_pct:"0.06",qmt_float_profit:"0.4",status:"TARGET_DIFF"}],
  });
  for (const val of ["45.20","0.40","-0.26","0.07","0.06%"]) assert.ok(ov.textContent.includes(val),val);

  vm.runInContext('state.token="tok";state.page="trades";',context);
  await context.renderTrades();
  vm.runInContext("stopPoll()",context); // the page schedules its own refresh
  const screenText=nodes.get("screen").textContent;
  for (const val of ["0.45","38.93","45.20","1491.00","0.40","105.50","105.30","1.90%","5 秒前"]) {
    assert.ok(screenText.includes(val),val);
  }
  assert.ok(!screenText.includes("0.4480001"));
  assert.ok(!screenText.includes("38.9250001"));
  const commInput=walk(nodes.get("screen"),n=>n.tagName==="input"&&n.name==="etf_commission_rate")[0];
  assert.equal(commInput.value,"0.00025");
});

test("login, overview reuse, and initial WS snapshot deduplicate /overview requests",async()=>{
  const nodes=new Map();
  const makeNode=(tag,id)=>{
    const el=new Element(tag,document);
    if (id==="login-form") {
      const btn=new Element("button",document);
      const tokenInput=new Element("input",document);
      tokenInput.name="token"; tokenInput.value="secret-tok";
      el.elements={token:tokenInput};
      el.querySelector=()=>btn;
      el.reset=()=>{};
    }
    return el;
  };
  const document={
    createElement(tag){return new Element(tag,this);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id))nodes.set(id,makeNode("div",id));return nodes.get(id);},
    querySelectorAll(){return [];},
    querySelector(){return null;},
  };
  let overviewCalls=0, draftsCalls=0;
  const overviewPayload={
    environment:"production",slots:["09:35","10:35","13:05","14:05","14:30"],
    reports:[],round_sectors:[],rotation_window:[],rotation:{},cycles:[],
    evaluation:{entered:0,closed:0,open_or_pending:0,cancelled_before_entry:0,GROSS:{closed:0,wins:0},NET:{closed:0,wins:0},profit_statistics:{}},
    evaluation_recent:null,new_cycle_rule:{},v22_account:null,qmt_summary:null,
    market:{observed_at:"2026-12-02T15:00:00+08:00",quality:{etf_quote_count:0,sector_count:0,missing_sectors:0},counts:{up:0,down:0,flat:0,unknown:0},leaders:[]},
  };
  const fetch=async(url)=>{
    if (url==="/api/v2/workspace/overview") { overviewCalls++; return {ok:true,json:async()=>overviewPayload}; }
    if (url==="/api/v2/workspace/drafts") { draftsCalls++; return {ok:true,json:async()=>({drafts:[]})}; }
    if (url==="/api/v2/workspace/touch") return {ok:true,json:async()=>({result:null})};
    if (url==="/api/v2/market/ws-ticket") return {ok:true,json:async()=>({ticket:"t1"})};
    if (url.startsWith("/api/v2/workspace/archive")) return {ok:true,json:async()=>({items:[],next_cursor:null})};
    return {ok:true,json:async()=>({})};
  };
  const sockets=[];
  class FakeWebSocket {
    constructor(url){this.url=url;this.listeners={};sockets.push(this);}
    addEventListener(name,fn){(this.listeners[name]??=[]).push(fn);}
    send(){}
    close(){}
    emit(name,ev){for (const fn of this.listeners[name]||[]) fn(ev);}
  }
  const scheduled=[];
  const context=vm.createContext({
    window:{},document,Node:Element,Intl,Date,URL,URLSearchParams,fetch,WebSocket:FakeWebSocket,
    setTimeout:(fn)=>scheduled.push(fn),clearTimeout:()=>{},
    location:{href:"http://127.0.0.1/",protocol:"http:"},
  });
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);

  await nodes.get("login-form").dispatch("submit",{currentTarget:nodes.get("login-form")});
  await settle();
  assert.equal(overviewCalls,1);

  // Initial WS snapshot with prevCursor 0-0 and reset=false must not re-fetch /overview.
  assert.equal(sockets.length,1);
  sockets[0].emit("message",{data:JSON.stringify({type:"snapshot",cursor:"10-0",reset:false})});
  assert.equal(scheduled.length,0);

  // Navigating back to overview reuses fresh state.view without re-fetching.
  await context.navigate("overview",{reuseView:true});
  assert.equal(overviewCalls,1);

  // Explicit reload button refreshes /overview once.
  await button(nodes.get("screen"),"刷新").dispatch("click");
  assert.equal(overviewCalls,2);

  // An actual update or reset=true snapshot triggers refreshFromStream on overview.
  await context.navigate("overview",{reuseView:true});
  sockets[0].emit("message",{data:JSON.stringify({type:"update",cursor:"11-0"})});
  assert.equal(scheduled.length,1);
  await scheduled.shift()();
  assert.equal(overviewCalls,3);
});

test("login failure keeps the token cleared and shows a friendly Chinese error without entering the workspace",async()=>{
  const nodes=new Map();
  const submitBtn=new Element("button",null);
  const makeNode=(tag,id)=>{
    const el=new Element(tag,document);
    if (id==="login-form") {
      const tokenInput=new Element("input",document);
      tokenInput.name="token"; tokenInput.value="bad-tok";
      el.elements={token:tokenInput};
      el.querySelector=()=>submitBtn;
      el.reset=()=>{};
    }
    return el;
  };
  const document={
    createElement(tag){return new Element(tag,this);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id))nodes.set(id,makeNode("div",id));return nodes.get(id);},
    querySelectorAll(){return [];},
    querySelector(){return null;},
  };
  document.body=document.createElement("body");
  const fetch=async(url)=>{
    if (url==="/api/v2/workspace/overview") return {ok:false,json:async()=>({error:"AUTH_REQUIRED"})};
    return {ok:true,json:async()=>({})};
  };
  const scheduled=[];
  const context=vm.createContext({
    window:{},document,Node:Element,Intl,Date,URL,URLSearchParams,fetch,
    setTimeout:(fn)=>scheduled.push(fn),clearTimeout:()=>{},
    location:{href:"http://127.0.0.1/",protocol:"http:"},
  });
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  document.getElementById("login").hidden=false;
  document.getElementById("workspace").hidden=true;

  await nodes.get("login-form").dispatch("submit",{currentTarget:nodes.get("login-form")});
  await settle();
  // 校验与提交逻辑不变：令牌清空、停留登录页、按钮恢复可用，错误为中文友好文案。
  assert.equal(nodes.get("login-status").textContent,"访问令牌无效");
  assert.equal(vm.runInContext("state.token",context),"");
  assert.equal(nodes.get("login").hidden,false);
  assert.equal(nodes.get("workspace").hidden,true);
  assert.equal(submitBtn.disabled,false);
  assert.ok(!document.body.className.includes("page-overview"));
});

const byTestId=(root,id)=>walk(root,node=>node.dataset&&node.dataset.testid===id)[0];
const headColumns=(root,testid)=>{const wrap=byTestId(root,testid);const table=wrap.children[0];return table.children[0].children[0].children.length;};

test("paper header: ≤30-char conclusion, badge, four KPIs, ≤8-char option subtitles and folded methodology",async()=>{
  const {screen}=await page();
  const conclusion=byTestId(screen,"data-updates-conclusion");
  assert.ok(conclusion.textContent.length<=30,conclusion.textContent);
  assert.equal(conclusion.textContent,"数据集已更新 · 覆盖至 2026-11-13");
  assert.equal(byTestId(screen,"data-updates-badge").textContent,"就绪");
  const kpis=byTestId(screen,"data-updates-kpis");
  assert.equal(kpis.children.length,4);
  assert.equal(byTestId(screen,"data-updates-kpi-latest").children[1].textContent,"2026-11-13");
  const options=byTestId(screen,"data-updates-options");
  assert.equal(options.children.length,5);
  for(const option of options.children){
    const subtitle=option.children[1];
    assert.ok(subtitle.textContent.length<=8,subtitle.textContent);
  }
  // 方法学全文收进卡片右上「说明」折叠，卡片副标题只留短词。
  const method=byTestId(screen,"data-updates-method");
  assert.equal(method.tagName,"details");
  for(const note of ["按日期补日线、复权、指标和筹码","只更新已经完成的交易周","股票资料、交易日历、申万行业","指定月份的概念成分和解禁","年度财务与最新业务日策略重算"])
    assert.ok(method.textContent.includes(note),note);
  assert.ok(!options.textContent.includes("按日期补日线、复权、指标和筹码"));
  const caliber=byTestId(screen,"data-updates-caliber");
  assert.equal(caliber.tagName,"details");
  assert.ok(caliber.textContent.includes("更新成功不代表全市场完整率"));
  assert.ok(byTestId(screen,"data-updates-coverage"));
});

test("failed datasets turn the conclusion abnormal, long error codes truncate with copy, tables stay ≤7 columns",async()=>{
  const errorCode="TRADE_CALENDAR_RANGE_MISSING_EXTRA_LONG";
  const {screen}=await page({latest_business_date:"2026-11-13",
    datasets:[{label:"日线行情",cadence:"每日",status:"FAILED",error_code:errorCode,row_count:null,last_success_at:null,details:{}}],
    recent_jobs:[{mode:"daily",status:"FAILED",business_date:"2026-11-13",created_at:"2026-11-13T09:00:00+08:00",finished_at:null,error_code:"X"}]});
  assert.equal(byTestId(screen,"data-updates-conclusion").textContent,"1 个数据集更新失败");
  assert.ok(byTestId(screen,"data-updates-badge").className.includes("badge-abnormal"));
  const failedKpi=byTestId(screen,"data-updates-kpi-failed");
  assert.equal(failedKpi.children[1].textContent,"1");
  assert.ok(failedKpi.children[1].className.split(/\s+/).includes("abnormal"));
  const chip=css(screen,"id-chip")[0];
  assert.equal(chip.children[0].textContent,errorCode.slice(0,8)+"…"+errorCode.slice(-4));
  assert.equal(chip.children[0].title,errorCode);
  assert.equal(chip.children[1].textContent,"复制");
  assert.ok(headColumns(screen,"data-updates-datasets-table")<=7);
  assert.ok(headColumns(screen,"data-updates-jobs-table")<=7);
});
