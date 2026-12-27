import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import {test, afterEach} from "node:test";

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
  prepend(...nodes){const existing=this.children;this.children=[];this.append(...nodes,...existing);}
  appendElement(tag){const node=this.ownerDocument.createElement(tag);this.append(node);return node;}
  createTHead(){return this.appendElement("thead");}
  createTBody(){return this.appendElement("tbody");}
  insertRow(){return this.appendElement("tr");}
  insertCell(){return this.appendElement("td");}
  get tBodies(){return this.children.filter(n=>n.tagName==="tbody");}
  get rows(){return this.children.filter(n=>n.tagName==="tr");}
  get cells(){return this.children.filter(n=>n.tagName==="td"||n.tagName==="th");}
  replaceChildren(...nodes){for(const child of this.children)child.parent=null;this.children=[];this._text="";this.append(...nodes);}
  set textContent(value){this.replaceChildren();this._text=String(value);}
  get textContent(){return this._text+this.children.map(child=>child.textContent).join("");}
  get isConnected(){return this===this.ownerDocument.body||Boolean(this.parent?.isConnected);}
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
  closest(){return null;}
  focus(){this.ownerDocument.activeElement=this;}
  scrollIntoView(){}
  showModal(){this.open=true;}
  close(){this.open=false;}
  async dispatch(name,extra={}){await Promise.all((this.events[name]||[]).map(fn=>fn({preventDefault(){},target:this,...extra})));}
}

function walk(root,predicate){return [...(predicate(root)?[root]:[]),...root.children.flatMap(c=>walk(c,predicate))];}
const css=(root,name)=>walk(root,n=>n.className.split(/\s+/).includes(name));
const button=(root,label)=>walk(root,n=>n.tagName==="button"&&n.textContent===label)[0];
const buttons=(root,label)=>walk(root,n=>n.tagName==="button"&&n.textContent===label);
const named=(root,name)=>walk(root,n=>n.name===name)[0];

const harnessContexts=[];
// Trades page schedules its own refresh; stop it so each test file can exit.
afterEach(()=>{for(const context of harnessContexts.splice(0)) vm.runInContext("stopPoll()",context);});

function createHarness(responder,overrides={}){
  const nodes=new Map(), calls=[];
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
    async fetch(url,options){
      calls.push({url,method:options?.method||"GET",body:options?.body?JSON.parse(options.body):null});
      return {ok:true,json:async()=>responder(url,options)};
    },
    ...overrides,
  });
  harnessContexts.push(context);
  vm.runInContext(readFileSync(new URL("../web/stock-penetration.js",import.meta.url),"utf8"),context);
  vm.runInContext(readFileSync(new URL("../web/app.js",import.meta.url),"utf8"),context);
  vm.runInContext('state.token="tok";',context);
  return {context,document,calls,screen:document.getElementById("screen")};
}

