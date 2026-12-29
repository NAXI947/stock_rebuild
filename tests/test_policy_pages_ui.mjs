import {test} from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

// Richer DOM shim: stores attributes (data-testid), tolerates layout/focus calls.
class Node {
  children=[];listeners={};attrs={};value="";isConnected=true;
  constructor(tag){this.tag=tag;}
  append(...k){this.children.push(...k);}
  prepend(...k){this.children.unshift(...k);}
  replaceChildren(...k){this.children=k;}
  setAttribute(k,v){this.attrs[k]=String(v);}
  getAttribute(k){return this.attrs[k];}
  addEventListener(k,f){this.listeners[k]=f;}
  querySelector(){return null;}
  getBoundingClientRect(){return{top:0,bottom:0,height:0};}
  scrollIntoView(){}
  focus(){}
  all(){return[this,...this.children.flatMap(c=>c.all())];}
}
function harness(){
  const window={},history={replaceState(){}};
  const ctx={window,history,document:{createElement:t=>new Node(t)},setTimeout,clearTimeout,structuredClone,Date,Math,Number,String,Object,Array,JSON,Promise,Error,URL:globalThis.URL};
  vm.runInNewContext(readFileSync("web/strategy-policy.js","utf8"),ctx);
  vm.runInNewContext(readFileSync("web/rule-configuration.js","utf8"),ctx);
  return window;
}
const byId=(root,id)=>root.all().find(n=>n.attrs?.["data-testid"]===id);
const head=stock=>({conclText:new Node("span"),badge:new Node("span"),kpis:new Node("div"),stock});

const etfRules=[
  {rule_id:"CHASE_DAY_GAIN",name:"禁追高",category_label:"入场",condition:"涨幅达到上限即拦截",config:{editor:"policy",group:"chase_guard.max_day_gain",fields:["max_day_gain"]}},
  {rule_id:"RED_EARLY_BLOCK",name:"红灯早拦",category_label:"风控",condition:"五轮红灯禁买",config:{editor:"fixed",fields:[],note:"固定规则"}}];
const etfSummary={version:7,revision:"v226-20261229-abcdef1234567890",editable:true,history:[],scheduled:null};
const stockRules=[{rule_id:"STK_ADV5_LIQUIDITY",name:"流动性",category_label:"范围",condition:"近五日均额",config:{editor:"fixed",fields:["adv5_min_cny"],note:"冻结参数"}}];
const stockSummary={threshold_version:4,research:{strategy_version:"v1.4",adv5_min_cny:"200000000"},
  book:{positions:1,orders:0,frozen_version:3,tracks:{}},
  modules:{stock_penetration:{version:1,ready:true,lane_state:"ACTIVE",current:{enabled:true,sampling:true},history:[]},
    stock_dual:{version:1,ready:true,lane_state:"ACTIVE",current:{mode:"observe",experiment:"baseline"},history:[]}}};
stockSummary.research={...stockSummary.research,top_n:15,mainboard_chase_gain:"0.07",growth_chase_gain:"0.13",roundtrip_bps:{STOCK:"15",ETF:"4"}};

