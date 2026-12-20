'use strict';
const el = id => document.getElementById(id);
const number = x => x.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct = x => x == null ? '—' : (100*x).toFixed(2)+'%';
const currency = x => x == null ? '—' : '¥'+number(x);
const metric = (title, value, detail='', style='') =>
  '<div><small>'+title+'</small><b class="'+style+'">'+value+'</b><small>'+detail+'</small></div>';
const groups = {domestic:['国内股票','#168678'],us:['美股','#4a82be'],bond:['国债','#274556'],
                gold:['黄金','#d6a343'],cash:['现金储备','#81bcb0'],other:['其他','#9586a9']};
let model = Object.keys(DATA.series)[0], local = null, span = 0, historyRows, position;
const account = () => local || DATA.series[model];
const last = () => historyRows.at(-1);

function note(id,text,warn=false) {
  el(id).textContent = text;
  el(id).classList.toggle('warn', warn);
}

function drawHoldings() {
  const weights = DATA.targets[model], values = account().values;
  position = Dashboard.exposure(values,DATA,weights);
  const {total,amount,drift} = position;
  let offset = 0, arcs = '', legend = '';
  for (const [k,[label,color]] of Object.entries(groups)) {
    if (k==='other' && !amount.other) continue;
    const share = amount[k]/total;
    if (share > 0) arcs += '<circle cx="80" cy="80" r="64" fill="none" stroke="'+color+
      '" pathLength="100" stroke-width="21" stroke-dasharray="'+(100*share)+' 100" stroke-dashoffset="'+(-offset)+'"/>';
    offset += 100*share;
    legend += '<div><span><i class="dot" style="background:'+color+'"></i>'+label+'</span><b>'+pct(share)+'</b></div>';
  }
  const equity = (amount.domestic+amount.us)/total;
  el('donut').innerHTML = '<svg viewBox="0 0 160 160" aria-hidden="true"><g transform="rotate(-90 80 80)">'+arcs+
    '</g><g text-anchor="middle"><text x="80" y="73" font-size="13" fill="#536c76">已知权益</text>'+
    '<text x="80" y="99" font-size="22" font-weight="600" fill="#142e38">'+pct(equity)+'</text></g></svg>';
  el('legend').innerHTML=legend;
  el('equity').textContent='对照 '+DATA.series[model].title;
  note('drift','单项最大偏离 '+number(drift*100)+' 个百分点'+
       (drift+1e-12>=DATA.drift?'，已达到复核线。':'，低于 '+DATA.drift*100+' 个百分点复核线。'),drift+1e-12>=DATA.drift);
  // Imported codes are restricted to six digits, names come exclusively from policy metadata.
  el('assets').innerHTML=[...new Set([...Object.keys(weights),...Object.keys(values)])].map(k=>{
    const value=values[k]||0, actual=value/total, target=weights[k]||0;
    const label=k==='003003'?'现金及货币基金':(DATA.names[k]||'未分类')+' '+k;
    return '<tr><td>'+label+'</td><td>'+number(value)+'</td><td>'+pct(actual)+'</td><td>'+pct(target)+
      '</td><td>'+(actual>target?'+':'')+number((actual-target)*100)+'</td></tr>';
  }).join('');
}

function drawBudget() {
  const read = id => {
    const field=el(id);
    return field.value && field.validity.valid ? Number(field.value) : null;
  };
  const annual=read('annual'), manual=local?read('manual'):null;
  const cash=position.amount.cash;
  const {year,paid,remaining,years}=Dashboard.budget(historyRows,annual,cash,manual);
  el('budgetTitle').textContent=year+' 年提款';
  el('budgetMetrics').innerHTML=metric('记录提款',currency(paid))+
    metric(remaining<0?'已超预算':'剩余预算',remaining==null?'—':currency(Math.abs(remaining)),'',remaining<0?'negative':'');
  el('bar').style.width=(annual && paid!=null?Math.min(100,paid/annual*100):0)+'%';
  el('bar').style.background=remaining<0?'#b86b24':'';
  const status=remaining==null?'待补充数据':'已用 '+pct(paid/annual);
  el('spent').textContent=status+(local ? (manual!=null?' · 手动填报':paid==null?'':' · 按当年快照净转出合计'):' · 仅统计本年已记录月份');
  note('reserve',annual?'现金 '+currency(cash)+'，按当前预算可覆盖 '+years.toFixed(2)+' 年。'+
       (years<DATA.reserve?'低于 '+DATA.reserve+' 年储备线。':'未计未来收益和通胀。'):'请输入正数年预算，金额最多两位小数。',
       annual && years<DATA.reserve);
  el('coverage').textContent=years==null?'—':years.toFixed(2)+' 年';
  el('coverage').className=years!=null && years<DATA.reserve?'negative':'';
}

