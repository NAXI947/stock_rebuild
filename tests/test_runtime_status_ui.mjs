import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Element {
  constructor(tag,document){
    this.tagName=tag;this.ownerDocument=document;this.children=[];this.attributes={};
    this.dataset={};this.style={};this.events={};this.className="";this.value="";
    this.hidden=false;this.open=false;this.disabled=false;this._text="";
    this.classList={
      add:(...names)=>names.forEach(n=>this.toggleClass(n,true)),
      remove:(...names)=>names.forEach(n=>this.toggleClass(n,false)),
      toggle:(n,v)=>this.toggleClass(n,v),
    };
  }
  toggleClass(name,value){
    const values=new Set(this.className.split(/\s+/).filter(Boolean));
    if(value??!values.has(name))values.add(name);else values.delete(name);
    this.className=[...values].join(" ");
  }
  append(...nodes){
    for(let node of nodes){
      if(typeof node==="string")node=this.ownerDocument.createTextNode(node);
      node.parent=this;this.children.push(node);
      if(this.tagName==="select"&&!this.value)this.value=node.value;
    }
  }
  appendElement(tag){const node=this.ownerDocument.createElement(tag);this.append(node);return node;}
  createTHead(){return this.appendElement("thead");}
  createTBody(){return this.appendElement("tbody");}
  insertRow(){return this.appendElement("tr");}
  insertCell(){return this.appendElement("td");}
  get rows(){return this.children.filter(n=>n.tagName==="tr");}
  get cells(){return this.children.filter(n=>n.tagName==="td"||n.tagName==="th");}
  replaceChildren(...nodes){for(const child of this.children)child.parent=null;this.children=[];this._text="";this.append(...nodes);}
  set textContent(value){this.replaceChildren();this._text=String(value);}
  get textContent(){return this._text+this.children.map(child=>child.textContent).join("");}
  setAttribute(name,value){this.attributes[name]=String(value);if(name==="class")this.className=String(value);}
  addEventListener(name,listener){(this.events[name]??=[]).push(listener);}
  querySelectorAll(selector){
    const cls=selector.startsWith(".")?selector.slice(1):null;
    const attr=/^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(selector);
    return walk(this,node=>{
      if(cls) return node.className.split(/\s+/).includes(cls);
      if(attr){
        const [,n,exp]=attr;
        const act=n.startsWith("data-")?node.dataset[n.slice(5)]:node.attributes[n];
        return act!==undefined&&(exp===undefined||exp===act);
      }
      return node.tagName===selector;
    });
  }
  querySelector(selector){return this.querySelectorAll(selector)[0]||null;}
  focus(){this.ownerDocument.activeElement=this;}
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(fn=>fn({preventDefault(){},target:this,...extra})));}
}

function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(c=>walk(c,predicate))];}
const css=(root,name)=>walk(root,n=>n.className.split(/\s+/).includes(name));
const button=(root,label)=>walk(root,n=>n.tagName==="button"&&n.textContent===label)[0];
const tid=(root,id)=>root.querySelector('[data-testid="'+id+'"]');

function createHarness(responder){
  const nodes=new Map(), calls=[], copied=[];
  const document={
    createElement(tag){return new Element(tag,this);},
    createElementNS(_ns,tag){return new Element(tag,this);},
    createTextNode(text){const n=new Element("#text",this);n.textContent=text;return n;},
    getElementById(id){if(!nodes.has(id)){const n=new Element("div",this);this.body.append(n);nodes.set(id,n);}return nodes.get(id);},
    querySelectorAll(){return [];},
    querySelector(){return null;},
  };
  document.body=new Element("body",document);
  const context=vm.createContext({
    window:{},document,Node:Element,Intl,Date,URLSearchParams,
    crypto:{getRandomValues:arr=>arr.fill(7)},
    setTimeout,clearTimeout,
    navigator:{clipboard:{writeText:async text=>{copied.push(text);}}},
    async fetch(url,options){
      calls.push({url,method:options?.method||"GET"});
      const body=responder(url,options);
      return {ok:true,json:async()=>body};
    },
  });
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="tok";',context);
  return {context,document,calls,copied,screen:document.getElementById("screen")};
}

