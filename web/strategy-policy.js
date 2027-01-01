"use strict";
(() => {
  const regimes = {BEAR_DEFENSE:"熊市防守", RANGE_ROTATION:"震荡轮动", BULL_OFFENSE:"牛市进攻", UNKNOWN:"未知"};
  const title = {priority_guard:"顺位与早盘门控",staged_entry:"分批建仓",stop_recovery:"止损恢复",entry_guard:"首仓买点保护",caps:"仓位",band:"偏离带",cooldown:"止损冷却",range_ma20:"震荡 MA20",
    red_overlay:"红灯叠加卖出",weak:"转弱与修复",chase_guard:"禁追高"};
  const caliberLabels = {LIVE_ACTUAL_BENCHMARK:"实盘真单基准",COUNTERFACTUAL_BOOK:"反事实回算",SIM_STANDARD_BENCHMARK:"模拟标准基准"};
  const labels = {PENDING_ACK:"等待回执",ACK_FAILED:"应用失败",QUEUED:"排队中",RUNNING:"计算中",CANCEL_REQUESTED:"取消中",CANCELLED:"已取消",
    FAILED:"失败",SUCCEEDED:"已完成",APPLIED:"已应用",SUPERSEDED:"已替换",SCHEDULED:"待生效"};
  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }
  function btn(label, run, cls) {
    const b = el("button",label,cls);
    b.type = "button";
    b.addEventListener("click",run);
    return b;
  }
  function menu(options, label) {
    const s = el("select");
    s.setAttribute("aria-label",label);
    for (const [value,text] of options) {
      const o = el("option",text); o.value=value; s.append(o);
    }
    return s;
  }
  function field(label,node) {
    const l = el("label",label);
    if(node.type==="checkbox"){
      l.className="policy-choice";
      l.prepend(node);
    }else{
      l.className="policy-field";
      node.setAttribute("aria-label",label);
      l.append(node);
    }
    return l;
  }
  function choiceGroup(title,choices){
    const box=el("fieldset",null,"policy-choices"),grid=el("div",null,"policy-options");
    grid.append(...choices);
    box.append(el("legend",title),grid);
    return box;
  }
  function thresholdLabel(version){
    if(version==="SIM_TEMPLATE_V1")return "模拟模板 V1";
    return version==null?"未配置":"v"+version;
  }
  // 长标识截断 + 复制（复制不可用时就地展开）；状态颜色 + 短词；折叠口径与技术字段。
  function idChip(value){const s=String(value??"");if(!s)return el("span","—","muted");
    const wrap=el("span",null,"id-chip"),label=el("span",s.length<=14?s:s.slice(0,8)+"…"+s.slice(-4),"id-text tabular");label.title=s;wrap.append(label);
    if(s.length>14){const copy=el("button","复制","id-copy");copy.type="button";copy.title="复制完整标识";
      copy.addEventListener("click",async()=>{try{if(typeof navigator!=="undefined"&&navigator.clipboard?.writeText)await navigator.clipboard.writeText(s);else label.textContent=s;}catch{label.textContent=s;}});
      wrap.append(copy);}
    return wrap;}
  function techFold(summaryText,testid){const fold=el("details",null,"tech-fold");if(testid)fold.setAttribute("data-testid",testid);
    const body=el("div",null,"fold-body");fold.append(el("summary",summaryText),body);return {fold,body};}
  function state(word,tone){const n=el("span",null,"state state-"+(tone||"off"));n.append(el("i"),el("span",word));return n;}
  function laneTone(s){return ["DRAINING_STUCK","CONFIG_SYNC_DEGRADED","INFRA_UNAVAILABLE"].includes(s)?"abnormal":(s==="ACTIVE"?"ready":(s==="STOPPED"?"off":"pending"));}
  function table(headers,rows) {
    const t=el("table"), wrap=el("div",null,"policy-table");
    const tr = (data,tag) => {
      const row=el("tr");
      for(const v of data) {
        const cell=el(tag);
        if(v && typeof v==="object") cell.append(v);
        else {
          cell.textContent=String(v ?? "—");
          if(tag==="td" && /^[-+]?[\d,]+(\.\d+)?(%| 元| 笔| 只)?$/.test(cell.textContent)) cell.className="numeric tabular";
        }
        row.append(cell);
      }
      return row;
    };
    const head=el("thead"),body=el("tbody");
    head.append(tr(headers,"th"));
    for(const data of rows) body.append(tr(data,"td"));
    t.append(head,body); wrap.append(t);
    return wrap;
  }
  function pageTable(headers,rows) {
    const wrap=el("div");
    let page=0;
    function draw() {
      const prev=btn("上一页",()=>{page--;draw();});
      const next=btn("下一页",()=>{page++;draw();});
      prev.disabled=!page; next.disabled=(page+1)*10>=rows.length;
      const actions=el("div",null,"actions");
      actions.append(prev,el("span",(page+1)+" / "+Math.max(1,Math.ceil(rows.length/10))+" 页 · "+rows.length+" 条"),next);
      wrap.replaceChildren(table(headers,rows.slice(page*10,page*10+10)),actions);
    }
    draw();return wrap;
  }
  const percent = ratio => Number((Number(ratio)*100).toFixed(4))+"%";
  const cents = v => Math.round(Number(v || 0)*100);
  function sum(rows,perRule=false) {
    const primary=rows.filter(r=>perRule?r.dedup_primary:r.global_primary);
    const decided=primary.filter(r=>["AVOIDED_RISK","MISSED_PROFIT","NEUTRAL"].includes(r.verdict));
    return {n:primary.length,
      avoided:(primary.reduce((v,r)=>v+Math.max(0,cents(r.rule_impact_cny)),0)/100).toFixed(2),
      missed:(primary.reduce((v,r)=>v+Math.min(0,cents(r.rule_impact_cny)),0)/100).toFixed(2),
      net:(primary.reduce((v,r)=>v+cents(r.rule_impact_cny),0)/100).toFixed(2),
      positive:decided.length?(100*decided.filter(r=>r.verdict==="AVOIDED_RISK").length/decided.length).toFixed(1)+"%":"—"};
  }
  function csv(rows) {
    const keys=["trade_date","at","rule_id","etf","symbol","board_group","market_regime_at_decision","execution_regime",
      "entry_regime","market_source","market_cutoff","sub_reason","evidence_quality","epoch","lifecycle_state",
      "week","run_id_market","research_mode","research_version","verdict","rule_impact_cny","dedup_primary",
      "global_primary","event_key","rule_cny","global_cny","opportunity_id","benchmark_caliber","live_actual_impact_cny","pending_reason","pending_note"];
    const cell=v=>{
      let s=String(v??"");
      if(/^[=+@\-\t\r]/.test(s)&&!/^[-+]?\d+(\.\d+)?$/.test(s)) s="'"+s;
      return '"'+s.replaceAll('"','""')+'"';
    };
    const lines=rows.map(r=>{
      const x={...r,rule_cny:r.dedup_primary?r.rule_impact_cny:null,global_cny:r.global_primary?r.rule_impact_cny:null};
      return keys.map(k=>cell(x[k])).join(",");
    });
    return "\uFEFF"+[keys.join(","),...lines].join("\r\n");
  }
  function download(text,name) {
    const a=el("a");
    a.download=name;
    a.href=URL.createObjectURL(new Blob([text],{type:"text/csv;charset=utf-8"}));
    a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  }
  function ranges(data,load) {
    const row=el("div",null,"actions");
    const days=data.available_days||data.calendar||[];
    if (!days.length) return row;
    const end=days.at(-1);
    for(const n of [5,10,20]) {
      const b=btn("近 "+n+" 日",()=>load(days.at(-n),end));
      b.disabled=days.length<n;row.append(b);
    }
    row.append(btn("本月",()=>load(end.slice(0,8)+"01",end)),btn("全部可查",()=>load(data.earliest||days[0],end)));
    return row;
  }
  function dimensions(data,load,dual) {
    const wrap=el("section",null,"card policy-view");
    if(!data?.algorithm) {wrap.hidden=true;return wrap;}
    const bar=el("div",null,"actions"),out=el("div"),details=el("div");
    const events=data.events;
    const names=new Map((data.rules||[]).map(r=>[r.rule_id,r.name]));
    function ruleLink(id,suffix=""){
      const label=(names.get(id)||id)+suffix;
      return names.has(id)&&window.RuleConfiguration
        ?window.RuleConfiguration.link(id.startsWith("STK_")?"stock":"etf",id,label):label;
    }
    const cols=[["market_regime_at_decision","大盘"],["epoch","纪元"],["rule_id","规则"],
      ["sub_reason","子原因"],["board_group","板块"],["evidence_quality","证据"],["research_version","研究版本"],["pending_note","待评估原因"]];
    const filters=[];
    for(const [k,name] of cols) {
      const vals=[...new Set(events.map(r=>r[k]).filter(Boolean))].sort();
      if(!vals.length) continue;
      const select=menu([["","全部"+name],...vals.map(x=>[x,k==="rule_id"?names.get(x)||x:regimes[x]||x])],name);
      select.addEventListener("change",draw);
      filters.push([k,select]);bar.append(select);
    }
    const view=menu([["DAY","按交易日"],["WEEK","按自然周"],["REGIME_RUN","按连续波段"]],"时间单位");
    view.addEventListener("change",draw);
    bar.prepend(view);
    let rows=[];
    bar.append(btn("导出筛选明细",()=>download(csv(rows),"规则贡献_"+data.calendar[0]+"_"+data.calendar.at(-1)+".csv")));
    wrap.append(el("h2",dual?"个股规则研究估算与覆盖":"规则贡献与覆盖"),ranges(data,load),bar,out,details);
    if(data.three_columns){
      const tc=data.three_columns;
      const box=el("div",null,"policy-table");
      box.setAttribute("data-testid","three-columns-summary");
      const s=tc.single_rule_summary||{};
      box.append(el("p","三栏口径独立，严禁跨口径相加","muted"),
        table(["栏目","口径","净值/金额（元）","说明"],[
          [tc.live_pnl?.label||"实盘盈亏",tc.live_pnl?.caliber||"LIVE_ACTUAL",tc.live_pnl?.value_cny??"待同步",tc.live_pnl?.note||""],
          [tc.feature_net_contribution?.label||"功能组合净贡献",tc.feature_net_contribution?.caliber||"PORTFOLIO_DELTA",tc.feature_net_contribution?.value_cny??"待重放",tc.feature_net_contribution?.note||""],
          ["单规则 · "+caliberLabels.LIVE_ACTUAL_BENCHMARK,"LIVE_ACTUAL_BENCHMARK",s.shadow_live_actual?.net_cny??"0.00","影子期实盘真单基准"],
          ["单规则 · "+caliberLabels.SIM_STANDARD_BENCHMARK,"SIM_STANDARD_BENCHMARK",s.sim_standard?.net_cny??"0.00","全组合同资金模拟基准"],
          ["单规则 · "+caliberLabels.COUNTERFACTUAL_BOOK,"COUNTERFACTUAL_BOOK",s.enforce_counterfactual?.net_cny??"0.00","启用期拦截/等待反事实回算"]]));
      wrap.append(box);
    }
    if (dual) {
      wrap.append(el("p","个股退出覆盖 "+(data.exit_samples||0)+" 条"+(data.exit_samples?"":" · 待评估")+
        "　双账户 "+(dual.experiment||"—")+"　配对轮次 "+(dual.frame_count||0)+(dual.frame_count?"":" · 待评估"),"muted"));
    }
    if(data.rule_intervals?.length) {
      const periods=el("details");
      const stage={ACTIVE:"生效",EXITED_SHADOW:"停用后对照",PRE_JOIN:"加入前"};
      periods.append(el("summary","规则生效与停用区间 · "+data.rule_intervals.length+" 段"),
        el("p","区间按生效日切分，截止日不含当日。贡献按已定价规则主项汇总，日均按区间内全部交易日计算。","muted"),
        pageTable(["规则 / 档位","生效至截止","状态","交易日分布","已定价 / 主项","贡献元","日均元"],
          data.rule_intervals.map(x=>[ruleLink(x.rule_id," "+(regimes[x.regime]||"")),(x.start?.slice(0,10)||"既有版本")+
            " 至 "+(x.end?.slice(0,10)||"当前"),stage[x.lifecycle_state],
            Object.entries(x.by_market).map(([k,v])=>regimes[k]+v).join(" · "),x.priced+" / "+x.sample,x.net_cny,x.daily_cny])));
      wrap.append(periods);
    }
    const shadows=data.shadow_events||[];
    const fold=el("details");
    fold.append(el("summary","历史对照 · 加入前未评估 · 影子 "+shadows.length+(data.shadow_truncated?"+":"")+" 条"));
    if(shadows.length) fold.append(pageTable(["时间","ETF","规则","对照版本","旧判定","新判定","覆盖"],
      shadows.map(s=>[s.at,s.etf,s.rule_id,"P"+s.old_policy_version+" → P"+s.new_policy_version,s.old_decision,s.new_decision,s.evaluation_status])));
    else fold.append(el("p","当前区间没有可用的影子对照。","muted"));
    if(!dual)wrap.append(fold);
    function drill(group) {
      details.replaceChildren(pageTable(["日期","标的","规则","子原因","证据","总账主项","贡献元 / 待评估原因"],group.map(r=>
        [r.trade_date,r.symbol||r.etf,ruleLink(r.rule_id),r.sub_reason,r.evidence_quality,r.global_primary?"是":"否",r.pending_note||r.rule_impact_cny])));
    }
    function draw(){
      rows=events.filter(r=>filters.every(([k,s])=>!s.value||s.value===r[k]));
      const rule=filters.some(([k,s])=>k==="rule_id" && s.value);
      const total=sum(rows),local=sum(rows,true);
      const pending=rows.filter(r=>r.global_primary && r.verdict==="PENDING");
      const missing=new Map();
      for (const r of pending) missing.set(r.pending_note,(missing.get(r.pending_note)||0)+1);
      const coverage=el("div",null,"actions");
      const selected=filters.find(([k])=>k==="rule_id")?.[1].value;
      if(selected&&names.has(selected))coverage.append(ruleLink(selected," · 规则与参数 →"));
      coverage.append(el("span","总账已判定 "+(total.n-pending.length)+" / "+total.n+" · 待评估 "+pending.length));
      for(const [reason,count] of missing) coverage.append(btn((reason||"缺少证据")+" "+count,
        ()=>drill(pending.filter(r=>r.pending_note===reason))));
      const fieldName={DAY:"trade_date",WEEK:"week",REGIME_RUN:"run_id_market"}[view.value];
      const groups=new Map();
      for(const r of rows){
        if(!groups.has(r[fieldName]))groups.set(r[fieldName],[]);
        groups.get(r[fieldName]).push(r);
      }
      const list=(data.by_period[view.value]||[]).map(p=>{
        const g=groups.get(p.id)||[],v=sum(g,rule);
        const b=btn(p.start===p.end?p.start:p.start+" 至 "+p.end,()=>drill(g));
        if(p.full_start)b.title="完整波段 "+p.full_start+" 至 "+p.full_end;
        return [b,regimes[p.regime]||"跨日",p.sessions,v.n,v.avoided,v.missed,v.net];
      });
      const matrix=Object.entries(regimes).map(([key,label])=>{
        const g=rows.filter(r=>r.market_regime_at_decision===key),v=sum(g,rule);
        return [btn(label,()=>drill(g)),g.length,v.n,v.avoided,v.missed,v.positive,v.net];
      });
      out.replaceChildren(el("p","跨规则总账 "+total.net+" 元（规避 +"+total.avoided+" / 丢失 "+total.missed+"） · "+total.n+" 个主项"+
        (rule?"　规则内 "+local.net+" 元（规避 +"+local.avoided+" / 丢失 "+local.missed+"）":"")+"　证据未知 "+rows.filter(r=>r.evidence_quality==="UNKNOWN").length+" 条"),
        coverage,table(["决策日大盘","触发","主项","规避（元）","丢失（元）","正向率","净贡献（元）"],matrix),
        el("p",(rule?"以下采用规则内去重":"以下采用跨规则去重")+"，点击日期查看原始触发。贡献归属触发日。","muted"),
        pageTable(["区间","档位","交易日","主项","规避（元）","丢失（元）","净贡献（元）"],list.reverse()));
      details.replaceChildren();
    }
    draw();return wrap;
  }

  // Isolate removal of a known entry block. Amounts use only the already-priced global primary.
  // Do not infer candidate fills, rerank holdings or add contributions across overlapping rules.
  function localImpact(rows,policy) {
    const releases={}, unknown={};
    let covered=0, priced=0, delta=0;
    for (const r of rows) {
      if (r.mechanism!=="ENTRY_BLOCK" || !r.global_primary) continue;
      let removed=false, known=true;
      const id=r.rule_id;
      if(id==="CHASE_DAY_GAIN"||id==="CHASE_DAY_HIGH") {
        const k=id==="CHASE_DAY_GAIN"?"day_gain":"day_high_gain";
        const limit=policy.chase_guard["max_"+k][r.execution_regime];
        if(limit===undefined||r[k]==null||!Number.isFinite(Number(r[k]))) known=false;
        else removed=limit===null||Number(r[k])<Number(limit);
      } else if(id==="RANGE_NON_BULLISH_DAILY") removed=!policy.range_ma20;
      else if(id==="STOP_COOLDOWN_TODAY" && policy.cooldown==="DISABLED") removed=true;
      else if(id==="PRICE_DEVIATION_CANCEL") {
        const b=r.band;
        if(!policy.band.enabled) removed=true;
        else if(b?.basis && b.ref && b.last_price) {
          const offset=Number(b.last_price)/Number(b.ref)-1;
          removed=offset>=-Number(policy.band.lower)*Number(b.basis)&&offset<=Number(policy.band.upper)*Number(b.basis);
        } else known=false;
      } else known=false;
      if(!known) {unknown[id]=(unknown[id]||0)+1;continue;}
      covered++;
      if(removed) {
        releases[id]=(releases[id]||0)+1;
        if(r.rule_impact_cny!=null) {priced++;delta-=cents(r.rule_impact_cny);}
      }
    }
    return {covered,priced,releases,unknown,delta:priced?(delta/100).toFixed(2):null};
  }
  // A reservation is a complete account policy. Keep pending edits outside this rule.
  function policyDraft(info,source,{group,fields}){
    const copy=value=>JSON.parse(JSON.stringify(value));
    const selected=copy({...info.defaults,...source});
    if(!group)return selected;
    const draft=copy({...info.current,...info.scheduled?.policy});
    const [key,child]=group.split(".");
    if(!Object.hasOwn(info.current,key)||!Object.hasOwn(selected,key))return null;
    if(child)fields=[child];
    if(!fields?.length)draft[key]=selected[key];
    else for(const field of fields){
      if(!Object.hasOwn(selected[key],field)||!Object.hasOwn(draft[key],field))return null;
      draft[key][field]=selected[key][field];
    }
    return draft;
  }
  function center(api,base,range,impacts,options={}) {
    const wrap=el("details",null,"card policy-view"), form=el("div"), note=el("p",null,"muted"), job=el("div");
    wrap.setAttribute("data-testid","policy-center");
    wrap.append(el("summary","ETF 策略配置 · 预览与试算"),note,form,job);
    let loaded=false, runId="", timer;
    function action(label,fn,cls) {
      const b=btn(label,async()=>{
        b.disabled=true;
        try {await fn();} catch(e) {note.textContent=e.message;} finally {b.disabled=false;}
      },cls);
      return b;
    }
    async function poll(delay=1000,page=1) {
      clearTimeout(timer);
      if(!wrap.isConnected||!runId)return;
      const id=runId;
      try {
        const s=await api(base+"/simulations/"+id+"?page="+page);
        if(id!==runId)return;
        job.replaceChildren(el("p",(s.spec.mode==="LOCAL"?"局部决策":"组合重放")+" · "+(labels[s.status]||s.status)+
          "　"+s.spec.start+" 至 "+s.spec.end+"　"+(s.error||"")));
        if(["QUEUED","RUNNING","CANCEL_REQUESTED"].includes(s.status)){
          if(s.status!=="CANCEL_REQUESTED") job.append(action("取消试算",async()=>{
            await api(base+"/simulations/"+id+"/cancel","POST",{});await poll();
          }));
          timer=setTimeout(()=>poll(Math.min(delay*2,10000)),delay);
        } else if(s.result) {
          const r=s.result;
          job.append(el("p",(r.coverage==="PARTIAL"?"覆盖不完整":"覆盖完整")+" · "+r.events+" 个事件 · "+
            (r.changed||0)+" 个决策变化　"+r.gaps.join(" / ")));
          if(r.gaps.includes("NO_ORDER_QUOTES")) job.append(el("p","部分订单缺少后续报价，截止撤单无法评估成交机会。"));
          if(r.coverage==="PARTIAL"&&r.baseline) job.append(el("p","以下仅列已记录的账户状态，缺口补齐前不计算方案差额。"));
          if(r.baseline&&r.candidate) job.append(table(["方案","现金","预占","净值","期间费用","回撤","未平仓"],
            [r.baseline,r.candidate].map((x,i)=>[i?"候选":"基线",x.cash,x.reserved,x.equity,x.period_fees,
              (100*Number(x.drawdown)).toFixed(2)+"%",x.open_positions.join("、")||"无"])));
          if(r.delta) job.append(el("p","候选减基线 · 净值变化差额 "+r.delta.net_change+" 元 · 回撤差 "+
            (Number(r.delta.drawdown)*100).toFixed(3)+" 个百分点"));
          if(r.daily && Object.keys(r.daily).length) {
            const series=el("details");
            series.append(el("summary","每日净值及累计费用"),
              pageTable(["交易日","基线净值","候选净值","基线费用","候选费用","基线买单预占","候选买单预占"],
                Object.entries(r.daily).map(([d,v])=>[d,v.baseline?.equity,v.candidate?.equity,
                  v.baseline?.fees,v.candidate?.fees,v.baseline?.reserved,v.candidate?.reserved])));
            job.append(series);
          }
          if(r.changes?.length) {
            job.append(table(["事件","基线","候选"],r.changes.map(x=>[x.event,JSON.stringify(x.baseline),JSON.stringify(x.candidate)])));
            if(page>1)job.append(action("上一页",()=>poll(1000,page-1)));
            if(page*25<Math.min(250,r.changed))job.append(action("下一页",()=>poll(1000,page+1)));
          }
          if(r.truncated)job.append(el("p","仅保留前 250 条差异。"));
        }
      } catch(e){job.replaceChildren(el("p",e.message),action("重新读取",()=>poll()));}
    }
    async function refresh() {
      note.textContent="正在读取已生效策略…";
      const info=await api(base);
      loaded=true;
      function render(source,origin){
        const draft=policyDraft(info,source,options);
        if(!draft){
          form.replaceChildren(el("p","当前账户修订尚未提供此规则的可编辑参数。"));
          note.textContent="生效策略 P"+info.version+" · "+info.revision;return;
        }
        const preview=el("div"),editor=el("div",null,"policy-fields");
        let sectionStart=0;
        function mark(group,field){
          const children=Array.from(editor.children).slice(sectionStart);
          for(const n of children)n.hidden=!!options.group&&(options.group!==group||
            !!field&&!!options.fields?.length&&!options.fields.includes(field));
          sectionStart=editor.children.length;
        }
        const reason=el("input");
        reason.placeholder="填写调整原因";reason.maxLength=200;
        let serial=0;
        const local=el("div");
        let refreshScope=()=>{};
        function update(){serial++; preview.replaceChildren();local.replaceChildren();showBudget();refreshScope();}
        function number(obj,k,min,max,scale=100){
          const x=el("input");x.type="number"; const integer=scale===1; if(scale==="atr")scale=1; x.min=min;x.max=max;
          x.value=obj[k]==null?"":String(Number((Number(obj[k])*scale).toFixed(6)));
          x.step=integer?"1":"0.0001"; x.placeholder="必填";
          x.setAttribute("aria-label",k);
          x.addEventListener("input",()=>{
            obj[k]=x.value===""?"":integer?Number(x.value):String(Number((Number(x.value)/scale).toFixed(6)));
            x.classList?.toggle("is-changed",x.value!==x.defaultValue);update();
          });x.defaultValue=x.value;return x;
        }
        function check(label,obj,k){
          const x=el("input"); x.type="checkbox";x.checked=obj[k];x.defaultChecked=x.checked;
          x.addEventListener("change",()=>{obj[k]=x.checked;x.classList?.toggle("is-changed",x.checked!==x.defaultChecked);update();});
          return field(label,x);
        }
        function guard(group,reg) {
          const obj=draft.chase_guard[group], toggle=el("input"),wrap=el("div",null,"policy-limit");
          toggle.type="checkbox";toggle.checked=obj[reg]!=null;
          const input=number(obj,reg,0.5,10);
          input.disabled=!toggle.checked;input.placeholder="关闭";
          const label=regimes[reg]+(group==="max_day_gain"?"现价":"日高")+"涨幅";
          toggle.setAttribute("aria-label",label+"启用");input.setAttribute("aria-label",label+"百分比");
          toggle.addEventListener("change",()=>{
            input.disabled=!toggle.checked;
            if(toggle.checked&&!input.value)input.value="2";
            obj[reg]=toggle.checked?String(Number((Number(input.value)/100).toFixed(6))):null;
            update();
          });
          wrap.append(toggle,input);return wrap;
        }
        const budgets=el("div");
        // 接口可能按英文键排序，各表统一按行情档位显示，并用同一个键取得输入框和生效值。
        const capKeys=Object.keys(regimes).filter(key=>Object.hasOwn(draft.caps,key));
        function showBudget(){
          const a=info.allocation;
          if(!a)return;
          const C=Number(info.capital),free=Number(info.cash)-Number(a.pending);
          budgets.replaceChildren(el("p","已占用 "+a.used+" 元 · 预占 "+a.pending+" 元 · 按当前余额估算下一笔预算","muted"),
            table(["档位","剩余席位","可用额度","下一笔预算（元）"],capKeys.map(reg=>{
              const c=draft.caps[reg];
              const room=C*Number(c.total)-Number(a.used)-Number(a.pending);
              const amount=c.slots>a.count&&room>=C*.1?Math.max(0,Math.min(C*c.total/c.slots,C*c.single,room,free)):0;
              return [regimes[reg],Math.max(0,c.slots-a.count),room.toFixed(2),(Math.floor(amount*100+1e-7)/100).toFixed(2)];
            })));
        }
        showBudget();
        const caps=capKeys.map(reg=>{
          const c=draft.caps[reg];
          const inputs=[number(c,"slots",1,8,1),number(c,"total",10,95),number(c,"single",10,50)];
          inputs.forEach((x,i)=>x.setAttribute("aria-label",regimes[reg]+["席位","总仓百分比","单只百分比"][i]));
          return [regimes[reg],...inputs,guard("max_day_gain",reg),guard("max_day_high_gain",reg)];
        });
        const cooldown=menu([["LEGACY_CONDITIONAL_EXEMPT","保留原有条件豁免"],["STRICT_SAME_DAY","当日一律冷却"],
          ["EXEMPT_NEW_STRENGTHEN","新起或加强豁免"],["DISABLED","关闭冷却"]],"止损冷却");
        cooldown.value=draft.cooldown;
        cooldown.addEventListener("change",()=>{draft.cooldown=cooldown.value;update();});
        editor.append(field("止损冷却",cooldown));mark("cooldown");
        editor.append(check("震荡 MA20",draft,"range_ma20"));mark("range_ma20");
        editor.append(check("红灯叠加卖出",draft,"red_overlay"));mark("red_overlay");
        editor.append(check("价格偏离带",draft.band,"enabled"),field("下界（倍 ATR）",number(draft.band,"lower",0,1,"atr")),
          field("上界（倍 ATR）",number(draft.band,"upper",0,1,"atr")));mark("band");
        editor.append(choiceGroup("转弱与修复条件",[check("跳过早盘转弱",draft.weak,"skip_morning"),check("转弱低于均价，缺均价用昨收",draft.weak,"check_price"),
          check("修复同时满足均价和昨收",draft.weak,"repair_requires_vwap_and_prev_close")]));
        const repairs=[];
        for(const slot of ["14:05","14:30"]){
          const x=el("input");x.type="checkbox";x.checked=draft.weak.late_repair_slots.includes(slot);
          x.addEventListener("change",()=>{
            draft.weak.late_repair_slots=draft.weak.late_repair_slots.filter(v=>v!==slot);
            if(x.checked)draft.weak.late_repair_slots.push(slot);
            draft.weak.late_repair_slots.sort();update();
          });
          repairs.push(field(slot,x));
        }
        editor.append(choiceGroup("尾盘修复轮次",repairs));
        mark("weak");
        if(draft.priority_guard) {
          const p=draft.priority_guard,s=draft.staged_entry,t=draft.stop_recovery;
          function group(text) {editor.append(el("h3",text,"policy-group"));}
          function select(label,obj,key,options){
            const node=menu(options,label);node.value=obj[key];
            node.addEventListener("change",()=>{obj[key]=node.value;update();});
            editor.append(field(label,node));
          }
          function toggles(title,obj,key,options){
            const choices=[];
            for(const [id,label] of options){
              const x=el("input");x.type="checkbox";x.checked=obj[key].includes(id);
              x.addEventListener("change",()=>{
                obj[key]=obj[key].filter(v=>v!==id);if(x.checked)obj[key].push(id);update();
              });
              choices.push(field(label,x));
            }
            const box=choiceGroup(title,choices);
            editor.append(box);
            return box;
          }
          function clock(label,obj,key){
            const x=el("input");x.type="time";x.step=1;x.min="09:30:00";x.max="09:59:59";x.value=obj[key];
            x.addEventListener("input",()=>{obj[key]=x.value.length===5?x.value+":00":x.value;update();});
            editor.append(field(label,x));
          }
          const markets=Object.entries(regimes).slice(0,3);
          const slots=["09:35","10:35","13:05","14:05","14:30"];
          group("顺位拦截");
          editor.append(check("顺位保护",p,"enabled"));
          const reasons=toggles("全局拦截原因 · 所有档位和轮次",p,"hard_block_reasons",[["PRIORITY_NOT_GIVEN","未给顺位"],["RATIONALE_CONTRADICTION","理由矛盾"],["CARRIER_DIVERGENT","载体偏离"]]);
          group("严格降级检查");
          editor.append(el("p","行情档位或交易轮次满足任一项，就会拦截顺位降级和回退候选。","policy-hint"));
          const marketBox=toggles("适用行情档位",p,"strict_block_regimes",markets);
          const slotBox=toggles("适用交易轮次",p,"strict_block_slots",slots.map(v=>[v,v]));
          const scope=el("div",null,"policy-scope");
          scope.setAttribute("aria-live","polite");
          refreshScope=()=>{
            for(const box of [reasons,marketBox,slotBox])box.disabled=!p.enabled;
            scope.replaceChildren(el("strong","草稿范围 · 严格降级检查"));
            if(!p.enabled){
              scope.append(el("p","顺位保护已关闭，全局拦截和严格降级检查均不启用。"));
              return;
            }
            const picked=slots.filter(slot=>p.strict_block_slots.includes(slot));
            for(const [key,label] of markets){
              const all=p.strict_block_regimes.includes(key)||picked.length===slots.length;
              const row=el("div");
              row.append(el("span",label),el("b",all?"全天五轮":picked.join("、")||"不启用"));
              scope.append(row);
            }
          };
          refreshScope();
          editor.append(scope);
          mark("priority_guard","hard_block_reasons");
          if(!options.group)group("早盘成交");
          editor.append(check("早盘成交门控",p,"morning_enabled"));
          clock("最早成交时间",p,"morning_fill_after");
          mark("priority_guard","morning_enabled");
          group("两批建仓 · 关闭时按整笔预算建仓");
          editor.append(check("启用分批",s,"enabled"));
          toggles("分批建仓适用档位",s,"regimes",markets);
          const first=number(s.tranche_ratios,0,30,70),second=el("output",percent(s.tranche_ratios[1]));
          first.addEventListener("input",()=>{
            const v=100-Number(first.value);
            s.tranche_ratios[1]=String(Number((v/100).toFixed(6)));second.textContent=percent(s.tranche_ratios[1]);
          });
          editor.append(field("首批 %",first),field("第二批",second),
            field("间隔交易秒数",number(s,"min_trading_seconds",1,100000,1)),
            field("回踩 ATR 倍数",number(s,"dip_atr_multiple",0,2,"atr")),
            field("回踩下限 %",number(s,"dip_floor",0,100)),field("回踩上限 %",number(s,"dip_cap",0,100)),
            field("反弹幅度 %",number(s,"rebound_ratio",0,100)),
            field("企稳秒数",number(s,"stabilize_seconds",1,100000,1)),
            field("确认涨幅上限 ATR",number(s,"confirm_max_gain_atr_multiple",0,2,"atr")));
          mark("staged_entry","enabled");
          if(!options.group)group("低位补仓与极端恐慌");
          editor.append(check("低位补仓豁免普通红灯",s,"dip_exempt_normal_red"),
            field("恐慌上涨家数占比 %",number(s,"extreme_panic_up_ratio",0,100)),
            field("恐慌跌停家数",number(s,"extreme_panic_limit_down",1,100000,1)));
          mark("staged_entry","extreme_panic_up_ratio");
          group("止损恢复 · 收盘解锁");
          editor.append(check("T+0 收盘解锁",t,"t0_close_unlock"),check("要求站上均价",t,"close_unlock_require_vwap"),
            field("解锁缓冲 %",number(t,"close_unlock_buffer",0,9.9999)));
          mark("stop_recovery","t0_close_unlock");
          group("止损恢复 · 隔夜退出");
          select("隔夜复核",t,"overnight_review_mode",[["V226","新版 · 默认截止 09:45"],["LEGACY","旧版 · 截止 09:40"],["DISABLED","关闭 · 开盘直接撮合"]]);
          clock("新版复核截止",t,"overnight_review_deadline");
          editor.append(field("撤单缓冲 %",number(t,"overnight_cancel_buffer",0,9.9999)),
            field("保护线占成本 %",number(t,"overnight_floor_cost_ratio",90,105)),
            field("保护线上移缓冲 %",number(t,"overnight_floor_stop_buffer",0,9.9999)));
          mark("stop_recovery","overnight_review_mode");
        }
        if(draft.entry_guard) {
          const eg=draft.entry_guard;
          editor.append(el("h3","首仓买点保护（etf-policy-3）","policy-group"));
          const egMode=menu([["OFF","关闭"],["SHADOW","观察（SHADOW）"],["ENFORCE","执行（ENFORCE）"]],"首仓保护模式");
          egMode.value=eg.anchor_cap.mode;
          egMode.addEventListener("change",()=>{
            eg.anchor_cap.mode=egMode.value;eg.wait_recovery.mode=egMode.value;update();
          });
          editor.append(field("首仓保护模式",egMode),
            field("早盘封顶 %",number(eg.anchor_cap,"max_anchor_gap_morning",0.05,5)),
            field("盘中封顶 %",number(eg.anchor_cap,"max_anchor_gap_intraday",0.05,5)),
            field("等待秒数",number(eg.wait_recovery,"wait_seconds",10,300,1)),
            field("独立确认帧数",number(eg.wait_recovery,"recheck_samples",1,5,1)),
            el("p","高位偏离均价（"+eg.high_vwap.mode+"）与量价脉冲（"+eg.pulse_support.mode+"）首期仅允许观察，禁止服务端开启执行模式。","policy-hint"));
          mark("entry_guard");
        }
        const dates=info.available_journal_range;
        const period=el("div",null,"actions policy-period");
        if(dates){
          const [earliest,end,opening]=dates;
          period.append(el("strong","试算区间"));
          range=range.start&&range.end?{...range}:{start:opening||earliest,end};
          for(const key of ["start","end"]){
            const x=el("input");x.type="date";x.min=earliest||"";x.max=end||"";x.value=range[key]||"";
            x.addEventListener("change",()=>{range[key]=x.value;update();});
            period.append(field(key==="start"?"起始日":"截止日",x));
          }
          period.append(el("span",opening?"可重放 "+opening+" 至 "+end:"尚无盘前日志 · 等待首个完整交易日","muted"));
        }
        const bar=el("div",null,"actions");
        async function simulate(mode){
          if(mode==="PORTFOLIO"&&(!range?.start||!range.end||range.start>range.end))throw Error("请先选择可用的日志日期");
          if(mode==="LOCAL"&&["priority_guard","staged_entry","stop_recovery","entry_guard"].some(k=>JSON.stringify(draft[k])!==JSON.stringify(info.current[k])))throw Error("顺位、早盘、分批、止损恢复或首仓买点保护变更请使用组合重放");
          update();
          if (mode==="LOCAL") {
            const stamp=serial;
            const query=range.start&&range.end?"?start="+range.start+"&end="+range.end:"";
            const evidence=impacts||await api(base.replace(/strategy-policy$/,"restriction-impacts")+query);
            if(stamp!==serial)return;
            const m=localImpact(evidence.events||[],draft);
            const count=obj=>Object.values(obj).reduce((a,b)=>a+b,0);
            local.append(el("p","已知入场主项 · 可评估 "+m.covered+" 条 · 证据不足或不适用 "+count(m.unknown)+
              " 条 · 单规则放行 "+count(m.releases)+" 条 · 已定价 "+m.priced+" 条"),
              el("p","规则净贡献变化 "+(m.delta==null?"待评估":m.delta+" 元")+"。仅扣除已放行的历史主项，其他门禁、实际成交和收紧后的新增拦截由事件回放检查。","muted"));
            if(count(m.releases))local.append(pageTable(["规则","单规则放行数"],Object.entries(m.releases)));
            return;
          }
          const res=await api(base+"/simulate","POST",{mode,policy:draft,start:range.start,end:range.end});
          runId=res.simulation_id; await poll();
        }
        bar.append(action("还原当前",()=>render(info.current,"当前生效值")),action("载入默认值",()=>render(info.defaults,"默认值")));
        bar.append(action("局部评估",()=>simulate("LOCAL")));
        if(info.simulations!==false) bar.append(action("组合重放",()=>simulate("PORTFOLIO")));
        if(info.editable) bar.append(action("预览变更",async()=>{
            const rev=serial;
            const p=await api(base+"/preview","POST",{policy:draft});
            if(rev!==serial)return;
            if((p.current_version!=null&&p.current_version!==info.version)||
                (p.replacing??null)!==(info.scheduled?.version??null)){
              preview.replaceChildren(el("p","生效策略或预约已更新。请重新读取后核对修改。","policy-warning"),action("重新读取策略",refresh));
              return;
            }
            preview.replaceChildren(el("p","预计 "+p.effective_date+" 09:00 生效 · "+(p.changed.map(k=>title[k]).join("、")||"与当前相同")+
              (p.replacing?" · 将替换 P"+p.replacing:"")+(p.deferred?" · 在途买单完成后应用":"")),
              el("p","现有持仓 "+(p.existing_positions.join("、")||"无")+"。仓位下调后等待自然退出。转弱和叠加卖出依原持仓版本能力执行，已有卖单保留。","muted"));
            if(p.entry_guard_preview?.length) preview.append(el("p","最小价位向下取整后有效偏离预览","muted"),
              table(["标的","锚价（元）","早盘上限 / 有效偏离 %","盘中上限 / 有效偏离 %"], p.entry_guard_preview.map(item=>{
                const fmt=(cap,gap)=>cap!=null?cap+(gap!=null?" ("+(Number(gap)*100).toFixed(3)+"%)":""):"—";
                if(item.morning_cap!=null||item.intraday_cap!=null)
                  return [item.etf||"—",item.anchor_price,fmt(item.morning_cap,item.morning_effective_gap),fmt(item.intraday_cap,item.intraday_effective_gap)];
                return [item.etf||"—",item.anchor_price,fmt(item.cap_price,item.effective_gap),"—"];
              })));
            if(p.allocation) preview.append(el("p","已占用 "+p.allocation.used+" 元 · 预占 "+p.allocation.pending+" 元"),
              table(["档位","剩余席位","剩余额度","下一笔预算"], Object.entries(p.allocation.regimes)
                .map(([r,v])=>[regimes[r],v.slots_remaining,v.room,v.next_budget])));
            const high=Object.entries(draft.caps).filter(([,c])=>Math.min(Number(c.single),Number(c.total)/c.slots)>.25);
            if(high.length)preview.append(el("p",high.map(([k,c])=>{
              const budget=Math.min(Number(c.single),Number(c.total)/c.slots);
              const ratios=draft.staged_entry?.enabled&&draft.staged_entry.regimes.includes(k)?draft.staged_entry.tranche_ratios:[1];
              return regimes[k]+" "+ratios.map(r=>(budget*Number(r)*100).toFixed(2)+"%").join(" + ");
            }).join("、")+"。按满额估算，单笔及补仓还受本机保护限制，可能整笔跳过。","policy-warning"));
            if(!p.changed.length)return;
            if(info.scheduled && JSON.stringify(draft)===JSON.stringify({...info.current,...info.scheduled.policy})){
              preview.replaceChildren(el("p","草稿与已有预约一致。"));return;
            }
            const agree=el("input");agree.type="checkbox";
            preview.append(field("已核对持仓及预约影响",agree));
            preview.append(reason,action("确认预约",async()=>{
              if(!agree.checked||!reason.value.trim())throw Error("请填写原因并确认影响");
              await api(base,"POST",{policy:draft,preview_id:p.preview_id,reason:reason.value});
              await refresh();
            },"primary"));
          },"primary"));
        form.replaceChildren();
        if(!options.group)form.append(metrics([["策略修订",idChip(info.revision)],["生效策略","P"+info.version],["待生效",info.scheduled?"P"+info.scheduled.version:"无"],["预约截止","08:55"]]));
        if(info.scheduled){
          const p=info.scheduled;
          form.append(el("p","预约 P"+p.version+" · "+p.effective_date+" · "+p.reason+" "+(p.deferred||"")),
            action("载入预约配置",()=>render(p.policy,"预约 P"+p.version)),action(options.group?"撤销整套预约 P"+p.version:"撤销预约",async()=>{
              await api(base+"/cancel","POST",{version:p.version});await refresh();
            }));
        }
        form.append(el("p","草稿来源 · "+origin+(info.scheduled&&options.group?"。其余参数沿用预约 P"+info.scheduled.version+"。":""),"muted"));
        const focus=options.group||"";
        if(!focus)form.append(table(["档位","席位","总仓 %","单只 %","现价涨幅 %","日高涨幅 %"],caps));
        else if(focus.startsWith("caps."))form.append(table(["档位","席位","总仓 %","单只 %"],
          caps.filter((_,i)=>capKeys[i]===focus.split(".")[1]).map(r=>r.slice(0,4))));
        else if(focus.startsWith("chase_guard.")){
          const key=focus.split(".")[1],live=info.current.chase_guard[key],day=key==="max_day_gain";
          form.append(table(["档位","当前生效",day?"现价涨幅上限 %":"日高涨幅上限 %"],
            capKeys.map((reg,i)=>[regimes[reg],live[reg]==null?"关闭":percent(live[reg]),caps[i][day?4:5]])));
        }
        const calNotes=[];
        if(!focus||focus.startsWith("chase_guard."))calNotes.push("勾选后启用，可填 0.5% 至 10%。涨幅达到上限即拦截。");
        if(!focus||focus.startsWith("caps."))calNotes.push("单笔预算取均分额度、单只上限、可用现金和剩余仓位的最小值，剩余仓位须达本金 10%。");
        calNotes.push("局部评估仅检查静态入场拦截。顺位、早盘成交、分批和止损恢复请使用组合重放。");
        if(!focus||focus.startsWith("caps."))form.append(budgets);
        form.append(editor,period,bar,local,preview);
        if(!info.editable&&!info.simulations){
          form.querySelectorAll("input,select").forEach(n=>n.disabled=true);
          form.append(el("p","当前为紧急只读状态，预约和试算操作已关闭。"));
        }
        if(info.fixed?.risk&&!focus) {
          const fixed=el("details");
          fixed.append(el("summary","共享红灯阈值 · ETF、双账户和跟随器只读"),
            table(["字段","值"],Object.entries(info.fixed.risk).map(([k,v])=>[k,JSON.stringify(v)])));
          form.append(fixed);
        }
        if(info.history.length)form.append(pageTable(["版本","状态","计划日","实际生效","原因","操作"],
          info.history.map(h=>["P"+h.version,labels[h.status],h.effective_date,h.applied_at,h.reason,
            action("载入",()=>render(h.policy,"历史 P"+h.version))])));
        // 第四层：方法学长句与版本号、原始聚焦字段统一下沉到折叠。
        const cal=techFold("口径与技术字段","policy-center-caliber");
        for(const t of calNotes)cal.body.append(el("p",t));
        const ct=el("table"),cb=el("tbody");
        const crow=(k,v)=>{const tr=el("tr"),kd=el("td",k),vd=el("td");if(v&&typeof v==="object")vd.append(v);else vd.textContent=v??"—";tr.append(kd,vd);cb.append(tr);};
        crow("策略修订",idChip(info.revision));crow("生效策略","P"+info.version);
        crow("待生效",info.scheduled?"P"+info.scheduled.version:"无");crow("预约截止","08:55");
        if(options.group)crow("聚焦规则",options.group+(options.fields?.length?" · "+options.fields.join("、"):""));
        ct.append(cb);const cwrap=el("div",null,"policy-table");cwrap.append(ct);cal.body.append(cwrap);
        form.append(cal.fold);
        note.textContent=info.revision+" · 生效 P"+info.version+(info.editable?"":info.compatible?" · 预约已由服务器关闭":" · 账户修订不支持预约")+(info.simulations===false?" · 试算已由服务器关闭":"")+" · 08:55 截止，交易日 09:00 生效。";
      }
      render(info.scheduled?.policy||info.current,info.scheduled?"预约 P"+info.scheduled.version:"当前生效值");
    }
    wrap.addEventListener("toggle",()=>{if(wrap.open&&!loaded)refresh().catch(e=>{note.textContent=e.message;});});
    return wrap;
  }
  const names={stock_penetration:"个股穿透流水线",stock_dual:"双账户实验",news_discovery:"新闻驱动方向发现",qq_push:"QQ 推送"};
  const lanes={ACTIVE:"运行中",STOPPED:"已停止",INFRA_UNAVAILABLE:"基础设施未就绪",DRAINING:"收尾中",DRAINING_STUCK:"收尾超时",CONFIG_SYNC_DEGRADED:"配置同步异常",STARTING:"启动中"};
  const modes={off:"关闭",observe:"观察",paper:"模拟交易",drain:"清退",shadow:"影子记录",on:"纳入方向池"};
  const penNames={enabled:"P1 候选门禁",sampling:"P2 盘口采样",fixed:"P3 固定评估",exit_replay:"P3 退出回放"};
  function desc(c){
    if(c.mode) return (modes[c.mode]||c.mode)+(c.experiment?" · "+c.experiment:"");
    if(!c.enabled)return "关闭";
    return Object.entries(penNames).filter(([k])=>c[k]).map(([,v])=>v).join("、").replace("P1 候选门禁","开启");
  }
  function metrics(rows){
    const box=el("div",null,"switch-kpis");
    for(const [label,value] of rows){
      const a=el("div"),s=el("strong");
      if(value&&typeof value==="object")s.append(value);else s.textContent=String(value);
      a.append(el("span",label,"muted"),s);box.append(a);
    }
    return box;
  }
  function modules(api,root,area,navigate,options={}){
    const host=el("div",null,"module-policies");
    host.setAttribute("data-testid","module-policies");
    const base=root+"/module-policies";
    const keys={stock:["stock_penetration","stock_dual"],etf:["news_discovery"],status:["qq_push"]}[area].filter(k=>!options.key||options.key===k);
    let ticket=0;
    async function load(){
      const id=++ticket;
      let data;
      try{data=await api(base);}catch(e){host.replaceChildren(el("p",e.message),btn("重试",load));return;}
      if(ticket!==id)return;
      const m=data.modules,b=data.book,dual=m.stock_dual,pen=m.stock_penetration;
      const exposed=b.state==="EXPOSED"||b.positions+b.orders>0;
      const nodes=[];
      if(area==="status"){
        const modulePages={news_discovery:["etf","NEWS_DISCOVERY"],stock_penetration:["stock","STK_PIPELINE"],stock_dual:["stock","STK_DUAL"]};
        function moduleLink(key){
          if(key==="qq_push")return "本页管理";
          if(modulePages[key]&&window.RuleConfiguration)return window.RuleConfiguration.link(...modulePages[key],"查看配置");
          return btn("查看配置",()=>navigate(key==="news_discovery"?"strategy-policy":"stock-policy"));
        }
        const [p,x,q]=await Promise.all(["strategy-policy","exit-thresholds","qmt-sync"].map(k=>api(root+"/"+k).catch(()=>null)));
        if(ticket!==id)return;
        const section=el("section",null,"card policy-view");
        section.append(el("h2","策略与链路接入总览"),table(["项目","版本或状态","配置入口"],[
          ["ETF 交易规则与风控",p?"P"+p.version+" · "+p.revision:"待核验",btn("查看策略",()=>navigate("strategy-policy"))],
          ["ETF 止盈止损门限",x?"v"+x.active.version:"待核验",btn("查看门限",()=>navigate("exit-thresholds"))],
          ...Object.entries(m).map(([key,v])=>[names[key],desc(v.current)+" · "+(lanes[v.lane_state]||v.lane_state),
            moduleLink(key)]),
          ["个股止盈止损门限",thresholdLabel(data.threshold_version),btn("查看门限",()=>navigate("stock-exit-thresholds"))],
          ["QMT 实盘跟单链路",({LIVE_ONLINE:"持仓同步在线",LIVE_STALE:"持仓同步延时",MARKET_CLOSED:"休市"})[q?.sync_state]||"未同步",
           "只读 · 交易模式由本机控制台管理"]
        ]));nodes.push(section);
      }
      if(area==="stock"){
        nodes.push(metrics([["个股门限",thresholdLabel(data.threshold_version)],["实验冻结门限",b.frozen_version==null?"未建账":thresholdLabel(b.frozen_version)],
          ["两轨持仓",b.positions+" 笔"],["未结委托",b.orders+" 笔"],
          ["观察组持仓",(b.observer_positions||0)+" 笔"],["观察组未结委托",(b.observer_orders||0)+" 笔"]]));
      }
      for(const key of keys){
        const mod=m[key],cfg={...mod.current};
        const section=el("section",null,"card policy-view"),actions=el("div",null,"actions");
        section.setAttribute("data-testid","module-"+key);
        const inputs=el("div",null,"policy-fields"),out=el("div"),note=el("p",null,"muted");
        section.append(el("h2",names[key]),state(lanes[mod.lane_state]||mod.lane_state,laneTone(mod.lane_state)),el("p","v"+mod.version+" · "+desc(mod.current)+" · "+
          (lanes[mod.lane_state]||mod.lane_state)+(mod.pending?" · v"+mod.pending.version+" 等待回执":"")+
          (mod.receipt?" · 最近回执 "+mod.receipt.outcome+" "+new Date(mod.receipt.acked_at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false}):"")));
        if(!mod.ready)section.append(el("p","基础设施未就绪，开启操作已锁定。","policy-warning"));
        if(mod.receipt?.detail?.error)section.append(el("p",mod.receipt.detail.error,"policy-warning"));
        let serial=0;
        const change=(k,v,x)=>{cfg[k]=v;serial++;out.replaceChildren();note.textContent="";
          x.classList?.toggle("is-changed",v!==mod.current[k]);};
        const controls={};
        if(key==="stock_penetration"||key==="qq_push"){
          for(const [k,label] of Object.entries(key==="qq_push"?{enabled:"推送任务与告警"}:penNames)){
            const x=el("input");x.type="checkbox";x.checked=cfg[k];controls[k]=x;
            x.disabled=(!mod.ready&&!cfg[k])||(key!=="qq_push"&&["enabled","sampling"].includes(k)&&
              (exposed||dual.current.mode!=="off"||!!dual.pending||!!dual.scheduled))||(k!=="enabled"&&!cfg.enabled);
            x.addEventListener("change",()=>{
              change(k,x.checked,x);
              if(k==="enabled")for(const [other,node] of Object.entries(controls)){
                if(other===k)continue;
                node.disabled=!x.checked;
                if(!x.checked){node.checked=false;change(other,false,node);}
              }
            });inputs.append(field(label,x));
          }
          section.append(el("p",key==="qq_push"?"停推后，当前发送完成，未发送的旧通知跳过。重新开启只发送新通知。":
            "双账户退出并清空后，方可关闭 P1、P2。","muted"));
        }else{
          const stock=key==="stock_dual";
          const select=menu((stock?["off","observe","paper","drain"]:["off","shadow","on"]).map(k=>[k,modes[k]]),"运行模式");
          select.value=cfg.mode;
          for(const opt of Array.from(select.options||[])){
            if(opt.value!==cfg.mode)opt.disabled=(!mod.ready&&opt.value!=="off")||
              (stock&&((exposed&&["off","observe"].includes(opt.value))||
               (opt.value!=="off"&&(!pen.current.enabled||!pen.current.sampling))));
          }
          select.addEventListener("change",()=>change("mode",select.value,select));
          inputs.append(field("模式",select));
          if(stock){
            const exp=el("input");exp.value=cfg.experiment;exp.maxLength=40;exp.disabled=exposed||!!mod.busy_since;
            exp.addEventListener("input",()=>change("experiment",exp.value,exp));inputs.append(field("实验批次",exp));
            section.append(el("p",(cfg.mode==="drain"?(exposed?"已停新买，正在清退":"清退完成"):"两轨账本")+
              " · "+(mod.busy_since?"有采集任务在途":"无在途采集")+" · 进入模拟或切换批次在交易日 09:00 生效。"),
              table(["账户","持仓","未结委托"],["PURE","FUSED"].map(t=>[t,b.tracks[t]?.positions??0,b.tracks[t]?.orders??0])));
          }else section.append(el("p","08:55 截止，09:00 生效。首轮已经启动时，变更顺延至下一交易日。","muted"));
        }
        function action(label,run){
          const x=btn(label,async()=>{
            x.disabled=true;
            try{await run();}catch(e){note.textContent=e.message;}finally{x.disabled=false;}
          });return x;
        }
        const preview=action("预览变更",async()=>{
          const rev=serial,request={module_key:key,config:{...cfg}};
          const r=await api(base+"/preview","POST",request);
          if(serial!==rev)return;
          const reason=el("input"),agree=el("input");agree.type="checkbox";reason.maxLength=200;
          reason.placeholder="填写调整原因";
          const save=action("确认提交",async()=>{
            if(!agree.checked||!reason.value.trim())throw Error("请填写原因并确认影响");
            await api(base,"POST",{...request,reason:reason.value.trim(),preview_id:r.preview_id});
            await load();
          });
          out.replaceChildren(el("p",desc(mod.current)+" → "+desc(cfg)+" · "+
            (r.effective_date?r.effective_date+" 09:00":"下一安全点生效，等待 Worker 回执")+
            (r.replacing?" · 将替换 v"+r.replacing:"")),reason,field("已核对变更影响",agree),save);
        });
        preview.disabled=!!mod.pending||(mod.lane_state==="DRAINING_STUCK"&&!!mod.busy_since);
        actions.append(preview,btn("刷新状态",load));
        if(mod.scheduled){
          const r=mod.scheduled;
          section.append(el("p","预约 v"+r.version+" · "+desc(r.config)+" · "+r.effective_date+" "+(r.deferred||"")));
          actions.append(action("撤销预约",async()=>{await api(base+"/cancel","POST",{module_key:key,version:r.version});await load();}));
        }
        const history=el("details");
        history.append(el("summary","配置历史与回执"),pageTable(["版本","配置","状态","操作原因","时间"],
          mod.history.map(r=>[r.version,desc(r.config),labels[r.status]||r.status,r.reason,r.applied_at||r.submitted_at])));
        section.append(inputs,actions,note,out,history);nodes.push(section);
      }
      if(area==="stock"&&data.research){
        const r=data.research;
        const info=el("section",null,"card policy-view");
        const params=el("dl",null,"policy-research");
        for(const [label,value] of [["成分股","Top "+r.top_n],["ADV5 下限",Number(r.adv5_min_cny)/1e8+" 亿元"],
          ["主板追高线",percent(r.mainboard_chase_gain)],["创业板追高线",percent(r.growth_chase_gain)],
          ["个股往返成本",r.roundtrip_bps.STOCK+" bps"],["ETF 往返成本",r.roundtrip_bps.ETF+" bps"]]){
          const entry=el("div");entry.append(el("dt",label,"muted"),el("dd",value));params.append(entry);
        }
        info.append(el("h2","冻结研究参数 · "+r.strategy_version),params);
        nodes.push(info);
      }
      host.replaceChildren(...nodes);
      if(keys.some(k=>m[k].pending))setTimeout(()=>{if(host.isConnected&&id===ticket)load();},3000);
    }
    load();return host;
  }
  window.StrategyPolicy={center,dimensions,sum,csv,localImpact,modules,policyDraft,thresholdLabel};
})();
