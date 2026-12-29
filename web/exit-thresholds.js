"use strict";

// ETF止盈止损门限: edit the three-regime exit thresholds of the simulated account that the live chain
// follows. A submitted table waits as scheduled and the worker applies it at the next 09:00 premarket.
(function () {
  const REGIMES = [["BEAR_DEFENSE","弱势防御"],["RANGE_ROTATION","震荡轮动"],["BULL_OFFENSE","强势进攻"]];
  const LINES = [
    ["stop","成本止损线","价格跌到 成本 ×（1 − 本线）卖出"],
    ["arm","保本启动线","浮盈达到后启用保本价（成本 × 1.005）"],
    ["target","目标止盈线","浮盈达到后减半，并启用移动止盈"],
    ["drawdown","移动止盈回撤线","自峰值回撤到本线卖出"],
  ];
  // [label, row index, sub index or null, kind]; kind: multiple | pct | days
  const FIELDS = [];
  LINES.forEach(([key,label,hint],i)=>{
    FIELDS.push([label+" · ATR 倍数",i,0,"multiple",key+".multiple",hint]);
    FIELDS.push([label+" · 下限 %",i,1,"pct",key+".floor"]);
    FIELDS.push([label+" · 上限 %",i,2,"pct",key+".cap"]);
  });
  FIELDS.push(["高浮盈收紧门槛 %",4,null,"pct","high","峰值浮盈达到后，回撤线收紧为 75%"]);
  FIELDS.push(["滞涨天数（交易日）",5,null,"days","stagnant_days"]);
  FIELDS.push(["滞涨收益线 %",6,null,"pct","stagnant_return","持有满滞涨天数且浮盈低于本线，14:05 后卖出"]);
  FIELDS.push(["持有上限（交易日）",7,null,"days","max_days","14:05 后到期卖出（浮盈超过 ATR 豁免）"]);
  const STATUS = {SCHEDULED:"待生效",APPLIED:"生效中",SUPERSEDED:"已被替换",CANCELLED:"已撤销"};
  const TRIGGERS = {STOP_LOSS_HIT:"成本止损",BREAKEVEN_PROTECT:"余仓保本",TRAILING_TAKE_PROFIT:"移动止盈",TARGET_PROFIT_REDUCE:"目标止盈减半"};
  const FIELD_NAMES = Object.fromEntries(FIELDS.map(f=>[f[4],f[0]]));
  const REGIME_NAMES = Object.fromEntries(REGIMES);

  // Exact decimal-point shifts on strings, so 2.5 % becomes "0.025" without floating point.
  function shift(value, places) {
    let [i,f=""]=String(value).split(".");
    i=i.replace(/^0+/,"");
    let digits=i+f, point=i.length+places;
    if (point<=0) { digits="0".repeat(1-point)+digits; point=1; }
    if (point>digits.length) digits=digits.padEnd(point,"0");
    let out=digits.slice(0,point)+"."+digits.slice(point);
    out=out.replace(/^0+(?=\d)/,"").replace(/\.?0+$/,"").replace(/\.$/,"");
    if (!out) out="0";
    if (out.startsWith(".")) out="0"+out;
    return out;
  }
  const toPct=fraction=>shift(fraction,2);
  const toFraction=pct=>shift(pct,-2);
  const same=(a,b)=>shift(a,0)===shift(b,0);
  const cell=(table,regime,field)=>field[2]===null ? table[regime][field[1]] : table[regime][field[1]][field[2]];
  const display=(value,kind)=>kind==="pct" ? toPct(value) : String(value);

  function explain(message) {
    const [code,field]=String(message||"").split(":");
    const where=field ? (()=>{const parts=field.split(".");const regime=REGIME_NAMES[parts[0]]||parts[0];
      return regime+" · "+(FIELD_NAMES[parts.slice(1).join(".")]||FIELD_NAMES[parts[1]]||parts.slice(1).join("."));})() : "";
    const text={PARAMETER_FORMAT:"数值格式不对",PARAMETER_OUT_OF_RANGE:"超出允许范围",PARAMETER_CAP_BELOW_FLOOR:"上限低于下限",
      PARAMETER_SHAPE:"参数结构不完整",PARAMETER_REGIMES:"需要三个档位的完整参数",REASON_REQUIRED:"请填写修改原因（200 字以内）",
      NO_CHANGE:"与当前生效值相同，无需提交",NOT_SCHEDULED:"该版本已不在待生效状态",ACCOUNT_NOT_INITIALIZED:"策略账户尚未初始化",
      TRADING_CALENDAR_EXHAUSTED:"交易日历缺少后续交易日"}[code];
    return text ? (where ? where+"："+text : text) : String(message||"请求失败");
  }

  window.renderExitThresholds = async function ({screen, api, apiRoot, isCurrent}) {
    const el=(tag,text,cls)=>{const node=document.createElement(tag);if(text!==undefined&&text!==null)node.textContent=text;if(cls)node.className=cls;return node;};
    const base=apiRoot+"/exit-thresholds";
    const root=el("div",undefined,"admin-page data-updates-page exit-thresholds-page");
    const techFold=(summaryText,testid)=>{const fold=el("details",undefined,"tech-fold");if(testid)fold.dataset.testid=testid;const body=el("div",undefined,"fold-body");fold.append(el("summary",summaryText),body);return {fold,body};};
    // 长标识截断展示，完整值留在 title，可一键复制；复制不可用时就地展开。
    const idChip=value=>{const s=String(value??"");if(!s)return el("span","—","admin-table__secondary");
      const wrap=el("span",undefined,"id-chip"),label=el("span",s.length<=14?s:s.slice(0,8)+"…"+s.slice(-4),"id-text tabular");label.title=s;wrap.append(label);
      if(s.length>14){const copy=el("button","复制","id-copy");copy.type="button";copy.title="复制完整标识";
        copy.addEventListener("click",async()=>{try{if(typeof navigator!=="undefined"&&navigator.clipboard?.writeText)await navigator.clipboard.writeText(s);else label.textContent=s;}catch{label.textContent=s;}});
        wrap.append(copy);}
      return wrap;};
    const metric=(label,testid)=>{const box=el("section",undefined,"admin-metric");box.dataset.testid=testid;const value=el("strong","—","admin-metric__value tabular"),hint=el("p","","admin-metric__hint");box.append(el("p",label,"admin-metric__label"),value,hint);return {box,value,hint};};
    // 已实现盈亏：正红负绿。
    const signedCny=value=>{const n=Number(value);return el("span",String(value),"tabular"+(Number.isFinite(n)&&n!==0?(n>0?" up":" down"):""));};
    const live=()=>isCurrent();
    let data=null, draft=null, previewed=null, busy=false;
    const message=el("p",undefined,"shell-note");message.setAttribute("role","status");message.hidden=true;
    const say=(text,bad=false)=>{message.textContent=text||"";message.hidden=!text;message.classList.toggle("update-error",bad);};
    const card=(title,note)=>{const section=el("section",undefined,"admin-card"),head=el("div",undefined,"admin-card__header"),copy=el("div");
      copy.append(el("h2",title));if(note)copy.append(el("p",note));head.append(copy);section.append(head);const body=el("div",undefined,"admin-card__body");section.append(body);return {section,head,body};};
    const table=(columns,rows)=>{const wrap=el("div",undefined,"admin-table-wrap"),t=el("table",undefined,"admin-table"),h=el("thead"),hr=el("tr"),b=el("tbody");
      for(const c of columns)hr.append(el("th",c));h.append(hr);
      for(const cells of rows){
        const r=el("tr");
        for(const [index,item] of cells.entries()){
          const td=el("td");
          if(item!==null&&typeof item==="object"){
            if(item.className==="exit-threshold-input")td.dataset.field=columns[index];
            td.append(item);
          }else td.textContent=item??"—";
          r.append(td);
        }
        b.append(r);
      }
      t.append(h,b);wrap.append(t);return wrap;};
    const button=(label,click,cls="ui-button admin-button")=>{const node=el("button",label,cls);node.type="button";
      node.addEventListener("click",async()=>{if(busy)return;busy=true;try{await click();}catch(error){say(explain(error.message),true);}finally{busy=false;}});return node;};
    const time=value=>value ? String(value).replace("T"," ").slice(0,19) : "—";
    const clone=table=>JSON.parse(JSON.stringify(table));

    function changedCount() {
      let n=0;
      for (const [regime] of REGIMES) for (const field of FIELDS) if (!same(cell(draft,regime,field),cell(data.active.parameters,regime,field))) n++;
      return n;
    }

    function editor() {
      const box=card("修改门限","百分比按 % 填写；倍数 × ATR20 后限制在下限与上限之间。");
      box.section.dataset.testid="exit-editor";
      const rows=FIELDS.map(field=>{
        const name=el("div");name.append(el("span",field[0],"admin-table__primary"));
        if (field[5]) name.append(el("span",field[5],"admin-table__secondary"));
        return [name,...REGIMES.map(([regime,regimeName])=>{
          const input=el("input",undefined,"exit-threshold-input");
          input.type="text";input.inputMode="decimal";input.name=regime+"."+field[4];
          input.setAttribute("aria-label",regimeName+" "+field[0]);
          input.value=display(cell(draft,regime,field),field[3]);
          const mark=()=>input.classList.toggle("is-changed",!same(cell(draft,regime,field),cell(data.active.parameters,regime,field)));
          input.addEventListener("input",()=>{
            const raw=input.value.trim();
            let value=raw;
            if (field[3]==="pct") value=/^\d{1,2}(\.\d{1,4})?$/.test(raw) ? toFraction(raw) : raw;
            if (field[3]==="days") value=/^\d{1,2}$/.test(raw) ? Number(raw) : raw;
            if (field[2]===null) draft[regime][field[1]]=value; else draft[regime][field[1]][field[2]]=value;
            previewed=null;mark();refreshLower();
          });
          mark();
          return input;
        })];
      });
      box.body.append(table(["参数",...REGIMES.map(r=>r[1])],rows));
      return box.section;
    }

    function previewCard() {
      const box=card("影响预览","按当前档位和最新保存的报价，在账户副本上试算。");
      box.section.dataset.testid="exit-preview";
      if (!previewed) { box.body.append(el("p","修改后点「预览影响」，核对每个持仓的新价位。","admin-empty")); return box.section; }
      const delta=(a,b)=>a===b ? (a??"未启用") : (a??"未启用")+" → "+(b??"未启用");
      const two=(a,b)=>{const d=el("div");d.append(el("span",a,"admin-table__primary"),el("span",b,"admin-table__secondary"));return d;};
      // 成本并入 ETF 列、目标线与持有上限合并，预览表控制在 7 列以内。
      const rows=previewed.positions.map(p=>[two(p.etf,p.cost),
        p.price ? p.price+"（"+time(p.price_at).slice(11)+"）" : "无报价",
        delta(p.before.stop_loss_price,p.after.stop_loss_price),delta(p.before.trailing_price,p.after.trailing_price),
        p.after.breakeven_price??"未启用",
        two(delta(toPct(p.before.lines.target)+"%",toPct(p.after.lines.target)+"%"),delta("T+"+p.before.max_days,"T+"+p.after.max_days)),
        p.triggers.length ? p.triggers.map(t=>TRIGGERS[t]||t).join("、") : "不触发"]);
      if (rows.length) { const wrap=table(["ETF / 成本","最新价","止损价","移动止盈价","保本价","目标线 / 持有上限","按最新价"],rows);wrap.dataset.testid="exit-preview-table";box.body.append(wrap); }
      else box.body.append(el("p","当前没有持仓，新门限只影响之后的开仓。","admin-empty"));
      const hot=previewed.positions.filter(p=>p.triggers.length);
      if (hot.length) { const banner=el("div",undefined,"alert-banner");banner.dataset.testid="exit-preview-hot";
        banner.append(el("strong","注意："+hot.map(p=>p.etf).join("、")+" 按最新价会立即触发卖出，生效后开盘即可能卖出，实盘会跟随。"));box.body.append(banner); }
      return box.section;
    }

    function submitCard() {
      const box=card("提交","提交后为待生效，在 "+(data.next_effective_date||"下一交易日")+" 09:00 盘前生效。");
      box.section.dataset.testid="exit-submit";
      const reason=el("input",undefined,"exit-threshold-reason");reason.type="text";reason.name="reason";reason.maxLength=200;reason.placeholder="修改原因（必填）";
      reason.value=root.dataset.reason||"";reason.addEventListener("input",()=>{root.dataset.reason=reason.value;});
      const confirm=el("input");confirm.type="checkbox";confirm.name="confirm";
      const label=el("label",undefined,"exit-threshold-confirm");label.append(confirm,document.createTextNode(" 我已核对预览，确认提交"));
      const count=changedCount();
      const submit=button("提交新门限",async()=>{
        if (!previewed) { say("请先预览影响",true); return; }
        if (!confirm.checked) { say("请勾选确认",true); return; }
        await api(base,"POST",{parameters:draft,reason:reason.value});
        root.dataset.reason="";say("已提交，等待生效");await load();
      },"ui-button ui-button--primary admin-button");
      submit.disabled=!count;
      box.body.append(el("p",count ? "共修改 "+count+" 项" : "尚未修改任何参数","admin-table__secondary"),el("p","先预览影响，再勾选确认提交。","exit-submit-hint"),reason,label,submit);
      return box.section;
    }

    function statusCards() {
      const row=el("div",undefined,"exit-status-row");
      const active=card("当前生效");
      active.body.append(el("p",(data.active.version ? "版本 v"+data.active.version+(data.active.applied_at?" · "+time(data.active.applied_at)+" 生效":"") : "初始版本（代码默认值）")));
      row.append(active.section);
      if (data.scheduled) {
        const s=data.scheduled, pending=card("待生效");
        pending.body.append(el("p","版本 v"+s.version+" · "+s.effective_date+" 09:00 生效 · 提交于 "+time(s.submitted_at)),el("p","原因："+s.reason,"admin-table__secondary"));
        pending.body.append(button("撤销待生效版本",async()=>{await api(base+"/cancel","POST",{version:s.version});say("已撤销 v"+s.version);await load();}));
        row.append(pending.section);
      }
      return row;
    }

    function historyCard() {
      const box=card("历史版本与胜率","胜率按平仓时生效的门限版本分组，版本 0 为初始值。");
      box.section.dataset.testid="exit-history";
      // 提交与生效时间合并为一列，历史表控制在 7 列以内。
      const histWrap=table(["版本","状态","生效日","提交 → 生效","原因"],data.history.map(h=>["v"+h.version,STATUS[h.status]||h.status,h.effective_date,time(h.submitted_at)+" → "+time(h.applied_at),h.reason]));
      histWrap.dataset.testid="exit-history-table";
      box.body.append(histWrap);
      if (data.stats.length) {
        const statsWrap=table(["门限版本","已平仓","盈利","胜率","已实现盈亏（元）"],data.stats.map(s=>["v"+s.version,s.closed,s.wins,s.win_pct+"%",signedCny(s.realized_cny)]));
        statsWrap.dataset.testid="exit-stats-table";
        box.body.append(statsWrap);
      }
      return box.section;
    }

    let lower=null;
    // Typing must not rebuild the editor (focus would be lost); only the preview and submit cards change.
    function refreshLower() {
      if (!lower) return;
      const next=el("div");next.append(previewCard(),submitCard());
      lower.replaceChildren(...next.children);
    }

    // 第四层：口径与技术字段（账户标识、生效机制与字段口径统一下沉）。
    function caliberFold() {
      const {fold,body}=techFold("口径与技术字段","exit-caliber");
      body.append(
        el("p","作用于当前实盘策略账户，提交后于生效交易日 09:00 盘前切换，同步驱动实盘卖出与交易规则追踪风控收益评估。当天 "+data.cutoff+" 之后提交顺延到下一交易日；生效前可以撤销或重新提交（新提交会替换待生效版本）。"),
        el("p","字段口径：倍数乘以 ATR20 后再限制在下限与上限之间；高浮盈收紧门槛达到后回撤线收紧为 75%；滞涨满天数且浮盈低于收益线于 14:05 后卖出；持有上限到期 14:05 后卖出（浮盈超过 ATR 豁免）。"),
        el("p","预览按当前档位和最新保存的报价在账户副本上试算；正式生效时按当天 09:00 的档位计算。"));
      const t=el("table",undefined,"admin-table"),b=el("tbody");
      const row=(label,value)=>{const r=el("tr"),k=el("td",label),c=el("td");if(value&&typeof value==="object")c.append(value);else c.textContent=value??"—";r.append(k,c);b.append(r);};
      row("策略账户",idChip(data.account));
      row("提交截止",data.cutoff);
      row("下一生效日",data.next_effective_date||"下一交易日");
      t.append(b);const wrap=el("div",undefined,"admin-table-wrap");wrap.append(t);body.append(wrap);
      return fold;
    }

    function paint() {
      if (!live()) return;
      const header=el("header",undefined,"admin-page__header"),intro=el("div"),actions=el("div",undefined,"admin-page__actions");
      // 页头一行结论（≤30 字）+ 短徽标。
      const concl=el("p",undefined,"page-conclusion"),conclText=el("span"),verdictBadge=el("span");
      conclText.dataset.testid="exit-conclusion";verdictBadge.dataset.testid="exit-badge";
      if (data.scheduled) {
        conclText.textContent="v"+data.scheduled.version+" 待生效 · "+data.scheduled.effective_date+" 09:00 切换";
        verdictBadge.textContent="待生效";verdictBadge.className="status-badge badge-pending";
      } else {
        conclText.textContent="门限生效中 · 当前"+(REGIME_NAMES[data.regime]||data.regime||"—");
        verdictBadge.textContent="生效中";verdictBadge.className="status-badge";
      }
      concl.append(conclText,verdictBadge);
      intro.append(el("p","系统管理 · 策略参数","admin-page__eyebrow"),el("h1","ETF止盈止损门限"),concl);
      actions.append(
        button("恢复为当前生效值",()=>{draft=clone(data.active.parameters);previewed=null;paint();}),
        button("填入代码默认值",()=>{draft=clone(data.defaults);previewed=null;paint();}),
        button("预览影响",async()=>{previewed=await api(base+"/preview","POST",{parameters:draft});say(previewed.changed?"":"与当前生效值相同");paint();},"ui-button ui-button--primary admin-button"),
      );
      header.append(intro,actions);
      const kRegime=metric("当前档位","exit-kpi-regime"),kVersion=metric("生效版本","exit-kpi-version"),kPositions=metric("持仓","exit-kpi-positions"),kPending=metric("待生效","exit-kpi-pending");
      kRegime.value.textContent=REGIME_NAMES[data.regime]||data.regime||"—";
      kVersion.value.textContent="v"+data.active.version;
      kPositions.value.textContent=data.positions+" 只";
      kPending.value.textContent=data.scheduled?"v"+data.scheduled.version:"无";
      kPending.value.classList.toggle("pending",Boolean(data.scheduled));
      const kpis=el("div",undefined,"admin-metrics du-kpis");kpis.dataset.testid="exit-kpis";kpis.append(kRegime.box,kVersion.box,kPositions.box,kPending.box);
      lower=el("div",undefined,"exit-thresholds-lower");lower.append(previewCard(),submitCard());
      root.replaceChildren(header,message,kpis,statusCards(),editor(),lower,historyCard(),caliberFold());
    }

    async function load() {
      const next=await api(base);
      if (!live()) return;
      data=next;
      if (!data.available) { root.replaceChildren(el("h1","ETF止盈止损门限"),el("p","策略账户尚未初始化。","admin-empty")); return; }
      draft=clone(data.scheduled ? data.scheduled.parameters : data.active.parameters);
      previewed=null;
      paint();
    }

    screen.replaceChildren(root);
    root.append(el("p","正在读取门限…","admin-empty"));
    try { await load(); } catch (error) { if (live()) { root.replaceChildren(); say(explain(error.message),true); root.append(message); } }
  };
  window.exitThresholdShift = shift;
})();
