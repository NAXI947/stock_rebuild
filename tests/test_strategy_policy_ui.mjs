import {test} from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
const window={};
class Node {
  children=[]; listeners={}; value=""; isConnected=true;
  constructor(tag){ this.tag=tag; }
  append(...kids){this.children.push(...kids);}
  prepend(...kids){this.children.unshift(...kids);}
  replaceChildren(...kids){this.children=kids;}
  setAttribute(){}
  addEventListener(k,fn){this.listeners[k]=fn;}
  click(){return this.listeners.click();}
  all(){return [this,...this.children.flatMap(k=>k.all())];}
}
vm.runInNewContext(readFileSync("web/strategy-policy.js","utf8"),{window,document:{createElement:t=>new Node(t)},setTimeout,clearTimeout});
const {sum,csv,dimensions,center}=window.StrategyPolicy;
const events=[{trade_date:"2026-12-25",rule_id:"A",etf:"X",global_primary:true,dedup_primary:true,
  rule_impact_cny:"100.12",verdict:"AVOIDED_RISK"},{rule_id:"B",etf:"=1+2",global_primary:false,dedup_primary:true,
  rule_impact_cny:"-15.08",verdict:"MISSED_PROFIT"}];
test("rule and global views stay distinct after filtering and CSV export",()=>{
  assert.equal(sum(events).net,"100.12");
  assert.equal(sum(events,true).net,"85.04");
  assert.equal(sum(events.slice(1)).net,"0.00");
  assert.ok(csv(events).includes("global_cny"));
  const sample={...events[0],verdict:"PENDING",rule_impact_cny:null,pending_note:"缺少报价",pending_reason:"QUOTE_MISSING"};
  assert.ok(csv([sample]).includes("QUOTE_MISSING"));
  const view=dimensions({events:[sample],algorithm:"test",by_period:{DAY:[]},calendar:["2026-12-25"]},()=>{});
  view.all().find(n=>n.textContent==="缺少报价 1").click();
  assert.ok(view.all().some(n=>n.textContent==="缺少报价"));
  assert.ok(csv(events).includes("'=1+2"));
  const panel=dimensions({events,algorithm:"test",by_period:{DAY:[]},calendar:["2026-12-25"]},()=>{});
  assert.ok(panel.all().some(n=>n.textContent?.includes("100.12")));
});
test("policy form loads on demand and editing invalidates preview",async()=>{
  const p={caps:{RANGE_ROTATION:{slots:3,single:"0.25",total:"0.7"}},band:{enabled:true,lower:"0.25",upper:"0.35"},
    chase_guard:{max_day_gain:{RANGE_ROTATION:null},max_day_high_gain:{RANGE_ROTATION:"0.02"}},
    weak:{late_repair_slots:[]},range_ma20:true,red_overlay:true};
  const calls=[];
  const api=async path=>{
    calls.push(path);
    return path.endsWith("preview")?{changed:["caps"],existing_positions:[],preview_id:"v"}:
      {current:p,defaults:p,editable:true,history:[],version:0};
  };
  const form=center(api,"/policy",{});
  const find=text=>form.all().find(n=>n.textContent===text);
  assert.equal(calls.length,0);
  form.open=true;form.listeners.toggle();await new Promise(resolve=>setImmediate(resolve));
  await find("预览变更").click();
  assert.ok(find("确认预约"));
  const first=form.all().find(n=>n.type==="number");
  first.value="4";first.listeners.input();
  assert.equal(find("确认预约"),undefined);
  assert.deepEqual(calls,["/policy","/policy/preview"]);
});

test("local decision pricing excludes overlaps, unknowns, and equality at the cap",()=>{
  const r={mechanism:"ENTRY_BLOCK",rule_id:"CHASE_DAY_GAIN",global_primary:true,
    execution_regime:"RANGE_ROTATION",day_gain:"0.025",rule_impact_cny:"-14.32"};
  const p={chase_guard:{max_day_gain:{RANGE_ROTATION:"0.025"}}};
  const run=()=>window.StrategyPolicy.localImpact([r,{...r,day_gain:null},{...r,global_primary:false}],p);
  assert.equal(run().priced,0);
  p.chase_guard.max_day_gain.RANGE_ROTATION="0.030";
  assert.equal(run().delta,"14.32");
  assert.equal(run().unknown.CHASE_DAY_GAIN,1);
  assert.equal(run().releases.CHASE_DAY_GAIN,1);
});
