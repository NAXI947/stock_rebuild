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
  vm.runInContext(readFileSync(new URL("../web/stock-penetration.js",import.meta.url),"utf8"),context);
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="test-token";state.page="validation"',context);
  return {context,document,calls,root:document.getElementById("screen")};
}
const stats=(samples,decided,target,stop,t1up,t1,max,min)=>({samples,labelled:samples,decided,target_first:target,stop_first:stop,both:null,timeout:null,t1_up:t1up,mean_t1_close:t1,mean_3d_max:max,mean_3d_min:min});
const daily=values=>values.map(([day,q,t])=>({trade_date:day,queued_mean:q,top_mean:t}));
const validationData={
  range:{start:"2026-11-26",end:"2026-12-26"},label:{target:"0.03",stop:"-0.02",sessions:3},
  label_version:"v22-regime-thresholds-net",rule_params:{version:"rule-engine-v1"},
  agreement:{same_top:12,rounds:20,mean_overlap:"0.6500"},
  engines:{
    AI:{engine:"AI",queued:stats(40,32,"0.6250","0.1563","0.5800","0.012000","0.035000","-0.020000"),
      by_queue:{Q1:stats(20,18,"0.7000","0.1000","0.6500","0.018000","0.040000","-0.015000"),Q2:stats(10,8,"0.5500","0.2000","0.5000","0.008000","0.030000","-0.025000"),Q3:stats(6,4,"0.5000","0.2500","0.5000","0.005000","0.025000","-0.030000"),"Q4+":stats(4,2,"0.5000","0.0","0.5000","0.001000","0.020000","-0.035000")},
      by_account:{FILLED:stats(10,9,"0.7000","0.1000","0.6000","0.015000","0.038000","-0.018000")},
      daily:daily([["2026-12-22","0.010000","0.015000"],["2026-12-23","-0.005000","-0.008000"],["2026-12-24","0.012000","0.020000"],["2026-12-25","0.003000","0.005000"],["2026-12-26","-0.002000","-0.004000"]])},
    RULE:{engine:"RULE",queued:stats(40,30,"0.5667","0.2000","0.5500","0.009000","0.030000","-0.022000"),
      by_queue:{Q1:stats(20,17,"0.6000","0.1500","0.6000","0.012000","0.035000","-0.018000"),Q2:stats(10,7,"0.5000","0.2500","0.5000","0.006000","0.028000","-0.026000"),Q3:stats(6,4,"0.5000","0.2500","0.5000","0.004000","0.022000","-0.030000"),"Q4+":stats(4,2,"0.5000","0.0","0.5000","0.000000","0.018000","-0.035000")},
      by_account:{FILLED:stats(0,0,null,null,null,null,null,null)},
      daily:daily([["2026-12-22","0.008000","0.012000"],["2026-12-23","-0.006000","-0.010000"],["2026-12-24","0.010000","0.016000"],["2026-12-25","0.002000","0.003000"],["2026-12-26","-0.003000","-0.005000"]])},
  }};
const newsData={compare_queued:{
  HEAT_TOP10:stats(12,10,"0.7500","0.1000","0.7000","0.020000","0.045000","-0.012000"),
  HEAT_OTHER:stats(10,8,"0.6000","0.1500","0.5500","0.010000","0.032000","-0.020000"),
  NO_HEAT:stats(10,8,"0.5000","0.2000","0.5000","0.005000","0.025000","-0.028000"),
  NO_SNAPSHOT:stats(8,6,"0.5000","0.1667","0.5000","0.004000","0.022000","-0.030000")}};
const mkEvent=i=>({rule_id:"CHASE_DAY_HIGH",category:"REGIME_TREND",mechanism:"ENTRY_BLOCK",trade_date:"2026-12-22",
  at:"2026-12-22T10:"+String(10+i%50).padStart(2,"0")+":00+08:00",slot:"10:35",etf:"159819.SZ",name:"人工智能ETF",
  sector_id:"kaipanla:801001",regime:"RANGE_ROTATION",stage:"报告期跳过",reason:"SKIP_CHASE_DAY_HIGH",
  detail:"最高 +2.46% ≥ 上限 +2.00%",ref_price:"1.406",compare_price:null,t1_return:"-0.024182",eval_return:"-0.020000",
  touch_first:"STOP",budget_or_amount_cny:"11666.66",rule_impact_cny:"233.33",dedup_primary:true,verdict:"AVOIDED_RISK"});
