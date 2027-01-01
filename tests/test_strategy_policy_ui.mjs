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

test("focused history/default loading changes only the selected rule",async()=>{
  const p={caps:{RANGE_ROTATION:{slots:3,single:"0.25",total:"0.7"}},band:{enabled:true,lower:"0.25",upper:"0.35"},
    chase_guard:{max_day_gain:{RANGE_ROTATION:null},max_day_high_gain:{RANGE_ROTATION:"0.02"}},
    weak:{late_repair_slots:[]},range_ma20:true,red_overlay:true,cooldown:"STRICT_SAME_DAY"};
  const defaults=structuredClone(p);defaults.red_overlay=false;defaults.cooldown="DISABLED";defaults.caps.RANGE_ROTATION.slots=5;
  let submitted;
  const api=async(path,method,body)=>{if(path.endsWith("preview")){submitted=body.policy;return {changed:[],existing_positions:[]};}
    return {current:p,defaults,editable:true,history:[],version:7};};
  const form=center(api,"/policy",{},null,{group:"red_overlay"});
  form.open=true;form.listeners.toggle();await new Promise(r=>setImmediate(r));
  await form.all().find(n=>n.textContent==="载入默认值").click();
  await form.all().find(n=>n.textContent==="预览变更").click();
  assert.equal(submitted.red_overlay,false);
  assert.equal(submitted.cooldown,"STRICT_SAME_DAY");
  assert.equal(submitted.caps.RANGE_ROTATION.slots,3);
  const editor=form.all().find(n=>n.className==="policy-fields");
  assert.deepEqual(editor.children.filter(n=>!n.hidden).map(n=>n.textContent),["红灯叠加卖出"]);
  const pending=structuredClone(p);
  pending.chase_guard.max_day_high_gain.RANGE_ROTATION="0.023";
  const high=center(async()=>({current:p,defaults,editable:true,history:[],version:7,scheduled:{version:8,policy:pending}}),
    "/policy",{},null,{group:"chase_guard.max_day_high_gain"});
  high.open=true;high.listeners.toggle();await new Promise(r=>setImmediate(r));
  assert.ok(high.all().some(n=>n.tag==="td"&&n.textContent==="2%"));
  const limits=high.all().filter(n=>n.className==="policy-limit");
  assert.equal(limits.length,1);
  assert.equal(limits[0].children[1].value,"2.3");
});
const events=[{trade_date:"2026-12-25",rule_id:"A",etf:"X",global_primary:true,dedup_primary:true,
  rule_impact_cny:"100.12",verdict:"AVOIDED_RISK"},{rule_id:"B",etf:"=1+2",global_primary:false,dedup_primary:true,
  rule_impact_cny:"-15.08",verdict:"MISSED_PROFIT"}];
