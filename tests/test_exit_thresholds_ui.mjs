import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test} from "node:test";

class Node {
  constructor(tag){this.tagName=tag;this.children=[];this._text="";this.className="";this.dataset={};this.attributes={};this.events={};this.value="";this.disabled=false;this.checked=false;
    this.classList={toggle:(name,on)=>{const set=new Set(this.className.split(/\s+/).filter(Boolean));if(on??!set.has(name))set.add(name);else set.delete(name);this.className=[...set].join(" ");},contains:name=>this.className.split(/\s+/).includes(name)};}
  append(...nodes){for(const node of nodes){node.parent=this;this.children.push(node);}}
  replaceChildren(...nodes){this.children=[];this._text="";this.append(...nodes);}
  set textContent(value){this.children=[];this._text=String(value);} get textContent(){return this._text+this.children.map(c=>c.textContent).join("");}
  setAttribute(name,value){this.attributes[name]=String(value);}
  addEventListener(name,fn){(this.events[name]??=[]).push(fn);}
  async fire(name){for(const fn of this.events[name]||[])await fn({});}
}
const walk=(root,ok)=>[...(ok(root)?[root]:[]),...root.children.flatMap(c=>walk(c,ok))];
const byText=(root,text)=>walk(root,n=>n.tagName==="button"&&n.textContent===text)[0];
const byName=(root,name)=>walk(root,n=>n.name===name)[0];
const settle=()=>new Promise(r=>setImmediate(r));

const PARAMS={
  BEAR_DEFENSE:[["0.8","0.02","0.038"],["0.5","0.018","0.028"],["0.7","0.022","0.035"],["0.38","0.012","0.02"],"0.06",2,"0.01",3],
  RANGE_ROTATION:[["0.9","0.025","0.045"],["0.55","0.02","0.032"],["0.8","0.028","0.042"],["0.45","0.015","0.024"],"0.08",3,"0.01",5],
  BULL_OFFENSE:[["1.0","0.025","0.05"],["0.65","0.025","0.038"],["1.0","0.035","0.052"],["0.55","0.018","0.028"],"0.1",4,"0.015",7],
};
const view=extra=>({available:true,account:"stock-v4:prod:baseline",regime:"RANGE_ROTATION",positions:1,cutoff:"08:55",
  next_effective_date:"2026-12-07",active:{version:0,parameters:PARAMS,applied_at:null},scheduled:null,history:[],stats:[],
  defaults:PARAMS,bounds:{},...extra});

function open(respond){
  const document={createElement:tag=>new Node(tag),createTextNode:text=>{const n=new Node("#text");n.textContent=text;return n;}};
  const window={};
  const context=vm.createContext({window,document,JSON,String,Number,Object,Array,Set,Promise});
  vm.runInContext(readFileSync(new URL("../web/exit-thresholds.js",import.meta.url),"utf8"),context);
  const calls=[],screen=new Node("div");
  const api=async(path,method="GET",body)=>{calls.push([path,method,body&&JSON.parse(JSON.stringify(body))]);return respond(path,method,body);};
  const done=window.renderExitThresholds({screen,api,apiRoot:"/api/v2/workspace",isCurrent:()=>true});
  return {screen,calls,done,window};
}

test("percent fields convert exactly and edits are marked against the active table",async()=>{
  const {screen,done,window}=open(()=>view());
  await done;
  assert.equal(window.exitThresholdShift("2.5",-2),"0.025");
  assert.equal(window.exitThresholdShift(".038",2),"3.8");
  const inputs=walk(screen,n=>n.tagName==="input"&&n.className.includes("exit-threshold-input"));
  assert.equal(inputs.length,48);
  const floor=byName(screen,"BEAR_DEFENSE.stop.floor");
  assert.equal(floor.parent.dataset.field,"弱势防御");
  assert.equal(floor.value,"2");
  assert.equal(byText(screen,"提交新门限").disabled,true);
  floor.value="1";await floor.fire("input");
  assert.ok(byName(screen,"BEAR_DEFENSE.stop.floor").classList.contains("is-changed"));
  assert.match(screen.textContent,/共修改 1 项/);
  assert.equal(byText(screen,"提交新门限").disabled,false);
  assert.match(screen.textContent,/2026-12-07 09:00 盘前生效/);
});