function drawRisk() {
  const input=el('riskLimit');
  const tolerance=input.value && input.validity.valid?Number(input.value)/100:null;
  const {loss,total,amount}=position;
  const allowed=tolerance==null?null:total*tolerance;
  el('loss').innerHTML=metric('可承受损失',currency(allowed))+metric('情景损失',currency(loss));
  const shock=DATA.shock;
  el('scenario').textContent=(local?'':'15% 为示例值。')+'假设国内股票 '+shock.domestic+'%、美股 '+shock.us+'%、国债 '+shock.bond+'%、黄金 '+shock.gold+'%，现金不变。';
  if (loss==null) return note('stress','未分类资产 '+currency(amount.other)+'，无法估算全账户损失。',true);
  if (allowed==null) return note('stress','情景跌幅 '+pct(loss/total)+'。填写可承受跌幅后可比较金额差距。');
  const over=loss-allowed>0.005;
  note('stress','情景跌幅 '+pct(loss/total)+'，'+(over?'超过设定值 '+currency(loss-allowed):
       '在设定范围内，差额 '+currency(allowed-loss))+'。仅作情景对照。',over);
}

function drawCalendar() {
  const next=local?el('firstReview').value:account().review;
  const months=Dashboard.calendar(last().day,next);
  el('next').textContent=local?'下次计划复核':'下次模拟再平衡　'+next;
  el('calendar').innerHTML=months.map(({month,review})=>
    '<div class="month '+(review?'review':'')+'">'+month.slice(2,4)+' / '+month.slice(5)+
    '<span>'+(review?'复核':'·')+'</span></div>').join('');
  el('reviewHint').textContent=local?'从选定月份起每三个月复核一次，仅作计划，不会执行交易。':
    '按净值记录日向后展示 12 个月。每月首个共同净值日提款，每三个月恢复目标权重。';
}