const impactsData={
  label_version:"v22-regime-thresholds-net",
  thresholds:{active_version:1,strategy_revision_id:"v224-20261217",versions_used:[0,1],
    regimes:{RANGE_ROTATION:{stop:["0.9","0.025","0.045"],arm:["0.5","0.015","0.026"],target:["0.7","0.021","0.034"],drawdown:["0.4","0.011","0.019"],high:"0.045",stagnant_days:3,stagnant_return:"0.01",max_days:5}}},
  range:{start:"2026-11-26",end:"2026-12-26"},
  categories:[{id:"REGIME_TREND",label:"档位与禁追高",catalog_rules:2,active_rules:1,triggers:25,unique_triggers:25,decided:25,positive_count:25,negative_count:0,neutral_count:0,pending_count:0,positive_rate:"1.0000",net_impact_cny:"5833.25",attributed_net_impact_cny:"5833.25",verdict:"AVOIDED_RISK"}],
  totals:{catalog_rules:2,active_rules:1,triggers:25,unique_triggers:25,decided:25,positive_count:25,negative_count:0,neutral_count:0,pending_count:0,entry_net_impact_cny:"5833.25",early_exit_net_impact_cny:null,exit_hold_net_impact_cny:null,exit_net_impact_cny:"0.00",live_net_impact_cny:"0.00",total_net_impact_cny:"5833.25"},
  rules:[
    {rule_id:"CHASE_DAY_HIGH",category:"REGIME_TREND",category_label:"档位与禁追高",name:"震荡档日内最高涨幅禁追高",condition:"最高涨幅 ≥2.0%",mechanism:"ENTRY_BLOCK",diagnostic:false,live_connected:true,live_status_label:"实盘已接入",triggers:25,unique_targets:1,decided:25,positive_count:25,negative_count:0,neutral_count:0,pending_count:0,positive_rate:"1.0000",mean_t1_return:"-0.028400",mean_eval_return:"-0.020000",net_impact_cny:"5833.25",verdict:"AVOIDED_RISK"},
    {rule_id:"LIMIT_BULL_OFFENSE",category:"REGIME_TREND",category_label:"档位与禁追高",name:"强势档持仓数量与仓位上限",condition:"最多 5 只",mechanism:"ENTRY_BLOCK",diagnostic:false,live_connected:false,live_status_label:"尚未接入",triggers:0,unique_targets:0,decided:0,positive_count:0,negative_count:0,neutral_count:0,pending_count:0,positive_rate:null,mean_t1_return:null,mean_eval_return:null,net_impact_cny:"0.00",verdict:null},
  ],
  events:Array.from({length:25},(_,i)=>mkEvent(i))};
const respond=url=>url.includes("/candidate-validation")?validationData:url.includes("/news-windows")?newsData:url.includes("/restriction-impacts")?impactsData:{};
const tid=(root,id)=>root.querySelector('[data-testid="'+id+'"]');
const tableOf=(root,id)=>tid(root,id).querySelector("table");
const headCols=(root,id)=>tableOf(root,id).children[0].rows[0].cells.length;
const bodyRows=(root,id)=>tableOf(root,id).tBodies[0].rows.length;

test("validation head is a conclusion + badge and two engine KPIs",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  const concl=tid(page.root,"validation-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.equal(concl.children[0].textContent,"第 1 顺位相同 12 / 20 轮");
  assert.ok(concl.children[0].textContent.length<=30);
  assert.equal(tid(page.root,"validation-badge").textContent,"就绪");
  const kpis=tid(page.root,"validation-kpis");
  assert.equal(kpis.children.length,2);
  assert.ok(kpis.textContent.includes("旧规则 · 先止盈率")&&kpis.textContent.includes("新规则 · 先止盈率"));
  assert.ok(kpis.textContent.includes("62.50%")&&kpis.textContent.includes("56.67%"));
});

test("block order: 2 KPIs → curve → queue table → news table → folded restriction",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  const kids=page.root.children;
  assert.equal(kids[1].dataset.testid,"validation-kpis");
  assert.equal(kids[2].dataset.testid,"validation-rule-caliber");
  assert.ok(kids[3].querySelector(".validation-chart"),"收益曲线紧随结论指标");
  assert.equal(kids[4].dataset.testid,"validation-queue-table");
  assert.equal(kids[5].dataset.testid,"validation-news-table");
  assert.equal(kids[6].dataset.testid,"restriction-fold");
  assert.equal(kids[6].open,false,"限制规则影响整块默认收起");
});

test("rule definitions and version note sink into the collapsed 新旧规则口径 fold",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  const fold=tid(page.root,"validation-rule-caliber");
  assert.equal(fold.open,false);
  assert.ok(fold.textContent.includes("谁来排买入顺位")&&fold.textContent.includes("rule-engine-v1"));
  assert.ok(fold.textContent.includes("标签版本 v22-regime-thresholds-net"));
  assert.ok(fold.textContent.includes("平均重合 65.00%"));
  // 页头与主区块不再出现长方法学段。
  assert.ok(!page.root.children[0].textContent.includes("以报告发布时的 ETF 报价为参考价"));
});

test("every validation table stays within seven columns",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  assert.equal(headCols(page.root,"validation-queue-table"),7);
  assert.equal(headCols(page.root,"validation-news-table"),7);
  assert.equal(headCols(page.root,"restriction-rule-table"),7);
  assert.equal(headCols(page.root,"restriction-event-table"),7);
});

