import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag,document){this.tagName=tag;this.ownerDocument=document;this.children=[];this.attributes={};this.dataset={};this.style={};this.events={};this.className="";this.value="";this._text="";this.open=false;
    this.classList={add:(...names)=>names.forEach(name=>this.toggleClass(name,true)),remove:(name)=>this.toggleClass(name,false),toggle:(name,value)=>this.toggleClass(name,value)};
  }
  toggleClass(name,value){const values=new Set(this.className.split(/\s+/).filter(Boolean));if(value??!values.has(name))values.add(name);else values.delete(name);this.className=[...values].join(" ");}
  append(...nodes){for(let node of nodes){if(typeof node==="string")node=this.ownerDocument.createTextNode(node);node.parent=this;this.children.push(node);if(this.tagName==="select"&&!this.value)this.value=node.value;}}
  appendElement(tag){const node=this.ownerDocument.createElement(tag);this.append(node);return node;}
  createTHead(){return this.appendElement("thead");} createTBody(){return this.appendElement("tbody");}
  insertRow(){return this.appendElement("tr");} insertCell(){return this.appendElement("td");}
  get tBodies(){return this.children.filter(node=>node.tagName==="tbody");} get rows(){return this.children.filter(node=>node.tagName==="tr");} get cells(){return this.children.filter(node=>["td","th"].includes(node.tagName));}
  replaceChildren(...nodes){for(const child of this.children)child.parent=null;this.children=[];this._text="";this.append(...nodes);}
  replaceWith(node){const parent=this.parent;parent.children[parent.children.indexOf(this)]=node;node.parent=parent;this.parent=null;}
  set textContent(value){this.replaceChildren();this._text=String(value);} get textContent(){return this._text+this.children.map(child=>child.textContent).join("");}
  get isConnected(){return this===this.ownerDocument.body||Boolean(this.parent?.isConnected);}
  contains(node){return Boolean(node)&&(node===this||this.contains(node.parent));}
  setAttribute(name,value){this.attributes[name]=String(value);if(name==="class")this.className=String(value);}
  addEventListener(name,listener){(this.events[name]??=[]).push(listener);}
  querySelectorAll(selector){
    const attribute=/^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(selector);
    const matches=node=>{
      if (!attribute) return selector.startsWith(".")?node.className.split(/\s+/).includes(selector.slice(1)):node.tagName===selector;
      const [,name,expected]=attribute;
      const actual=name.startsWith("data-") ? node.dataset[name.slice(5)] : node.attributes[name];
      return actual!==undefined && (expected===undefined || expected===actual);
    };
    return this.children.flatMap(child=>walk(child,matches));
  }
  querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
  remove(){if(this.parent)this.parent.children=this.parent.children.filter(node=>node!==this);this.parent=null;}
  reportValidity(){return walk(this,node=>node.tagName==="input"&&node.type==="number").every(node=>node.value!==""&&Number.isFinite(Number(node.value))&&Number(node.value)>=Number(node.min)&&Number(node.value)<=Number(node.max));}
  focus(){this.ownerDocument.activeElement=this;} showModal(){this.open=true;} close(){this.open=false;}
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(listener=>listener({preventDefault(){},...extra})));}
}
function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(child=>walk(child,predicate))];}
const css=(root,name)=>walk(root,node=>node.className.split(/\s+/).includes(name));
const button=(root,label)=>walk(root,node=>node.tagName==="button"&&node.textContent===label)[0];
const named=(root,name)=>walk(root,node=>node.name===name)[0];
const settle=()=>new Promise(resolve=>setImmediate(resolve));
const deferred=()=>{let resolve;const promise=new Promise(yes=>resolve=yes);return {promise,resolve};};

function harness(respond){
  const nodes=new Map(),calls=[];
  const document={createElement(tag){return new Element(tag,this);},createElementNS(ns,tag){return this.createElement(tag);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id)){const node=this.createElement("div");this.body.append(node);nodes.set(id,node);}return nodes.get(id);},
    querySelectorAll(){return [];},querySelector(selector){return this.body.querySelector(selector);}};
  document.body=document.createElement("body");
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams,setTimeout,clearTimeout,
    async fetch(url,options){calls.push({url,options});return {ok:true,json:()=>respond(url)};}});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="test-token";state.page="left-right"',context);
  return {context,document,calls,root:document.getElementById("screen")};
}
const row=(code="000001.SZ",score="80")=>({ts_code:code,name:code==="000001.SZ"?"平安银行":"第二股票",family:"RIGHT",trade_date:"2026-11-17",status:"READY",setup_score:score,close:"10.10",return_ratio:"0.01",version_id:"right-v1",quality:{daily_count:80,completed_weeks:28},subscores:{parts:{trend:80},weights:{trend:.2}}});
const info=(items=[row()])=>({items,available_dates:["2026-11-17"],selected_trade_date:"2026-11-17",family:"RIGHT",page:1,page_size:20,pages:1,total:items.length,summary:{total:items.length,valid_score_count:items.length,max_score:"80",valid_return_count:1,up_count:1,high_return_count:0},batch:{version_id:"right-v1",published_at:"2026-11-17T16:00:00+08:00"}});
const days=["2026-11-10","2026-11-11","2026-11-12","2026-11-13","2026-11-16","2026-11-17"];

const marketSnapshot = (upCount=4) => ({
  background:{up_count:upCount,down_count:6,up_ratio:upCount/(upCount+6)},regime:null,turnover:null,
  global_indices:{items:[{group:"全球股指",code:"SH000001",name:"上证指数",price:"3000",return_ratio:"0.01"}]},
});

async function openMarket(readSnapshot) {
  const page=harness(url=>{
    if (url.endsWith("/overview")) return {market:{observed_at:"2026-11-17T11:00:00+08:00"}};
    assert.ok(url.endsWith("/market-panorama"),url);
    return readSnapshot();
  });
  // Advance the stream debounce on the next event-loop turn. HTTP responses remain controllable.
  page.context.setTimeout=callback=>setImmediate(callback);
  page.context.clearTimeout=clearImmediate;
  await page.context.navigate("market");
  page.calls.length=0;
  return {...page,async notify(){page.context.refreshFromStream();await settle();}};
}

test("market stream refresh keeps open charts and keyboard focus while an unchanged snapshot is pending and after it arrives",async()=>{
  let read=()=>marketSnapshot();
  const {root,document,calls,notify}=await openMarket(()=>read());
  const panels=css(root,"panorama-section"),tile=css(root,"global-tile")[0],detail=css(root,"global-detail")[0];
  tile.focus();
  await tile.dispatch("click");
  const pending=deferred();
  read=()=>pending.promise;
  await notify();
  const checkInteraction=()=>{
    assert.ok(tile.isConnected,"the focused index was removed from the page");
    assert.ok(document.activeElement===tile,"focus moved away from the selected index");
    assert.equal(detail.hidden,false);
    assert.equal(button(root,"刷新行情")?.disabled,false);
  };
  checkInteraction();
  pending.resolve(marketSnapshot());
  await settle();
  checkInteraction();
  assert.ok(panels.every(panel=>panel.isConnected));
  assert.deepEqual(calls.map(call=>call.url),["/api/v2/workspace/market-panorama"]);
});

