import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag,document){this.tagName=tag;this.ownerDocument=document;this.children=[];this.attributes={};this.dataset={};this.style={setProperty(name,value){this[name]=value;}};this.events={};this.className="";this.value="";this._text="";this.open=false;this.title="";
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
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(listener=>listener({preventDefault(){},target:this,...extra})));}
}
function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(child=>walk(child,predicate))];}
const css=(root,name)=>walk(root,node=>node.className.split(/\s+/).includes(name));
const button=(root,label)=>walk(root,node=>node.tagName==="button"&&node.textContent===label)[0];
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function harness(respond){
  const nodes=new Map(),calls=[];
  const document={createElement(tag){return new Element(tag,this);},createElementNS(ns,tag){return this.createElement(tag);},
    createTextNode(text){const node=this.createElement("#text");node.textContent=text;return node;},
    getElementById(id){if(!nodes.has(id)){const node=this.createElement("div");this.body.append(node);nodes.set(id,node);}return nodes.get(id);},
    querySelectorAll(){return [];},querySelector(selector){return this.body.querySelector(selector);}};
  document.body=document.createElement("body");
  const context=vm.createContext({window:{},document,Node:Element,Intl,Date,URLSearchParams,setTimeout,clearTimeout,
    CSS:{escape:value=>String(value)},
    async fetch(url,options){calls.push({url,options});return {ok:true,json:()=>respond(url)};}});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="test-token";state.page="hot-sectors"',context);
  return {context,document,calls,root:document.getElementById("screen")};
}
const stockRow=(ts_code,name,family,score,ret,memberDate)=>({ts_code,name,family,trade_date:"2026-12-24",setup_score:score,return_ratio:ret,status:"READY",close:"10.00",
  sectors:[{id:"kaipanla:801001",membership_date:memberDate,source_batch:"a".repeat(64)}]});
const historicalDay={trade_date:"2026-12-24",stock_mode:"HISTORICAL_LR",score_trade_date:"2026-12-24",
  source:"开盘啦 042 已保存收盘强度榜单",source_observed_at:"2026-12-24T15:00:00+08:00",collected_at:"2026-12-24T15:05:00+08:00",
  source_batches:["b".repeat(64)],coverage:{loaded:2,reported_total:2},
  top_sectors:[
    {sector_id:"kaipanla:801001",name:"半导体",rank:1,strength_raw:82,net_cny:5.2e8,return_ratio:0.032,observed_at:"2026-12-24T15:00:00+08:00",
      stock_groups:{LEFT:[stockRow("600519.SH","贵州茅台","LEFT",88.5,0.021,"2026-12-20")],RIGHT:[stockRow("000001.SZ","平安银行","RIGHT",76.2,-0.012,"2026-12-21")]},
      group_totals:{LEFT:1,RIGHT:1}},
    {sector_id:"kaipanla:801002",name:"新能源",rank:2,strength_raw:75,net_cny:-2.1e8,return_ratio:-0.018,observed_at:"2026-12-24T15:00:00+08:00",
      stock_groups:{LEFT:[],RIGHT:[]},group_totals:{LEFT:0,RIGHT:0}},
  ]};
const latestDay={trade_date:"2026-12-26",stock_mode:"TODAY_SECTORS_ONLY",score_trade_date:null,
  source:"开盘啦 041 已保存榜单",source_observed_at:"2026-12-26T14:35:00+08:00",collected_at:"2026-12-26T14:36:00+08:00",
  source_batches:["c".repeat(64)],coverage:{loaded:1,reported_total:1},
  top_sectors:[{sector_id:"kaipanla:801001",name:"半导体",rank:1,strength_raw:90,net_cny:8.8e8,return_ratio:0.041,observed_at:"2026-12-26T14:35:00+08:00",stock_groups:{LEFT:[],RIGHT:[]},group_totals:{LEFT:0,RIGHT:0}}]};
const hotData={today_shanghai:"2026-12-26",latest_trade_date:"2026-12-26",available_dates:["2026-12-26","2026-12-24"],days_requested:5,limit:10,q:"",issues:[],days:[latestDay,historicalDay]};
const tid=(root,id)=>root.querySelector('[data-testid="'+id+'"]');
const respond=url=>url.includes("/hot-sectors-info")?hotData:{};

