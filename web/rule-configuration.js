"use strict";
(() => {
  const kinds={policy:"可调参数", "etf-exit":"ETF 门限", "stock-exit":"个股门限",module:"模块开关",fixed:"固定规则"};
  const fieldNames={top_n:"成分股数量",adv5_min_cny:"近 5 日均额下限（元）",mainboard_chase_gain:"主板禁追高上限",growth_chase_gain:"创业板 / 科创板禁追高上限",
    max_quote_age_seconds:"报价最大时延（秒）",max_stock_etf_skew_seconds:"股基报价最大时差（秒）",mainboard_soft_pen_gain:"主板软扣分起点",
    growth_soft_pen_gain:"创业板 / 科创板软扣分起点",soft_penalty_points:"软扣分（分）",sampling_window_seconds:"采样窗口（秒）",
    max_receive_latency_seconds:"最大接收时延（秒）",max_quote_book_skew_seconds:"报价与盘口最大时差（秒）",max_pair_source_skew_seconds:"配对源最大时差（秒）",weights:"打分权重",r2_reasons:"R2 切换原因",
    anchor_cap:"首仓锚价封顶",wait_recovery:"超价等待回带",high_vwap:"高位偏离均价（观察）",pulse_support:"量价脉冲支撑（观察）",
    max_anchor_gap_morning:"早盘封顶偏离",max_anchor_gap_intraday:"盘中封顶偏离",wait_seconds:"等待秒数",recheck_samples:"独立确认帧数"};
  const reasonNames={LIMIT_LOCKED:"封板不可买",CHASE_GUARD:"禁追高",NO_ASK:"无卖盘",THIN_BOOK:"盘口不足",LIMIT_POLICY:"涨停价限买"};
  function el(tag,text,cls){const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;}
  function button(text,fn,cls){const n=el("button",text,cls);n.type="button";n.addEventListener("click",fn);return n;}
  function href(scope,id){return "#rules/"+scope+"/"+encodeURIComponent(id);}
  let feedback=null;
  function reset(){feedback=null;}
  function restore(scope,screen){
    if(feedback?.scope!==scope)return;
    const a=screen.querySelector('.rule-config-link[href="'+href(scope,feedback.id)+'"]');
    reset();
    if(!a)return;
    for(let parent=a.closest("details");parent;parent=parent.parentElement?.closest("details"))parent.open=true;
    a.focus({preventScroll:true});a.scrollIntoView({block:"center"});
  }
  function link(scope,rule,label="规则与参数 →",range){
    const id=typeof rule==="string"?rule:rule.rule_id;
    const a=el("a",label,"rule-config-link");a.href=href(scope,id);
    a.setAttribute("aria-label",typeof rule==="string"?label:rule.name+(label?" · "+label:""));
    if(rule.triggers!=null)a.addEventListener("click",e=>{
      if(e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
      const dates=range?.start&&range?.end?range.start+" 至 "+range.end+" · ":"";
      const fmtCny=v=>Number(v).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});
      const amount=rule.net_impact_cny==null||!rule.decided?"待评估":fmtCny(rule.net_impact_cny)+" 元";
      const split=rule.decided&&rule.avoided_risk_cny!=null&&rule.missed_profit_cny!=null
        ?"（规避 +"+fmtCny(rule.avoided_risk_cny)+" / 丢失 "+fmtCny(rule.missed_profit_cny)+"）":"";
      feedback={scope,id,range,text:dates+"触发 "+rule.triggers+" 次 · 已判定 "+(rule.decided||0)+" 次 · "+
        (rule.diagnostic?"诊断项":"单规则")+"估算净贡献 "+amount+split};
    });
    return a;
  }
  function strategies(scope){
    const row=el("nav",null,"rule-strategy-links");row.setAttribute("aria-label","策略规则入口");
    row.append(el("span","策略规则","muted"));
    const items=scope==="etf"?[["ETF_AI_RESEARCH","旧规则 · AI"],["ETF_RULE_RESEARCH","新规则 · 打分"],["ETF_EXIT_THRESHOLDS","止盈止损"],["ETF_FULL_POLICY","全部交易参数"]]:
      [["STK_TRACK_ETF","母 ETF"],["STK_TRACK_TOP_WEIGHT","第一权重股"],["STK_TRACK_PURE","纯穿透"],["STK_TRACK_FUSED","融合榜"],["STK_EXIT_STOP_AND_TRAIL","个股退出门限"]];
    for(const [id,name] of items)row.append(link(scope,id,name));return row;
  }
  const percent=value=>Number((Number(value)*100).toFixed(4))+"%";
  const modeNames={off:"关闭",observe:"观察",paper:"模拟",drain:"清退",shadow:"影子",on:"开启"};
  // 长标识截断展示，完整值留在 title，可一键复制；复制不可用时就地展开。
  function idChip(value){const s=String(value??"");if(!s)return el("span","—","muted");
    const wrap=el("span",null,"id-chip"),label=el("span",s.length<=14?s:s.slice(0,8)+"…"+s.slice(-4),"id-text tabular");label.title=s;wrap.append(label);
    if(s.length>14){const copy=el("button","复制","id-copy");copy.type="button";copy.title="复制完整标识";
      copy.addEventListener("click",async()=>{try{if(typeof navigator!=="undefined"&&navigator.clipboard?.writeText)await navigator.clipboard.writeText(s);else label.textContent=s;}catch{label.textContent=s;}});
      wrap.append(copy);}
    return wrap;}
  // 折叠的「口径与技术字段」：方法学长句、版本号、原始字段统一下沉。
  function techFold(summaryText,testid){const fold=el("details",null,"tech-fold");if(testid)fold.setAttribute("data-testid",testid);
    const body=el("div",null,"fold-body");fold.append(el("summary",summaryText),body);return {fold,body};}
  function indicators(rows){
    const values=el("dl",null,"rule-config-values");
    for(const [name,value] of rows){
      const row=el("div");row.append(el("dt",name),el("dd",value));values.append(row);
    }
    return values;
  }
  function stockIndicators(r,research){
    const rows=[];
    for(const k of r.config.fields){
      const value=research?.[k];
      if(k==="weights"&&value){
        const {E,Q,F,right_floor}=value;
        rows.push(["穿透分 E","权重排名 "+percent(E.W)+" · 调整后相对涨幅 "+percent(E.R_adj)+" · 量价分 "+percent(E.Q)],
          ["量价分 Q","成交额比排名 "+percent(Q.V)+" · 日内位置 "+percent(Q.D)+" · 站上均价加 "+Q.above_vwap+" 分"]);
        if(r.rule_id==="STK_TRACK_FUSED")rows.push(["融合分 F","穿透分 "+percent(F.E)+" · 右侧分 "+percent(F.L)+" · 右侧分下限 "+right_floor]);
      }else rows.push([fieldNames[k]||k,readable(k,value)]);
    }
    return indicators(rows);
  }
  function riskIndicators(s){
    if(!s)return el("p","当前修订未提供红灯阈值。");
    return indicators([["禁买轮次",s.blocked_slots.join("、")],["采样间隔",s.interval_seconds+" 秒"],
      ["条件 A 起点",s.a_from+" · 连续 "+s.a_samples+" 次"],["市场 / 板块上涨占比",percent(s.a_up_ratio)+" / "+percent(s.a_board_up_ratio)],
      ["恐慌跌停家数 / 上涨占比",s.a_panic_limit_down+" 家 / "+percent(s.a_panic_up_ratio)],
      ["条件 B 起点",s.b_from],["市场 / 板块回落幅度",percent(s.b_drop)+" / "+percent(s.b_board_drop)],
      ["板块窗口 / 上限",s.b_board_window_minutes+" 分钟 / "+percent(s.b_board_ceiling)],["锁定时间",s.lock_minutes+" 分钟"],
      ["解除 A 上涨占比 / B 反弹",percent(s.release_a_up_ratio)+" / "+percent(s.release_b_rebound)],
      ["最少覆盖 / 时效",s.min_breadth_count+" 家 / "+s.fresh_seconds+" 秒"]]);
  }
  function readable(key,value){
    if(value==null)return "未提供";
    if(key.endsWith("_gain"))return Number((Number(value)*100).toFixed(4))+"%";
    if(Array.isArray(value))return value.map(v=>reasonNames[v]||v).join("、");
    return typeof value==="number"||key.endsWith("_cny")?Number(value).toLocaleString("zh-CN"):String(value);
  }
  async function directory({screen,api,apiRoot,scope,ruleId,isCurrent,navigate,head}){
    const host=el("div",null,"rule-config-directory"),notice=el("p","正在读取规则目录…","muted");
    host.setAttribute("data-testid","rule-directory");
    screen.append(host);host.append(notice);
    let data;
    try{data=await api(apiRoot+"/rule-configuration?scope="+scope);}
    catch(e){if(isCurrent()){if(head){head.conclText.textContent="规则目录读取失败";head.badge.textContent="待核验";head.badge.className="status-badge badge-pending";}
      host.replaceChildren(el("p",e.message,"message"),button("重新读取",()=>{host.remove();directory({screen,api,apiRoot,scope,ruleId,isCurrent,navigate,head});}));}return;}
    if(!isCurrent())return;
    // 页头 KPI / 结论 / 徽标所需的生效版本与模块状态；读取失败时降级为待核验，不阻塞目录。
    let summary=null;
    try{summary=await api(apiRoot+(scope==="etf"?"/strategy-policy":"/module-policies"));}catch(e){summary=null;}
    if(!isCurrent())return;
    const stock=scope==="stock";
    function paintHead(){
      if(!head)return;
      const {conclText,badge,kpis}=head;
      const setBadge=(word,tone)=>{badge.textContent=word;badge.className="status-badge"+(tone?" badge-"+tone:"");};
      kpis.replaceChildren();
      const metric=(label,testid,value,tone)=>{const box=el("section",null,"admin-metric");box.setAttribute("data-testid",testid);
        box.append(el("p",label,"admin-metric__label"),el("strong",value??"—","admin-metric__value tabular"+(tone?" "+tone:"")));kpis.append(box);};
      if(stock){
        const b=summary?.book,dual=summary?.modules?.stock_dual,pen=summary?.modules?.stock_penetration;
        if(!summary){conclText.textContent="策略状态待核验";setBadge("待核验","pending");
          metric("个股门限","stock-policy-kpi-threshold");metric("两轨持仓","stock-policy-kpi-positions");
          metric("未结委托","stock-policy-kpi-orders");metric("双账户","stock-policy-kpi-dual");return;}
        const abnormal=[dual,pen].some(m=>m&&(["DRAINING_STUCK","CONFIG_SYNC_DEGRADED","INFRA_UNAVAILABLE"].includes(m.lane_state)||m.receipt?.detail?.error));
        const pending=[dual,pen].some(m=>m?.pending);
        const pos=b?.positions??0;
        metric("个股门限","stock-policy-kpi-threshold",window.StrategyPolicy.thresholdLabel(summary.threshold_version));
        metric("两轨持仓","stock-policy-kpi-positions",pos+" 笔");
        metric("未结委托","stock-policy-kpi-orders",(b?.orders??0)+" 笔");
        metric("双账户","stock-policy-kpi-dual",modeNames[dual?.current?.mode]||"关闭",abnormal?"abnormal":pending?"pending":"");
        if(abnormal){conclText.textContent="模块异常 · 持仓 "+pos+" 笔";setBadge("异常","abnormal");}
        else if(pending){conclText.textContent="变更待回执 · 持仓 "+pos+" 笔";setBadge("待回执","pending");}
        else{conclText.textContent="穿透"+(pen?.current?.enabled?"开启":"关闭")+" · 双账户"+(modeNames[dual?.current?.mode]||"关闭")+" · 持仓 "+pos+" 笔";setBadge(!pen?.current?.enabled&&dual?.current?.mode==="off"?"已关闭":"运行中","");}
      }else{
        if(!summary){conclText.textContent="策略状态待核验";setBadge("待核验","pending");
          metric("生效策略","policy-kpi-version");metric("待生效","policy-kpi-scheduled");
          metric("规则目录","policy-kpi-rules");metric("可调参数","policy-kpi-editable");return;}
        const editable=data.rules.filter(r=>r.config.editor!=="fixed").length;
        metric("生效策略","policy-kpi-version","P"+summary.version);
        metric("待生效","policy-kpi-scheduled",summary.scheduled?"P"+summary.scheduled.version:"无",summary.scheduled?"pending":"");
        metric("规则目录","policy-kpi-rules",data.rules.length+" 项");
        metric("可调参数","policy-kpi-editable",editable+" 项");
        if(summary.scheduled){conclText.textContent="P"+summary.version+" 生效 · P"+summary.scheduled.version+" 待生效";setBadge("待生效","pending");}
        else if(!summary.editable){conclText.textContent="P"+summary.version+" 生效 · 预约已关闭";setBadge("只读","pending");}
        else{conclText.textContent="P"+summary.version+" 生效 · "+data.rules.length+" 项规则 · "+editable+" 项可调";setBadge("生效中","");}
      }
    }
    paintHead();
    const search=el("input"),filter=el("select"),bar=el("div",null,"rule-config-toolbar");
    search.type="search";search.placeholder="搜索规则、指标或编号";search.setAttribute("aria-label","搜索规则");search.setAttribute("data-testid","rule-search");
    filter.setAttribute("aria-label","规则配置类型");filter.setAttribute("data-testid","rule-filter");
    for(const [id,label] of [["","全部规则"],["editable","可调整"],["fixed","固定规则"]]){const opt=el("option",label);opt.value=id;filter.append(opt);}
    const count=el("span",null,"muted"),list=el("nav",null,"rule-config-list"),detail=el("section",null,"rule-config-detail");
    count.setAttribute("data-testid","rule-count");list.setAttribute("data-testid","rule-list");detail.setAttribute("data-testid","rule-detail");
    list.setAttribute("aria-label","与规则追踪对应的配置目录");detail.setAttribute("aria-label","规则指标与配置");
    const layout=el("div",null,"rule-config-layout");layout.append(list,detail);
    bar.append(search,filter,count);
    const cal=techFold("口径与技术字段",stock?"stock-policy-caliber":"policy-caliber");
    function paintCaliber(r){
      const body=cal.body;body.replaceChildren();
      body.append(el("p","按规则追踪的名称与编号查找。选择规则即可查看指标、调整参数并核对生效版本。固定规则只读；可调参数经预览与确认后于交易日 09:00 盘前生效，08:55 截止。"));
      const t=el("table"),b=el("tbody");
      const row=(k,v)=>{const tr=el("tr"),kd=el("td",k),vd=el("td");if(v&&typeof v==="object")vd.append(v);else vd.textContent=v??"—";tr.append(kd,vd);b.append(tr);};
      row("作用域",scope);
      row("规则目录",data.rules.length+" 项");
      row("当前选中",r?idChip(r.rule_id):"未选择");
      row("配置类型",r?(kinds[r.config.editor]+" · "+r.config.editor):"—");
      row("原始字段",r?((r.config.fields||[]).join("、")||"无"):"—");
      if(!stock&&summary){row("策略修订",idChip(summary.revision));row("生效策略","P"+summary.version);row("待生效",summary.scheduled?"P"+summary.scheduled.version:"无");row("预约截止","08:55");}
      if(stock&&summary){
        row("研究版本",summary.research?.strategy_version||"未提供");
        row("个股门限",window.StrategyPolicy.thresholdLabel(summary.threshold_version));
        const frozen=summary.book?.frozen_version;
        row("实验冻结门限",frozen==null?"未建账":window.StrategyPolicy.thresholdLabel(frozen));
      }
      t.append(b);const wrap=el("div",null,"admin-table-wrap");wrap.append(t);body.append(wrap);
    }
    host.replaceChildren(bar,layout,cal.fold);
    let selection=ruleId||"",serial=0;
    function draw(){
      const q=search.value.trim().toLowerCase();
      const rows=data.rules.filter(r=>(!q||[r.name,r.rule_id,r.condition,r.category_label,r.config.group,...(r.config.fields||[]).map(k=>fieldNames[k]||k)].join(" ").toLowerCase().includes(q))&&
        (!filter.value||(filter.value==="fixed") === (r.config.editor==="fixed")));
      count.textContent=rows.length+" / "+data.rules.length+" 项";
      list.replaceChildren();let category="";
      const grouped=[...new Set(rows.map(r=>r.category_label))].flatMap(c=>rows.filter(r=>r.category_label===c));
      for(const r of grouped){
        if(category!==r.category_label){category=r.category_label;list.append(el("h3",category));}
        const a=link(scope,r,"");a.className="rule-config-item";
        a.append(el("strong",r.name),el("span",kinds[r.config.editor]+" · "+r.rule_id,"muted"));
        if(selection===r.rule_id)a.setAttribute("aria-current","true");
        a.addEventListener("click",e=>{
          if(e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
          e.preventDefault();history.replaceState(null,"",href(scope,r.rule_id));
          if(selection!==r.rule_id)select(r.rule_id,true);
          else detail.scrollIntoView?.({block:"start"});
        });list.append(a);
      }
      if(!rows.length)list.append(el("p","没有匹配的规则，请更换关键词。","muted"));
    }
    async function select(id,focus=false){
      const token=++serial;selection=id;draw();
      const r=data.rules.find(r=>r.rule_id===id);
      paintCaliber(r||null);
      if(!r){detail.replaceChildren(el("h2",id?"未找到这条规则":"选择一条规则"),el("p",id?"请从左侧目录选择当前版本的规则。":"左侧名称与股票研究规则追踪一致，固定规则与可调参数分别标注。","muted"));return;}
      const current=()=>isCurrent()&&serial===token;
      const heading=el("h2",r.name);heading.tabIndex=-1;
      const editor=el("div",null,"rule-config-editor");
      const kind=el("span",kinds[r.config.editor],"rule-config-kind kind-"+r.config.editor);kind.setAttribute("data-testid","rule-kind");
      const condition=el("p",r.condition,"rule-config-condition");condition.setAttribute("data-testid","rule-condition");
      detail.replaceChildren(el("p",r.category_label+" · "+r.rule_id,"eyebrow"),heading,kind,condition);
      const origin=feedback?.scope===scope&&feedback.id===id?feedback:null;
      if(origin)detail.append(el("p",origin.text,"rule-config-feedback"));
      detail.append(editor);
      // Keep the page header and search visible when opening a deep link.
      const item=list.querySelector?.('[aria-current="true"]');
      if(item){
        const row=item.getBoundingClientRect(),box=list.getBoundingClientRect();
        if(row.top<box.top||row.bottom>box.bottom)list.scrollTop+=row.top-box.top-(box.height-row.height)/2;
      }
      if(focus){
        heading.focus?.({preventScroll:true});
        const top=detail.getBoundingClientRect().top;
        if(top<80||top>window.innerHeight/2)detail.scrollIntoView({block:"start"});
      }
      const cfg=r.config;
      // Scope every asynchronous read and edit to this selection and login session.
      const scopedApi=async(...args)=>{
        if(!current())throw Error("页面已切换，请重新打开规则");
        const value=await api(...args);
        if(!current())throw Error("页面已切换，请重新打开规则");
        if(value&&args[0]===apiRoot+(stock?"/module-policies":"/strategy-policy")&&(args[1]||"GET")==="GET"){
          summary=value;
          paintHead();
          paintCaliber(r);
        }
        return value;
      };
      try{
        if(cfg.editor==="policy"){
          if(cfg.note)editor.append(el("p",cfg.note,"muted"));
          const form=window.StrategyPolicy.center(scopedApi,apiRoot+"/strategy-policy",origin?.range||{},null,cfg);editor.append(form);form.open=true;
          if(id==="WEAK_CONFIRMATION_HOLD")editor.append(link("etf","ETF_OVERNIGHT_REVIEW","隔夜止损复核与保护线"));
          if(id==="SKIP_ADD_EXTREME_PANIC")editor.append(link("etf","ETF_STAGED_ENTRY","分批开关与适用档位"));
        }else if(cfg.editor==="module"){
          editor.append(window.StrategyPolicy.modules(scopedApi,apiRoot,scope,navigate,{key:cfg.group}));
        }else if(cfg.editor==="etf-exit"||cfg.editor==="stock-exit"){
          await (cfg.editor==="etf-exit"?window.renderExitThresholds:window.renderStockExitThresholds)({screen:editor,api:scopedApi,apiRoot,isCurrent:current});
        }else{
          editor.append(el("p",cfg.note,"rule-config-fixed"));
          if(scope==="stock"&&cfg.fields.length){
            const info=summary||await scopedApi(apiRoot+"/module-policies");
            editor.append(el("h3","当前研究指标 · "+(info.research?.strategy_version||"未提供")),stockIndicators(r,info.research));
          }
          if(id==="ETF_RULE_RESEARCH"&&r.metrics){
            const m=r.metrics,w=m.weights;
            editor.append(el("h3","打分权重 · "+m.version),indicators([
              ["板块",percent(w.sector)],["新闻",percent(w.news)],["载体",percent(w.carrier)],["流动性",percent(w.liquidity)],
              ["T+1",percent(w.t1)],["最少覆盖",percent(m.min_coverage)],["新起上涨占比",percent(m.new_up_ratio)],
              ["加强上涨占比",percent(m.strengthen_up_ratio)],["最多 ETF",m.max_etfs]]));
          }
          if(scope==="etf"&&["RED_EARLY_BLOCK","PRE_ADMISSION_UNREADY"].includes(id)){
            const info=summary||await scopedApi(apiRoot+"/strategy-policy");
            editor.append(el("p","生效策略 P"+info.version+" · "+info.revision,"muted"));
            if(id==="PRE_ADMISSION_UNREADY")editor.append(el("p","配对暴露下限 "+Number(info.fixed.exposure)*100+"% · 近 5 日均额下限 "+Number(info.fixed.turnover).toLocaleString("zh-CN")+" 元"));
            else editor.append(riskIndicators(info.sys_risk));
          }
          const related=el("div",null,"rule-strategy-links");
          if(scope==="stock")related.append(link("stock","STK_PIPELINE","管理研究流水线"),link("stock","STK_EXIT_STOP_AND_TRAIL","修改个股退出门限"));
          if(id==="STK_UPSTREAM_RED_OR_LIMIT")related.append(button("ETF 规则目录",()=>navigate("strategy-policy")));
          if(["PRE_ADMISSION_UNREADY","STK_PARENT_ETF_UNREADY"].includes(id))related.append(button("ETF 映射与白名单",()=>navigate("etf-mapping")));
          if(id==="PRIORITY_DEMOTION_UNFILLED")related.append(link("etf","PRIORITY_DEMOTION_BLOCK","现行顺位硬拦截"));
          if(id==="ETF_AI_RESEARCH")related.append(link("etf","ETF_FULL_POLICY","调整交易参数"),link("etf","ETF_EXIT_THRESHOLDS","修改退出门限"));
          editor.append(related);
        }
      }catch(e){if(current())editor.append(el("p","读取失败："+e.message,"message"),button("重试",()=>select(id)));}
    }
    search.addEventListener("input",draw);filter.addEventListener("change",draw);
    await select(selection||(scope==="etf"?"CHASE_DAY_GAIN":"STK_EXIT_STOP_AND_TRAIL"),!!ruleId&&window.matchMedia?.("(max-width:1280px)").matches);
  }
  function route(hash){const m=/^#rules\/(etf|stock)\/([A-Z0-9_]+)$/.exec(hash||"");return m?{scope:m[1],ruleId:m[2]}:null;}
  window.RuleConfiguration={directory,link,strategies,route,reset,restore};
})();