test("rule and global views stay distinct after filtering and CSV export",()=>{
  assert.equal(sum(events).net,"100.12");
  assert.equal(sum(events,true).net,"85.04");
  assert.equal(sum(events,true).avoided,"100.12");
  assert.equal(sum(events,true).missed,"-15.08");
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

test("policy config moved to management, static assessment is lazy, gain gates are explicit",async()=>{
  const app=readFileSync("web/app.js","utf8");
  assert.ok(!app.includes('center(api,apiRoot+"/strategy-policy",data.range'));
  const html=readFileSync("web/index.html","utf8");
  for(const page of ["stock-policy","strategy-policy"])assert.ok(html.split('id="admin-navigation"')[1].includes('data-page="'+page+'"'));
  const p={caps:{RANGE_ROTATION:{slots:3,single:"0.25",total:"0.7"}},band:{enabled:true,lower:"0.25",upper:"0.35"},
    chase_guard:{max_day_gain:{RANGE_ROTATION:null},max_day_high_gain:{RANGE_ROTATION:"0.02"}},
    weak:{late_repair_slots:[]},range_ma20:true,red_overlay:true};
  const calls=[];
  let draft;
  const api=async (path,method,data)=>{
    calls.push(path);
    if(path.includes("restriction-impacts"))return {events:[]};
    if(path.endsWith("preview")){draft=data.policy;return {changed:[],existing_positions:[]};}
    return {current:p,defaults:p,editable:true,history:[],version:0};
  };
  const form=center(api,"/strategy-policy",{});
  form.open=true;form.listeners.toggle();await new Promise(resolve=>setImmediate(resolve));
  const find=text=>form.all().find(n=>n.textContent===text);
  assert.deepEqual(calls,["/strategy-policy"]);
  const gate=form.all().find(n=>n.className==="policy-limit");
  assert.equal(gate.children[1].disabled,true);
  gate.children[0].checked=true;gate.children[0].listeners.change();
  assert.equal(gate.children[1].disabled,false);
  await find("预览变更").click();
  assert.equal(draft.chase_guard.max_day_gain.RANGE_ROTATION,"0.02");
  await find("局部评估").click();
  assert.deepEqual(calls,["/strategy-policy","/strategy-policy/preview","/restriction-impacts"]);
});

test("exposure freezes experiment and P1/P2, drain acknowledgement distinguishes holdings",async()=>{
  const lane=current=>({version:1,ready:true,lane_state:"ACTIVE",current,history:[]});
  const modules={stock_penetration:lane({enabled:true,sampling:true,fixed:true,exit_replay:true}),
    stock_dual:lane({mode:"drain",experiment:"baseline"})};
  const view=window.StrategyPolicy.modules(async()=>({modules,threshold_version:4,
    book:{positions:1,orders:0,frozen_version:3,tracks:{}}}),"/api","stock",()=>{});
  await new Promise(resolve=>setImmediate(resolve));
  const boxes=view.all().filter(n=>n.type==="checkbox");
  assert.ok(boxes[0].disabled&&boxes[1].disabled);
  assert.ok(view.all().some(n=>n.value==="baseline"&&n.disabled));
  assert.ok(view.all().some(n=>n.textContent?.includes("已停新买，正在清退")));
});

test("research ratios render without floating point tails and receipts use Shanghai time",async()=>{
  const lane=current=>({version:1,ready:true,lane_state:"ACTIVE",current,history:[]});
  const modules={stock_penetration:lane({enabled:true,sampling:true,fixed:true,exit_replay:true}),
    stock_dual:lane({mode:"observe",experiment:"baseline"})};
  modules.stock_dual.receipt={outcome:"APPLIED",acked_at:"2026-12-29T01:03:04+00:00"};
  const research={strategy_version:"v1.4",top_n:15,adv5_min_cny:"200000000",mainboard_chase_gain:"0.07",
    growth_chase_gain:"0.13",roundtrip_bps:{STOCK:"15",ETF:"4"}};
  const view=window.StrategyPolicy.modules(async()=>({modules,research,threshold_version:0,
    book:{positions:0,orders:0,tracks:{}}}),"/api","stock",()=>{});
  await new Promise(resolve=>setImmediate(resolve));
  const values=view.all().filter(n=>n.tag==="dd").map(n=>n.textContent);
  assert.deepEqual(values,["Top 15","2 亿元","7%","13%","15 bps","4 bps"]);
  assert.ok(view.all().some(n=>n.textContent?.includes("09:03:04")));
});
test("focused changes preserve scheduled sibling fields and other rules",()=>{
  const current={priority_guard:{enabled:true,morning_enabled:true,morning_fill_after:"09:40"},cooldown:"A"};
  const scheduled={policy:{priority_guard:{...current.priority_guard,enabled:false},cooldown:"B"}};
  const info={current,scheduled,defaults:current};
  const draft=window.StrategyPolicy.policyDraft(info,{priority_guard:{...current.priority_guard,morning_fill_after:"09:50"}},
    {group:"priority_guard",fields:["morning_enabled","morning_fill_after"]});
  assert.equal(draft.priority_guard.morning_fill_after,"09:50");
  assert.equal(draft.priority_guard.enabled,false);
  assert.equal(draft.cooldown,"B");
  assert.equal(scheduled.policy.priority_guard.morning_fill_after,"09:40");
  assert.equal(window.StrategyPolicy.policyDraft(info,current,{group:"staged_entry"}),null);
});
test("a newly scheduled policy invalidates the focused preview",async()=>{
  const p={caps:{},band:{},weak:{late_repair_slots:[]},red_overlay:true};
  const api=async path=>path.endsWith("preview")?{replacing:8,current_version:7,changed:["red_overlay"],existing_positions:[]}:
    {current:p,defaults:p,editable:true,history:[],version:7};
  const form=center(api,"/policy",{},null,{group:"red_overlay"});
  form.open=true;form.listeners.toggle();await new Promise(r=>setImmediate(r));
  await form.all().find(n=>n.textContent==="预览变更").click();
  assert.ok(form.all().some(n=>n.textContent==="重新读取策略"));
  assert.ok(!form.all().some(n=>n.textContent==="确认预约"));
});

test("entry_guard renders rounded cap preview and three-column caliber labels stay separate",async()=>{
  const eg={anchor_cap:{mode:"SHADOW",max_anchor_gap_morning:"0.004",max_anchor_gap_intraday:"0.004",tick_size:"0.001",paths:["REPORT_ENTRY"]},
    wait_recovery:{mode:"SHADOW",wait_seconds:90,recheck_samples:2},high_vwap:{mode:"SHADOW",high_vwap_gap:"0.005"},
    pulse_support:{mode:"SHADOW",windows_seconds:[30,60,180]}};
  const p={caps:{},band:{},weak:{late_repair_slots:[]},priority_guard:{enabled:true,hard_block_reasons:[],strict_block_regimes:[],strict_block_slots:[],morning_enabled:true,morning_fill_after:"09:41:15"},
    staged_entry:{enabled:false,regimes:[],tranche_ratios:["0.5","0.5"]},stop_recovery:{t0_close_unlock:true,close_unlock_require_vwap:true,close_unlock_buffer:"0",overnight_review_mode:"V226",overnight_review_deadline:"09:45:00",overnight_cancel_buffer:"0",overnight_floor_cost_ratio:"0.98",overnight_floor_stop_buffer:"0"},
    entry_guard:eg,red_overlay:true};
  const api=async path=>path.endsWith("preview")?{changed:["entry_guard"],existing_positions:[],preview_id:"pv",
    entry_guard_preview:[{etf:"515980.SH",anchor_price:"0.744",tick_size:"0.001",morning_cap:"0.746",morning_effective_gap:"0.002688",intraday_cap:"0.746",intraday_effective_gap:"0.002688"}]}:
    {current:p,defaults:p,editable:true,history:[],version:9};
  const form=center(api,"/policy",{},null,{group:"entry_guard",fields:["anchor_cap","wait_recovery"]});
  form.open=true;form.listeners.toggle();await new Promise(r=>setImmediate(r));
  await form.all().find(n=>n.textContent==="预览变更").click();
  assert.ok(form.all().some(n=>n.textContent==="0.746 (0.269%)"));
  const panel=dimensions({events:[{...events[0],opportunity_id:"opp-1",benchmark_caliber:"LIVE_ACTUAL_BENCHMARK",live_actual_impact_cny:"12.34"}],
    algorithm:"test",by_period:{DAY:[]},calendar:["2026-12-31"],
    three_columns:{mutually_exclusive_do_not_sum:true,live_pnl:{label:"实盘盈亏",caliber:"LIVE_ACTUAL",value_cny:"88.00"},
      feature_net_contribution:{label:"功能组合净贡献",caliber:"PORTFOLIO_DELTA",value_cny:"50.00"},
      single_rule_summary:{shadow_live_actual:{net_cny:"12.34"},sim_standard:{net_cny:"10.00"},enforce_counterfactual:{net_cny:"-5.00"}}}},()=>{});
  assert.ok(panel.all().some(n=>n.textContent?.includes("严禁跨口径相加")));
  assert.ok(panel.all().some(n=>n.textContent?.includes("实盘真单基准")));
  assert.ok(panel.all().some(n=>n.textContent?.includes("反事实回算")));
  assert.ok(csv([{...events[0],opportunity_id:"opp-1",benchmark_caliber:"LIVE_ACTUAL_BENCHMARK",live_actual_impact_cny:"12.34"}]).includes("benchmark_caliber"));
});
