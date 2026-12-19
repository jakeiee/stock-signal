function createGuardrails() {
  const active=()=>!el('guardrails').hidden;
  const ids=['lossCny','needCny','needGrowth','needYears','budgetReview'];
  const output=['guardStats','guardTable','guardScenario','guardMix','guardRule',
                'guardCash','guardRunway','guardDates','guardDrift'];
  const table=(head,rows)=>'<table><thead><tr>'+head.map(s=>'<th>'+s+'</th>').join('')+
    '</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(s=>'<td>'+s+'</td>').join('')+
    '</tr>').join('')+'</tbody></table>';
  const gap=n=>n < -1e-7?'<b class="negative">缺 '+currency(-n)+'</b>':'余 '+currency(Math.max(0,n));
  function clear() {
    el('guardBody').hidden=true;
    el('saveBudget').disabled=true;
    for (const id of output) el(id).replaceChildren();
  }
  function reset() {
    clear();
    el('guardNote').textContent='';
    el('budgetIntro').textContent='';
    el('lossCny').value=local?'':'15000';
    el('needCny').value=local?'':DATA.annual;
    el('needGrowth').value='0';
    el('needYears').value='2';
    const next=local?el('firstReview').value:account().review;
    el('budgetReview').replaceChildren();
    for (const i of [1,2,3]) {
      const month=Dashboard.plusMonths(last().day.slice(0,7),i);
      el('budgetReview').add(new Option(month,month));
    }
    el('budgetReview').value=next;
    el('budgetReview').disabled=!local;
  }

  function draw() {
    clear();
    const {total,amount,drift}=position;
    el('budgetIntro').textContent='按 '+last().day+' 的账户总额 '+currency(total)+' 测算。'+
      (local?'':'预填金额仅作演示。')+'净提款指生活支出扣除其他稳定收入后需从本账户提取的金额。金额仅用于本页试算。个人复核月与总览同步。';
    if (ids.some(id=>!el(id).value||!el(id).validity.valid)) {
      note('guardNote','请补全损失预算和未来首年净提款，金额非负且最多两位小数，支出增幅为 0% 至 20%。',true);
      return;
    }
    const [limit,annual,growth,years]=ids.slice(0,4).map(id=>Number(el(id).value));
    let result;
    try {
      result=Guardrails.evaluate(position,DATA,model,{limit,annual,growth,years});
    } catch(e) { note('guardNote',e.message,true); return; }
    const {current,targets,base,upper,cap,needed,due,shortMonth}=result;
    const unknown=current.loss===null, over=!unknown&&current.loss>limit+1e-7;
    const short=current.cash+1e-7<needed;
    const risk=unknown?'有 '+currency(amount.other)+' 未分类，当前权益和全账户损失待核对':
      over?'当前压力损失超预算 '+currency(current.loss-limit):'当前压力损失在预算内';
    note('guardNote',risk+'。'+years+' 年现金储备'+(short?'缺 '+currency(needed-current.cash):'充足')+
      '。'+(unknown?'下方目标组合仅供独立比较。':''),unknown||over||short);
    el('guardStats').innerHTML=metric('损失预算占比',pct(limit/total))+metric('当前压力损失',currency(current.loss),'',over?'negative':'')+
      metric('当前现金储备',currency(current.cash))+metric(years+' 年提款需求',currency(needed),'',short?'negative':'');
    const rows=[current,...targets].map(t=>[t.key?DATA.series[t.key].title:'当前持仓',pct(t.share),
      currency(t.loss),t.loss===null?'待核对':gap(limit-t.loss),currency(t.cash),gap(t.cash-needed)]);
    el('guardTable').innerHTML=table(['配置','权益','压力损失','损失预算','现金储备','储备目标'],rows);
    const s=DATA.shock;
    el('guardScenario').textContent='同时冲击一次，国内股票 '+s.domestic+'%、美股 '+s.us+'%、国债 '+s.bond+
      '%、黄金 '+s.gold+'%、现金 '+s.cash+'%。目标按当前本金重新分配，未扣转换成本。提款另算，未来实际回撤可能更大。';

    if (cap.mix) {
      const mix=cap.mix;
      el('guardMix').innerHTML='<div class="pair">'+metric('测算上限',pct(cap.share),
        cap.share+1e-9>=upper?'已达研究范围上限':'本情景内')+metric('对应压力损失',currency(cap.loss))+'</div>'+
        Object.keys(DATA.groups).map(k=>'<div class="dxBar"><span>'+groups[k][0]+'</span><i><i style="width:'+
          mix[k]*100+'%"></i></i><b>'+pct(mix[k])+'</b></div>').join('');
    } else {
      el('guardMix').innerHTML='<div class="note warn">'+cap.reason+'。请复核现金比例和支出假设。</div>';
    }
    el('guardRule').textContent='权益中，国内股票占 '+pct(base.domestic/(base.domestic+base.us))+'，其余为美股。固定黄金 '+pct(base.gold)+
      '，现金取 '+pct(base.cash)+' 与储备目标中较高者，向上取整至 0.1 个百分点。其余资金在国债和权益间分配，权益从 0 至 '+
      pct(upper)+' 每次增加 0.1 个百分点。结果只反映此组假设，不能保证最大回撤。';

    el('guardCash').innerHTML=table(['时间','累计提款','现金余缺'],[12,24,36].map(m=>
      ['第 '+m+' 个月',currency(due[m]),gap(current.cash-due[m])]));
    note('guardRunway',shortMonth>0?'按当前储备，首次不足在第 '+shortMonth+' 个月（'+
      Dashboard.plusMonths(last().day.slice(0,7),shortMonth)+'）。':'当前储备可覆盖未来 36 个月的计划提款。',shortMonth>0);
    const dates=Dashboard.calendar(last().day,el('budgetReview').value);
    el('guardDates').innerHTML=table(['复核月','届时累计提款','月末现金余缺','复核内容'],
      dates.flatMap(({month,review},i)=>review?[[month,currency(due[i+1]),gap(current.cash-due[i+1]),
        '更新持仓 · 核对现金 · 复算风险']]:[]));
    const check=drift+1e-12>=DATA.drift;
    note('guardDrift',unknown?'先核对未分类持仓，再判断是否偏离目标。':
      '相对 '+DATA.series[model].title+' 目标，当前单项最大偏离 '+number(drift*100)+' 个百分点，'+
      (check?'已达到':'低于')+number(DATA.drift*100)+' 个百分点复核线。',unknown||check);
    el('guardBody').hidden=false;
    el('saveBudget').disabled=false;
  }

  el('guardDiagnosis').onclick=()=>el('dxBtn').click();
  el('saveBudget').onclick=()=>{
    if (!active()||el('guardBody').hidden) return;
    const text=['ETF 季度复核表 · '+el('source').textContent+' · 对照 '+DATA.series[model].title,
      el('budgetIntro').textContent,'损失预算 '+currency(Number(el('lossCny').value))+
      '，首年净提款 '+currency(Number(el('needCny').value))+'，每年增幅 '+el('needGrowth').value+
      '%，现金储备目标 '+el('needYears').value+' 年',el('guardNote').textContent,el('guardBody').innerText.replace(el('guardDiagnosis').textContent+'\n','')].join('\n\n');
    const a=document.createElement('a');
    a.download='ETF-review-'+last().day+'.txt';
    a.href=URL.createObjectURL(new Blob([text],{type:'text/plain;charset=utf-8'}));
    a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  };
  for (const id of ids) el(id).oninput=draw;
  el('budgetReview').onchange=()=>{
    if (local) el('firstReview').value=el('budgetReview').value;
  };
  return {active,reset,draw};
}