function drawChart() {
  const field=el('metric').value, plot=el('plot');
  const balance=field==='balance', dd=field==='dd';
  const cutoff=new Date(last().day);
  cutoff.setUTCFullYear(cutoff.getUTCFullYear()-span);
  const rows=span?historyRows.filter(p=>p.day>=cutoff.toISOString().slice(0,10)):historyRows;
  const fmt = x=>balance?currency(x):pct(x);
  const values=rows.map(p=>dd?-p.dd:p[field]);
  const w=plot.clientWidth, h=plot.clientHeight;
  const tick=x=>balance?(Math.abs(x)>=1e4?(x/1e4).toFixed(2)+'万':number(x)):(x*100).toFixed(1)+'%';
  const left=balance?77:53, width=w-left-12, height=h-42;
  const min=values.reduce((a,b)=>Math.min(a,b),values[0]);
  const max=values.reduce((a,b)=>Math.max(a,b),values[0]);
  const pad=(max-min || Math.abs(max)*.1 || .01)*.09;
  const lo=min-pad, hi=dd?0:max+pad;
  const times=rows.map(p=>Date.parse(p.day));
  const xs=times.map(t=>left+width*(rows.length===1 ? 0.5 : (t-times[0])/(times.at(-1)-times[0])));
  const ys=values.map(v=>12+height*(hi-v)/(hi-lo));
  const color=dd?'#b47525':'#0c8273';
  let grid='';
  for (let i=0;i<5;i++) {
    const y=12+height*i/4;
    grid+='<path d="M'+left+' '+y+'h'+width+'" stroke="#e0e8e7" stroke-dasharray="3 4"/>'+
      '<text x="'+(left-8)+'" text-anchor="end" y="'+(y+4)+'">'+tick(hi-(hi-lo)*i/4)+'</text>';
  }
  const short=times.at(-1)-times[0]<100*86400000;
  const labels=Math.min(w<470?3:5,rows.length);
  for (let i=0;i<labels;i++) {
    const ratio=labels===1 ? 0.5 : i/(labels-1);
    const time=times[0]+ratio*(times.at(-1)-times[0]);
    grid+='<text x="'+(left+ratio*width)+'" text-anchor="'+(ratio===0?'start':ratio===1?'end':'middle')+
      '" y="'+(h-6)+'">'+(short?new Date(time).toISOString().slice(5,10):new Date(time).toISOString().slice(0,7))+'</text>';
  }
  const path=xs.map((x,i)=>(i?'L':'M')+x.toFixed(2)+' '+ys[i].toFixed(2)).join('');
  plot.innerHTML='<svg aria-hidden="true" fill="#627780" font-size="11"><defs><linearGradient id="fade" x2="0" y2="1">'+
    '<stop stop-color="'+color+'" stop-opacity=".20"/><stop offset="1" stop-color="'+color+'" stop-opacity=".01"/></linearGradient></defs>'+
    grid+'<path d="'+path+'L'+xs.at(-1)+' '+(12+height)+'H'+xs[0]+'Z" fill="url(#fade)"/>'+
    '<path d="'+path+'" fill="none" stroke="'+color+'" stroke-width="1.9" stroke-linejoin="round"/>'+
    '<line id="guide" stroke="'+color+'" stroke-dasharray="3 3" y1="10" y2="'+(h-30)+'" opacity="0"/>'+
    '<circle id="point" cx="'+xs.at(-1)+'" cy="'+ys.at(-1)+'" r="4" fill="'+color+'" stroke="white" stroke-width="1.5"/></svg>'+
    '<div id="tooltip" hidden></div>';
  const text=i=>rows[i].day+'　'+fmt(values[i]);
  plot.setAttribute('aria-label',el('metric').selectedOptions[0].text+' '+text(rows.length-1)+'。方向键可浏览历史。');
  el('basis').textContent=rows.length===1?'仅有一个快照，暂时无法展示趋势。':
    (balance?'余额包含提款和入金的影响。':dd?'相对历次净值高点的跌幅。':'按净值累计，剔除外部出入金。')+
    '区间切换只改变显示范围。';
  let index=rows.length-1;
  function focus(i,show=true) {
    index=Math.max(0,Math.min(rows.length-1,i));
    const x=xs[index], y=ys[index], tip=el('tooltip');
    el('point').setAttribute('cx',x); el('point').setAttribute('cy',y);
    el('guide').setAttribute('opacity',show?0.6:0);
    for (const key of ['x1','x2']) el('guide').setAttribute(key,x);
    tip.hidden=!show;
    tip.textContent=text(index);
    tip.style.left=Math.max(0,Math.min(w-tip.offsetWidth,x-tip.offsetWidth/2))+'px';
    tip.style.top=(y>58?y-47:y+11)+'px';
  }
  plot.onpointermove=e=>{
    const x=e.clientX-plot.getBoundingClientRect().left;
    let a=0,b=xs.length-1;
    while (a<b) {const mid=(a+b)>>1; if (xs[mid]<x) a=mid+1; else b=mid;}
    focus(a && x-xs[a-1]<xs[a]-x?a-1:a);
  };
  plot.onpointerleave=plot.onblur=()=>focus(rows.length-1,false);
  plot.onkeydown=e=>{
    if (['ArrowLeft','ArrowRight'].includes(e.key)) {
      e.preventDefault(); focus(index+(e.key==='ArrowLeft'?-1:1));
    }
  };
}