function sampleOverview(){
  const exitRow={stop_loss:["1.0","0.01","0.03"],trail_start:["0.5","0.02","0.04"],trail_drawdown:["0.4","0.01","0.02"],target_reduce:["0.8","0.03","0.06"],stagnant_days:2,stagnant_return:"0.01",max_days:5};
  const rule={version:"hermes_signal_cycle_v2_2",reduce_ratio:"0.50",regime_mode:"DUAL",time_exit_enabled:true,
    weak_exit_trade_days:2,breakeven_arm_return:"0.03",breakeven_buffer:"1.002",
    regime_bull_volume_ratio:"1.10",regime_bear_volume_ratio:"0.90",
    exit_table:{BEAR_DEFENSE:exitRow,RANGE_ROTATION:exitRow,BULL_OFFENSE:exitRow},
    allocation:{BULL_OFFENSE:{positions:4,invested_ratio:"0.80"},RANGE_ROTATION:{positions:3,invested_ratio:"0.60"},BEAR_DEFENSE:{positions:2,invested_ratio:"0.40"}}};
  return {
    environment:"production",
    slots:["09:35","10:35","13:05","14:05","14:30"],
    reports:[],
    round_sectors:[{id:"kaipanla:801001",name:"半导体"}],
    rotation:{"kaipanla:801001":{name:"半导体",phase:"STRENGTHEN",streak:2}},
    rotation_window:[],
    new_cycle_rule:rule,
    v22_account:{
      version:"hermes_signal_cycle_v2_2",
      capital:"50000.00",cash:"40000.00",used:"10000.00",reserved:"0.00",
      regime:"RANGE_ROTATION",positions_count:1,pending_orders_count:0,closed_cycles_count:1,
      failures:1,paused:false,alerts:["单只预算低于一手已忽略"],last_event_at:"2026-12-06T14:35:00+08:00",
      total_realized:"350.00",total_fees:"12.50",market_value:"10420.00",unrealized:"420.00",
      equity:"50420.00",total_profit:"770.00",total_return_pct:"1.5400",invested_ratio_pct:"20.00",
      pnl_curve:[
        {day:"2026-12-04",day_pnl:"0.00",cumulative_pnl:"0.00",equity:"50000.00",return_pct:"0.0000",closed_count:0,baseline:true},
        {day:"2026-12-05",day_pnl:"350.00",cumulative_pnl:"350.00",equity:"50350.00",return_pct:"0.7000",closed_count:1,current:false},
        {day:"2026-12-06",day_pnl:"420.00",cumulative_pnl:"770.00",equity:"50420.00",return_pct:"1.5400",closed_count:0,current:true},
      ],
      allocation:rule.allocation,
      exit_table:rule.exit_table,
    },
    evaluation:{entered:2,closed:1,open_or_pending:1,cancelled_before_entry:1,basis:"NET",
      NET:{closed:1,wins:1,win_pct:"100.0000"},profit_statistics:{NET:{average_profit:"350.00",average_loss:null,payoff_ratio:null}}},
    evaluation_recent:null,
    cycles:[
      {
        id:"v22:515880.SH:2026-12-05",etf:"515880.SH",display_name:"通信ETF",primary_sector:"kaipanla:801001",
        status:"OPEN",opened_at:"2026-12-05T10:35:00+08:00",elapsed_trade_days:1,valuation_price_at:"2026-12-06T14:35:00+08:00",
        rule,valuation:{basis:"NET",cost_basis:"10000.00",price_cny:"1.042",shares:10000,market_value:"10420.00",unrealized:"420.00",realized:"0.00",return_pct:"4.2000"},
        exit_view:{regime:"RANGE_ROTATION",stop_loss_price:"0.970",arm_ratio:"0.025",drawdown_ratio:"0.015",target_ratio:"0.060",trailing_price:"1.028",weak_days:["2026-12-06"],max_days:5},
        orders:[{id:"o1",action:"BUY",status:"FILLED",trigger_reason:"REPORT_ENTRY",requested_at:"2026-12-05T10:35:00+08:00",budget:"10000.00"}],
        book:{fills:[{action:"BUY",order_id:"o1",filled_at:"2026-12-05T10:35:05+08:00",data_at:"2026-12-05T10:35:00+08:00",raw_price:"1.000",price:"1.000",quantity:10000,amount:"10000.00",fee:"5.00"}],
          lots:[{bought_on:"2026-12-05",sellable_from:"2026-12-06",remaining:10000}]},
      },
      {
        id:"v22:512480.SH:2026-12-04",etf:"512480.SH",display_name:"半导体ETF",primary_sector:"kaipanla:801001",
        status:"CLOSED",opened_at:"2026-12-04T09:35:00+08:00",closed_at:"2026-12-05T14:05:00+08:00",elapsed_trade_days:1,
        rule,valuation:{basis:"NET",shares:0,unrealized:"0.00",realized:"350.00",return_pct:"3.5000"},
        exit_view:{regime:"RANGE_ROTATION",stop_loss_price:"0.960",max_days:5},
        orders:[{id:"o2",action:"BUY",status:"FILLED",trigger_reason:"REPORT_ENTRY",requested_at:"2026-12-04T09:35:00+08:00"}],
        book:{fills:[{action:"BUY",order_id:"o2",filled_at:"2026-12-04T09:35:05+08:00",price:"1.000",quantity:10000,amount:"10000.00",fee:"2.50"}],lots:[]},
      },
      {
        id:"v22:pending:o3",etf:"159805.SZ",display_name:"传媒ETF",primary_sector:"kaipanla:801001",
        status:"CANCELLED",opened_at:"2026-12-05T13:05:00+08:00",pending_reason:"SKIP_LIMIT_UP",
        rule,valuation:{basis:"NET",shares:0,unrealized:null,realized:"0.00",return_pct:null},
        exit_view:{},orders:[{id:"o3",action:"BUY",status:"CANCELLED",trigger_reason:"REPORT_ENTRY",close_reason:"SKIP_LIMIT_UP",requested_at:"2026-12-05T13:05:00+08:00"}],
        book:{fills:[],lots:[]},
      },
    ],
    market:{observed_at:"2026-12-06T14:35:00+08:00",quality:{etf_quote_count:50}},
  };
}

test("index.html and overview remove the retired backtest workbench and simulation cabin",async()=>{
  const html=readFileSync(new URL("../web/index.html",import.meta.url),"utf8");
  assert.ok(!html.includes('data-page="backtest"'));
  assert.ok(!html.includes("回测工作台"));
  const ov={...sampleOverview(),qmt_summary:{sync_state:"MARKET_CLOSED",snapshot_at:"2026-12-24T15:00:00+08:00",
    account_alias:"hermes-auto",account_tail:"9072",strategy_asset_base:"75463.26",strategy_market_value:"8442.84",
    strategy_position_ratio_pct:"11.19",cash_available:"67020.42",cash_ratio_pct:"88.81",
    qmt_float_profit_cny:"20.00",ledger_realized_pnl_cny:"0.00",total_fees_cny:"5.00",
    strategy_positions_count:1,non_strategy_positions_count:0,top_positions:[]}};
  const {screen,context}=createHarness(url=>url.endsWith("/overview")?ov:{});
  await context.navigate("overview");
  assert.ok(!screen.textContent.includes("自动持仓与待执行"));
  assert.ok(!screen.textContent.includes("交易链 · 研判到成交"));
  assert.ok(screen.textContent.includes("实盘策略持仓"));
  assert.ok(screen.textContent.includes("实盘账户与持仓摘要"));
});