test("hot head is a conclusion + badge and four KPIs",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  const concl=tid(page.root,"hot-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.equal(concl.children[0].textContent,"12-26 榜首 半导体");
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(tid(page.root,"hot-badge").textContent,"就绪");
  const kpis=tid(page.root,"hot-kpis");
  assert.equal(kpis.children.length,4);
  assert.ok(kpis.textContent.includes("最新交易日")&&kpis.textContent.includes("已保存交易日")&&kpis.textContent.includes("榜首板块")&&kpis.textContent.includes("榜首强度"));
  assert.ok(kpis.textContent.includes("2026-12-26")&&kpis.textContent.includes("半导体")&&kpis.textContent.includes("90"));
});

test("hot board drops the scroll hint and the per-column stock notes",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  assert.ok(!page.root.textContent.includes("最新日期在左"));
  assert.ok(!page.root.textContent.includes("左右滚动查看更多日期"));
  assert.equal(css(page.root,"hot-stock-note").length,0);
  assert.equal(css(page.root,"hot-day-source").length,0);
  assert.equal(css(page.root,"sector-etf-scope").length,0);
});

test("each day column keeps exactly one caliber fold; stock groups collapse by default",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  const columns=css(page.root,"hot-day-column");
  assert.equal(columns.length,2);
  // 每列一个口径折叠。
  assert.equal(page.root.querySelectorAll('[data-testid="hot-day-caliber"]').length,2);
  for(const column of columns)assert.equal(column.querySelectorAll('[data-testid="hot-day-caliber"]').length,1);
  // 历史归档列有股票组折叠且默认收起；最新仅板块列没有股票组。
  const stockFolds=css(page.root,"hot-stock-fold");
  assert.equal(stockFolds.length,1);
  assert.equal(stockFolds[0].open,false);
  assert.equal(columns[0].querySelectorAll(".hot-stock-fold").length,0);
  assert.equal(columns[1].querySelectorAll(".hot-stock-fold").length,1);
  // 股票组内容仍在折叠内。
  assert.ok(stockFolds[0].textContent.includes("LEFT ≥ 75 分")&&stockFolds[0].textContent.includes("RIGHT ≥ 70 分"));
  assert.ok(stockFolds[0].textContent.includes("贵州茅台")&&stockFolds[0].textContent.includes("平安银行"));
});

test("caliber fold sinks source, score date, membership rule and truncates batch ids",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  const caliber=css(page.root,"hot-day-column")[1].querySelector('[data-testid="hot-day-caliber"]');
  assert.ok(caliber.textContent.includes("盘后评分 2026-12-24"));
  assert.ok(caliber.textContent.includes("按评分日及之前最新已存成员关系筛选"));
  assert.ok(caliber.textContent.includes("源批次")&&caliber.textContent.includes("板块涨跌"));
  assert.ok(caliber.querySelector(".id-chip"),"长批次哈希应截断为 id-chip");
  assert.ok(caliber.querySelector(".id-copy"),"长标识可复制");
});

test("metric tab switches the selected heading and sector selection stays in scope",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  const heading=css(page.root,"hot-selected-title")[0];
  assert.ok(heading.textContent.includes("板块强度"));
  await button(page.root,"净额曲线").dispatch("click");await settle();
  assert.ok(heading.textContent.includes("主力净额（亿元）"));
  // 点击历史列的板块行，选中态更新且仍在本页（重建后重新取行）。
  const row=css(page.root,"hot-sector-row").find(node=>node.dataset.day==="2026-12-24"&&node.dataset.sector==="kaipanla:801002");
  await row.dispatch("click");await settle();
  const selectedRow=css(page.root,"hot-sector-row").find(node=>node.dataset.day==="2026-12-24"&&node.dataset.sector==="kaipanla:801002");
  assert.equal(selectedRow.attributes["aria-pressed"],"true");
  assert.ok(heading.textContent.includes("新能源"));
});

test("navigate scopes the paper theme to the hot page only",async()=>{
  const page=harness(respond);
  await page.context.navigate("hot-sectors");
  assert.ok(page.document.body.className.includes("page-hot"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-hot"));
});

test("hot page shares the paper research tokens",()=>{
  const cssText=readFileSync(new URL("../web/style.css",import.meta.url),"utf8");
  const block=cssText.split(":is(body.page-panorama, body.page-sectors, body.page-leftright, body.page-hot, body.page-validation) {")[1].split("}")[0];
  assert.ok(/--paper:\s*#faf6ee/.test(block),"暖纸底");
  assert.ok(/--up:\s*#b3341f/.test(block),"正红");
  assert.ok(/--down:\s*#2f7d4f/.test(block),"负绿");
  assert.ok(cssText.includes("body.page-hot .hot-stock-fold"),"股票组折叠按页作用域");
});