const REPORT_ID="rep-20261226-0935-abcdef123456";
function sampleStatus(overrides={}){
  return {
    paused:false,
    worker:{observed_at:"2026-12-26T14:35:00+08:00",hermes_schedule:true,official_collection:true,
      stock_research:true,qq_push:true,findesk_iopv:false},
    schedule:{timezone:"Asia/Shanghai",slots:["09:35","10:35","13:05","14:05","14:30"],
      upcoming:[{trade_date:"2026-12-26",slot:"14:30",planned_at:"2026-12-26T14:30:00+08:00"}]},
    octop:{report_id:REPORT_ID,published_at:"2026-12-26T09:36:00+08:00",model_expert:"my-stock",
      configured_model:"qwen/max",last_failure:null},
    diagnostics:[],
    deliveries:[
      {target:"redis",report_id:REPORT_ID,state:"SENT",attempts:1,error:null,
        delivered_at:"2026-12-26T09:36:05+08:00",last_sent_at:"2026-12-26T09:36:05+08:00",receipt:{}},
      {target:"octop",report_id:REPORT_ID,state:"SENT",attempts:1,error:null,format_state:"READY",
        delivered_at:"2026-12-26T09:36:08+08:00",last_sent_at:"2026-12-26T09:36:08+08:00",receipt:{}},
    ],
    rounds:[
      {trade_date:"2026-12-26",slot:"09:35",state:"PUBLISHED",error:null},
      {trade_date:"2026-12-26",slot:"10:35",state:"RUNNING",error:null},
    ],
    notifications:[{target:"octop",state:"PENDING",count:2}],
    temporary:{filesystem_free_bytes:12*1024**3,filesystem_total_bytes:100*1024**3,budget_bytes:2*1024**3,
      minimum_free_bytes:5*1024**3,hard_limit:true,managed_bytes:512*1024**2,managed_entries:42,
      last_cleanup:{at:"2026-12-26T03:00:00+08:00",removed:10,failed:0,error:null},usage_error:null,
      services:{worker:{bytes:256*1024**2,entries:20},sdk:{bytes:256*1024**2,entries:22}}},
    ...overrides,
  };
}
function sampleNews(){
  return {day:"2026-12-26",mx_usage:{requests:3,ok:3,failures:0},mx_daily_cap:50,windows:[],
    timeliness:{lead:{},n0:{}},news_led:{with_candidates:0,rounds:0},heat_window:"09:30",heat:[]};
}
function responderFor(status,news=sampleNews()){
  return url=>{
    if(url.endsWith("/status")) return status;
    if(url.endsWith("/news-windows")) return news;
    if(url.endsWith("/overview")) return {environment:"test",market:{observed_at:"2026-12-26T14:35:00+08:00"},reports:[],rotation:{},rotation_window:[]};
    return {};
  };
}