test("market refresh retains the saved figures on failure and applies changed figures on recovery",async()=>{
  let read=()=>marketSnapshot();
  const {root,notify}=await openMarket(()=>read());
  const tile=css(root,"global-tile")[0],definition=css(root,"panorama-definition")[0];
  await tile.dispatch("click");
  definition.open=true;
  read=()=>{throw new Error("offline");};
  await notify();
  const notice=()=>css(root,"panorama-notice")[0];
  assert.equal(notice().hidden,false);
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"10");
  assert.equal(tile.isConnected,true);
  read=()=>marketSnapshot(8);
  await notify();
  assert.equal(notice().hidden,true);
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"14");
  assert.equal(css(root,"panorama-definition")[0].open,true);
  assert.equal(tile.isConnected,true);
  assert.equal(css(root,"global-detail")[0].hidden,false);
});

test("market notifications during a slow read share one follow-up read for the latest snapshot",async()=>{
  let read=()=>marketSnapshot();
  const {root,calls,notify}=await openMarket(()=>read());
  const pending=deferred();
  read=()=>pending.promise;
  await notify();
  await notify();
  await notify();
  const reads=()=>calls.filter(call=>call.url.endsWith("/market-panorama")).length;
  assert.equal(reads(),1);
  read=()=>marketSnapshot(12);
  pending.resolve(marketSnapshot(8));
  await settle();
  await settle();
  assert.equal(reads(),2);
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"18");
});

test("market refresh restores the focused index and its open details with a new price",async()=>{
  let snapshot=marketSnapshot();
  const {root,document,notify}=await openMarket(()=>snapshot);
  const tile=css(root,"global-tile")[0];
  tile.focus();
  await tile.dispatch("click");
  snapshot=marketSnapshot();
  snapshot.global_indices.items[0].price="3050";
  await notify();
  const currentTile=css(root,"global-tile")[0],detail=css(root,"global-detail")[0];
  assert.ok(document.activeElement===currentTile,"focus did not follow the selected index");
  assert.equal(currentTile.attributes["aria-expanded"],"true");
  assert.equal(detail.hidden,false);
  assert.match(detail.textContent,/3050/);
});

test("late market reads after leaving the page cannot overwrite the new visit",async()=>{
  let read=()=>marketSnapshot();
  const {root,context,calls,notify}=await openMarket(()=>read());
  const pending=deferred();
  read=()=>pending.promise;
  await notify();
  await notify();
  context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await context.navigate("data-updates");
  read=()=>marketSnapshot(20);
  await context.navigate("market");
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"26");
  pending.resolve(marketSnapshot(8));
  await settle();
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"26");
  assert.equal(calls.filter(call=>call.url.endsWith("/market-panorama")).length,2);
});

test("ETF report renders the five saved counting dimensions and their selectable tiers",()=>{
  const {context,calls,root}=harness(()=>{throw new Error("saved report must not recollect data");});
  const fixtures=[
    ["A",3,6,1,2,6,0], ["B",1,1,1,1,1,0], ["C",1,1,0,1,0,1],
  ];
  const log=process.env.ETF_ACCEPTANCE_LOG;
  const saved=log && Object.fromEntries(Array.from(readFileSync(log,"utf8")
    .matchAll(/T24_WORKBENCH ([ABC]) (\{[^\r\n]+\})/g),m=>[m[1],JSON.parse(m[2])]));
  for (const [name,sectors,pairs,indexes,products,core,unknown] of fixtures) {
    const statistics=saved ? saved[name] : {
      sectors:{total:sectors,with_selectable:sectors},
      pairs:{total:pairs,selectable:pairs,selectable_by_tier:{core,below_core:0,unknown}},
      indexes:{total:1,weights_available:indexes}, products:{total:products,selectable:products},
      orders:{total:1},
    };
    const report={raw:JSON.stringify({sectors:[]}),round_slot:"09:35",status:"PARTIAL",
      input_meta:{representation:{statistics}}};
    context.reportDetail(root,report,()=>{});
    for (const text of ["可选板块"+sectors+"/"+sectors,"可选配对"+pairs+"/"+pairs,
                       "有权重指数"+indexes+"/1","可选 ETF"+products+"/"+products,
                       "本轮节点1","主干配对"+core,"低暴露配对0","未知暴露配对"+unknown]) {
      assert.ok(root.textContent.includes(text),name+" "+text);
    }
  }
  assert.equal(calls.length,0);
});

test("report labels publication counts separately from subsequent account orders",()=>{
  const {context,root}=harness(()=>{throw new Error("report detail already includes the ledger projection");});
  const statistics={sectors:{total:1,with_selectable:1},indexes:{total:1,weights_available:1},
    pairs:{total:1,selectable:1,selectable_by_tier:{core:1,below_core:0,unknown:0}},
    products:{total:1,selectable:1},orders:{total:0}};
  const report={raw:JSON.stringify({sectors:[]}),round_slot:"10:35",status:"PARTIAL",
    input_meta:{representation:{statistics}},account_orders:{total:2,by_status:{FILLED:1,CANCELLED:1},
      as_of:"2026-11-27T10:38:34+08:00"}};
  context.reportDetail(root,report,()=>{});
  for (const label of ["账本累计订单2","已成交1","已取消1","账本更新 2026-11-27 10:38:34"]) {
    assert.ok(root.textContent.includes(label),label);
  }
  assert.ok(!root.textContent.includes("本轮节点0") && !root.textContent.includes("发布时订单0"));
  statistics.orders={total:1,source:"v22_accounts"};
  context.reportDetail(root,report,()=>{});
  assert.ok(root.textContent.includes("发布时订单1") && root.textContent.includes("账本累计订单2"));
});

test("report names a sector whose saved pair group is empty as not found in the current material scope",()=>{
  const {context,calls,root}=harness(()=>{throw new Error("saved report must not recollect data");});
  const statistics={sectors:{total:2,with_selectable:1},indexes:{total:1,weights_available:1},
    pairs:{total:1,selectable:1,selectable_by_tier:{core:1,below_core:0,unknown:0}},
    products:{total:1,selectable:1},orders:{total:0}};
  const report={raw:JSON.stringify({sectors:[{kaipanla_plate_id:"801027",sector_name:"银行"},
      {kaipanla_plate_id:"801001",sector_name:"芯片"}]}),round_slot:"09:35",status:"PARTIAL",
    input_meta:{representation:{statistics,pairs:{"kaipanla:801027":{"512800.SH":{}},"kaipanla:801001":{}}}}};
  context.reportDetail(root,report,()=>{});
  assert.ok(root.textContent.includes("当前资料范围未找到：芯片"),root.textContent);
  assert.ok(!root.textContent.includes("全市场无") && !root.textContent.includes("纯游资"));
  delete report.input_meta.representation.pairs;
  context.reportDetail(root,report,()=>{});
  assert.ok(!root.textContent.includes("当前资料范围未找到"));
  assert.equal(calls.length,0);
});