function render(reset=false) {
  const a=account();
  historyRows=Dashboard.timeline(a);
  const point=last();
  el('source').textContent=local?.example?'虚构样例':local?'个人持仓 · 仅本机':DATA.source;
  el('date').textContent=historyRows[0].day+' 至 '+point.day+'　·　'+historyRows.length+
    (local?' 个持仓快照':' 个共同净值日')+'　·　人民币';
  el('switchTitle').textContent=local?'目标对照':'模拟组合';
  for (const button of el('models').children) button.setAttribute('aria-pressed',button.dataset.model===model);
  for (const id of ['reset','manualBox','firstReview']) el(id).hidden=!local;
  if (reset) {
    el('manual').value='';
    el('annual').value=local?'':DATA.annual;
    el('riskLimit').value=local?.example?18:local?'':15;
    el('planLimit').value=el('riskLimit').value;
    planner.reset();
    diagnosis.reset();
    el('metric').value=point.gain===null?'balance':'gain';
    span=0;
    for (const b of el('range').children) b.setAttribute('aria-pressed',Number(b.dataset.span)===0);
    el('firstReview').innerHTML=[1,2,3].map(n=>'<option>'+Dashboard.plusMonths(point.day.slice(0,7),n)+'</option>').join('');
    guardrails.reset();
  }
  for (const opt of el('metric').options) opt.disabled=point.gain===null && opt.value!=='balance';
  const noNav=point.gain===null;
  el('metrics').innerHTML=metric('账户总资产',currency(point.balance),'余额回撤 '+pct(point.balanceDD))+
    metric('累计收益率',pct(point.gain),noNav?'需多期含出入金的快照':'已剔除外部出入金',noNav?'':point.gain>=0?'positive':'negative')+
    metric('当前净值回撤',pct(point.dd),noNav?'数据不足':'历史最大 '+pct(point.worst))+
    '<div><small>现金可覆盖</small><b id="coverage"></b><small>按下方年预算估算</small></div>';
  drawHoldings(); drawBudget(); drawRisk(); drawCalendar();
  if (planner.active()) planner.update();
  else if (!el('holding').hidden) drawHolding();
  else if (guardrails.active()) guardrails.draw();
  else if (diagnosis.active()) diagnosis.draw();
  else drawChart();
}
for (const [k,s] of Object.entries(DATA.series)) {
  const button=document.createElement('button');
  button.dataset.model=k; button.textContent=s.title;
  button.onclick=()=>{
    if (planner.active()) planner.select(k);
    else {if (model!==k && !local) diagnosis.reset(); model=k; planner.select(k); render();}
  };
  el('models').append(button);
}
for (const button of el('range').children) {
  button.setAttribute('aria-pressed',Number(button.dataset.span)===span);
  button.onclick=()=>{
    span=Number(button.dataset.span);
    for (const b of el('range').children) b.setAttribute('aria-pressed',b===button);
    drawChart();
  };
}
el('metric').onchange=drawChart;
el('manual').oninput=el('annual').oninput=drawBudget;
el('riskLimit').oninput=drawRisk;
el('firstReview').onchange=()=>{
  el('budgetReview').value=el('firstReview').value;
  drawCalendar();
};
el('import').onclick=()=>{el('error').textContent='';el('dialog').showModal();};
el('close').onclick=()=>el('dialog').close();
el('reset').onclick=()=>{local=null;render(true);};
el('template').onclick=()=>{
  const csv='date,code,value,external\n2026-10-30,CASH,10000,0\n2026-10-30,510300,30000,0\n2026-10-30,511010,60000,0\n2026-11-30,CASH,9750,-250\n2026-11-30,510300,30600,0\n2026-11-30,511010,60100,0\n';
  const link=document.createElement('a');
  link.href=URL.createObjectURL(new Blob([csv],{type:'text/csv;charset=utf-8'}));
  link.download='etf-snapshots.csv'; link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),1000);
};
el('file').onchange=async e=>{
  const file=e.target.files[0]; e.target.value='';
  if (!file) return;
  try {
    if (file.size>5*1024*1024) throw Error('请选择小于 5 MB 的 CSV。');
    const data=Dashboard.personal(await file.text());
    if (!el('dialog').open) return;
    local=data;render(true);el('dialog').close();
  } catch(error) {el('error').textContent=error.message;}
};
window.addEventListener('resize',()=>{if (!el('overview').hidden) drawChart();});
const guardrails=createGuardrails();
const diagnosis=createDiagnosis();
const planner=createPlanner();
render(true);