test("priority protection groups choices and explains the draft union without editing the active policy",async()=>{
  const w=harness(),current={caps:{},band:{},weak:{late_repair_slots:[]},
    priority_guard:{enabled:true,hard_block_reasons:["PRIORITY_NOT_GIVEN"],strict_block_regimes:["BEAR_DEFENSE"],strict_block_slots:["09:35"]},
    staged_entry:{regimes:[],tranche_ratios:["0.5","0.5"]},stop_recovery:{}};
  const form=w.StrategyPolicy.center(async()=>({...etfSummary,current,defaults:current}),"/policy",{},null,
    {group:"priority_guard",fields:Object.keys(current.priority_guard)});
  form.open=true;
  form.listeners.toggle();
  await new Promise(r=>setImmediate(r));
  const fields=form.all().find(n=>n.className==="policy-fields").children.filter(n=>!n.hidden);
  const groups=fields.filter(n=>n.tag==="fieldset");
  assert.deepEqual(groups.map(g=>g.children[0].textContent),["全局拦截原因 · 所有档位和轮次","适用行情档位","适用交易轮次"]);
  const scope=fields.find(n=>n.className==="policy-scope");
  const range=()=>scope.all().filter(n=>n.tag==="b").map(n=>n.textContent);
  const change=(name,checked)=>{
    const box=fields.flatMap(n=>n.all()).find(n=>n.tag==="label"&&n.textContent===name).children[0];
    assert.equal(box.type,"checkbox");
    box.checked=checked;
    box.listeners.change();
  };
  assert.deepEqual(range(),["全天五轮","09:35","09:35"]);
  change("震荡轮动",true);
  change("14:30",true);
  assert.deepEqual(range(),["全天五轮","全天五轮","09:35、14:30"]);
  change("顺位保护",false);
  assert.ok(groups.every(g=>g.disabled));
  assert.match(scope.children[1].textContent,/已关闭/);
  change("顺位保护",true);
  assert.ok(groups.every(g=>!g.disabled));
  assert.deepEqual(range(),["全天五轮","全天五轮","09:35、14:30"]);
  change("09:35",false);
  change("14:30",false);
  assert.deepEqual(range(),["全天五轮","全天五轮","不启用"]);
  assert.deepEqual(current.priority_guard.strict_block_slots,["09:35"]);
  assert.deepEqual(current.priority_guard.strict_block_regimes,["BEAR_DEFENSE"]);
});

test("stock policy distinguishes the simulation template and disabled modules",async()=>{
  const w=harness(),screen=new Node("main"),h=head(true),summary=structuredClone(stockSummary);
  summary.threshold_version="SIM_TEMPLATE_V1";
  summary.modules.stock_penetration.current.enabled=false;
  summary.modules.stock_dual.current.mode="off";
  await w.RuleConfiguration.directory({screen,scope:"stock",ruleId:"STK_ADV5_LIQUIDITY",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async p=>p.includes("rule-configuration")?{rules:stockRules}:summary});
  assert.equal(byId(h.kpis,"stock-policy-kpi-threshold").children[1].textContent,"模拟模板 V1");
  assert.equal(h.badge.textContent,"已关闭");
});

test("ETF page head carries conclusion, badge and four KPI anchored by testid",async()=>{
  const w=harness(),screen=new Node("main"),h=head(false);
  await w.RuleConfiguration.directory({screen,scope:"etf",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async p=>p.includes("rule-configuration")?{rules:etfRules}:etfSummary});
  assert.ok(h.conclText.textContent.includes("P7 生效"));
  assert.equal(h.badge.textContent,"生效中");
  assert.equal(h.kpis.children.length,4);
  assert.equal(byId(h.kpis,"policy-kpi-version").all().find(n=>n.tag==="strong").textContent,"P7");
  assert.equal(byId(h.kpis,"policy-kpi-scheduled").all().find(n=>n.tag==="strong").textContent,"无");
  assert.equal(byId(h.kpis,"policy-kpi-rules").all().find(n=>n.tag==="strong").textContent,"2 项");
  assert.equal(byId(h.kpis,"policy-kpi-editable").all().find(n=>n.tag==="strong").textContent,"1 项");
  // 层4 口径折叠：原始 rule_id 与长修订截断 + 复制。
  const cal=byId(screen,"policy-caliber");assert.ok(cal);
  assert.ok(cal.all().some(n=>/id-text/.test(n.className||"")&&n.title==="v226-20261229-abcdef1234567890"));
  assert.ok(cal.all().some(n=>n.className==="id-copy"));
  const kind=byId(screen,"rule-kind");assert.ok(kind.className.includes("kind-policy"));
});