test("trades page follows the four-layer paper layout: conclusion + 4 KPIs, 7-column tables, folded run info",async()=>{
  const ov=sampleOverview();
  const tradesResp={
    fee_rules:{etf_commission_rate:"0.00025",etf_min_fee_cny:"0",transfer_fee_rate:"0",stamp_duty_sell_rate:"0",updated_at:null},
    summary:{open_cost_cny:"10000.00",realized_pnl_cny:"120.50",total_fees_cny:"6.50",unconfirmed_fee_count:1,incomplete_count:1},
    closed_summary:[{etf:"512480.SH",name:"半导体ETF",buy_quantity:5000,buy_amount_cny:"5000.00",sell_quantity:5000,sell_amount_cny:"5123.00",total_fees_cny:"2.50",realized_pnl_cny:"120.50"}],
    positions:[],
    fills:[
      {request_id:"qmt-1",etf:"515880.SH",side:"BUY",executed_at:"2026-12-06T10:00:00+08:00",price_cny:"1.000",quantity:5000,amount_cny:"5000.00",fees_cny:"1.25",source:"QMT_SYNC",fee_source:"ESTIMATED"},
      {request_id:"qmt-2",etf:"159805.SZ",side:"SELL",executed_at:"2026-12-06T11:00:00+08:00",price_cny:"1.050",quantity:1000,amount_cny:"1050.00",fees_cny:"2.75",source:"MANUAL",fee_source:"MANUAL_CONFIRMED"},
    ],
  };
  const qmtResp={
    sync_state:"LIVE_ONLINE",age_seconds:5.2,
    snapshot:{account_alias:"hermes-auto",account_tail:"9072",snapshot_at:"2026-12-06T14:35:00+08:00",cash_frozen:"0"},
    portfolio_summary:{
      total_asset:"52000.00",strategy_asset_base:"50000.00",strategy_market_value:"10420.00",
      strategy_position_ratio_pct:"20.84",cash_available:"39580.00",cash_ratio_pct:"79.16",
      non_strategy_market_value:"2000.00",non_strategy_float_profit_cny:"-35.00",
      qmt_float_profit_cny:"420.00",ledger_realized_pnl_cny:"120.50",total_pnl_cny:"540.50",
      total_fees_cny:"6.50",target_diff_count:1,ledger_diff_count:0,unconfirmed_fee_count:1,
      closed_performance:{
        basis:"NET",open_cycles:1,incomplete_count:1,
        all:{closed:4,wins:3,losses:1,flat:0,win_pct:"75.00",average_profit_cny:"100.00",average_loss_cny:"50.00",payoff_ratio:"2.00",realized_pnl_cny:"250.00"},
        recent_20d:{closed:2,wins:1,losses:1,flat:0,win_pct:"50.00",average_profit_cny:"80.00",average_loss_cny:"40.00",payoff_ratio:"2.00",realized_pnl_cny:"40.00"},
      },
    },
    reconciliation:[
      {etf:"515880.SH",name:"通信ETF",target_shares:10000,qmt_shares:5000,qmt_sellable:5000,target_minus_qmt:5000,
        qmt_current_price:"1.042",qmt_unit_cost:"1.000",qmt_market_value:"5210.00",weight_pct:"10.42",
        qmt_float_profit:"210.00",qmt_return_pct:"4.20",ledger_shares:5000,ledger_basis_cny:"5001.25",ledger_realized_pnl_cny:"0",qmt_minus_ledger:0,status:"TARGET_DIFF"},
      {etf:"159207.SZ",sim_shares:9400,follow_ratio:"1.5284058",target_shares:14300,qmt_shares:14300,
        qmt_sellable:14300,target_minus_qmt:0,ledger_shares:14300,status:"MATCHED"},
      {etf:"512480.SH",sim_shares:500,follow_ratio:null,target_shares:null,qmt_shares:100,
        target_minus_qmt:null,status:"TARGET_UNKNOWN"},
      {etf:"159805.SZ",name:"传媒ETF",target_shares:0,qmt_shares:0,qmt_sellable:0,target_minus_qmt:0,
        qmt_current_price:null,qmt_unit_cost:null,qmt_market_value:"0",weight_pct:"0",
        qmt_float_profit:null,qmt_return_pct:null,ledger_issue:"MISSING_PRIOR_BUY",ledger_issue_detail:"卖出 1000 份缺历史买入",
        suggested_backfill:{etf:"159805.SZ",side:"BUY",quantity:1000,suggested_before:"2026-12-06T11:00:00+08:00"},status:"LEDGER_DIFF"},
    ],
    non_strategy_positions:[{symbol:"000833.SZ",name:"测试股",total_shares:100,sellable_shares:100,market_value:"2000.00",total_asset_weight_pct:"3.85",unit_cost:"20.35",float_profit:"-35.00"}],
    closed_summary:tradesResp.closed_summary,
  };
  const {screen,context,calls}=createHarness(url=>{
    if(url.endsWith("/trades")) return tradesResp;
    if(url.endsWith("/qmt-sync")) return qmtResp;
    if(url.endsWith("/overview")) return ov;
    if(url.endsWith("/trades/fee-adjust")) return {record:{}};
    return {};
  });
  await context.navigate("trades");

  // Must NOT request /left-right anymore
  assert.ok(!calls.some(c=>c.url.endsWith("/left-right")));
  assert.ok(!screen.textContent.includes("LEFT/RIGHT 盘后参考"));

  // 第一层：页头一行结论（≤30 字）+ 短徽标 + 4 KPI；运维状态条已下沉到折叠。
  const tid=id=>screen.querySelector('[data-testid="'+id+'"]');
  assert.equal(css(screen,"status-strip").length,0);
  const concl=tid("trades-conclusion");
  assert.ok(concl.className.includes("page-conclusion"));
  assert.ok(concl.children[0].textContent.length<=30);
  assert.ok(concl.children[0].textContent.includes("实盘总盈亏 +540.50 元"));
  assert.equal(tid("trades-badge").textContent,"在线");
  assert.equal(css(tid("trades-kpis"),"kpi-card").length,4);
  for (const id of ["trades-kpi-base","trades-kpi-position","trades-kpi-pnl","trades-kpi-closed"]) assert.ok(tid(id),id);
  // 费用并入盈亏卡副行，金额保持中性墨色（不着涨跌色）。
  const pnlCard=tid("trades-kpi-pnl");
  assert.ok(pnlCard.textContent.includes("累计费用 6.50 元"));
  assert.ok(pnlCard.textContent.includes("待核销 1 笔"));
  const feeLine=css(pnlCard,"kpi-fee-line")[0];
  assert.ok(!feeLine.children[0].className.includes("up")&&!feeLine.children[0].className.includes("down"));
  // 告警条：数量 + 一键过滤。
  const alerts=tid("trades-alerts");
  assert.ok(alerts.className.includes("alert-banner"));
  assert.ok(alerts.textContent.includes("3 项待处理"));
  assert.ok(alerts.textContent.includes("目标偏差 1"));
  assert.ok(alerts.textContent.includes("待核销费用 1"));
  assert.ok(button(alerts,"仅看偏差 (2)"));
  assert.ok(button(alerts,"仅看待核销 (1)"));
  // 闭合胜率与盈亏比 KPI + 周期切换；方法学长段移入「口径与技术字段」折叠。
  assert.ok(screen.textContent.includes("闭合胜率与盈亏比"));
  assert.ok(screen.textContent.includes("75.00%"));
  assert.ok(screen.textContent.includes("盈利 3 / 4 闭合周期 · 盈亏比 2.00"));
  assert.ok(tid("trades-caliber").textContent.includes("【闭合胜率与盈亏比】按实盘账本 FIFO 完整闭合周期"));
  await button(screen,"近20日").dispatch("click");
  assert.ok(screen.textContent.includes("50.00%"));
  assert.ok(screen.textContent.includes("+540.50"));
  // 对账表压到 7 列；策略基础线列并入指标详情弹层。
  const reconTable=css(screen,"recon-table")[0];
  assert.equal(reconTable.querySelector("thead").rows[0].cells.length,7);
  assert.ok(!screen.textContent.includes("策略基础线（元）"));
  assert.ok(screen.textContent.includes("差 +5000 份"));
  assert.ok(screen.textContent.includes("实盘 14300 / 跟单目标 14300"));
  assert.ok(screen.textContent.includes("跟单系数 1.5284"));
  assert.ok(!screen.textContent.includes("模拟持仓"));
  assert.ok(screen.textContent.includes("实盘 100 / 跟单目标 待核对"));
  assert.ok(!screen.textContent.includes("差 -4900 份"));
  assert.ok(screen.textContent.includes("-35.00"));
  // 状态用颜色 + 短词：偏差异常色、一致就绪色。
  const rowByStatus=s=>walk(reconTable,n=>n.tagName==="tr"&&n.dataset.status===s)[0];
  assert.ok(css(rowByStatus("TARGET_DIFF"),"state-abnormal").length);
  assert.ok(css(rowByStatus("MATCHED"),"state-ready").length);

  // Backfill button opens entry modal with prefilled fields
  await button(screen,"补录历史买入").dispatch("click");
  const dialogs=walk(screen,n=>n.tagName==="dialog");
  assert.equal(dialogs.length,4); // entry, fee rules, fee adjust, exit indicators
  assert.equal(dialogs[0].open,true);
  assert.equal(named(dialogs[0],"etf").value,"159805.SZ");
  assert.equal(named(dialogs[0],"quantity").value,"1000");
  await button(dialogs[0],"取消").dispatch("click");
  assert.equal(dialogs[0].open,false);

  // 成交表默认只显示待核销（1 笔），可切换已核实 / 全部；表 ≤7 列。
  const fillsCard=tid("trades-fills");
  const fillRows=()=>fillsCard.querySelector("tbody").rows;
  assert.equal(css(fillsCard,"fills-table")[0].querySelector("thead").rows[0].cells.length,7);
  assert.equal(fillRows().length,1);
  assert.ok(fillRows()[0].textContent.includes("515880.SH"));
  const feeSel=named(screen,"fill_fee");
  assert.equal(feeSel.value,"UNCONFIRMED");
  feeSel.value="CONFIRMED"; await feeSel.dispatch("change");
  assert.equal(fillRows().length,1);
  assert.ok(fillRows()[0].textContent.includes("159805.SZ"));
  feeSel.value="ALL"; await feeSel.dispatch("change");
  assert.equal(fillRows().length,2);
  feeSel.value="UNCONFIRMED"; await feeSel.dispatch("change");

  await button(fillsCard,"核销费用").dispatch("click");
  assert.equal(dialogs[2].open,true);
  assert.equal(named(dialogs[2],"adj_fees_cny").value,"1.25");
  await button(dialogs[2],"取消").dispatch("click");

  // 运行信息折叠：冻结资金 / 费率 / 自动刷新 / 更新时间 / 账户尾号等脱敏信息。
  const runInfo=tid("trades-runinfo");
  assert.equal(runInfo.tagName,"details");
  assert.equal(runInfo.open,false);
  for (const text of ["冻结资金","费率","自动刷新","更新时间","尾号 9072"]) assert.ok(runInfo.textContent.includes(text),text);

  // Retired "回测周期" jump button must be gone.
  assert.equal(buttons(screen,"回测周期").length,0);
});