test("submission needs a preview and a confirmation, then posts the fractions",async()=>{
  let current=view();
  const {screen,calls,done}=open((path,method,body)=>{
    if (path.endsWith("/preview")) return {changed:true,regime:"RANGE_ROTATION",parameters:body.parameters,positions:[
      {etf:"159253.SZ",cost:"1.001",peak:"1.02",price:"1.02",price_at:"2026-12-04T14:56:36+08:00",regime:"RANGE_ROTATION",
       before:{lines:{stop:"0.025",arm:"0.02",target:"0.028",drawdown:"0.015"},stagnant_days:3,max_days:5,stop_loss_price:"0.975975",breakeven_price:null,trailing_price:null},
       after:{lines:{stop:"0.01",arm:"0.02",target:"0.028",drawdown:"0.015"},stagnant_days:3,max_days:5,stop_loss_price:"0.99099",breakeven_price:null,trailing_price:null},
       triggers:["STOP_LOSS_HIT"]}]};
    if (method==="POST" && path.endsWith("/exit-thresholds")) {
      current=view({scheduled:{version:1,status:"SCHEDULED",parameters:body.parameters,effective_date:"2026-12-07",submitted_at:"2026-12-05T20:00:00+08:00",reason:body.reason},
        history:[{version:1,status:"SCHEDULED",effective_date:"2026-12-07",submitted_at:"2026-12-05T20:00:00+08:00",applied_at:null,reason:body.reason}]});
      return {scheduled:current.scheduled};
    }
    if (path.endsWith("/cancel")) { current=view({history:[{version:1,status:"CANCELLED",effective_date:"2026-12-07",submitted_at:"x",applied_at:null,reason:"r"}]}); return {cancelled:{version:1}}; }
    return current;
  });
  await done;
  const floor=byName(screen,"RANGE_ROTATION.stop.floor");
  floor.value="1";await floor.fire("input");
  await byText(screen,"提交新门限").fire("click");
  assert.match(screen.textContent,/请先预览影响/);
  await byText(screen,"预览影响").fire("click");
  assert.deepEqual(calls.at(-1)[2].parameters.RANGE_ROTATION[0],["0.9","0.01","0.045"]);
  assert.match(screen.textContent,/0\.975975 → 0\.99099/);
  assert.match(screen.textContent,/159253\.SZ 按最新价会立即触发卖出/);
  byName(screen,"reason").value="收紧止损";await byName(screen,"reason").fire("input");
  await byText(screen,"提交新门限").fire("click");
  assert.match(screen.textContent,/请勾选确认/);
  byName(screen,"confirm").checked=true;
  await byText(screen,"提交新门限").fire("click");
  const post=calls.find(c=>c[1]==="POST"&&c[0].endsWith("/exit-thresholds"));
  assert.equal(post[2].reason,"收紧止损");
  assert.equal(post[2].parameters.RANGE_ROTATION[0][1],"0.01");
  assert.equal(post[2].parameters.BEAR_DEFENSE[5],2);
  assert.match(screen.textContent,/版本 v1 · 2026-12-07 09:00 生效/);
  await byText(screen,"撤销待生效版本").fire("click");
  assert.deepEqual(calls.find(c=>c[0].endsWith("/cancel"))[2],{version:1});
  assert.match(screen.textContent,/已撤销/);
});

test("server field errors are explained in Chinese",async()=>{
  const {screen,done}=open((path)=>{ if (path.endsWith("/preview")) throw new Error("PARAMETER_OUT_OF_RANGE:BULL_OFFENSE.max_days"); return view(); });
  await done;
  await byText(screen,"预览影响").fire("click");
  assert.match(screen.textContent,/强势进攻 · 持有上限（交易日）：超出允许范围/);
});

const byTestId=(root,id)=>walk(root,n=>n.dataset&&n.dataset.testid===id)[0];
test("ETF 持仓为零时保留数字与单位",async()=>{
  const {screen,done}=open(()=>view({positions:0}));
  await done;
  assert.equal(byTestId(screen,"exit-kpi-positions").children[1].textContent,"0 只");
});
const headColumns=(root,testid)=>{const wrap=byTestId(root,testid);return wrap.children[0].children[0].children[0].children.length;};
const previewRespond=(path,method,body)=>{
  if (path.endsWith("/preview")) return {changed:true,regime:"RANGE_ROTATION",parameters:body.parameters,positions:[
    {etf:"159253.SZ",cost:"1.001",peak:"1.02",price:"1.02",price_at:"2026-12-04T14:56:36+08:00",regime:"RANGE_ROTATION",
     before:{lines:{stop:"0.025",arm:"0.02",target:"0.028",drawdown:"0.015"},stagnant_days:3,max_days:5,stop_loss_price:"0.975975",breakeven_price:null,trailing_price:null},
     after:{lines:{stop:"0.01",arm:"0.02",target:"0.028",drawdown:"0.015"},stagnant_days:3,max_days:5,stop_loss_price:"0.99099",breakeven_price:null,trailing_price:null},
     triggers:["STOP_LOSS_HIT"]}]};
  return view();
};

