"use strict";
(() => {
  const regimes = {BEAR_DEFENSE:"熊市防守", RANGE_ROTATION:"震荡轮动", BULL_OFFENSE:"牛市进攻", UNKNOWN:"未知"};
  const title = {caps:"仓位",band:"偏离带",cooldown:"止损冷却",range_ma20:"震荡 MA20",
    red_overlay:"红灯叠加卖出",weak:"转弱与修复",chase_guard:"禁追高"};
  const labels = {QUEUED:"排队中",RUNNING:"计算中",CANCEL_REQUESTED:"取消中",CANCELLED:"已取消",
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
    l.append(node);
    return l;
  }
  function table(headers,rows) {
    const t=el("table"), wrap=el("div",null,"policy-table");
    const tr = (data,tag) => {
      const row=el("tr");
      for(const v of data) {
        const cell=el(tag);
        if(v && typeof v==="object") cell.append(v);
        else cell.textContent=String(v ?? "—");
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
  const cents = v => Math.round(Number(v || 0)*100);
  function sum(rows,perRule=false) {
    const primary=rows.filter(r=>perRule?r.dedup_primary:r.global_primary);
    const decided=primary.filter(r=>["AVOIDED_RISK","MISSED_PROFIT","NEUTRAL"].includes(r.verdict));
    return {n:primary.length,net:(primary.reduce((v,r)=>v+cents(r.rule_impact_cny),0)/100).toFixed(2),
      positive:decided.length?(100*decided.filter(r=>r.verdict==="AVOIDED_RISK").length/decided.length).toFixed(1)+"%":"—"};
  }
  function csv(rows) {
    const keys=["trade_date","at","rule_id","etf","symbol","board_group","market_regime_at_decision","execution_regime",
      "entry_regime","market_source","market_cutoff","sub_reason","evidence_quality","epoch","lifecycle_state",
      "week","run_id_market","research_mode","research_version","verdict","rule_impact_cny","dedup_primary",
      "global_primary","event_key","rule_cny","global_cny","pending_reason","pending_note"];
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
    const cols=[["market_regime_at_decision","大盘"],["epoch","纪元"],["rule_id","规则"],
      ["sub_reason","子原因"],["board_group","板块"],["evidence_quality","证据"],["research_version","研究版本"],["pending_note","待评估原因"]];
    const filters=[];
    for(const [k,name] of cols) {
      const vals=[...new Set(events.map(r=>r[k]).filter(Boolean))].sort();
      if(!vals.length) continue;
      const select=menu([["","全部"+name],...vals.map(x=>[x,regimes[x]||x])],name);
      select.addEventListener("change",draw);
      filters.push([k,select]);bar.append(select);
    }
    const view=menu([["DAY","按交易日"],["WEEK","按自然周"],["REGIME_RUN","按连续波段"]],"时间单位");
    view.addEventListener("change",draw);
    bar.prepend(view);
    let rows=[];
    bar.append(btn("导出筛选明细",()=>download(csv(rows),"规则贡献_"+data.calendar[0]+"_"+data.calendar.at(-1)+".csv")));
    wrap.append(el("h2","规则贡献与覆盖"),ranges(data,load),bar,out,details);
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
          data.rule_intervals.map(x=>[x.rule_id+" "+(regimes[x.regime]||""),(x.start?.slice(0,10)||"既有版本")+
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
    wrap.append(fold);
    function drill(group) {
      details.replaceChildren(pageTable(["日期","标的","规则","子原因","证据","总账主项","贡献元 / 待评估原因"],group.map(r=>
        [r.trade_date,r.symbol||r.etf,r.rule_id,r.sub_reason,r.evidence_quality,r.global_primary?"是":"否",r.pending_note||r.rule_impact_cny])));
    }
    function draw(){
      rows=events.filter(r=>filters.every(([k,s])=>!s.value||s.value===r[k]));
      const rule=filters.some(([k,s])=>k==="rule_id" && s.value);
      const total=sum(rows),local=sum(rows,true);
      const pending=rows.filter(r=>r.global_primary && r.verdict==="PENDING");
      const missing=new Map();
      for (const r of pending) missing.set(r.pending_note,(missing.get(r.pending_note)||0)+1);
      const coverage=el("div",null,"actions");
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
        return [b,regimes[p.regime]||"跨日",p.sessions,g.length,v.n,v.positive,v.net];
      });
      const matrix=Object.entries(regimes).map(([key,label])=>{
        const g=rows.filter(r=>r.market_regime_at_decision===key),v=sum(g,rule);
        return [btn(label,()=>drill(g)),g.length,v.n,v.positive,v.net];
      });
      out.replaceChildren(el("p","跨规则总账 "+total.net+" 元 · "+total.n+" 个主项"+
        (rule?"　规则内 "+local.net+" 元":"")+"　证据未知 "+rows.filter(r=>r.evidence_quality==="UNKNOWN").length+" 条"),
        coverage,table(["决策日大盘","触发","主项","正向率","贡献（元）"],matrix),
        el("p",(rule?"以下采用规则内去重":"以下采用跨规则去重")+"，点击日期查看原始触发。贡献归属触发日。","muted"),
        pageTable(["区间","档位","交易日","触发","主项","正向率","贡献（元）"],list.reverse()));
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
  function center(api,base,range,impacts) {
    const wrap=el("details",null,"card policy-view"), form=el("div"), note=el("p",null,"muted"), job=el("div");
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
      function render(source){
        const draft=JSON.parse(JSON.stringify(source));
        const preview=el("div"),editor=el("div",null,"policy-fields");
        const reason=el("input");
        reason.placeholder="填写调整原因";reason.maxLength=200;
        let serial=0;
        const local=el("div");
        function update(){serial++; preview.replaceChildren();local.replaceChildren();}
        function number(obj,k,min,max,scale=100,nullable=false){
          const x=el("input");x.type="number"; const integer=scale===1; if(scale==="atr")scale=1; x.min=min;x.max=max;
          x.value=obj[k]==null?"":String(Number((Number(obj[k])*scale).toFixed(6)));
          x.step=integer?"1":"0.0001"; x.placeholder=nullable?"关闭":"必填";
          x.setAttribute("aria-label",k);
          x.addEventListener("input",()=>{
            obj[k]=x.value===""?(nullable?null:""):integer?Number(x.value):String(Number((Number(x.value)/scale).toFixed(6)));
            update();
          });return x;
        }
        function check(label,obj,k){
          const x=el("input"); x.type="checkbox";x.checked=obj[k];
          x.addEventListener("change",()=>{obj[k]=x.checked;update();});
          return field(label,x);
        }
        const caps=Object.entries(draft.caps).map(([reg,c])=>[regimes[reg],
          number(c,"slots",1,8,1),number(c,"total",10,95),number(c,"single",10,50),
          number(draft.chase_guard.max_day_gain,reg,0.5,10,100,true),
          number(draft.chase_guard.max_day_high_gain,reg,0.5,10,100,true)]);
        const cooldown=menu([["LEGACY_CONDITIONAL_EXEMPT","保留原有条件豁免"],["STRICT_SAME_DAY","当日一律冷却"],
          ["EXEMPT_NEW_STRENGTHEN","新起或加强豁免"],["DISABLED","关闭冷却"]],"止损冷却");
        cooldown.value=draft.cooldown;
        cooldown.addEventListener("change",()=>{draft.cooldown=cooldown.value;update();});
        editor.append(field("止损冷却",cooldown),check("震荡 MA20",draft,"range_ma20"),check("红灯叠加卖出",draft,"red_overlay"),
          check("价格偏离带",draft.band,"enabled"),field("下界（倍 ATR）",number(draft.band,"lower",0,1,"atr")),
          field("上界（倍 ATR）",number(draft.band,"upper",0,1,"atr")),
          check("跳过早盘转弱",draft.weak,"skip_morning"),check("转弱低于均价，缺均价用昨收",draft.weak,"check_price"),
          check("修复同时满足均价和昨收",draft.weak,"repair_requires_vwap_and_prev_close"));
        for(const slot of ["14:05","14:30"]){
          const x=el("input");x.type="checkbox";x.checked=draft.weak.late_repair_slots.includes(slot);
          x.addEventListener("change",()=>{
            draft.weak.late_repair_slots=draft.weak.late_repair_slots.filter(v=>v!==slot);
            if(x.checked)draft.weak.late_repair_slots.push(slot);
            draft.weak.late_repair_slots.sort();update();
          });
          editor.append(field(slot+" 修复",x));
        }
        const bar=el("div",null,"actions");
        async function simulate(mode){
          update();
          if (mode==="LOCAL" && impacts?.events) {
            const m=localImpact(impacts.events,draft);
            const count=obj=>Object.values(obj).reduce((a,b)=>a+b,0);
            local.append(el("p","已知入场主项 · 可评估 "+m.covered+" 条 · 证据不足或不适用 "+count(m.unknown)+
              " 条 · 单规则放行 "+count(m.releases)+" 条 · 已定价 "+m.priced+" 条"),
              el("p","规则净贡献变化 "+(m.delta==null?"待评估":m.delta+" 元")+"。仅扣除已放行的历史主项，其他门禁、实际成交和收紧后的新增拦截由事件回放检查。","muted"));
            if(count(m.releases))local.append(pageTable(["规则","单规则放行数"],Object.entries(m.releases)));
          }
          const res=await api(base+"/simulate","POST",{mode,policy:draft,start:range.start,end:range.end});
          runId=res.simulation_id; await poll();
        }
        bar.append(action("还原当前",()=>render(info.current)),action("载入默认值",()=>render(info.defaults)));
        if(info.simulations!==false) bar.append(action("局部评估",()=>simulate("LOCAL")),
          action("组合重放",()=>simulate("PORTFOLIO")));
        if(info.editable) bar.append(action("预览变更",async()=>{
            const rev=serial;
            const p=await api(base+"/preview","POST",{policy:draft});
            if(rev!==serial)return;
            preview.replaceChildren(el("p","预计 "+p.effective_date+" 09:00 生效 · "+(p.changed.map(k=>title[k]).join("、")||"与当前相同")+
              (p.replacing?" · 将替换 P"+p.replacing:"")+(p.deferred?" · 在途买单完成后应用":"")),
              el("p","现有持仓 "+(p.existing_positions.join("、")||"无")+"。仓位下调后等待自然退出。转弱和叠加卖出依原持仓版本能力执行，已有卖单保留。","muted"));
            if(p.allocation) preview.append(el("p","已占用 "+p.allocation.used+" 元 · 预占 "+p.allocation.pending+" 元"),
              table(["档位","剩余席位","剩余额度","下一笔预算"], Object.entries(p.allocation.regimes)
                .map(([r,v])=>[regimes[r],v.slots_remaining,v.room,v.next_budget])));
            if(!p.changed.length)return;
            preview.append(reason,action("确认预约",async()=>{
              await api(base,"POST",{policy:draft,preview_id:p.preview_id,reason:reason.value});
              await refresh();
            },"primary"));
          },"primary"));
        form.replaceChildren();
        if(info.scheduled){
          const p=info.scheduled;
          form.append(el("p","预约 P"+p.version+" · "+p.effective_date+" · "+p.reason+" "+(p.deferred||"")),
            action("载入预约配置",()=>render(p.policy)),action("撤销预约",async()=>{
              await api(base+"/cancel","POST",{version:p.version});await refresh();
            }));
        }
        if(info.editable || (info.compatible && info.simulations))form.append(table(["档位","席位","总仓 %","单只 %","现价涨幅 %","日高涨幅 %"],caps),
          el("p","追高阈值留空即关闭。单笔预算取均分额度、单只上限、可用现金和剩余仓位的最小值，剩余仓位须达本金 10%。","muted"),editor,bar,local,preview);
        else form.append(el("p",info.compatible?"当前仅开放只读追踪。":"当前账户版本仅供查看，需 v225 修订。"));
        if(info.fixed?.risk) {
          const fixed=el("details");
          fixed.append(el("summary","共享红灯阈值 · ETF、双账户和跟随器只读"),
            table(["字段","值"],Object.entries(info.fixed.risk).map(([k,v])=>[k,JSON.stringify(v)])));
          form.append(fixed);
        }
        if(info.history.length)form.append(pageTable(["版本","状态","计划日","实际提交","原因","操作"],
          info.history.map(h=>["P"+h.version,labels[h.status],h.effective_date,h.applied_at,h.reason,
            action("载入",()=>render(h.policy))])));
        note.textContent=info.revision+" · 生效 P"+info.version+(info.editable?"":" · 预约已关闭")+" · 08:55 截止。红灯五轮禁买、共享风险阈值、15% 暴露、500 万元成交额及个股双账户只读。";
      }
      render(info.current);
    }
    wrap.addEventListener("toggle",()=>{if(wrap.open&&!loaded)refresh().catch(e=>{note.textContent=e.message;});});
    return wrap;
  }
  window.StrategyPolicy={center,dimensions,sum,csv,localImpact};
})();