test("strategy baseline moves into the exit-detail modal; recon table keeps 7 columns with colored status",async()=>{
  const v={status:"OPEN",strategy_revision_id:"v221-20261210",regime:"RANGE_ROTATION",strategy_cost:"1.236",
    sampled_at:"2026-12-14T10:33:33+08:00",price:"1.259",after_open:true,quote_live:true,
    arm_price:"1.254540",breakeven_price:"1.242180",stop_loss_price:"1.205100",target_price:"1.261956",
    arm_ratio:"0.015",target_ratio:"0.021",stop_ratio:"0.025",drawdown_ratio:"0.011",high_ratio:"0.045",
    weak_days:0,elapsed_trade_days:1,stagnant_days:3,stagnant_return:"0.01",max_days:5,peak_price:"1.260"};
  const row={etf:"159207.SZ",qmt_shares:14300,qmt_sellable:14300,qmt_unit_cost:"1.240",qmt_current_price:"1.261",
    target_shares:14300,status:"MATCHED",exit_indicators:v};
  const sync={sync_state:"LIVE_ONLINE",reconciliation:[row,{etf:"515880.SH",qmt_shares:100,status:"TARGET_UNKNOWN"}]};
  const {screen,context,calls}=createHarness(url=>url.endsWith("/qmt-sync")?sync:{summary:{},fills:[]});
  await context.navigate("trades");
  // 基础线列并入弹层：正文不再铺策略基础线，但风控短签以独立成色留在状态列。
  assert.equal(buttons(screen,"指标详情").length,1);
  assert.equal(css(screen,"exit-summary").length,0);
  const reconTable=css(screen,"recon-table")[0];
  assert.equal(reconTable.querySelector("thead").rows[0].cells.length,7);
  assert.ok(screen.textContent.includes("距止盈 0.23%"));
  assert.ok(css(reconTable,"state-ready").length);
  const requestCount=calls.length;
  await button(screen,"指标详情").dispatch("click");
  const dialog=walk(screen,n=>n.tagName==="dialog"&&n.open)[0];
  // 策略基础线摘要与逐线价格都收在弹层内。
  const summary=css(dialog,"exit-summary")[0];
  for (const text of ["止损 1.205100","保本已激活 1.242180","首次止盈 1.261956","移动止盈未激活","距止盈 0.23%"])
    assert.ok(summary.textContent.includes(text),text);
  for (const text of ["v221-20261210","策略采样 2026-12-14 10:33:33","策略成本1.236000","券商成本1.240000",
    "+0.004000","1.254540","+0.002956+0.23%","-0.016820-1.34%","T+1 / T+5","T+3 起低于 1.00%"])
    assert.ok(dialog.textContent.includes(text),text);
  assert.equal(calls.length,requestCount);
  await button(dialog,"关闭").dispatch("click");
  assert.equal(dialog.open,false);
});