test("paper header: ≤30-char conclusion, badge, four KPIs; account sinks into caliber; preview and history stay ≤7 columns",async()=>{
  const {screen,done}=open(previewRespond);
  await done;
  const conclusion=byTestId(screen,"exit-conclusion");
  assert.ok(conclusion.textContent.length<=30,conclusion.textContent);
  assert.equal(conclusion.textContent,"门限生效中 · 当前震荡轮动");
  assert.equal(byTestId(screen,"exit-badge").textContent,"生效中");
  const kpis=byTestId(screen,"exit-kpis");
  assert.equal(kpis.children.length,4);
  assert.equal(byTestId(screen,"exit-kpi-regime").children[1].textContent,"震荡轮动");
  assert.equal(byTestId(screen,"exit-kpi-version").children[1].textContent,"v0");
  assert.equal(byTestId(screen,"exit-kpi-positions").children[1].textContent,"1 只");
  assert.equal(byTestId(screen,"exit-kpi-pending").children[1].textContent,"无");
  const caliber=byTestId(screen,"exit-caliber");
  assert.equal(caliber.tagName,"details");
  const chip=walk(caliber,n=>n.className.includes("id-chip")).find(n=>n.children[0].title==="stock-v4:prod:baseline");
  assert.ok(chip);
  assert.equal(chip.children[0].textContent,"stock-v4…line");
  assert.equal(chip.children[1].textContent,"复制");
  assert.ok(!byTestId(screen,"exit-conclusion").textContent.includes("stock-v4"));
  await byText(screen,"预览影响").fire("click");
  assert.equal(headColumns(screen,"exit-preview-table"),7);
  assert.ok(byTestId(screen,"exit-preview-hot").className.includes("alert-banner"));
  assert.equal(headColumns(screen,"exit-history-table"),5);
});

test("a scheduled version turns the header pending and shows in the KPI strip",async()=>{
  const {screen,done}=open(()=>view({scheduled:{version:1,status:"SCHEDULED",parameters:PARAMS,effective_date:"2026-12-07",submitted_at:"2026-12-05T20:00:00+08:00",reason:"收紧止损"}}));
  await done;
  const conclusion=byTestId(screen,"exit-conclusion");
  assert.ok(conclusion.textContent.length<=30,conclusion.textContent);
  assert.equal(conclusion.textContent,"v1 待生效 · 2026-12-07 09:00 切换");
  assert.ok(byTestId(screen,"exit-badge").className.includes("badge-pending"));
  const pending=byTestId(screen,"exit-kpi-pending");
  assert.equal(pending.children[1].textContent,"v1");
  assert.ok(pending.children[1].className.includes("pending"));
});
test("个股门限常驻提交区、预览失效、确认保存与回读", async()=>{
  const window={}, screen=new Node("div"), calls=[];
  vm.runInNewContext(readFileSync(new URL("../web/stock-exit-thresholds.js",import.meta.url),"utf8"),
    {window,document:{createElement:tag=>new Node(tag)}});
  const template={};
  for(const b of ["MAINBOARD","CHINEXT","STAR"]){
    template[b]={};
    for(const r of Object.keys(PARAMS))
      template[b][r]={sl:"0.04",gain1:"0.025",trail1:"0.02",gain2:"0.05",trail2:"0.015",limit_up_break:"0.015"};
  }
  let pending=null;
  const api=async(path,method,body)=>{
    calls.push([path,method,structuredClone(body)]);
    if(method==="POST" && path==="/api/stock-exit-thresholds"){
      pending={version:1,parameters:body.parameters,effective_date:"2026-12-28"};
      return {version:1};
    }
    return method?{changes:[],preview_id:"p",effective_date:"2026-12-28"}:{template,history:[],pending};
  };
  await window.renderStockExitThresholds({screen,api,apiRoot:"/api",isCurrent:()=>true});
  assert.match(screen.textContent,/当前 模拟模板 V1\s+待生效 无/);
  assert.equal(walk(screen,n=>n.className.includes("exit-threshold-input")).length,54);
  const submit=byText(screen,"提交新门限"), check=byName(screen,"confirm");
  assert.ok(submit.disabled && check.disabled);
  const field=byName(screen,"MAINBOARD.BULL_OFFENSE.sl");
  assert.equal(field.parent.dataset.field,"硬止损");
  field.value="4.25";
  await field.fire("input");
  await byText(screen,"预览影响").fire("click");
  assert.equal(calls[1][0],"/api/stock-exit-thresholds/preview");
  assert.equal(calls[1][2].parameters.MAINBOARD.BULL_OFFENSE.sl,"0.042500");
  assert.equal(submit.disabled,false);
  await submit.fire("click");
  assert.match(screen.textContent,/请填写修改原因/);
  byName(screen,"reason").value="测试保存";
  await submit.fire("click");
  assert.match(screen.textContent,/请勾选确认/);
  check.checked=true;
  await field.fire("input");
  assert.ok(submit.disabled && !check.checked);
  assert.equal(calls.length,2);
  await byText(screen,"预览影响").fire("click");
  check.checked=true;
  await submit.fire("click");
  assert.equal(calls[3][2].preview_id,"p");
  assert.equal(calls[3][2].reason,"测试保存");
  assert.equal(calls.length,5);
  assert.match(screen.textContent,/已保存 v1/);
  assert.match(screen.textContent,/待生效 v1/);
  assert.equal(byName(screen,"MAINBOARD.BULL_OFFENSE.sl").value,"4.25");
});