test("history keeps zero scores, breaks at missing days and version changes, and respects cutoff",()=>{
  const {context}=harness(()=>{});
  const data={trade_dates:[...days,"2026-11-18"],items:[
    {trade_date:days[0],family:"LEFT",setup_score:0,status:"READY",version_id:"v1"},
    {trade_date:days[1],family:"LEFT",setup_score:70,status:"READY",version_id:"v1"},
    {trade_date:days[2],family:"LEFT",setup_score:99,status:"MISSING",version_id:"v1"},
    {trade_date:days[3],family:"LEFT",setup_score:75,status:"READY",version_id:"v1"},
    {trade_date:days[4],family:"LEFT",setup_score:77,status:"READY",version_id:"v2"},
    {trade_date:days[5],family:"LEFT",setup_score:80,status:"READY",version_id:"v2"}],
    bars:[{trade_date:days[0],close:"10"},{trade_date:days[2],close:"11"}]};
  const before=JSON.stringify(data),model=context.lrHistoryModel(data,"2026-11-17");
  assert.deepEqual(Array.from(model.days),days);
  assert.deepEqual(Array.from(model.segments.LEFT,segment=>Array.from(segment,point=>point.value)),[[0,70],[75],[77,80]]);
  assert.deepEqual(Array.from(model.segments.PRICE,segment=>segment.length),[1,1]);
  assert.equal(model.values.RIGHT[0].value,null);
  assert.equal(JSON.stringify(data),before);
});

test("history plots three series and aligned price/return rows with independent toggles",async()=>{
  const {context,calls}=harness(()=>{throw new Error("chart rendering must not request data");});
  const data={trade_dates:days.slice(0,2),items:days.slice(0,2).flatMap(day=>["LEFT","RIGHT"].map(family=>({trade_date:day,family,setup_score:family==="LEFT"?0:80,status:"READY",version_id:family+"v1"}))),bars:days.slice(0,2).map(day=>({trade_date:day,close:10,return_ratio:0}))};
  const chart=context.lrHistoryChart(data,"2026-11-17");
  assert.equal(walk(chart,node=>node.tagName==="polyline").length,3);
  assert.ok(chart.textContent.includes("0.0"));assert.ok(chart.textContent.includes("收盘价（元）"));assert.ok(chart.textContent.includes("日涨跌幅"));
  await button(chart,"LEFT").dispatch("click");await settle();
  assert.equal(walk(chart,node=>node.tagName==="polyline").length,2);
  assert.equal(button(chart,"LEFT").attributes["aria-pressed"],"false");
  await button(chart,"RIGHT").dispatch("click");await button(chart,"收盘价").dispatch("click");await settle();
  assert.ok(chart.textContent.includes("选择上方曲线即可显示趋势"));assert.equal(calls.length,0);
});

test("shape mode applies original thresholds, resets page and preserves server ranking",async()=>{
  const {context,root,calls}=harness(()=>info([row("000002.SZ","90"),row("000001.SZ","80")]));
  await context.renderLeftRight();
  const mode=named(root,"structure_mode");mode.value="PULLBACK";await mode.dispatch("change");await settle();
  let query=new URL(calls.at(-1).url,"https://test.invalid").searchParams;
  assert.equal(query.get("structure_mode"),"PULLBACK");assert.equal(query.get("family"),"RIGHT");
  assert.equal(query.get("min_left"),"70");assert.equal(query.get("min_right_gain"),"3");assert.equal(query.get("max_ma20_distance"),"0.1");
  named(root,"min_left").value="75";named(root,"min_right_gain").value="5";named(root,"max_ma20_distance").value="8";
  await named(root,"min_left").dispatch("input");assert.ok(root.textContent.includes("参数尚未应用"));
  await css(root,"lr-parameter-form")[0].dispatch("submit");await settle();
  query=new URL(calls.at(-1).url,"https://test.invalid").searchParams;
  assert.equal(query.get("min_left"),"75");assert.equal(query.get("min_right_gain"),"5");assert.equal(query.get("max_ma20_distance"),"0.08");assert.equal(query.get("page"),"1");
  const table=css(root,"lr-table")[0];assert.equal(table.tBodies[0].rows[0].cells[1].textContent,"第二股票000002.SZ");
  await button(root,"LEFT 左侧结构").dispatch("click");await settle();
  query=new URL(calls.at(-1).url,"https://test.invalid").searchParams;
  assert.equal(query.get("structure_mode"),"ALL");assert.equal(query.get("family"),"LEFT");
  assert.ok(calls.every(call=>call.options.method==="GET"));
});

test("rapid mode changes ignore stale responses",async()=>{
  const old=deferred(),{context,root}=harness(url=>new URL(url,"https://test.invalid").searchParams.get("structure_mode")==="STARTUP"?old.promise:info([row("000002.SZ","91")]));
  await context.renderLeftRight();const mode=named(root,"structure_mode");
  mode.value="STARTUP";await mode.dispatch("change");mode.value="PULLBACK";await mode.dispatch("change");await settle();
  old.resolve(info([row("000001.SZ","10")]));await settle();
  const table=css(root,"lr-table")[0];assert.ok(table.textContent.includes("第二股票"));assert.ok(!table.textContent.includes("平安银行"));
});

test("shape screening displays progress wording and translated SCREEN_BUSY message",async()=>{
  const pending=deferred();
  const nodes=new Map();
  const document={createElement(tag){return new Element(tag,this);},createElementNS(ns,tag){return this.createElement(tag);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id)){const node=this.createElement("div");this.body.append(node);nodes.set(id,node);}return nodes.get(id);},
    querySelectorAll(){return [];},querySelector(selector){return this.body.querySelector(selector);}};
  document.body=document.createElement("body");
  let nextResponse=()=>({ok:true,json:()=>info([row()])});
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams,setTimeout,clearTimeout,
    fetch(){return Promise.resolve(nextResponse());}});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="test-token";state.page="left-right"',context);
  const root=document.getElementById("screen");
  await context.renderLeftRight();
  const mode=named(root,"structure_mode");
  nextResponse=()=>({ok:true,json:()=>pending.promise});
  mode.value="STARTUP";const waitStartup=mode.dispatch("change");await settle();
  assert.ok(css(root,"sector-etf-notice")[0].textContent.includes("正在全市场筛选形态（首次计算约需数秒）"));
  nextResponse=()=>({ok:false,json:async()=>({error:"SCREEN_BUSY"})});
  mode.value="PULLBACK";await mode.dispatch("change");await settle();
  assert.equal(css(root,"sector-etf-notice")[0].textContent,"形态筛选正在计算中，请稍候片刻再试");
  pending.resolve(info([row()]));await waitStartup;await settle();
});

test("shape results show both scores, progress and complete-universe counts",async()=>{
  const structure={pattern:"STARTUP",label:"整理后刚转强",left_score:72,right_score:81,right_gain_2d:5,left_peak:77,stage:"WATCH",stage_label:"观察中",confirmed_count:3,confirmation_total:4,reasons:["最新收盘上涨"],pending_confirmations:["成交量收敛待确认"]};
  const data={...info([{...row(),structure}]),structure_counts:{universe:5000,evaluated:4500,matched:25,insufficient:500,watch:20,confirmed:5},insufficient_reasons:[{reason:"完整周线不足",count:500}]};
  const {context,root}=harness(()=>data);await context.renderLeftRight();
  assert.ok(root.textContent.includes("L 72.0 · R 81.0"));assert.ok(root.textContent.includes("RIGHT两日净增 5.0"));
  assert.ok(root.textContent.includes("3 / 4 项确认"));assert.ok(root.textContent.includes("底池 5,000"));
  assert.ok(root.textContent.includes("资料待补 500"));assert.ok(root.textContent.includes("完整周线不足 · 500只"));
  const dialog=context.showLrDetail({...row(),structure},root);assert.ok(dialog.textContent.includes("成交量收敛待确认"));
});