test("exit proximity uses enabled lines and suppresses stale, pending and completed signals",()=>{
  const {context}=createHarness(()=>({}));
  const base={status:"OPEN",quote_live:true,after_open:true,price:"1",stop_loss_price:"0.98",arm_price:"1.001",
    target_price:"1.003",breakeven_price:"0.993",trailing_price:"0.996"};
  const badges=(overrides={},sync_state="LIVE_ONLINE")=>context.exitBadges({exit_indicators:{...base,...overrides}},{sync_state});
  assert.equal(css(badges(),"pill-danger")[0].textContent,"距保护线 0.40%");
  assert.equal(css(badges({trailing_price:null}),"pill-near")[0].textContent,"距保护线 0.70%");
  assert.equal(badges({after_open:false}).textContent,"");
  assert.equal(badges({status:"WAIT_EXIT"}).textContent,"等待退出");
  assert.equal(badges({quote_tradeable:false}).textContent,"策略行情不可交易");
  assert.equal(badges({reduce_pending:true}).textContent,"减仓在途距保护线 0.40%");
  assert.equal(badges({trailing_price:"0.990",breakeven_price:null,target_price:"1.005"}).textContent,"");
  assert.equal(badges({quote_live:false}).textContent,"历史快照");
  assert.equal(badges({},"LIVE_STALE").textContent,"历史快照");
  assert.equal(badges({price:null}).textContent,"缺策略报价");
  assert.equal(badges({target_filled:true}).textContent,"距保护线 0.40%");
  assert.equal(badges({reduced:true,locked_until:"2026-12-15"}).textContent,"策略 T+1距保护线 0.40%");
  assert.equal(badges({trailing_price:"1.1",target_price:"1"}).textContent,"已到保护线已到止盈价");
});


test("trades page refreshes itself while open and pauses for dialogs, closed market and other pages",async()=>{
  const timers=[];
  const fakeSetTimeout=(fn,ms)=>{const t={fn,ms,cleared:false};timers.push(t);return t;};
  const fakeClearTimeout=t=>{if(t)t.cleared=true;};
  const pending=()=>timers.filter(t=>!t.cleared);
  const fire=async()=>{const [t]=pending();assert.ok(t,"refresh timer pending");t.cleared=true;await t.fn();};
  let syncState="LIVE_ONLINE", price="1.261";
  const sync=()=>({sync_state:syncState,age_seconds:3,reconciliation:[{etf:"159207.SZ",qmt_shares:14300,qmt_sellable:14300,
    qmt_unit_cost:"1.240",qmt_current_price:price,target_shares:14300,status:"MATCHED"}]});
  const ov=sampleOverview();
  const {screen,context,calls}=createHarness(url=>url.endsWith("/qmt-sync")?sync():url.endsWith("/overview")?ov:{summary:{},fills:[]},
    {setTimeout:fakeSetTimeout,clearTimeout:fakeClearTimeout});
  const syncReads=()=>calls.filter(c=>c.url.endsWith("/qmt-sync")).length;

  await context.navigate("trades");
  assert.equal(pending().length,1);
  assert.equal(pending()[0].ms,10000);
  assert.ok(screen.querySelector('[data-testid="trades-runinfo"]').textContent.includes("10 秒"));
  assert.ok(screen.textContent.includes("1.2610"));

  price="1.300";
  let reads=syncReads();
  await fire();
  assert.equal(syncReads(),reads+1);
  assert.ok(screen.textContent.includes("1.3000"));
  assert.equal(pending().length,1);

  // An open dialog keeps its draft: the tick skips the fetch and waits for the next one.
  await button(screen,"+ 录入成交").dispatch("click");
  const dialog=walk(screen,n=>n.tagName==="dialog"&&n.open)[0];
  named(dialog,"price_cny").value="1.234";
  reads=syncReads();
  await fire();
  assert.equal(syncReads(),reads);
  assert.equal(dialog.open,true);
  assert.equal(named(dialog,"price_cny").value,"1.234");
  assert.equal(pending().length,1);
  await button(dialog,"取消").dispatch("click");
  context.document.activeElement=null;

  // After the close the page slows down to one read per minute.
  syncState="MARKET_CLOSED";
  await fire();
  assert.equal(syncReads(),reads+1);
  assert.equal(pending()[0].ms,60000);
  assert.ok(screen.querySelector('[data-testid="trades-runinfo"]').textContent.includes("60 秒"));

  // A failed background read keeps the rendered page and retries.
  const text=screen.textContent, onlineFetch=context.fetch;
  context.fetch=async()=>{throw new Error("offline");};
  await fire();
  assert.equal(screen.textContent,text);
  assert.equal(pending().length,1);
  context.fetch=onlineFetch;

  await context.navigate("overview");
  assert.equal(pending().length,0);
});