test("status page follows the four-layer paper layout: conclusion + badge + 4 KPIs, 4 folds, folded caliber",async()=>{
  const {screen,context,copied}=createHarness(responderFor(sampleStatus()));
  await context.navigate("status");
  assert.ok(document_body_has(context,"page-status"));

  // 第一层：一行结论（≤30 字）+ 短徽标 + 4 核心 KPI；旧的 9 项指标网格已移除。
  const concl=tid(screen,"status-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.ok(concl.children[0].textContent.length<=30);
  assert.ok(concl.children[0].textContent.includes("五轮调度就绪"));
  assert.equal(tid(screen,"status-badge").textContent,"就绪");
  assert.equal(css(tid(screen,"status-kpis"),"kpi-card").length,4);
  for (const id of ["status-kpi-maintenance","status-kpi-hermes","status-kpi-collection","status-kpi-disk"]) assert.ok(tid(screen,id),id);
  assert.equal(tid(screen,"status-kpi-maintenance").querySelector(".kpi-value").textContent,"正常");
  assert.equal(tid(screen,"status-kpi-hermes").querySelector(".kpi-value").textContent,"启用");
  assert.equal(tid(screen,"status-kpi-disk").querySelector(".kpi-value").textContent,"12.00 GiB");
  // 其余 5 项指标不在 KPI 区。
  const kpiText=tid(screen,"status-kpis").textContent;
  for (const label of ["个股研究报价","QQ 项目通知","Findesk IOPV","应用临时预算","文件系统硬配额"]) assert.ok(!kpiText.includes(label),label);
  assert.ok(!screen.textContent.includes("未收到运行状态"));
  // 就绪态无异常横幅。
  assert.equal(tid(screen,"status-alerts"),null);

  // 第二层：4 个折叠块，默认只展开调度。
  assert.equal(tid(screen,"status-fold-schedule").open,true);
  for (const id of ["status-fold-delivery","status-fold-disk","status-fold-news"]) assert.equal(tid(screen,id).open,false,id);
  assert.equal(tid(screen,"status-fold-schedule").tagName,"details");
  // 方法学长句不在调度卡片正文，下沉到口径折叠。
  assert.ok(!tid(screen,"status-fold-schedule").textContent.includes("Stock V4 worker 调度五轮"));
  assert.ok(!tid(screen,"status-fold-schedule").textContent.includes("默认模型在 OCTOP"));
  assert.ok(tid(screen,"status-fold-schedule").textContent.includes("常规轮次 09:35"));

  // 状态用颜色 + 短词：轮次就绪/研判中，投递就绪。
  const roundsTable=tid(screen,"status-rounds-table");
  assert.ok(css(roundsTable,"state-ready").length);
  assert.ok(css(roundsTable,"state-pending").length);
  assert.ok(css(tid(screen,"status-fold-delivery"),"state-ready").length);

  // 长报告编号截断 + 可复制。
  const idText=css(tid(screen,"status-fold-delivery"),"id-text")[0];
  assert.equal(idText.title,REPORT_ID);
  assert.ok(idText.textContent.includes("…"));
  assert.ok(idText.textContent.length<REPORT_ID.length);
  await button(tid(screen,"status-fold-delivery"),"复制").dispatch("click");
  assert.deepEqual(copied,[REPORT_ID]);

  // 第四层：口径与技术字段折叠，含「其余开关」子折叠与方法学说明、模型/版本技术字段。
  const caliber=tid(screen,"status-caliber");
  assert.equal(caliber.tagName,"details");
  assert.equal(caliber.open,false);
  assert.ok(caliber.textContent.includes("Stock V4 worker 调度五轮"));
  assert.ok(caliber.textContent.includes("默认模型在 OCTOP"));
  assert.ok(caliber.textContent.includes("模型配置来源"));
  assert.ok(caliber.textContent.includes("qwen/max"));
  const other=tid(screen,"status-other-switches");
  assert.equal(other.open,false);
  for (const label of ["个股研究报价","QQ 项目通知","Findesk IOPV","应用临时预算","文件系统硬配额"]) assert.ok(other.textContent.includes(label),label);
  assert.ok(other.textContent.includes("2.00 GiB"));
  assert.ok(other.textContent.includes("已确认"));
  // Findesk IOPV 关闭 → 中性 off 色，不就绪。
  assert.ok(css(other,"state-off").length);
});

test("status page surfaces abnormal state with independent plum banner and badge",async()=>{
  const status=sampleStatus({rounds:[{trade_date:"2026-12-25",slot:"14:30",state:"FAILED",error:"TimeoutError"}]});
  const {screen,context}=createHarness(responderFor(status));
  await context.navigate("status");
  assert.equal(tid(screen,"status-badge").textContent,"异常");
  assert.ok(tid(screen,"status-badge").className.includes("badge-abnormal"));
  assert.ok(tid(screen,"status-conclusion").children[0].textContent.includes("失败"));
  const banner=tid(screen,"status-alerts");
  assert.ok(banner.className.includes("alert-banner"));
  assert.ok(banner.textContent.includes("轮次失败 1"));
  assert.ok(css(tid(screen,"status-rounds-table"),"state-abnormal").length);
  // 异常 KPI 成色（维护正常仍中性）。
  assert.ok(!tid(screen,"status-kpi-maintenance").querySelector(".kpi-value").className.includes("abnormal"));
});

test("status page marks missing worker as pending and folds news outage",async()=>{
  const status=sampleStatus({worker:null});
  const {screen,context}=createHarness(url=>{
    if(url.endsWith("/news-windows")) throw new Error("down");
    return responderFor(status)(url);
  });
  await context.navigate("status");
  assert.equal(tid(screen,"status-badge").textContent,"待核验");
  assert.ok(tid(screen,"status-badge").className.includes("badge-pending"));
  assert.equal(tid(screen,"status-kpi-hermes").querySelector(".kpi-value").textContent,"待核验");
  assert.ok(tid(screen,"status-kpi-hermes").querySelector(".kpi-value").className.includes("pending"));
  assert.ok(tid(screen,"status-alerts").textContent.includes("未收到 worker 状态"));
  // 新闻接口不可用 → 折叠内提示，不铺在正文。
  assert.equal(tid(screen,"status-fold-news").open,false);
  assert.ok(tid(screen,"status-fold-news").textContent.includes("新闻接口暂不可用"));
});

function document_body_has(context,cls){
  return vm.runInContext("document.body.className",context).split(/\s+/).includes(cls);
}
