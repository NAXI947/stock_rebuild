import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag,document){this.tagName=tag;this.ownerDocument=document;this.children=[];this.attributes={};this.dataset={};this.style={setProperty(name,value){this[name]=value;}};this.events={};this.className="";this.value="";this._text="";this.open=false;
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
  focus(){this.ownerDocument.activeElement=this;} showModal(){this.open=true;} close(){this.open=false;}
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(listener=>listener({preventDefault(){},...extra})));}
}
function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(child=>walk(child,predicate))];}
const css=(root,name)=>walk(root,node=>node.className.split(/\s+/).includes(name));
const settle=()=>new Promise(resolve=>setImmediate(resolve));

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
  vm.runInContext('state.token="test-token";state.page="market"',context);
  return {context,document,calls,root:document.getElementById("screen")};
}
const snapshot=(extra={})=>({
  background:{trade_date:"2026-11-17",up_count:4,down_count:6,flat_count:2,limit_up_count:1,limit_down_count:0,up_ratio:0.4,
    source:"开盘啦",observed_at:"2026-11-17T11:00:00+08:00"},
  intraday_risk:{state:"NORMAL",metrics:{up_ratio:0.4,board_up_ratio:0.5,limit_down_count:0,peak_up_ratio:0.6},
    lit_at:null,evaluated_at:"2026-11-17T11:00:00+08:00",data_at:"2026-11-17T11:00:00+08:00"},
  regime:{indexes:[{name:"上证指数"},{name:"深证成指"}],observed_at:"2026-11-17",
    days:[{trade_date:"2026-11-17",market_regime:"RANGE_ROTATION",volume_ratio:1.1,
      indexes:[{name:"上证指数",above_ma20:true,ma20_rising:true},{name:"深证成指",above_ma20:false,ma20_rising:false}]}]},
  turnover:{trade_date:"2026-11-17",scope:"沪深A股",default_slot:"15:00",
    slots:[{time:"15:00",current_amount_cny:1.5e12,previous_ratio:0.05,average5_ratio:0.1,baseline_count:5,average5_amount_cny:1.4e12,
      points:[{trade_date:"2026-11-17",amount_cny:1.5e12,observed_at:"2026-11-17"}]}]},
  global_indices:{observed_at:"2026-11-17T11:00:00+08:00",items:[
    {group:"全球股指",code:"SH000001",name:"上证指数",price:"3000",return_ratio:0.01},
    {group:"全球股指",code:"SPX",name:"标普500",price:"5000",return_ratio:-0.005},
    {group:"汇率",code:"USDCNH",name:"美元离岸人民币",price:"7.2",return_ratio:0}]},
  ...extra,
});
async function openMarket(data){
  const page=harness(url=>{
    if (url.endsWith("/overview")) return {market:{observed_at:"2026-11-17T11:00:00+08:00"}};
    assert.ok(url.endsWith("/market-panorama"),url);
    return data;
  });
  await page.context.navigate("market");
  return page;
}
const tid=(root,id)=>root.querySelector('[data-testid="'+id+'"]');