test("restriction rule table shows only triggered rules; event table defaults to 20",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  assert.equal(bodyRows(page.root,"restriction-rule-table"),1,"只显已触发规则");
  assert.ok(tableOf(page.root,"restriction-rule-table").textContent.includes("震荡档日内最高涨幅禁追高"));
  assert.ok(!tableOf(page.root,"restriction-rule-table").textContent.includes("强势档持仓数量与仓位上限"));
  assert.equal(bodyRows(page.root,"restriction-event-table"),20,"逐笔默认前 20 条");
  const pager=()=>css(page.root,"rule-event-pager")[0];
  assert.ok(button(pager(),"上一页").disabled);
  await button(pager(),"下一页").dispatch("click");
  assert.equal(bodyRows(page.root,"restriction-event-table"),5);
  assert.ok(button(pager(),"下一页").disabled);
  for (const size of [10,50]) {
    const select=walk(pager(),n=>n.tagName==="select")[0];
    select.value=String(size);
    await select.dispatch("change");
    assert.equal(bodyRows(page.root,"restriction-event-table"),Math.min(25,size));
    assert.ok(button(pager(),"首页").disabled);
  }
});

test("600-char methodology and threshold basis sink into the nested restriction caliber fold",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  const caliber=tid(page.root,"restriction-caliber");
  assert.ok(caliber.textContent.includes("覆盖盘中红灯"));
  assert.ok(caliber.textContent.includes("当前交易底座 · 门限 v1"));
  assert.equal(caliber.open,false);
});

test("navigate scopes the paper theme to the validation page only",async()=>{
  const page=harness(respond);
  await page.context.navigate("validation");
  assert.ok(page.document.body.className.includes("page-validation"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-validation"));
});

test("validation page shares the paper research tokens",()=>{
  const cssText=readFileSync(new URL("../web/style.css",import.meta.url),"utf8");
  const block=cssText.split(":is(body.page-panorama, body.page-sectors, body.page-leftright, body.page-hot, body.page-validation) {")[1].split("}")[0];
  assert.ok(/--paper:\s*#faf6ee/.test(block),"暖纸底");
  assert.ok(/--up:\s*#b3341f/.test(block),"正红");
  assert.ok(/--down:\s*#2f7d4f/.test(block),"负绿");
  assert.ok(cssText.includes("body.page-validation .restriction-fold"),"限制折叠按页作用域");
});

test("navigate scopes paper theme to stock-rule-tracking; logout restores the login paper scope",async()=>{
  const page=harness(respond);
  page.context.window.renderStockRuleTracking=async({screen})=>screen.replaceChildren();
  await page.context.navigate("stock-rule-tracking");
  assert.ok(page.document.body.className.includes("page-stock-rule-tracking"));
  assert.ok(!page.document.body.className.includes("page-validation"));
  assert.ok(!page.document.body.className.includes("page-login"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-stock-rule-tracking"));
  // logout 会调用 login-form.reset()；harness 节点补一个空实现。
  page.document.getElementById("login-form").reset=()=>{};
  page.context.logout();
  assert.ok(page.document.body.className.includes("page-login"));
  assert.equal(page.document.getElementById("login").hidden,false);
  assert.equal(page.document.getElementById("workspace").hidden,true);
});

test("restriction summary and rule table show both avoided risk and missed profit",async()=>{
  const dualImpacts={
    ...impactsData,
    categories:[{...impactsData.categories[0],avoided_risk_cny:"600.00",missed_profit_cny:"-250.00",net_impact_cny:"350.00",attributed_avoided_risk_cny:"400.00",attributed_missed_profit_cny:"-200.00",attributed_net_impact_cny:"200.00"}],
    totals:{...impactsData.totals,positive_count:3,negative_count:2,avoided_risk_cny:"600.00",missed_profit_cny:"-250.00",total_net_impact_cny:"350.00"},
    rules:[{...impactsData.rules[0],avoided_risk_cny:"600.00",missed_profit_cny:"-250.00",net_impact_cny:"350.00"}],
  };
  const page=harness(url=>url.includes("/candidate-validation")?validationData:url.includes("/news-windows")?newsData:url.includes("/restriction-impacts")?dualImpacts:{});
  await page.context.navigate("validation");
  const fold=tid(page.root,"restriction-fold");
  assert.ok(fold.textContent.includes("+600.00")&&fold.textContent.includes("-250.00"),"展示规避与丢失双侧总额");
  assert.ok(fold.textContent.includes("避险 +600.00 / 少赚 -250.00"),"规则表展示双侧拆解");
  const card=css(fold,"restriction-cat-card")[0];
  assert.ok(card.textContent.includes("+200.00 元"),"分类卡主数字展示总账归属净贡献");
  assert.ok(card.textContent.includes("规避 +400.00 / 丢失 -200.00"),"分类卡副行展示归属双边金额");
  assert.ok(card.textContent.includes("（避 +600.00 / 失 -250.00）"),"卡片内规则摘要展示双边金额");
  assert.ok(card.textContent.includes("单类独立（未跨类去重）+350.00（避 +600.00 / 失 -250.00）"),"单类独立额下沉并带双边金额");
  assert.equal(headCols(page.root,"restriction-rule-table"),7,"保持七列以内");
});
