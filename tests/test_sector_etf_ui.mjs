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
    async fetch(url,options){calls.push({url,options});return {ok:true,json:()=>respond(url)};}});
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="test-token";state.page="sector-etf"',context);
  return {context,document,calls,root:document.getElementById("screen")};
}
const summary={trade_date:"2026-12-26",quality:{board_count:86,etf_quote_count:1024},etf_amount_cny:1.52e12,etf_amount_count:980,
  counts:{up:48,down:33,flat:4,unknown:1},observed_at:"2026-12-26T14:05:00+08:00",source:"开盘啦",leaders:[{name:"半导体",return_ratio:0.032}]};
const sectors=[{id:"kaipanla:1",name:"半导体",code:"80100",return_ratio:0.032,strength:82,source:"开盘啦",observed_at:"2026-12-26T14:05:00+08:00",etfs:[{name:"半导体ETF",code:"512480.SH",report_at:"2026-12-26T10:35:00+08:00",report_id:"rpt-1"}]}];
const etfs=[{code:"512480.SH",name:"半导体ETF",price_cny:"1.234",return_ratio:0.032,amount_cny:8e8,volume_shares:5e8,source:"Tushare",observed_at:"2026-12-26T14:05:00+08:00",sectors:[{name:"半导体",code:"80100",report_at:"2026-12-26T10:35:00+08:00",report_id:"rpt-1"}]}];
const tid=(root,id)=>root.querySelector('[data-testid="'+id+'"]');
const tableOf=root=>css(root,"sector-etf-table")[0];

test("sector head is a conclusion + badge and the summary is a one-line status bar",async()=>{
  const page=harness(url=>url.endsWith("/overview")?{market:{}}:{items:sectors,summary,page:1,page_size:20,pages:1,total:1});
  await page.context.navigate("sector-etf");
  const concl=tid(page.root,"sectors-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.equal(concl.children[0].textContent,"上涨 48 个板块，下跌 33 个");
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(tid(page.root,"sectors-badge").textContent,"就绪");
  const bar=tid(page.root,"sectors-status-bar");
  assert.equal(css(bar,"sector-status-item").length,4);
  assert.ok(bar.textContent.includes("交易日")&&bar.textContent.includes("ETF 快照成交额（亿元）"));
  assert.equal(css(page.root,"sector-etf-summary")[0].querySelectorAll(".grid").length,0);
});

test("sector table keeps four columns with provenance folded inline in the identity cell",async()=>{
  const page=harness(url=>url.endsWith("/overview")?{market:{}}:{items:sectors,summary,page:1,page_size:20,pages:1,total:1});
  await page.context.navigate("sector-etf");
  const t=tableOf(page.root);
  assert.equal(t.children[0].rows[0].cells.length,4);
  assert.equal(t.tBodies[0].rows[0].cells.length,4);
  assert.ok(!t.children[0].textContent.includes("来源与时间"));
  const identity=t.tBodies[0].rows[0].cells[0];
  assert.ok(identity.querySelector(".sector-etf-provenance"),"来源与时间应行内折叠在标识列");
  assert.ok(identity.textContent.includes("半导体"));
  const fold=tid(page.root,"sectors-caliber");
  assert.ok(fold.textContent.includes("只有效报价汇总"));
});

test("ETF table keeps five columns and merges volume under turnover",async()=>{
  const page=harness(url=>{
    if(url.endsWith("/overview")) return {market:{}};
    const kind=new URL(url,"https://test.invalid").searchParams.get("kind");
    const items=kind==="etfs"?etfs:sectors;
    return {items,summary,page:1,page_size:20,pages:1,total:items.length};
  });
  await page.context.navigate("sector-etf");
  await button(page.root,"已采集 ETF 行情").dispatch("click");await settle();
  const t=tableOf(page.root);
  assert.equal(t.children[0].rows[0].cells.length,5);
  assert.ok(!t.children[0].textContent.includes("成交量（万份）"));
  const amountCell=t.tBodies[0].rows[0].cells[3];
  assert.ok(amountCell.querySelector(".cell-stack"),"成交额与成交量应同格");
  assert.ok(amountCell.textContent.includes("万份"));
  assert.ok(t.tBodies[0].rows[0].cells[0].querySelector(".sector-etf-provenance"));
});

test("navigate scopes the paper theme to the sectors page only",async()=>{
  const page=harness(url=>url.endsWith("/overview")?{market:{}}:{items:sectors,summary,page:1,page_size:20,pages:1,total:1});
  await page.context.navigate("sector-etf");
  assert.ok(page.document.body.className.includes("page-sectors"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-sectors"));
});
