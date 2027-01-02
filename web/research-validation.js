/* Standalone read-only research page. Never trigger collection or model calls. */
window.renderResearchValidation = async function({screen, api, apiRoot, isCurrent}) {
  const node = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text != null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  };
  const root = node("section",null,"admin-page research-page");
  const form = node("form"), status = node("p"), results = node("div");
  const regimes = {"":"全部市场",BULL_OFFENSE:"强势",RANGE_ROTATION:"震荡",BEAR_DEFENSE:"弱势",UNKNOWN:"数据不足"};
  const slots = ["09:35","10:05","10:35","11:05","13:05","13:35","14:05","14:30","14:50"];
  const views = {matrix:"研判矩阵",samples:"样本明细",outcomes:"后续收益",execution:"交易回执",reviews:"轮间复核",performance:"任务负荷"};
  const periods = {M5:"5 分钟",M15:"15 分钟",M30:"30 分钟",M60:"60 分钟",CLOSE:"当日收盘",
    NEXT_OPEN:"次日开盘",NEXT_0935:"次日 09:35",NEXT_CLOSE:"次日收盘",D3_CLOSE:"第三日收盘"};
  function add(name,label,options,defaultValue) {
    const el = node(options ? "select":"input"), wrap = node("label",label);
    el.name = name;
    if (options) Object.entries(options).forEach(([v,t])=>el.add(new Option(t,v)));
    else el.type="date";
    if(defaultValue) el.value=defaultValue;
    wrap.append(el);
    form.append(wrap);
  }
  add("view","查看",views);
  add("start","起始日"); add("end","截止日");
  add("target","对象",{sector:"板块",etf:"关注 ETF",control:"对照 ETF"});
  add("time_group","矩阵行",{slot:"九个时点",period:"四个时段"});
  add("cohort","取样",{"all":"逐轮",first:"同日首次"});
  add("schema","协议",{"":"全部协议","light-observation-v2":"轻轮 v2","light-v1":"轻轮 v1","legacy":"正式旧版","v1":"正式预测 v1"});
  add("regime","市场",regimes);
  add("slot","轮次",{"":"全部时点",...Object.fromEntries(slots.map(s=>[s,s]))});
  add("window","期限",periods,"M30");
  const search=node("button","查询"), download=node("button","导出 JSON"), excel=node("button","导出 Excel");
  excel.type=download.type="button";
  form.append(search,download,excel);
  root.append(node("p","大盘与穿透研究 · 只读验证","admin-page__eyebrow"),node("h1","AI 研判验证"),
    node("p","按交易分钟对齐。14:50 单列风险预警。仅终值进入收益统计，主期限与评价规则齐备后展示命中率。"),form,status,results);
  screen.replaceChildren(root);
  const titles={trade_date:"交易日",slot:"时点",regime:"环境",schema_version:"协议",samples:"样本",days:"交易日",valid:"终值",
    coverage:"到期覆盖率",participation:"参与率",worst:"最大不利变动",positive:"正收益占比",negative:"负收益占比",waiting:"待源",pending:"未到期",excluded:"无效窗口",
    continuation:"转弱延续率",false_alarm:"误报率",lead_minutes:"首次领先分钟",sim_status:"模拟状态",follow_status:"实盘跟随",first_fill:"首次成交",cycle_realized:"周期已实现损益",cycle_fees:"周期费用",exit_reasons:"退出原因",mfe:"最大有利变动",mae:"最大不利变动",
    equal_sector:"板块等权",valid_days:"有效天数",day_mean:"日均收益",best_rate:"同池最优率",beat_rate:"跑赢市场",tracking_mean:"平均跟随差",selection_mean:"平均同池超额",
    scored:"已评判",accuracy:"命中率",median_return:"收益中位数",mean_return:"平均收益",precision:"预警精确率",recall:"召回率",
    missing:"缺失",provisional:"待确认",unknown:"未知",tier:"风险层",baseline:"观察时状态",target_key:"对象",name:"板块",
    direction:"预测",horizon:"主期限",state:"核验状态",gain:"收益",relative:"相对收益",pool_excess:"同池超额",rank:"排名",
    admitted:"正式入池",confirmed:"正式确认",phase:"正式状态",sector_id:"板块编号",reason:"复核结果",mode:"模式",replaced:"被替换方向",kind:"类型",
    seconds:"耗时（秒）",sectors:"板块",input_bytes:"输入字节",output_bytes:"输出字节",returned:"返回数",omitted:"未入选"};
  const fields={matrix:"slot regime schema_version days samples valid coverage participation scored accuracy median_return positive negative mean_return equal_sector valid_days day_mean worst best_rate beat_rate tracking_mean selection_mean unknown provisional missing pending waiting excluded tier baseline precision recall false_alarm continuation",
    samples:"trade_date slot regime name target_key direction horizon state gain",outcomes:"trade_date slot name target_key state gain relative pool_excess rank mfe mae sim_status",
    execution:"trade_date slot name target_key sim_status follow_status first_fill cycle_realized cycle_fees exit_reasons",
    reviews:"trade_date slot sector_id mode rank reason admitted phase confirmed lead_minutes replaced",performance:"trade_date slot kind sectors returned omitted input_bytes output_bytes seconds"};
  function matrix(rows,q) {
    const display=v=>v==null?"—":(Number(v)*100).toFixed(2)+"%";
    const columns=Object.keys(regimes).filter(k=>k && (!q.get("regime") || q.get("regime")===k));
    const table=node("table",null,"research-matrix"), head=node("tr");
    head.append(node("th","交易时点"));
    for(const k of columns) head.append(node("th",regimes[k]));
    table.append(head);
    const grouped=q.get("time_group")==="period";
    const lines=grouped?["早盘","午间","午后","尾盘"]:slots.filter(s=>!q.get("slot") || q.get("slot")===s);
    for(const s of lines) {
      const tr=node("tr"), label=s<"11:00"?"早盘":s<"13:30"?"午间":s<"14:30"?"午后":"尾盘";
      tr.append(node("th",grouped?s:label+" "+s));
      for(const k of columns) {
        const cell=node("td"), matches=rows.filter(r=>r.slot===s && r.regime===k);
        if(!matches.length) cell.textContent="—";
        for(const r of matches) {
          const summary=node("div");
          const risk=s==="14:50" || r.baseline!=null;
          const tier=["持仓","待单","活动已转弱","其他活动","其余转弱"][r.tier];
          summary.append(node("strong",r.schema_version+(risk?" · "+(tier||"未分层")+" · "+r.baseline:"")),
            node("div",r.valid+" / "+r.samples+" 条 · "+r.days+" 日 · 覆盖 "+display(r.coverage)),
            node("div","中位收益 "+display(r.median_return)+" · 最大不利 "+display(r.worst)),
            node("div",risk?(r.baseline==="WEAKENING"?"转弱延续 "+display(r.continuation):
              "精确率 "+display(r.precision)+" · 召回 "+display(r.recall)):
              "命中 "+display(r.accuracy)+" · 正收益 "+display(r.positive)));
          cell.append(summary);
        }
        tr.append(cell);
      }
      table.append(tr);
    }
    results.append(table,node("h2","统计明细"));
  }
  let seq=0;
  async function load(offset=0) {
    const id=++seq, q=new URLSearchParams(new FormData(form)), view=q.get("view");
    q.delete("view");q.set("offset",String(offset));
    status.textContent="正在读取已保存的验证结果…";
    excel.disabled=download.disabled=true;
    try {
      const data=await api(apiRoot+"/research-validation/"+view+"?"+q);
      if (!isCurrent() || id!==seq) return;
      results.replaceChildren();
      if(!data.enabled || !data.rows.length) {
        status.textContent=data.enabled?"当前条件下暂无样本。":"验证展示尚未启用。";
        return;
      }
      status.textContent="评价版本 "+data.evaluation_version+" · "+data.as_of+" · 点击行末查看证据与追踪编号";
      if(view==="matrix") matrix(data.rows,q);
      const table=node("table"), head=node("tr"), keys=fields[view].split(" ");
      keys.forEach(k=>head.append(node("th",titles[k])));head.append(node("th","追踪"));table.append(head);
      for (const r of data.rows) {
        const tr=node("tr");
        for(const k of keys) {
          let v=r[k];
          if(k==="regime") v=regimes[v]||v;
          if(v!=null && ["equal_sector","day_mean","best_rate","beat_rate","tracking_mean","selection_mean","coverage","positive","negative","continuation","false_alarm","participation","worst","mae","mfe","accuracy","gain","median_return","mean_return","precision","recall","relative","pool_excess"].includes(k)) v=(100*Number(v)).toFixed(2)+"%";
          tr.append(node("td",v??"—"));
        }
        const details=node("details"),cell=node("td");
        details.append(node("summary","详情"),node("pre",JSON.stringify(r,null,2)));cell.append(details);tr.append(cell);table.append(tr);
      }
      results.append(table);
      for(const [n,t] of [[offset-100,"上一页"],[offset+100,"下一页"]]){
        if(n<0 || (n>offset&&!data.more)) continue;
        const b=node("button",t); b.onclick=()=>load(n);results.append(b);
      }
      excel.disabled=download.disabled=false;
      excel.onclick=async()=>{
        excel.disabled=true;
        try {
          const blob=await api(apiRoot+"/research-validation/"+view+"?"+q+"&format=xlsx","GET",undefined,"blob");
          if (!isCurrent() || id!==seq) return;
          const a=node("a");
          a.href=URL.createObjectURL(blob);a.download="research-"+view+".xlsx";a.click();
          setTimeout(()=>URL.revokeObjectURL(a.href),1000);
        } catch(e) { if(isCurrent()&&id===seq) status.textContent="导出失败 · "+e.message; }
        finally { if(id===seq) excel.disabled=false; }
      };
      download.onclick=()=>{
        const a=node("a");
        a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));
        a.download="research-"+view+".json";a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
      };
    } catch(e) {if(isCurrent() && id===seq) status.textContent="读取失败 · "+e.message;}
  }
  form.onsubmit=e=>{e.preventDefault();load();};
  return load();
};