test("stock page head reflects module state and threshold KPI",async()=>{
  const w=harness(),screen=new Node("main"),h=head(true);
  await w.RuleConfiguration.directory({screen,scope:"stock",ruleId:"STK_ADV5_LIQUIDITY",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async p=>p.includes("rule-configuration")?{rules:stockRules}:stockSummary});
  assert.ok(h.conclText.textContent.includes("穿透开启"));
  assert.equal(h.badge.textContent,"运行中");
  assert.equal(byId(h.kpis,"stock-policy-kpi-threshold").all().find(n=>n.tag==="strong").textContent,"v4");
  assert.equal(byId(h.kpis,"stock-policy-kpi-positions").all().find(n=>n.tag==="strong").textContent,"1 笔");
  const cal=byId(screen,"stock-policy-caliber");assert.ok(cal);
  assert.ok(cal.all().some(n=>n.textContent==="v1.4"));
});

test("abnormal lane turns badge plum and KPI abnormal; pending turns amber",async()=>{
  const w=harness(),screen=new Node("main"),h=head(true);
  const bad=structuredClone(stockSummary);bad.modules.stock_dual.lane_state="DRAINING_STUCK";
  await w.RuleConfiguration.directory({screen,scope:"stock",ruleId:"STK_ADV5_LIQUIDITY",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async p=>p.includes("rule-configuration")?{rules:stockRules}:bad});
  assert.equal(h.badge.textContent,"异常");
  assert.ok(h.badge.className.includes("badge-abnormal"));
  assert.ok(byId(h.kpis,"stock-policy-kpi-dual").all().find(n=>n.tag==="strong").className.includes("abnormal"));
});

test("directory read failure degrades head to 待核验 and offers retry",async()=>{
  const w=harness(),screen=new Node("main"),h=head(false);
  await w.RuleConfiguration.directory({screen,scope:"etf",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async()=>{throw new Error("服务请求失败");}});
  assert.equal(h.badge.textContent,"待核验");
  assert.ok(screen.all().some(n=>n.textContent==="重新读取"));
});

test("search empty state is anchored by count, not gray copy",async()=>{
  const w=harness(),screen=new Node("main"),h=head(false);
  await w.RuleConfiguration.directory({screen,scope:"etf",apiRoot:"/api",head:h,isCurrent:()=>true,navigate(){},
    api:async p=>p.includes("rule-configuration")?{rules:etfRules}:etfSummary});
  const search=byId(screen,"rule-search");search.value="zzz-no-match";search.listeners.input();
  assert.equal(byId(screen,"rule-count").textContent,"0 / 2 项");
});

test("module switches expose lane state span, numeric cells and testids",async()=>{
  const w=harness();
  const view=w.StrategyPolicy.modules(async()=>stockSummary,"/api","stock",()=>{});
  await new Promise(r=>setImmediate(r));
  assert.ok(byId(view,"module-policies"));
  assert.ok(byId(view,"module-stock_dual"));
  assert.ok(view.all().some(n=>n.className==="state state-ready"));
  assert.ok(view.all().some(n=>n.tag==="td"&&/numeric/.test(n.className||"")));
});

test("center sinks methodology and revision into a caliber fold",async()=>{
  const w=harness();
  const p={caps:{RANGE_ROTATION:{slots:3,single:"0.25",total:"0.7"}},band:{enabled:true,lower:"0.25",upper:"0.35"},
    chase_guard:{max_day_gain:{RANGE_ROTATION:null},max_day_high_gain:{RANGE_ROTATION:"0.02"}},
    weak:{late_repair_slots:[]},range_ma20:true,red_overlay:true};
  const form=w.StrategyPolicy.center(async()=>({current:p,defaults:p,editable:true,history:[],version:7,revision:"v226-20261229-abcdef1234567890"}),"/policy",{});
  form.open=true;form.listeners.toggle();await new Promise(r=>setImmediate(r));
  const cal=byId(form,"policy-center-caliber");assert.ok(cal);
  assert.ok(cal.all().some(n=>n.textContent?.includes("局部评估仅检查静态入场拦截")));
  assert.ok(cal.all().some(n=>/id-text/.test(n.className||"")&&n.title==="v226-20261229-abcdef1234567890"));
  // 方法学长句不再以散段落形式出现在表单主层（只留在折叠内）。
  assert.ok(!form.children.some(n=>n.tag==="p"&&n.textContent?.includes("单笔预算取均分额度")));
});