test("panorama head follows four-layer layout: conclusion + badge + 4 KPIs",async()=>{
  const {root}=await openMarket(snapshot());
  const concl=tid(root,"panorama-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(concl.children[0].textContent,"大盘震荡轮动，涨股占比 40.00%");
  assert.equal(tid(root,"panorama-badge").textContent,"就绪");
  assert.equal(css(tid(root,"panorama-kpis"),"card").length,4);
  assert.ok(tid(root,"panorama-kpis").textContent.includes("两市成交（亿元）"));
});

test("intraday risk converges seven rows to a badge plus three metrics and a caliber fold",async()=>{
  const {root}=await openMarket(snapshot());
  const section=tid(root,"intraday-risk");
  assert.ok(tid(root,"intraday-risk-badge").textContent.includes("正常"));
  const trio=tid(root,"intraday-risk-trio");
  assert.equal(trio.children.length,3);
  assert.ok(trio.textContent.includes("涨股占比")&&trio.textContent.includes("跌停家数")&&trio.textContent.includes("点亮时间"));
  assert.ok(!trio.textContent.includes("上涨板块占比"));
  const fold=tid(root,"intraday-risk-caliber");
  assert.equal(fold.tagName,"details");assert.equal(fold.open,false);
  assert.ok(fold.textContent.includes("上涨板块占比")&&fold.textContent.includes("当日峰值")&&fold.textContent.includes("评估时间"));
  assert.ok(section.contains(fold));
});

test("market background keeps the breadth ring and folds caliber with source",async()=>{
  const {root}=await openMarket(snapshot());
  assert.equal(css(root,"breadth-ring-value")[0].textContent,"10");
  const trio=tid(root,"background-trio");
  assert.equal(trio.children.length,3);
  assert.ok(trio.textContent.includes("上涨家数")&&trio.textContent.includes("下跌家数")&&trio.textContent.includes("平盘家数"));
  assert.ok(trio.textContent.includes("涨停 1")&&trio.textContent.includes("跌停 0"));
  const def=css(root,"panorama-definition")[0];
  assert.equal(def.tagName,"details");
  assert.ok(def.textContent.includes("交易日 2026-11-17"));
});

test("regime panel shows a three-metric summary and folds the methodology note",async()=>{
  const {root}=await openMarket(snapshot());
  const trio=tid(root,"regime-trio");
  assert.equal(trio.children.length,3);
  assert.ok(trio.textContent.includes("最新档位")&&trio.textContent.includes("量能比")&&trio.textContent.includes("MA20上方"));
  assert.ok(trio.textContent.includes("1 / 2"));
  assert.ok(css(root,"regime-figure").length);
  const fold=tid(root,"regime-caliber");
  assert.ok(fold.textContent.includes("每个交易日收盘后判定一次"));
  assert.ok(!trio.textContent.includes("每个交易日收盘后判定一次"));
});

test("turnover keeps three metrics and slot controls, folds the scope note",async()=>{
  const {root}=await openMarket(snapshot());
  assert.equal(tid(root,"turnover-trio").children.length,3);
  assert.equal(css(root,"panorama-slots")[0].children.length,6);
  const fold=tid(root,"turnover-caliber");
  assert.ok(fold.textContent.includes("上证A股指数与深证A股指数成交额合计"));
});

test("global indices default to only the first group expanded and fold the color legend",async()=>{
  const {root}=await openMarket(snapshot());
  const groups=css(root,"global-group");
  assert.equal(groups.length,4);
  assert.equal(groups[0].open,true);
  assert.deepEqual(groups.slice(1).map(g=>g.open),[false,false,false]);
  const trio=tid(root,"global-trio");
  assert.ok(trio.textContent.includes("上涨")&&trio.textContent.includes("下跌"));
  const fold=tid(root,"global-caliber");
  assert.ok(fold.textContent.includes("红涨 · 绿跌 · 灰平/缺失"));
  // 第一组的指数卡片仍可点开详情。
  const tile=css(root,"global-tile")[0];
  await tile.dispatch("click");
  assert.equal(css(root,"global-detail")[0].hidden,false);
});

test("red and stale risk states drive an independent abnormal / pending badge",async()=>{
  const red=await openMarket(snapshot({intraday_risk:{state:"RED",trigger:"涨股占比低于阈值",metrics:{up_ratio:0.2,limit_down_count:30},lit_at:"2026-11-17T10:00:00+08:00"}}));
  assert.equal(tid(red.root,"panorama-badge").textContent,"异常");
  assert.ok(tid(red.root,"panorama-badge").className.includes("badge-abnormal"));
  assert.equal(tid(red.root,"panorama-conclusion").children[0].textContent,"盘中红灯点亮，防范系统性风险");
  assert.ok(tid(red.root,"panorama-kpis").textContent.includes("30"));
  const stale=await openMarket(snapshot({intraday_risk:{state:"DATA_STALE_SILENT",metrics:{},stale_reasons:["采样中断"]}}));
  assert.equal(tid(stale.root,"panorama-badge").textContent,"待核验");
  assert.ok(tid(stale.root,"intraday-risk-caliber").textContent.includes("静默原因"));
});

test("navigate scopes the paper theme to the panorama page only",async()=>{
  const page=harness(url=>url.endsWith("/overview")?{market:{}}:snapshot());
  await page.context.navigate("market");
  assert.ok(page.document.body.className.includes("page-panorama"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-panorama"));
});