test("invalid threshold input does not issue a new request",async()=>{
  const {context,root,calls}=harness(()=>info());await context.renderLeftRight();
  named(root,"min_left").value="91";await css(root,"lr-parameter-form")[0].dispatch("submit");await settle();
  assert.equal(calls.length,1);
});

test("empty shape results retain coverage facts and differ from an unsaved score board",async()=>{
  const {context,root}=harness(url=>{
    const mode=new URL(url,"https://test.invalid").searchParams.get("structure_mode");
    return mode==="ALL"?info([]):{...info([]),structure_counts:{universe:5000,evaluated:4800,matched:0,insufficient:200,watch:0,confirmed:0},insufficient_reasons:[{reason:"完整周线不足",count:200}]};
  });
  await context.renderLeftRight();
  assert.ok(root.textContent.includes("所选日期、家族和搜索条件下暂无已保存评分"));
  const mode=named(root,"structure_mode");
  for(const value of ["STARTUP","PULLBACK"]){
    mode.value=value;await mode.dispatch("change");await settle();
    assert.ok(root.textContent.includes("暂无匹配结果"));
    assert.ok(!root.textContent.includes("暂无已保存评分"));
    assert.ok(root.textContent.includes("资料待补 200"));
    assert.ok(root.textContent.includes("完整周线不足 · 200只"));
  }
  mode.value="ALL";await mode.dispatch("change");await settle();
  assert.ok(root.textContent.includes("所选日期、家族和搜索条件下暂无已保存评分"));
  assert.ok(!root.textContent.includes("暂无匹配结果"));
});

test("detail requests dated 30-day history and explains missing scores in Chinese",async()=>{
  const {context,root,calls}=harness(()=>({trade_dates:days,items:[],bars:[]}));
  const missing={...row(),status:"MISSING",setup_score:null,reasons:["COST85_UNAVAILABLE","weekly"]};
  const dialog=context.showLrDetail(missing,root);await settle();
  const query=new URL(calls[0].url,"https://test.invalid");assert.equal(query.pathname,"/api/v2/workspace/left-right-history");assert.equal(query.searchParams.get("ts_code"),"000001.SZ");assert.equal(query.searchParams.get("trade_date"),"2026-11-17");assert.equal(query.searchParams.get("days"),"30");
  assert.ok(dialog.textContent.includes("资料待补"));assert.ok(dialog.textContent.includes("筹码成本缺失"));assert.ok(dialog.textContent.includes("周线状态资料待补"));assert.ok(dialog.textContent.includes("日线条数80"));assert.ok(!dialog.textContent.includes("MISSING"));
});

test("history result arriving after dialog close does not update it",async()=>{
  const pending=deferred(),{context,root}=harness(()=>pending.promise),dialog=context.showLrDetail(row(),root);
  dialog.close();pending.resolve({trade_dates:days,items:[],bars:[]});await settle();
  assert.equal(css(dialog,"lr-history").length,0);
});

const roundSlots=["09:35","10:35","13:05","14:05","14:30"];
const roundCellOf=(fields={})=>({active:true,phase:"WEAKEN",streak:1,covered:true,was_active:true,judged:"WEAKEN",advanced:"WEAKEN",
  skipped:null,reasons:["板块涨跌 -1.23%"],change:"-0.0123",...fields});
const outsideCell=(fields={})=>roundCellOf({active:false,phase:null,streak:0,was_active:false,advanced:null,...fields});
function overview(extra={}) {
  const report=slot=>({id:"report-"+slot,at:"2026-11-20T"+slot+":40+08:00",status:"PARTIAL",slot,summary:slot+" 的原文摘要"});
  return {slots:roundSlots,reports:["14:05","13:05","10:35","09:35"].map(report),rotation:{},rotation_window:[],cycles:[],
    evaluation:{open_or_pending:0},market:null,round_sectors:[
      {id:"kaipanla:1",name:"连续",rounds:{"09:35":roundCellOf({streak:2}),"10:35":roundCellOf({streak:3}),
        "13:05":roundCellOf({phase:"MAINTAIN",judged:"MAINTAIN",advanced:"MAINTAIN",change:"0.004"}),
        "14:05":roundCellOf({phase:"STRENGTHEN",judged:"STRENGTHEN",advanced:"STRENGTHEN",streak:5,change:null})}},
      {id:"kaipanla:2",name:"入场后离场",rounds:{"09:35":outsideCell({covered:false,judged:null,reasons:[],change:null}),
        "10:35":roundCellOf({phase:"NEW",judged:"NEW",advanced:"NEW",streak:0,was_active:false}),
        "13:05":roundCellOf({active:false,phase:null,streak:0,judged:"RETREAT",advanced:"RETREAT"}),
        "14:05":outsideCell({judged:"WEAKEN",skipped:"NO_ACTIVE_DIRECTION"})}},
      {id:"kaipanla:3",name:"沿用",rounds:{"09:35":roundCellOf({streak:4}),
        "10:35":roundCellOf({streak:4,judged:"UNKNOWN",advanced:null}),
        "13:05":roundCellOf({streak:4,advanced:null,skipped:"DUPLICATE_EVIDENCE"}),
        "14:05":roundCellOf({streak:4,covered:false,judged:null,advanced:null,reasons:[],change:null})}},
      {id:"kaipanla:4",name:null,rounds:{"09:35":outsideCell({judged:"MAINTAIN",skipped:"NO_ACTIVE_DIRECTION"})}},
    ],...extra};
}
function openOverview(view) {
  const page=harness(url=>url.includes("/report?")?{id:"report-10:35",at:"2026-11-20T10:35:40+08:00",status:"PARTIAL",sectors:[]}:{items:[]});
  page.context.overviewFixture=view;
  vm.runInContext("state.page='overview';state.view=overviewFixture;roundsUI.source=false;roundsUI.idle=false;renderOverview()",page.context);
  const card=()=>css(page.root,"round-card")[0];
  const grid=()=>Object.fromEntries(css(card(),"round-matrix")[0].tBodies[0].rows.map(row=>[row.children[0].textContent,
    row.children.slice(1).map(cell=>cell.children[0])]));
  return {...page,card,grid,heads:()=>css(card(),"round-matrix")[0].children[0].rows[0].children};
}

