import {test} from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
class Node {
  children=[];listeners={};attrs={};value="";
  constructor(tag){this.tag=tag;}
  append(...kids){this.children.push(...kids);}
  replaceChildren(...kids){this.children=kids;}
  setAttribute(k,v){this.attrs[k]=v;}
  addEventListener(k,f){this.listeners[k]=f;}
  all(){return [this,...this.children.flatMap(k=>k.all())];}
}
function harness(){
  const window={},history={replaceState(){}};
  vm.runInNewContext(readFileSync("web/strategy-policy.js","utf8"),{window});
  vm.runInNewContext(readFileSync("web/rule-configuration.js","utf8"),{window,history,document:{createElement:t=>new Node(t)}});
  return window;
}
test("links use one stable route and reject unknown scopes or markup",()=>{
  const r=harness().RuleConfiguration;
  assert.equal(r.link("stock",{rule_id:"STK_ADV5_LIQUIDITY",name:"流动性"}).href,"#rules/stock/STK_ADV5_LIQUIDITY");
  assert.equal(r.route("#rules/stock/STK_ADV5_LIQUIDITY").ruleId,"STK_ADV5_LIQUIDITY");
  assert.equal(r.route("#rules/invalid/RULE"),null);
  assert.equal(r.route("#rules/etf/%3Cscript%3E"),null);
});
test("directory searches name/id and loads actual frozen indicators for the selected rule",async()=>{
  const r=harness().RuleConfiguration,screen=new Node("main"),calls=[];
  const rules=[{rule_id:"STK_ADV5_LIQUIDITY",name:"流动性",category_label:"范围",condition:"近五日均额",config:{editor:"fixed",fields:["adv5_min_cny"],note:"冻结参数"}},
    {rule_id:"EXIT",name:"退出",category_label:"退出",condition:"门限",config:{editor:"stock-exit"}}];
  r.link("stock",{...rules[0],triggers:9,decided:6,avoided_risk_cny:"120.00",missed_profit_cny:"-270.20",net_impact_cny:"-150.20"},undefined,{start:"2026-12-01",end:"2026-12-28"}).listeners.click({});
  await r.directory({screen,scope:"stock",ruleId:"STK_ADV5_LIQUIDITY",apiRoot:"/api",isCurrent:()=>true,navigate(){},api:async p=>{
    calls.push(p);return p.includes("rule-configuration")?{rules}:{research:{strategy_version:"v1.4",adv5_min_cny:"200000000"}};
  }});
  assert.deepEqual(calls,["/api/rule-configuration?scope=stock","/api/module-policies"]);
  assert.ok(screen.all().some(n=>n.textContent==="200,000,000"));
  assert.ok(screen.all().some(n=>n.textContent?.includes("2026-12-01 至 2026-12-28 · 触发 9 次 · 已判定 6 次 · 单规则估算净贡献 -150.20 元（规避 +120.00 / 丢失 -270.20）")));
  const fold={open:false};let focused=false;
  r.restore("stock",{querySelector:selector=>{
    assert.match(selector,/STK_ADV5_LIQUIDITY/);
    return {closest:()=>fold,focus(){focused=true;},scrollIntoView(){}};
  }});
  assert.ok(fold.open&&focused);
  r.restore("stock",{querySelector(){assert.fail("should be cleared");}});
  const q=screen.all().find(n=>n.type==="search");q.value="STK_ADV5";q.listeners.input();
  assert.equal(screen.all().filter(n=>n.className==="rule-config-item").length,1);
  const filter=screen.all().find(n=>n.tag==="select");filter.value="editable";filter.listeners.change();
  assert.equal(screen.all().filter(n=>n.className==="rule-config-item").length,0);
});
test("late responses cannot populate a navigation that is no longer current",async()=>{
  const r=harness().RuleConfiguration,screen=new Node("main");let resolve,live=true;
  const task=r.directory({screen,scope:"stock",apiRoot:"/api",isCurrent:()=>live,api:()=>new Promise(r=>resolve=r)});
  live=false;resolve({rules:[]});await task;
  assert.equal(screen.all().some(n=>n.className==="rule-config-layout"),false);
});
