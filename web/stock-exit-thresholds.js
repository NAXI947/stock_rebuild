"use strict";
window.renderStockExitThresholds = async function({screen, api, apiRoot, isCurrent}) {
  const base = apiRoot + "/stock-exit-thresholds";
  const boards = {MAINBOARD:"主板", CHINEXT:"创业板", STAR:"科创板"};
  const regimes = {BEAR_DEFENSE:"弱势防御", RANGE_ROTATION:"震荡轮动", BULL_OFFENSE:"强势进攻"};
  const fields = {sl:"硬止损", gain1:"一级启动", trail1:"一级回撤", gain2:"二级启动", trail2:"二级回撤", limit_up_break:"炸板回撤"};
  const el = (tag, text="", cls="") => {
    const node = document.createElement(tag);
    node.className = cls;
    node.textContent = text;
    return node;
  };
  const root = el("div","","admin-page data-updates-page exit-thresholds-page");
  const notice = el("p","","exit-submit-hint");
  notice.setAttribute("role","status");
  let busy=false, data, revision=0;
  function button(label, fn) {
    const b=el("button",label,"ui-button admin-button");
    b.type="button";
    b.addEventListener("click",async()=>{
      if (busy || !isCurrent()) return;
      busy=true;
      notice.textContent="";
      try { await fn(); }
      catch(e) { notice.textContent=e.message; notice.scrollIntoView?.({block:"nearest"}); }
      finally { busy=false; }
    });
    return b;
  }
  function card(title) {
    const section=el("section","","admin-card");
    const head=el("div","","admin-card__header"), body=el("div","","admin-card__body");
    head.append(el("h2",title));
    section.append(head,body);
    root.append(section);
    return body;
  }
  function table(labels, rows) {
    const wrap=el("div","","admin-table-wrap"), t=el("table","","admin-table");
    for (const [i,row] of [labels,...rows].entries()) {
      const tr=el("tr");
      for (const [index,v] of row.entries()) {
        const td=el(i?"td":"th");
        if(v?.className==="exit-threshold-input")td.dataset.field=labels[index];
        if (v && typeof v==="object") td.append(v);
        else td.textContent=v??"—";
        tr.append(td);
      }
      t.append(tr);
    }
    wrap.append(t);
    return wrap;
  }
  const pct=v=>Number((Number(v)*100).toFixed(6));
  const version=v=>v?"v"+v.version:"未配置";
  function paint(source) {
    if (!isCurrent()) return;
    revision++;
    notice.textContent="";
    const draft=JSON.parse(JSON.stringify(source));
    const preview=el("div");
    const active=data.current?.parameters || data.template;
    root.replaceChildren(el("h1","个股止盈止损门限"),
      el("p","研究验证 · 未接入实盘　当前 "+(data.current?version(data.current):"模拟模板 V1")+"　待生效 "+(data.pending?version(data.pending):"无")+" "+(data.pending?.effective_date||"")),
      el("p","交易日 08:55 前预约当日生效，09:00 起由个股任务应用。已入场样本沿用原版本。保本增幅 0.3%，T+1 14:50 时间退出，受阻追踪至 T+3。","muted"));
    const editor=card("按板别与档位设置百分比（%）");
    const rows=[];
    const reason=el("input","","exit-threshold-reason"), check=el("input"), label=el("label","","exit-threshold-confirm");
    reason.name="reason"; reason.placeholder="修改原因（必填，最多 300 字）"; reason.maxLength=300;
    check.type="checkbox"; check.name="confirm";
    const confirmation=el("span");
    label.append(check,confirmation);
    let reviewed=null;
    const submit=button("提交新门限",async()=>{
      if (!reviewed) throw Error("请先预览影响");
      if (!reason.value.trim()) throw Error("请填写修改原因");
      if (!check.checked) throw Error("请勾选确认");
      const date=reviewed.effective_date;
      const inputs=[...rows.flatMap(row=>row.slice(2)),reason,check,submit];
      inputs.forEach(input=>input.disabled=true);
      let saved;
      try {
        saved=await api(base,"POST",{parameters:draft,reason:reason.value.trim(),preview_id:reviewed.preview_id});
      } finally {
        inputs.forEach(input=>input.disabled=false);
        invalidate();
      }
      const message="已保存 v"+saved.version+"，计划于 "+date+" 09:00 起生效";
      try { await load(); }
      catch { throw Error(message+"。重新读取失败，请刷新页面核对"); }
      notice.textContent=message;
      notice.scrollIntoView?.({block:"nearest"});
    });
    submit.className+=" ui-button--primary";
    function invalidate(){
      reviewed=null;
      check.checked=false;
      check.disabled=submit.disabled=true;
      confirmation.textContent="我已核对预览，确认提交";
      preview.replaceChildren();
      notice.textContent="请先预览影响，再填写修改原因并勾选确认。";
    }
    invalidate();
    for (const [b,board] of Object.entries(boards)) {
      for (const [r,regime] of Object.entries(regimes)) {
        rows.push([board,regime,...Object.keys(fields).map(k=>{
          const input=el("input","","exit-threshold-input");
          input.name=[b,r,k].join(".");
          input.inputMode="decimal";
          input.value=String(pct(draft[b][r][k]));
          input.setAttribute("aria-label",board+regime+fields[k]+"百分比");
          input.addEventListener("input",()=>{
            const raw=input.value.trim();
            draft[b][r][k]=/^\d{1,2}(\.\d{1,4})?$/.test(raw)?(Number(raw)/100).toFixed(6):null;
            input.classList.toggle("is-changed",Number(draft[b][r][k])!==Number(active[b][r][k]));
            revision++;
            invalidate();
          });
          return input;
        })]);
      }
    }
    editor.append(table(["板别","档位",...Object.values(fields)],rows),
      button("恢复当前值",()=>paint(active)),button("填入个股模板",()=>paint(data.template)),
      button("预览影响",async()=>{
        const id=++revision;
        invalidate();
        notice.textContent="正在预览…";
        const p=await api(base+"/preview","POST",{parameters:draft});
        if (id!==revision || !isCurrent()) return;
        const changes=[];
        for (const c of p.changes) for (const k of Object.keys(fields)) {
          if (Number(c.old[k])!==Number(c.new[k]))
            changes.push([boards[c.board],regimes[c.regime],fields[k],pct(c.old[k]),pct(c.new[k]),c.before+" → "+c.after]);
        }
        confirmation.textContent="我已核对预览，确认预约 "+p.effective_date+(p.replacing?"，替换 v"+p.replacing:"");
        preview.append(el("p",changes.length?"公式示例按成本 100、峰值 106 计算":"与待生效值、当前值或初始模板一致"),
          table(["板别","档位","参数","原值 %","新值 %","示例保护线"],changes),
          el("p",p.samples?.length?"假设按草稿与已存峰值试算，最多显示 30 笔，缺行情显示空值":"暂无可试算的持仓样本"),
          table(["标的","版本","成本","峰值","最新价","行情时间","原线","试算线"],(p.samples||[]).map(s=>
            [s.symbol,"v"+s.version,s.cost,s.peak,s.mark,s.at,s.before,s.after])));
        reviewed=p;
        check.disabled=submit.disabled=false;
        notice.textContent="预览已完成，请填写修改原因并勾选确认后提交。";
        preview.scrollIntoView?.({block:"nearest"});
      }),preview);
    card("提交").append(notice,reason,label,submit);
    if (data.pending) editor.append(button("撤销待生效版本",async()=>{
      await api(base+"/cancel","POST",{version:data.pending.version});
      await load();
      notice.textContent="已撤销待生效版本";
    }));
    const stats=card("分钟退出统计");
    stats.append(data.stats?.length?table(["版本","模式","板别","档位","退出数","胜率 %","平均净收益 %","待验证"],data.stats.map(s=>
      ["v"+s.version,s.mode,boards[s.board],regimes[s.regime],s.closed,s.closed?pct(s.win):null,s.closed?pct(s.mean):null,s.pending])):el("p","待验证"));
    const status={APPLIED:"生效中",SUPERSEDED:"历史",CANCELLED:"已撤销",SCHEDULED:"待生效"};
    card("版本历史").append(table(["版本","状态","提交人","提交时间","计划日期","实际生效","原因","操作"],data.history.map(v=>
      ["v"+v.version,status[v.status],v.operator,v.submitted_at,v.effective_date,v.applied_at,v.reason,button("载入草稿",()=>paint(v.parameters))])));
    screen.replaceChildren(root);
  }
  async function load(){
    data=await api(base);
    paint((data.pending||data.current)?.parameters||data.template);
  }
  await load();
};