test("five-round card lays sectors against rounds with entry, streaks, exit and carried state",()=>{
  const {card,grid,heads}=openOverview(overview());
  assert.deepEqual(heads().map(th=>th.textContent),["板块","09:35","10:35","13:05","14:05","14:30待报告"]);
  const rows=grid(), text=name=>rows[name].map(cell=>cell.textContent), kinds=name=>rows[name].map(cell=>cell.children[0]?.className ?? cell.className);
  // Sectors that never were an active direction today stay folded away until asked for.
  assert.deepEqual(Object.keys(rows),["连续","沿用","入场后离场"]);
  assert.deepEqual(text("连续"),["减弱×2-1.23%","减弱×3-1.23%","维持+0.40%","加强×5","·"]);
  assert.deepEqual(kinds("连续"),["rm-chip rm-weaken","rm-chip rm-weaken","rm-chip rm-maintain","rm-chip rm-strengthen","rm-wait"]);
  assert.deepEqual(text("入场后离场"),["·","新增-1.23%","退潮-1.23%","减弱","·"]);
  assert.deepEqual(kinds("入场后离场").slice(0,4),["rm-chip rm-idle","rm-chip rm-new","rm-chip rm-retreat","rm-chip rm-idle"]);
  assert.deepEqual(text("沿用"),["减弱×4-1.23%","减弱×4-1.23%","减弱×4-1.23%","减弱×4","·"]);
  assert.deepEqual(kinds("沿用").slice(1,4),Array(3).fill("rm-chip rm-weaken rm-carried"));
  assert.equal(rows["沿用"][1].title,"沿用 · 10:35\n状态沿用：减弱×4\nAI 本轮判断：待确认\n板块涨跌 -1.23%");
  assert.match(rows["沿用"][2].title,/证据与上一轮相同，状态沿用/);
  assert.match(rows["沿用"][3].title,/本轮报告未覆盖该板块/);
  assert.match(rows["入场后离场"][2].title,/本轮退潮，退出活动方向/);
  assert.match(rows["入场后离场"][3].title,/不在活动方向内[\s\S]*未判新增不入场/);
  assert.equal(css(card(),"slot").length,0);
});