test("a red-light cycle the live account skipped is labelled instead of asking for its target",async()=>{
  const sync={sync_state:"LIVE_ONLINE",reconciliation:[
    {etf:"159613.SZ",name:"信息安全ETF",sim_shares:14200,follow_ratio:null,target_shares:null,qmt_shares:0,
      qmt_sellable:0,target_minus_qmt:null,status:"RED_LIGHT_SKIPPED"},
    {etf:"515880.SH",sim_shares:500,follow_ratio:null,target_shares:null,qmt_shares:100,target_minus_qmt:null,status:"TARGET_UNKNOWN"}]};
  const {screen,context}=createHarness(url=>url.endsWith("/qmt-sync")?sync:{summary:{},fills:[]});
  await context.navigate("trades");
  assert.ok(screen.textContent.includes("红灯未跟"));
  assert.ok(screen.textContent.includes("实盘 0 / 跟单目标 不跟（红灯期间入场）"));
  assert.ok(!screen.textContent.includes("模拟持仓"));
  assert.ok(screen.textContent.includes("实盘 100 / 跟单目标 待核对"));
  assert.equal(css(screen,"alert-banner").length,0);
});

test("navigate scopes the paper theme to the trades page and restores the default on leaving",async()=>{
  const sync={sync_state:"LIVE_ONLINE",reconciliation:[]};
  const page=createHarness(url=>url.endsWith("/qmt-sync")?sync:{summary:{},fills:[]});
  await page.context.navigate("trades");
  assert.ok(page.document.body.className.includes("page-trades"));
  assert.ok(!page.document.body.className.includes("page-overview"));
  page.context.window.renderDataUpdates=async({screen})=>screen.replaceChildren();
  await page.context.navigate("data-updates");
  assert.ok(!page.document.body.className.includes("page-trades"));
});

