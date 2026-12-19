function createPlanner() {
  const names=Transition.strategies;
  const colors={add:'#286ba5',once:'#087760',phased:'#b46714'};
  const keys=Object.keys(names);
  const yuan=n=>number(n/100);
  const signed=n=>(n>0?'+':'')+yuan(n);
  const checks=[...el('checks').querySelectorAll('input')];
  const active=()=>!el('transition').hidden;
  let target,axis='risk',result,options,months;

  function reset() {
    target=model;
    result=null;
    el('upfront').value='0';
    el('monthly').value=account().example?'1000':'0';
    el('duration').value='6';
    el('bps').value=DATA.costBps;
    el('period').selectedIndex=0;
    el('strategy').value='phased';
    el('reason').value='';
    el('cooldown').value='48';
    for (const id of ['planResults','planAssets','monthRisk','flow','planSummary','discipline',
                      'planWarning','pathChart','period']) el(id).replaceChildren();
    checks.forEach(c=>c.checked=false);
  }

  function readOptions() {
    function read(id) {
      const f=el(id);
      if (f.value==='' || !f.validity.valid) throw Error('请补全有效参数。资金非负、最多两位小数，费率为 0 至 200 的整数基点。');
      return Number(f.value);
    }
    return {upfront:Math.round(read('upfront')*100), monthly:Math.round(read('monthly')*100),
      months:read('duration'), bps:read('bps'),limit:el('planLimit').value===''?null:read('planLimit')/100};
  }

  function drawChart() {
    if (!active()||!result) return;
    const area=el('pathChart'),w=area.clientWidth,h=area.clientHeight;
    const series=keys.map(k=>[result.initial,...result.plans[k].rows].map(r=>r[axis]));
    const threshold=axis==='risk'?options.limit:null;
    const data=series.flat();
    if (threshold!==null) data.push(threshold);
    const low=Math.min(...data),high=Math.max(...data);
    const margin=Math.max((high-low)*.1,axis==='risk' ? .002 : 100);
    const bottom=Math.max(0,low-margin),top=high+margin,left=axis==='risk'?57:80;
    const x=i=>left+(w-left-20)*i/12,y=v=>13+(h-44)*(top-v)/(top-bottom);
    const fmt=v=>axis==='risk'?pct(v):yuan(v);
    let svg='';
    for (let i=0;i<=4;i++) {
      const v=bottom+(top-bottom)*i/4;
      svg+='<path d="M'+left+' '+y(v)+'H'+(w-16)+'" stroke="#dce6e6"/><text text-anchor="end" x="'+
        (left-6)+'" y="'+(y(v)+4)+'">'+fmt(v)+'</text>';
    }
    for (let i=0;i<=12;i+=w<590?3:1)
      svg+='<text x="'+x(i)+'" y="'+(h-6)+'" text-anchor="middle">'+(i?'第'+i+'月':'期初')+'</text>';
    if (threshold!==null)
      svg+='<path d="M'+left+' '+y(threshold)+'H'+x(12)+'" stroke="#a24c4a" stroke-dasharray="5 4" stroke-width="1.5"/>';
    keys.forEach((k,j)=>{
      svg+='<polyline points="'+series[j].map((v,i)=>x(i)+','+y(v)).join(' ')+
        '" fill="none" stroke="'+colors[k]+'" stroke-width="2.4" '+(j===2?'stroke-dasharray="7 4"':'')+'/>';
      series[j].forEach((v,i)=>{
        svg+='<circle cx="'+x(i)+'" cy="'+y(v)+'" r="3" fill="'+colors[k]+'"><title>'+
          (i?months[i-1]:'期初')+' · '+names[k]+' '+fmt(v)+'</title></circle>';
      });
    });
    area.innerHTML='<svg width="100%" height="100%" font-size="11" fill="#536c76">'+svg+'</svg>';
    el('planLegend').innerHTML=keys.map(k=>'<span><i class="swatch" style="background:'+colors[k]+'"></i>'+names[k]+'</span>').join('')+
      (threshold!==null?'<span class="negative">虚线复核值 '+pct(threshold)+'</span>':'');
  }

  function summary(k) {
    const p=result.plans[k],r=p.end;
    return [names[k],yuan(p.sales),yuan(p.costs),pct(r.equity),number(r.drift*100)+' 个百分点',
      yuan(r.loss)+'（'+pct(r.risk)+'）',p.above===null?'未设置':p.above+' / 12'];
  }

  function detail() {
    if (!result) return;
    const k=el('strategy').value,i=el('period').selectedIndex;
    const rows=result.plans[k].rows,r=rows[i];
    const opening=i?rows[i-1].capital:result.initial.capital;
    el('flow').textContent='期初 '+yuan(opening)+' 元，新增 '+yuan(r.deposit)+' 元，买入 '+yuan(r.buys)+
      ' 元，卖出 '+yuan(r.sales)+' 元，费用 '+yuan(r.fee)+' 元，期末 '+yuan(r.capital)+' 元。';
    el('planAssets').innerHTML=Object.entries(DATA.targets[target]).map(([code,weight])=>{
      const label=code==='003003'?'现金及货币基金':DATA.names[code]+' '+code;
      return '<tr><td>'+label+'</td><td>'+yuan(r.next[code]-r.changes[code])+'</td><td>'+
        signed(r.changes[code])+'</td><td>'+yuan(r.next[code])+'</td><td>'+pct(r.next[code]/r.capital)+
        '</td><td>'+pct(weight)+'</td></tr>';
    }).join('');
    el('monthRisk').textContent='本月情景损失 '+yuan(r.loss)+' 元，占资产 '+pct(r.risk)+
      '。现金增减包含入金、买卖和费用。请在各期使用最新快照重新测算。';
  }

  function update() {
    if (!active()) return;
    checks.forEach(c=>c.checked=false);
    el('planBody').hidden=true;
    el('savePlan').disabled=true;
    result=null;
    el('sample').hidden=!!local;
    el('switchTitle').textContent='过渡目标';
    for (const b of el('models').children) b.setAttribute('aria-pressed',b.dataset.model===target);
    try {
      options=readOptions();
      result=Transition.compare(account().values,DATA.targets[target],DATA,options);
    } catch (error) {
      note('planSummary',error.message,true);
      return;
    }
    const {initial:s,plans}=result;
    const {limit,months:n,monthly,upfront}=options;
    months=Array.from({length:12},(_,i)=>Dashboard.plusMonths(last().day.slice(0,7),i+1));
    const period=Math.max(0,el('period').selectedIndex);
    el('period').innerHTML=months.map(m=>'<option>'+m+'</option>').join('');
    el('period').selectedIndex=period;
    const source=local?(local.example?'虚构样例':'个人快照'):DATA.series[model].title+'模拟';
    note('planSummary',source+' · 期初 '+yuan(s.capital)+' 元，权益 '+pct(s.equity)+'，情景损失 '+
      yuan(s.loss)+' 元（'+pct(s.risk)+'）。全年净新增 '+yuan(monthly*12+upfront)+' 元。');
    el('planBody').hidden=false;
    el('savePlan').disabled=false;
    const headers=[...el('planResults').closest('table').querySelectorAll('th')];
    el('planResults').innerHTML=keys.map(k=>'<tr>'+summary(k).map((v,i)=>
      '<td data-label="'+headers[i].textContent+'">'+v+'</td>').join('')+'</tr>').join('');
    const q=DATA.shock;
    el('shockText').textContent='每月单独假设国内股票 '+q.domestic+'%、美股 '+q.us+'%、黄金 '+q.gold+
      '%、国债 '+q.bond+'%，现金不变。各月冲击不累积。超线月数只统计当月调整后情景跌幅超过设定值的月份。';
    const warnings=[];
    if (limit!==null && plans.once.end.risk>limit+1e-10)
      warnings.push('即使完成目标配置，情景跌幅仍超过设定值。请先复核目标和可承受损失。');
    if (plans.add.end.risk<s.risk && plans.add.end.loss>s.loss)
      warnings.push('只用新增资金时，情景损失占比下降，但金额增加 '+yuan(plans.add.end.loss-s.loss)+' 元。');
    if (plans.add.end.drift>=DATA.drift)
      warnings.push('只用新增资金后，仍有单项偏离达到 '+pct(DATA.drift)+'。');
    note('planWarning',warnings.join(' ')||'各方案的费用和风险路径仅用于比较。实际执行前需重新核对市值、现金用途和交易限制。',warnings.length>0);
    const annual=Number(el('annual').value);
    if (annual>0 && el('annual').validity.valid) {
      const minimum=Math.min(...plans[el('strategy').value].rows.map(r=>r.cash))/100/annual;
      el('planWarning').textContent+=' '+names[el('strategy').value]+'最低月末现金覆盖 '+minimum.toFixed(2)+' 年（按总览预算）。';
      if (minimum<DATA.reserve) el('planWarning').classList.add('warn');
    }
    const reviewMonths=Dashboard.calendar(last().day,local?el('firstReview').value:account().review)
      .filter(m=>m.review).map(m=>m.month);
    el('discipline').textContent=months[0]+' 至 '+months[11]+'，目标 '+DATA.series[target].title+
      '。每月先确认实际结余。分批方案前 '+n+' 个月复核剩余偏差，此后只分配新增资金。'+
      '季度复核月为 '+reviewMonths.join('、')+'。';
    drawChart(); detail();
  }

  function save() {
    if (!result) return;
    const k=el('strategy').value;
    const lines=['ETF 年度过渡复核计划 · '+last().day,el('planSummary').textContent,el('discipline').textContent,
      '首月额外资金 '+yuan(options.upfront)+' 元，每月净新增 '+yuan(options.monthly)+' 元，单边费率 '+options.bps+
      ' 基点。可承受跌幅 '+pct(options.limit)+'。','价格不变，净新增已扣除生活支出。'+el('shockText').textContent,
      '', '方案 | 全年卖出 | 费用 | 期末权益 | 期末最大偏离 | 期末情景损失 | 超线月数',
      ...keys.map(x=>summary(x).join(' | ')), '', names[k]+' · 逐月计划（人民币元）',
      el('planWarning').textContent];
    result.plans[k].rows.forEach((r,i)=>{
      lines.push('',months[i]+'　新增 '+yuan(r.deposit)+'，费用 '+yuan(r.fee)+'，余额 '+yuan(r.capital)+
        '，压力损失 '+yuan(r.loss)+'（'+pct(r.risk)+'）');
      lines.push(Object.keys(DATA.targets[target]).map(c=>(c==='003003'?'现金及货基':DATA.names[c]+' '+c)+
        ' '+signed(r.changes[c])).join('　'));
    });
    lines.push('','现金变化含入金、买卖和费用。仅供复核，不是交易指令。每月按最新市值重新计算。',
      '计划外操作冷静期 '+el('cooldown').value+' 小时。',
      ...checks.map(c=>(c.checked?'[已核对] ':'[待核对] ')+c.parentNode.textContent),
      '复核理由',el('reason').value.trim()||'未填写');
    const link=document.createElement('a');
    link.href=URL.createObjectURL(new Blob([lines.join('\n')],{type:'text/plain;charset=utf-8'}));
    link.download='ETF-plan-'+last().day+'-'+k+'.txt';link.click();
    setTimeout(()=>URL.revokeObjectURL(link.href),1000);
  }

  function view(selected) {
    const sections={overview:'overviewBtn',diagnosis:'dxBtn',guardrails:'guardBtn',transition:'planBtn',holding:'holdingBtn'};
    for (const [section,button] of Object.entries(sections)) {
      el(section).hidden=section!==selected;
      el(button).setAttribute('aria-pressed',section===selected);
    }
    el('heading').textContent=el(sections[selected]).textContent;
    if (selected==='transition') {
      el('planLimit').value=el('riskLimit').value;
      update();
    } else render();
  }
  for (const k of keys) el('strategy').add(new Option(names[k],k));
  el('planBtn').onclick=()=>view('transition');
  el('overviewBtn').onclick=()=>view('overview');
  el('dxBtn').onclick=()=>view('diagnosis');
  el('holdingBtn').onclick=()=>view('holding');
  el('guardBtn').onclick=()=>view('guardrails');
  el('period').onchange=detail;
  el('strategy').onchange=update;
  el('savePlan').onclick=save;
  el('sample').onclick=()=>{
    local=Dashboard.personal('date,code,value\n2026-11-30,CASH,7000\n2026-11-30,510300,13000\n2026-11-30,512890,5000\n2026-11-30,513500,25000\n2026-11-30,511010,20000\n2026-11-30,511020,25000\n2026-11-30,518880,5000');
    local.example=true;
    render(true);
  };
  for (const id of ['upfront','monthly','duration','bps','planLimit']) el(id).oninput=()=>{
    el('riskLimit').value=el('planLimit').value; update();
  };
  for (const button of el('axis').children) button.onclick=()=>{
    axis=button.dataset.axis;
    for(const b of el('axis').children) b.setAttribute('aria-pressed',b===button);
    drawChart();
  };
  window.addEventListener('resize',drawChart);
  return {active, reset, update, select(key){target=key;update();}};
}