test("matrix cells are ochre intensity heat tiles with solid phase chips and paper-backed change",()=>{
  const {card}=openOverview(overview());
  const tiles=card().querySelectorAll('[data-testid="heat-tile"]');
  assert.ok(tiles.length);
  // 热力只用赭石同色系深浅编码相位强度：加强 > 维持 > 减弱。
  const alpha=t=>parseFloat(/rgba\(122,78,34,([\d.]+)\)/.exec(t.style.background)[1]);
  const byKind=k=>tiles.filter(t=>t.dataset.kind===k);
  assert.ok(byKind("strengthen").length&&byKind("maintain").length&&byKind("weaken").length);
  assert.ok(alpha(byKind("strengthen")[0])>alpha(byKind("maintain")[0])&&alpha(byKind("maintain")[0])>alpha(byKind("weaken")[0]));
  assert.ok(tiles.every(t=>/^rgba\(122,78,34,/.test(t.style.background)),"热力不得混入红绿底");
  // 每砖首子为实底白字相位印章（与活动方向/弹层同一组件），保留 ×N 与涨跌幅。
  assert.ok(tiles.every(t=>t.children[0].className.startsWith("rm-chip rm-")));
  assert.ok(tiles.every(t=>t.children[0].dataset.testid==="round-chip"));
  const changed=tiles.filter(t=>t.querySelector('[data-testid="heat-change"]'));
  assert.ok(changed.length);
  assert.ok(changed.every(t=>t.querySelector('[data-testid="heat-change"]').parent.className.includes("heat-foot")),"涨跌幅落纸底小条保证红绿对比");
  assert.ok(card().querySelector('[data-testid="heat-legend"]'));
  assert.ok(card().textContent.includes("赭石深浅＝相位强度")&&card().textContent.includes("红绿细条＝涨跌幅度"));
});

test("phase chip solid backgrounds keep white text at WCAG >=4.5:1 across the three surfaces",()=>{
  const cssText=readFileSync(new URL("../web/style.css",import.meta.url),"utf8");
  const grab=(scope,name)=>{
    const block=(scope==="overview"?cssText.split("body.page-overview {")[1]:cssText.split(":root {")[1]).split("}")[0];
    return new RegExp(name+":\\s*(#[0-9a-f]{6})").exec(block)[1];
  };
  const lum=hex=>{const c=[1,3,5].map(i=>parseInt(hex.slice(i,i+2),16)/255).map(v=>v<=.03928?v/12.92:((v+.055)/1.055)**2.4);return .2126*c[0]+.7152*c[1]+.0722*c[2];};
  const contrast=(a,b)=>{const [hi,lo]=[lum(a),lum(b)].sort((p,q)=>q-p);return (hi+.05)/(lo+.05);};
  const palette={strengthen:grab("overview","--up"),weaken:grab("overview","--down"),
    new:grab("root","--phase-new"),maintain:grab("root","--slate"),retreat:grab("root","--plum")};
  for (const [kind,hex] of Object.entries(palette))
    assert.ok(contrast(hex,"#ffffff")>=4.5,kind+" 实底白字对比应 ≥4.5:1，实际 "+contrast(hex,"#ffffff").toFixed(2));
  // 印章以 CSS 变量绑定实底白字，矩阵/活动方向/弹层共用同一 rm-chip 组件。
  assert.ok(cssText.includes(".rm-strengthen { --chip: var(--up); --chip-ink: #fff }"));
  assert.ok(cssText.includes(".rm-weaken { --chip: var(--down); --chip-ink: #fff }"));
  assert.ok(cssText.includes(".rm-new { --chip: var(--phase-new); --chip-ink: #fff }"));
  assert.ok(cssText.includes(".rm-maintain { --chip: var(--slate); --chip-ink: #fff }"));
});

test("active directions are grouped by phase with sector names and the longest streak first",()=>{
  const member=(phase,streak,label,name)=>({phase,streak,label,name,member:true,report_id:"report-"+phase+streak});
  const {root}=openOverview(overview({rotation:{
    "kaipanla:11":member("WEAKEN",1,"减弱","甲"),"kaipanla:12":member("WEAKEN",5,"减弱×5","乙"),
    "kaipanla:13":member("MAINTAIN",2,"维持×2","丙"),"kaipanla:14":member("NEW",0,"新增","丁"),
    "kaipanla:15":member("WEAKEN",3,"减弱×3",null)}}));
  const groups=css(root,"dir-groups")[0].children, lines={};
  for (let i=0;i<groups.length;i+=2) lines[groups[i].textContent]=groups[i+1].children.map(item=>item.textContent);
  // 成员为热力砖：板块名 + ×连续次数（>1 才标），相位词由组头实底印章统一表达。
  assert.deepEqual(lines,{"加强0":["无"],"新增1":["丁"],"维持1":["丙×2"],"减弱3":["乙×5","kaipanla:15×3","甲"]});
  assert.deepEqual(groups.filter((_,i)=>i%2===0).map(head=>head.className),
    ["rm-chip rm-strengthen","rm-chip rm-new","rm-chip rm-maintain","rm-chip rm-weaken"]);
  const [named,unnamed]=groups[7].children;
  assert.equal(named.className,"dir-heat dir-weaken");
  assert.equal(groups[7].children[2].className,"dir-heat dir-weaken");
  assert.equal(named.title,"kaipanla:12\n最近一次变动的报告 report-WEAKEN5");
  assert.match(unnamed.title,/^未取得板块名称/);
  // 热力砖锚定 data-testid：连续次数越长赭石越深（同色系深浅），且与组头相位一致。
  const heats=root.querySelectorAll('[data-testid="dir-heat"]');
  assert.equal(heats.length,5);
  assert.deepEqual(heats.map(h=>h.dataset.streak),["0","2","5","3","1"]);
  assert.ok(heats.every(h=>h.dataset.phase==="weaken"||h.dataset.phase==="maintain"||h.dataset.phase==="new"));
  const alpha=h=>parseFloat(/rgba\(122,78,34,([\d.]+)\)/.exec(h.style.background)[1]);
  assert.ok(alpha(named)>alpha(unnamed)&&alpha(unnamed)>alpha(groups[7].children[2]),"连续次数越长热力越深");
  assert.equal(css(openOverview(overview()).root,"dir-groups").length,0);
  assert.ok(openOverview(overview()).root.textContent.includes("当前暂无已确认的活动方向"));
});

test("five-round card unfolds idle sectors, shows report summaries and the saved review file",async()=>{
  const {card,grid,calls,root}=openOverview(overview({review_report:{
    directory:"/server/reports",filename:"latest-report.json",trigger:"MANUAL",
    report_at:"2026-11-23T14:30:01+08:00",saved_at:"2026-11-23T16:00:00+08:00",request:null,
  }}));
  const idle=button(card(),"非活动板块 1");
  assert.equal(idle.attributes["aria-pressed"],"false");
  await idle.dispatch("click");
  assert.deepEqual(Object.keys(grid()).at(-1),"kaipanla:4");
  assert.equal(grid()["kaipanla:4"][0].textContent,"维持");
  assert.equal(button(card(),"非活动板块 1").attributes["aria-pressed"],"true");
  await button(card(),"看摘要").dispatch("click");
  assert.equal(css(card(),"round-matrix").length,0);
  assert.deepEqual(css(card(),"slot").map(row=>row.textContent),["09:3509:35 的原文摘要","10:3510:35 的原文摘要",
    "13:0513:05 的原文摘要","14:0514:05 的原文摘要","14:30待报告"]);
  await button(card(),"看摘要").dispatch("click");
  assert.equal(css(card(),"round-matrix").length,1);
  const tid=id=>root.querySelector('[data-testid="'+id+'"]');
  assert.ok(tid("review-report"),"复核报告卡片缺少 data-testid");
  assert.equal(tid("review-report-at").textContent,"2026-11-23 14:30:01");
  assert.equal(tid("review-saved-at").textContent,"2026-11-23 16:00:00");
  assert.ok(root.textContent.includes("/server/reports"));
  assert.equal(calls.length,0);
  assert.ok(root.textContent.includes("活动轮动方向"));
});

test("review report is saved only when requested and the card follows the worker until it is saved",async()=>{
  const saved={directory:"/server/reports",filename:"latest-report.json",trigger:"MANUAL",
    report_at:null,saved_at:null,request:null};
  const pending={request_id:"r1",status:"PENDING",requested_at:"2026-12-05T16:00:00+08:00"};
  let current=overview({review_report:saved});
  const page=harness(url=>url.endsWith("/review-report")?{request:pending}:current);
  const timers=[];
  page.context.setTimeout=callback=>{timers.push(callback);return timers.length;};
  page.context.clearTimeout=()=>{};
  page.context.overviewFixture=current;
  vm.runInContext("state.page='overview';state.view=overviewFixture;roundsUI.source=false;roundsUI.idle=false;renderOverview()",page.context);
  const tid=id=>page.root.querySelector('[data-testid="'+id+'"]');
  assert.match(page.root.textContent,/尚未生成/);
  assert.match(page.root.textContent,/手动触发/);
  assert.doesNotMatch(page.root.textContent,/每周一/);
  assert.equal(timers.length,0);
  current=overview({review_report:{...saved,request:pending}});
  await button(page.root,"生成报告").dispatch("click");
  await settle();
  assert.deepEqual(page.calls.map(call=>[call.url,call.options.method]),
    [["/api/v2/workspace/review-report","POST"],["/api/v2/workspace/overview","GET"]]);
  assert.equal(button(page.root,"生成中…").disabled,true);
  assert.equal(tid("review-request-state").textContent,"等待后台生成");
  assert.equal(timers.length,1);
  current=overview({review_report:{...saved,report_at:"2026-11-20T14:05:40+08:00",saved_at:"2026-12-05T16:00:06+08:00",
    request:{...pending,status:"SAVED",started_at:"2026-12-05T16:00:03+08:00",finished_at:"2026-12-05T16:00:06+08:00",
      report_id:"report-14:05",report_at:"2026-11-20T14:05:40+08:00"}}});
  await timers[0]();
  await settle();
  assert.equal(button(page.root,"生成报告").disabled,false);
  assert.equal(tid("review-report-at").textContent,"2026-11-20 14:05:40");
  assert.equal(tid("review-request-state").textContent,"已生成");
  assert.equal(timers.length,1);
  current=overview({review_report:{...saved,request:{...pending,status:"FAILED",error:"NO_REPORT",
    finished_at:"2026-12-05T16:01:00+08:00"}}});
  await page.context.pollReviewReport();
  assert.equal(tid("review-request-state").textContent,"生成失败（暂无已发布的报告）");
});

test("five-round card tolerates a day without reports, missing fields and a failed round",()=>{
  const empty=openOverview(overview({reports:[],round_sectors:undefined}));
  assert.deepEqual(empty.heads().slice(1).map(th=>th.textContent),roundSlots.map(slot=>slot+"待报告"));
  assert.ok(empty.card().textContent.includes("暂无已落库的板块判断"));
  const sparse=openOverview(overview({rotation_window:[{trade_date:"2026-11-20",slot:"14:30",status:"FAILED"}],
    round_sectors:[{id:"kaipanla:9",rounds:{"09:35":{active:true,was_active:true,covered:true}}},{id:"kaipanla:8"}]}));
  assert.notEqual(sparse.heads()[5].textContent,"14:30待报告");
  assert.deepEqual(sparse.grid()["kaipanla:9"].map(cell=>cell.textContent),["沿用","·","·","·","·"]);
  assert.equal(button(sparse.card(),"非活动板块 1").textContent,"非活动板块 1");
  // A retreat whose earlier membership lies before the loaded reports is still an exit worth showing.
  const edge=openOverview(overview({round_sectors:[{id:"kaipanla:7",name:"窗口外退潮",rounds:{
    "09:35":roundCellOf({active:false,phase:null,streak:0,was_active:null,judged:"RETREAT",advanced:"RETREAT"}),
    "10:35":outsideCell({judged:"RETREAT",advanced:"RETREAT"})}}]}));
  assert.deepEqual(edge.grid()["窗口外退潮"].slice(0,2).map(cell=>cell.textContent),["退潮-1.23%","退潮"]);
  assert.match(edge.grid()["窗口外退潮"][0].title,/超出已加载的报告范围/);
  assert.equal(button(edge.card(),"非活动板块 1"),undefined);
});

test("overview follows the four-layer layout: conclusion + KPIs, main table, folded technical fields",()=>{
  const longId="a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0";
  const {root,context}=openOverview(overview({
    rotation:{
      "kaipanla:21":{phase:"STRENGTHEN",streak:3,label:"加强×3",name:"甲",report_id:"r1"},
      "kaipanla:22":{phase:"WEAKEN",streak:1,label:"减弱",name:"乙",report_id:"r2"},
    },
    rotation_window:[{trade_date:"2026-11-20",slot:"14:05",status:"PUBLISHED",report_id:longId}],
    qmt_summary:{snapshot_at:"2026-11-20T15:00:00+08:00",account_alias:"hermes-auto",strategy_positions_count:2,
      incomplete_count:3,unconfirmed_fee_count:2,strategy_asset_base:"10000",strategy_market_value:"5000",
      strategy_position_ratio_pct:"50",cash_available:"5000",cash_ratio_pct:"50",qmt_float_profit_cny:"10",
      ledger_realized_pnl_cny:"0",total_fees_cny:"1",top_positions:[]},
    review_report:{directory:"/server/reports",filename:"latest-report.json",trigger:"MANUAL",report_at:null,saved_at:null,request:null},
  }));
  const tid=id=>root.querySelector('[data-testid="'+id+'"]');
  // 第一层：一行结论（≤30 字）+ 短徽标 + 4 KPI。
  const concl=tid("overview-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(concl.children[0].textContent,"2 个活动方向，1 个加强");
  assert.equal(tid("overview-badge").textContent,"报告已保存");
  assert.equal(css(tid("overview-kpis"),"card").length,4);
  // 异常警告独立成色，不与灰字口径混排。
  const alerts=tid("overview-alerts");
  assert.ok(alerts.className.includes("alert-banner"));
  assert.ok(alerts.textContent.includes("3 个标的缺少历史买入成本"));
  assert.ok(alerts.textContent.includes("2 笔成交费用"));
  // 第二层：主表与活动方向分列主/侧栏。
  assert.ok(css(root,"overview-primary")[0].contains(tid("round-card")));
  assert.ok(css(root,"overview-side")[0].querySelector('[data-testid="dir-group"]'));
  // 第四层：口径与技术字段默认折叠，收纳轨迹/复核/检索。
  const fold=tid("overview-tech-fold");
  assert.equal(fold.tagName,"details");
  assert.equal(fold.open,false);
  assert.ok(fold.textContent.includes("1.5 日轮动轨迹"));
  assert.ok(fold.querySelector('[data-testid="review-report"]'));
  assert.ok(fold.textContent.includes("历史报告检索"));
  // 长哈希标识截断 + 复制。
  const chip=css(fold,"id-chip")[0];
  assert.equal(css(chip,"id-text")[0].textContent,context.shortId(longId));
  assert.ok(css(chip,"id-copy").length);
  // 相位 chip 用颜色 + 短词 + data 属性，不再叠加冗余符号。
  const chips=root.querySelectorAll('[data-testid="round-chip"]');
  assert.ok(chips.length);
  assert.ok(chips.some(c=>c.dataset.carried==="true"&&c.dataset.kind==="weaken"));
  assert.ok(chips.every(c=>!c.querySelector(".rm-sign")));
  // 空态：无活动方向、无报告、无实盘快照。
  const empty=openOverview(overview({rotation:{},reports:[],qmt_summary:null}));
  const etid=id=>empty.root.querySelector('[data-testid="'+id+'"]');
  assert.equal(etid("overview-conclusion").children[0].textContent,"今日暂无已确认的活动方向");
  assert.equal(etid("overview-badge").textContent,"待报告");
  assert.equal(etid("overview-alerts"),null);
});

test("sparkline plots per-round values downward when fading, with red/green callouts under each point",()=>{
  const {context}=harness(()=>({}));
  const chart=context.sparkline([{label:"09:35",value:0.0315},{label:"10:35",value:0.0105},{label:"13:05",value:0.0102},
    {label:"14:05",value:0.006},{label:"14:30",value:0.0058}]);
  assert.ok(chart.querySelector('[data-testid="spark-line"]'));
  const dots=chart.querySelectorAll('[data-testid="spark-point"]');
  assert.equal(dots.length,5);
  assert.equal(css(chart,"spark-end").length,1);
  const tops=dots.map(dot=>parseFloat(dot.style.top));
  assert.ok(tops.every((top,i)=>!i||top>tops[i-1]),"涨幅一路递减时轨迹应一路向下");
  const values=chart.querySelectorAll('[data-testid="spark-value"]');
  assert.deepEqual(values.map(v=>v.textContent),["+3.15%","+1.05%","+1.02%","+0.60%","+0.58%"]);
  assert.ok(values.every(v=>v.className.includes("up")));
  assert.deepEqual(dots.map(dot=>dot.dataset.label),["09:35","10:35","13:05","14:05","14:30"]);
  assert.ok(chart.textContent.includes("09:35")&&chart.textContent.includes("14:30"));
  // 自检：收盘下跌的板块，末点必须在起点下方，且末点标注绿色。
  const down=context.sparkline([{label:"09:35",value:0.021},{label:"14:30",value:-0.012}]);
  const downDots=down.querySelectorAll('[data-testid="spark-point"]');
  assert.ok(parseFloat(downDots[1].style.top)>parseFloat(downDots[0].style.top));
  const downValues=down.querySelectorAll('[data-testid="spark-value"]');
  assert.equal(downValues[1].textContent,"-1.20%");
  assert.ok(downValues[1].className.includes("down"));
  const sparse=context.sparkline([{label:"09:35",value:0}],{});
  assert.ok(sparse.textContent.includes("暂无足够轨迹数据"));
  assert.equal(sparse.querySelectorAll('[data-testid="spark-line"]').length,0);
});

test("status is a colored short word with a dot, separate from gray caliber text",()=>{
  const {context}=harness(()=>({}));
  const ready=context.statusDot("就绪","ready");
  assert.ok(ready.className.includes("state-ready"));
  assert.equal(ready.textContent,"就绪");
  assert.equal(ready.children[0].tagName,"i");
  assert.ok(context.statusDot("异常","abnormal").className.includes("state-abnormal"));
  assert.ok(context.statusDot("待核验","pending").className.includes("state-pending"));
});

test("overview tables render status as colored words and money with thousands separators",()=>{
  const {root}=openOverview(overview({
    rotation_window:[{trade_date:"2026-11-20",slot:"14:05",status:"PUBLISHED",report_id:"r1"}],
    qmt_summary:{snapshot_at:"2026-11-20T15:00:00+08:00",strategy_asset_base:"1000000",strategy_positions_count:1,
      top_positions:[{etf:"512480.SH",name:"半导体ETF",qmt_shares:"10000",qmt_market_value:"386420",weight_pct:"38.6",qmt_float_profit:"12840",status:"MATCHED"}]},
  }));
  const tid=id=>root.querySelector('[data-testid="'+id+'"]');
  assert.ok(tid("overview-timeline").querySelector(".state-ready"),"轨迹状态应为就绪色词");
  const qmt=tid("qmt-card");
  assert.ok(css(qmt,"qmt-positions")[0].querySelector(".state-ready"),"持仓状态应为就绪色词");
  assert.ok(qmt.textContent.includes("1,000,000"),"金额应千分位");
  assert.ok(qmt.textContent.includes("386,420"));
});

test("live account KPI row keeps four compact cards with A-share pnl coloring and neutral fees",()=>{
  const {root}=openOverview(overview({qmt_summary:{snapshot_at:"2026-12-25T15:14:13+08:00",account_alias:"hermes-auto",account_tail:"9072",
    strategy_asset_base:"75231.20",strategy_market_value:"14490.00",strategy_position_ratio_pct:"19.26",
    cash_available:"60740.20",cash_ratio_pct:"80.74",qmt_float_profit_cny:"-378.00",ledger_realized_pnl_cny:"-1357.95",
    total_fees_cny:"158.62",top_positions:[]}}));
  const strip=root.querySelector('[data-testid="qmt-kpis"]');
  assert.ok(strip,"实盘摘要应有 KPI 行");
  assert.equal(strip.children.length,4);
  assert.ok(root.querySelector('[data-testid="qmt-kpi-base"]').textContent.includes("75,231.20"));
  const pos=root.querySelector('[data-testid="qmt-kpi-position"]');
  assert.ok(pos.textContent.includes("14,490.00")&&pos.textContent.includes("19.26%"));
  assert.ok(root.querySelector('[data-testid="qmt-kpi-cash"]').textContent.includes("60,740.20"));
  // 第四卡三值各自成 span：负数绿、正数红、费用保持默认墨色。
  const triple=css(root.querySelector('[data-testid="qmt-kpi-pnl"]'),"qmt-kpi-value")[0];
  assert.equal(triple.children.length,5);
  assert.equal(triple.children[0].textContent,"-378.00");
  assert.ok(triple.children[0].className.includes("down"));
  assert.equal(triple.children[2].textContent,"-1,357.95");
  assert.ok(triple.children[2].className.includes("down"));
  assert.equal(triple.children[4].textContent,"158.62");
  assert.ok(!triple.children[4].className.includes("up")&&!triple.children[4].className.includes("down"));
  const gain=openOverview(overview({qmt_summary:{snapshot_at:"2026-12-25T15:14:13+08:00",qmt_float_profit_cny:"12.5",
    ledger_realized_pnl_cny:"0",total_fees_cny:"1"}}));
  const gainTriple=css(gain.root.querySelector('[data-testid="qmt-kpi-pnl"]'),"qmt-kpi-value")[0];
  assert.ok(gainTriple.children[0].className.includes("up"),"正浮盈应红色");
  assert.ok(!gainTriple.children[2].className.includes("up")&&!gainTriple.children[2].className.includes("down"),"零已实现不着涨跌色");
});

test("sector detail modal shows the trajectory and round evidence, then drills into the saved report",async()=>{
  const view=overview();
  const reportRow={id:"report-14:05",at:"2026-11-20T14:05:40+08:00",status:"PARTIAL",round_slot:"14:05",
    raw:JSON.stringify({sectors:[],summary:"半导体方向加强"}),input_meta:{},sectors:{},qq_brief:null};
  const page=harness(url=>url.includes("/report?")?reportRow:{items:[]});
  page.context.overviewFixture=view;
  vm.runInContext("state.page='overview';state.view=overviewFixture;renderOverview()",page.context);
  const sector=view.round_sectors[0];
  const modal=page.context.openSectorModal({name:sector.name,rounds:sector.rounds},view);
  assert.equal(modal.dialog.open,true);
  assert.ok(css(modal.body,"spark-wrap").length,"弹层应含 1.5 日轨迹 sparkline");
  // 轨迹与表格同源：取每轮时点涨跌幅，而非累计值（累计会把递减涨幅画成上扬线）。
  assert.deepEqual(modal.body.querySelectorAll('[data-testid="spark-value"]').map(v=>v.textContent),
    ["-1.23%","-1.23%","+0.40%"]);
  // 方向一轨迹：折线 + 区间带（当日活动板块 min–max），图下注明离散度参照、非个券不确定度。
  assert.ok(modal.body.querySelector('[data-testid="spark-band"]'),"弹层轨迹应含区间带");
  assert.ok(modal.body.querySelector('[data-testid="spark-zero"]'),"跨零轴应画零线");
  assert.ok(modal.body.querySelector('[data-testid="spark-band-cap"]').textContent.includes("离散度参照，非个券不确定度"));
  // 弹层相位列与矩阵/活动方向同一枚实底白字印章。
  assert.ok(modal.body.querySelectorAll('[data-testid="round-chip"]').length>=4);
  assert.ok(modal.body.textContent.includes("研判证据"));
  const drill=modal.body.querySelector('[data-testid="sector-report-open"]');
  assert.ok(drill,"应有查看完整报告入口");
  await drill.dispatch("click");await settle();
  assert.ok(page.calls.some(call=>call.url.includes("/report?id=")));
  assert.ok(modal.body.textContent.includes("半导体方向加强"));
});

test("navigate scopes the paper theme to the overview page only",async()=>{
  const view=overview();
  const page=harness(url=>url.endsWith("/overview")?view:{items:[]});
  await page.context.navigate("overview");
  assert.ok(page.document.body.className.includes("page-overview"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-overview"));
});

test("left-right head is conclusion + badge + 4 KPIs and the leaderboard folds date/version into a tooltip",async()=>{
  const {context,root}=harness(()=>info([row()]));
  await context.renderLeftRight();
  const tid=id=>root.querySelector('[data-testid="'+id+'"]');
  const concl=tid("lr-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(concl.children[0].textContent,"RIGHT 结构分榜 · 1 个候选");
  assert.equal(tid("lr-badge").textContent,"就绪");
  assert.equal(css(tid("lr-kpis"),"card").length,4);
  const t=css(root,"lr-table")[0];
  assert.equal(t.children[0].rows[0].cells.length,7);
  assert.ok(!t.children[0].textContent.includes("评分日期 / 版本"));
  assert.equal(t.tBodies[0].rows[0].cells[1].children[0].title,"评分日期 2026-11-17 · 版本 right-v1");
});

test("coverage is three pills plus a folded caliber and applied thresholds are pills not a sentence",async()=>{
  const data={...info([row()]),structure_counts:{universe:5000,evaluated:4500,matched:25,insufficient:500,watch:20,confirmed:5}};
  const {context,root}=harness(()=>data);
  await context.renderLeftRight();
  const coverage=css(root,"lr-coverage")[0];
  assert.equal(coverage.hidden,false);
  const pills=css(coverage,"pill");
  assert.deepEqual(pills.map(p=>p.textContent),["底池 5,000","匹配 25","条件齐备 5"]);
  const fold=root.querySelector('[data-testid="lr-coverage-fold"]');
  assert.ok(fold.textContent.includes("资料待补 500")&&fold.textContent.includes("可判定 4,500"));
  assert.ok(!root.textContent.includes("已应用：LEFT峰值参考"));
  assert.equal(css(root,"lr-applied")[0].children.length,3);
});

test("detail modal folds the three technical tables while keeping missing-score explanations visible",async()=>{
  const {context,root}=harness(()=>({trade_dates:days,items:[],bars:[]}));
  const missing={...row(),status:"MISSING",setup_score:null,reasons:["COST85_UNAVAILABLE","weekly"]};
  const dialog=context.showLrDetail(missing,root);await settle();
  const caliber=dialog.querySelector('[data-testid="lr-detail-caliber"]');
  assert.equal(caliber.tagName,"details");assert.equal(caliber.open,false);
  assert.ok(caliber.textContent.includes("日线条数80")&&caliber.textContent.includes("结构分构成")&&caliber.textContent.includes("已存板块关联"));
  assert.ok(dialog.textContent.includes("筹码成本缺失")&&dialog.textContent.includes("周线状态资料待补"));
  assert.ok(dialog.querySelector('[data-testid="lr-history-detail"]'));
  assert.ok(!dialog.textContent.includes("MISSING"));
});

test("navigate scopes the paper theme to the left-right page only",async()=>{
  const page=harness(url=>url.endsWith("/overview")?{market:{}}:info([row()]));
  await page.context.navigate("left-right");
  assert.ok(page.document.body.className.includes("page-leftright"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-leftright"));
});