test("trades page shares the paper research tokens: warm paper, ochre, A-share red-up/green-down",()=>{
  const cssText=readFileSync(new URL("../web/style.css",import.meta.url),"utf8");
  const block=cssText.split("body.page-trades {")[1].split("}")[0];
  assert.ok(/--paper:\s*#faf6ee/.test(block),"暖纸底");
  assert.ok(/--background:\s*#ece3d2/.test(block));
  assert.ok(/--up:\s*#b3341f/.test(block),"正红");
  assert.ok(/--down:\s*#2f7d4f/.test(block),"负绿");
  assert.ok(!/a7ddd2|1e3a5f/.test(block),"主色不用青绿/藏青");
  // 主题按页作用域，未改造页面不受影响：默认 :root 仍为藏青主色。
  const root=cssText.split(":root {")[1].split("}")[0];
  assert.ok(/--brand:\s*#1e3a5f/.test(root));
});

test("the comparison page summarizes every trading restriction and drills down into its events", async () => {
  const {context} = createHarness(() => ({}));
  const impacts = {
    label_version: "v22-regime-thresholds-net",
    thresholds: {
      active_version: 1,
      strategy_revision_id: "v224-20261217",
      versions_used: [0, 1],
      regimes: {
        BEAR_DEFENSE: {stop:["0.8","0.02","0.038"], arm:["0.45","0.013","0.022"], target:["0.6","0.018","0.028"],
          drawdown:["0.35","0.009","0.016"], high:"0.035", stagnant_days:2, stagnant_return:"0.01", max_days:3},
        RANGE_ROTATION: {stop:["0.9","0.025","0.045"], arm:["0.5","0.015","0.026"], target:["0.7","0.021","0.034"],
          drawdown:["0.4","0.011","0.019"], high:"0.045", stagnant_days:3, stagnant_return:"0.01", max_days:5},
      },
    },
    range: {start: "2026-11-25", end: "2026-12-23"},
    categories: [
      {id: "RED_LIGHT", label: "红灯风控", catalog_rules: 3, active_rules: 1, triggers: 1, unique_triggers: 1,
        decided: 1, positive_count: 1, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: "1.0000", net_impact_cny: "131.63", attributed_net_impact_cny: "131.63", verdict: "AVOIDED_RISK"},
      {id: "REGIME_TREND", label: "档位与禁追高", catalog_rules: 2, active_rules: 1, triggers: 2, unique_triggers: 1,
        decided: 2, positive_count: 2, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: "1.0000", net_impact_cny: "233.33", attributed_net_impact_cny: "233.33", verdict: "AVOIDED_RISK"},
      {id: "EXIT_AND_LIVE", label: "持仓卖出与实盘", catalog_rules: 1, active_rules: 1, triggers: 1, unique_triggers: 1,
        decided: 1, positive_count: 1, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: "1.0000", net_impact_cny: "50.00", attributed_net_impact_cny: "50.00", verdict: "AVOIDED_RISK"},
    ],
    totals: {
      catalog_rules: 3, active_rules: 2, triggers: 5, unique_triggers: 3, decided: 3,
      positive_count: 2, negative_count: 1, neutral_count: 0, pending_count: 0,
      entry_net_impact_cny: "233.33", early_exit_net_impact_cny: "-10.00",
      exit_hold_net_impact_cny: "60.00", exit_net_impact_cny: "50.00",
      live_net_impact_cny: "-120.00", total_net_impact_cny: "163.33",
    },
    rules: [
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", category_label: "档位与禁追高",
        name: "震荡档日内最高涨幅禁追高", condition: "最高涨幅 ≥2.0%", mechanism: "ENTRY_BLOCK", diagnostic: false,
        live_connected: true, live_status: "LIVE_ACTIVE", live_status_label: "实盘已接入", live_status_note: "现行实盘生效",
        triggers: 2, unique_targets: 1, decided: 2, positive_count: 2, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: "1.0000", mean_t1_return: "-0.028400", mean_eval_return: "-0.020000",
        net_impact_cny: "233.33", verdict: "AVOIDED_RISK"},
      {rule_id: "LIMIT_BULL_OFFENSE", category: "REGIME_TREND", category_label: "档位与禁追高",
        name: "强势档持仓数量与仓位上限", condition: "最多 5 只", mechanism: "ENTRY_BLOCK", diagnostic: false,
        live_connected: false, live_status: "NOT_CONNECTED", live_status_label: "尚未接入", live_status_note: "测试标记",
        triggers: 0, unique_targets: 0, decided: 0, positive_count: 0, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: null, mean_t1_return: null, mean_eval_return: null, net_impact_cny: "0.00", verdict: null},
      {rule_id: "WEAK_CONFIRMATION_HOLD", category: "EXIT_AND_LIVE", category_label: "持仓卖出与实盘",
        name: "AI 转弱卖出的时段与量价确认限制", condition: "09:35 首轮不确认", mechanism: "EXIT_HOLD", diagnostic: false,
        live_connected: true, live_status: "LIVE_ACTIVE", live_status_label: "实盘已接入", live_status_note: "现行实盘生效",
        triggers: 1, unique_targets: 1, decided: 1, positive_count: 1, negative_count: 0, neutral_count: 0, pending_count: 0,
        positive_rate: "1.0000", mean_t1_return: "0.010000", mean_eval_return: "0.010000",
        net_impact_cny: "50.00", verdict: "AVOIDED_RISK"},
    ],
    events: [
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", mechanism: "ENTRY_BLOCK", trade_date: "2026-12-21",
        at: "2026-12-21T13:09:32+08:00", slot: "13:05", etf: "159819.SZ", name: "人工智能ETF",
        sector_id: "kaipanla:801001", regime: "RANGE_ROTATION", stage: "报告期跳过", reason: "SKIP_CHASE_DAY_HIGH",
        detail: "最高 +2.46% ≥ 上限 +2.00%", ref_price: "1.406", compare_price: null,
        t1_return: "-0.024182", eval_return: "-0.020000", touch_first: "STOP",
        budget_or_amount_cny: "11666.66", rule_impact_cny: "233.33", dedup_primary: true, verdict: "AVOIDED_RISK"},
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", mechanism: "ENTRY_BLOCK", trade_date: "2026-12-21",
        at: "2026-12-21T14:35:00+08:00", slot: "14:30", etf: "159819.SZ", name: "人工智能ETF",
        sector_id: "kaipanla:801001", regime: "RANGE_ROTATION", stage: "报告期跳过", reason: "SKIP_CHASE_DAY_HIGH",
        detail: "最高 +2.46% ≥ 上限 +2.00%", ref_price: "1.400", compare_price: null,
        t1_return: "-0.020000", eval_return: "-0.020000", touch_first: "STOP",
        budget_or_amount_cny: "11666.66", rule_impact_cny: "233.33", dedup_primary: false, verdict: "AVOIDED_RISK"},
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", mechanism: "ENTRY_BLOCK", trade_date: "2026-12-22",
        at: "2026-12-22T10:40:00+08:00", slot: "10:35", etf: "512480.SH", name: "半导体ETF",
        sector_id: "kaipanla:801003", regime: "RANGE_ROTATION", stage: "成交前撤单", reason: "SKIP_LIMIT_UP",
        detail: "涨停无卖盘", ref_price: "0.843", compare_price: null, t1_return: "-0.007117", eval_return: null,
        touch_first: "UNFILLABLE", budget_or_amount_cny: "11666.66", rule_impact_cny: "0.00", dedup_primary: true,
        verdict: "NEUTRAL"},
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", mechanism: "ENTRY_BLOCK", trade_date: "2026-12-22",
        at: "2026-12-22T10:50:00+08:00", slot: "10:35", etf: "159980.SZ", name: "有色ETF",
        sector_id: "kaipanla:801004", regime: "RANGE_ROTATION", stage: "报告期跳过", reason: "SKIP_CHASE_DAY_HIGH",
        detail: "最高 +2.46% ≥ 上限 +2.00%", ref_price: "1.001", compare_price: "1.005", t1_return: "0.003992",
        eval_return: "0.003992", touch_first: "SAME_DAY_BOUGHT", budget_or_amount_cny: "10010.00",
        rule_impact_cny: "-40.00", dedup_primary: true, verdict: "MISSED_PROFIT"},
      {rule_id: "CHASE_DAY_HIGH", category: "REGIME_TREND", mechanism: "ENTRY_BLOCK", trade_date: "2026-12-22",
        at: "2026-12-22T11:00:00+08:00", slot: "10:35", etf: "515700.SH", name: "新能车ETF",
        sector_id: "kaipanla:801005", regime: "RANGE_ROTATION", stage: "报告期跳过", reason: "SKIP_ACCOUNT_LIMIT",
        detail: "封顶满额对照同期在持 +0.50%（候选 -2.00%）", ref_price: "1.600", compare_price: null,
        t1_return: "-0.020000", eval_return: "-0.025000", touch_first: "CAPACITY_FULL",
        budget_or_amount_cny: "9000.00", rule_impact_cny: "225.00", dedup_primary: false, verdict: "AVOIDED_RISK"},
      {rule_id: "WEAK_CONFIRMATION_HOLD", category: "EXIT_AND_LIVE", mechanism: "EXIT_HOLD", trade_date: "2026-12-22",
        at: "2026-12-22T09:39:04+08:00", slot: "09:35", etf: "159992.SZ", name: "创新药ETF",
        sector_id: "kaipanla:801002", regime: "RANGE_ROTATION", stage: "持仓卖出确认", reason: "SKIP_WEAK_MORNING_SLOT",
        detail: "早盘首轮不确认转弱", ref_price: "0.800", compare_price: "0.808",
        t1_return: "0.010000", eval_return: "0.010000", touch_first: null,
        budget_or_amount_cny: "4000.00", rule_impact_cny: "50.00", dedup_primary: true, verdict: "AVOIDED_RISK"},
      {rule_id: "RED_LATE_LIVE_SKIP", category: "RED_LIGHT", mechanism: "LIVE_SKIP", trade_date: "2026-12-23",
        at: "2026-12-23T14:34:45+08:00", slot: null, etf: "510880.SH", name: "红利ETF",
        sector_id: "kaipanla:801733", regime: "BEAR_DEFENSE", stage: "实盘未跟", reason: "SKIP_INTRADAY_SYS_RISK",
        detail: "红灯期间入场，实盘永久跳过；持有中，按最新采样价浮动盈亏；模拟 3300 份（-88.65 元），实盘本金 75544.55 元 ×1.5109 → 4900 份",
        ref_price: "3.484", compare_price: null, t1_return: "-0.007706", eval_return: "-0.007706",
        touch_first: null, budget_or_amount_cny: "17071.60", rule_impact_cny: "131.63", dedup_primary: true,
        verdict: "AVOIDED_RISK"},
    ],
  };
  assert.equal(typeof context.redLightSkipsCard, "undefined");
  const node = context.restrictionImpactsCard(impacts);
  for (const text of ["当前交易底座 · 门限 v1 · 策略 v224-20261217", "v0 / v1",
                      "2 / 3 项触发", "+163.33", "净规避风险", "净保住利润", "同日重复·未累加", "159819.SZ",
                      "去重决策 3 次", "不可成交", "同日已买·计价差", "满额·换仓对照", "满额换仓·未累加",
                      "实盘本金 75544.55 元 ×1.5109 → 4900 份",
                      "红灯早卖 -10.00", "转弱缓卖 +60.00", "实盘未跟 -120.00",
                      "各风控机制独立收益", "震荡档日内最高涨幅禁追高 +233.33",
                      "实盘已接入 1 项", "尚未接入 1 项", "测试标记"]) {
    assert.ok(node.textContent.includes(text), text);
  }
  const catCards = css(node, "restriction-cat-card");
  assert.equal(catCards.length, 3);
  const ruleTableText = () => walk(node, n => n.tagName === "table")[1].textContent;
  await catCards[1].dispatch("click");
  assert.ok(ruleTableText().includes("震荡档日内最高涨幅禁追高"));
  assert.ok(!ruleTableText().includes("AI 转弱卖出的时段与量价确认限制"));
  await css(node, "restriction-cat-card")[1].dispatch("click");
  assert.ok(ruleTableText().includes("AI 转弱卖出的时段与量价确认限制"));
  // 整块默认收起；方法学下沉到嵌套口径折叠。
  assert.equal(node.open, false);
  assert.equal(node.dataset.testid, "restriction-fold");
  const caliber = node.querySelector('[data-testid="restriction-caliber"]');
  assert.ok(caliber.textContent.includes("覆盖盘中红灯"), "600 字方法学下沉口径折叠");
  assert.ok(caliber.textContent.includes("当前交易底座"), "门限底座下沉口径折叠");
  // 默认只显已触发规则；展开后可见未触发规则与「区间未触发」短签，再收起。
  assert.ok(!ruleTableText().includes("强势档持仓数量与仓位上限"));
  await button(node, "显示全部 3 项规则").dispatch("click");
  assert.ok(ruleTableText().includes("强势档持仓数量与仓位上限"));
  assert.ok(node.textContent.includes("区间未触发"));
  await button(node, "隐藏未触发规则").dispatch("click");
  assert.ok(!ruleTableText().includes("强势档持仓数量与仓位上限"));
  // Filter by category tab.
  await button(node, "持仓卖出与实盘").dispatch("click");
  assert.ok(ruleTableText().includes("AI 转弱卖出的时段与量价确认限制"));
  assert.ok(!ruleTableText().includes("震荡档日内最高涨幅禁追高"));
  // Drill down into a specific rule.
  await button(node, "全部").dispatch("click");
  await button(node, "查看 (2)").dispatch("click");
  assert.ok(node.textContent.includes("逐笔明细 · 震荡档日内最高涨幅禁追高（5 条）"));
  assert.ok(!node.textContent.includes("SKIP_WEAK_MORNING_SLOT"));
  assert.ok(button(node, "查看全部明细"));
  // Null fallback.
  assert.ok(context.restrictionImpactsCard(null).textContent.includes("限制规则影响接口暂不可用"));
});
