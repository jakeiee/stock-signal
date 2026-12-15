function createDiagnosis() {
  const sample=`date,code,group,value,net_buy,fee,income,external
2025-11-28,CASH,cash,10000,0,0,0,0
2025-11-28,510300,china,30000,0,0,0,0
2025-11-28,512890,china,20000,0,0,0,0
2025-11-28,513500,us,20000,0,0,0,0
2025-11-28,511010,bond,20000,0,0,0,0
2026-03-31,CASH,cash,10790,0,0,0,-500
2026-03-31,510300,china,24000,1000,5,0,0
2026-03-31,512890,china,16500,-2000,5,300,0
2026-03-31,513500,us,18500,0,0,0,0
2026-03-31,511010,bond,20200,0,0,0,0
2026-11-30,CASH,cash,10284,0,0,0,1000
2026-11-30,510300,china,26000,0,0,0,0
2026-11-30,512890,china,18000,0,0,0,0
2026-11-30,513500,us,20800,1500,6,0,0
2026-11-30,511010,bond,20500,0,0,0,0`;
  const demoFunds=`as_of,etf,security,weight_pct
2026-09-30,510300,DEMO.A,25
2026-09-30,510300,DEMO.B,10
2026-09-30,510300,DEMO.C,30
2026-09-30,512890,DEMO.A,15
2026-09-30,512890,DEMO.B,20
2026-09-30,512890,DEMO.D,15`;
  const active=()=>!el('diagnosis').hidden;
  const label=k=>k==='CASH'?'现金':(DATA.names[k]||'其他')+' '+k;
  const signed=x=>(x>0?'+':'')+number(x/100);
  const colored=x=>'<strong class="'+(x<0?'negative':'positive')+'">'+signed(x)+'</strong>';
  const hint=(text,warn=false)=>'<div class="note'+(warn?' warn':'')+'">'+text+'</div>';
  const table=(headers,rows)=>'<div class="scroll"><table><thead><tr>'+
    headers.map(h=>'<th>'+h+'</th>').join('')+'</tr></thead><tbody>'+
    rows.map(row=>'<tr>'+row.map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
  let funds=null, generation=0;

  function pnl() {
    const a=account(), mode=el('dxInterval').value;
    const p=Diagnosis.profit(a,DATA,mode);
    if (!p) {
      el('pnl').innerHTML=hint(last().gain===null?'需至少两期持仓并填写 external 才能区分入金与收益。仍可查看当前集中度与成分重叠。':
        '本段净值记录没有回撤。');
      return;
    }
    let html='<p class="sub">'+p.first+' 至 '+p.last+' · 期初 '+currency(p.opening/100)+'，期末 '+currency(p.ending/100)+'</p>'+
      '<div class="dxMetrics">'+metric('净盈亏',currency(p.net/100),'已扣除外部净入金',p.net<0?'negative':'positive')+
      metric('区间收益率',pct(p.gain),'按单位净值计算')+
      metric('外部净入金',signed(p.flow),'负数代表净转出')+
      metric('费用',p.fees===null?'—':currency(p.fees/100),'已计入净盈亏')+'</div>';
    if (!p.parts.length) {
      el('pnl').innerHTML=html+hint('要查看单项盈亏，请同时提供 net_buy、fee、income 和 external。缺少交易数据时不拆分到单只基金。');
      return;
    }
    const worst=p.parts[0];
    html+=hint(worst.net<0?'区间内拖累最大的是 '+label(worst.code)+'，贡献 '+signed(worst.net)+' 元。'+
      (a.private?'按实际买卖与已到账收入计算。':'模拟费用在账户层单列。'):'各项资产在此区间均未产生负贡献。',worst.net<0);
    if (a.private) {
      html+=table(['持仓','净买入','价差损益','分红或利息','费用','净贡献'],
        p.parts.map(x=>[label(x.code),signed(x.buy),signed(x.price),number(x.income/100),number(x.fee/100),colored(x.net)]));
    } else {
      html+=table(['持仓','市值变动贡献（元）'],p.parts.map(x=>[label(x.code),colored(x.net)]));
    }
    el('pnl').innerHTML=html+'<p class="sub">'+(a.private?
      '价差损益按期末市值减期初市值再减净买入额计算。现金只计利息和费用。':
      '按上个净值日调整后持仓计算下一日市场损益。各项合计扣除费用后为净盈亏，四舍五入可能有分差。')+
      '盈亏贡献不能单独证明择时对错。</p>';
  }

  function concentration() {
    const c=Diagnosis.concentration(account().values,DATA);
    let left='<h2>最新持仓集中度</h2><p class="sub">不含现金和货币基金 · '+c.invested.length+' 项</p>';
    if (c.base) {
      left+='<div class="pair">'+metric('最大单项占比',pct(c.top))+metric('前三项合计',pct(c.top3))+'</div>';
      for (const [key,v] of c.invested.slice(0,5)) {
        left+='<div class="dxBar"><span>'+label(key)+'</span><i><i style="width:'+100*v/c.base+'%"></i></i><b>'+pct(v/c.base)+'</b></div>';
      }
      left+='<p class="sub">按权重平方和的倒数折算，相当于 '+c.effective.toFixed(2)+' 项等权持仓。该指标未考虑相关性或成分重叠。</p>';
    } else left+=hint('当前只有现金储备。');
    let right='<h2>压力损失来自哪里</h2><p class="sub">按最新全账户市值分组测算</p>';
    const rows=c.exposures.map(x=>[groups[x.key][0],pct(x.weight),DATA.shock[x.key]+'%',currency(x.loss||0)]);
    if (c.other) rows.push(['未分类',pct(c.other/c.total),'—','—']);
    right+=table(['资产','占比','假设变动','损失'],rows);
    if (c.other) right+=hint('有 '+currency(c.other)+' 未分类，仅列出已知部分，无法判断全部风险。',true);
    else {
      const worst=c.exposures[0], sum=c.exposures.reduce((n,x)=>n+x.loss,0);
      right+=hint(sum?'总情景损失 '+currency(sum)+'。其中 '+pct(worst.loss/sum)+' 来自'+groups[worst.key][0]+'。':'当前假设下无压力损失。');
    }
    el('concentration').innerHTML='<div class="box">'+left+'</div><div class="box">'+right+'</div>';
  }

  function overlaps() {
    el('dxClear').hidden=!funds;
    const target=el('lookthrough');
    if (!funds) {
      target.innerHTML=hint('请导入同一披露日的成分明细。未提供明细时无法判断重叠程度，不能据此认为持仓分散。')+
        '<p class="sub">按基金披露的实际权重填写百分数，例如 3.5 表示 3.5%。跨市场请使用统一的带市场标识的证券代码。只披露部分时不重新归一化。</p>';
      return;
    }
    const d=funds;
    let html='<p class="sub">披露日 '+d.date+' · 覆盖全账户 '+pct(d.mapped/d.total)+' · '+
      d.held.map(f=>f.code+' 已列 '+pct(f.coverage)).join('，')+'</p>';
    if (d.demo) html+=hint('虚构成分示例，仅演示算法，不代表基金真实持仓。',true);
    if (d.missing.length) html+='<p class="sub">缺少明细的非现金持仓　'+d.missing.join('、')+'</p>';
    if (d.pairs.length) {
      html+=table(['基金组合','共同证券数','权重重叠','较小一侧合计'],
        d.pairs.map(p=>[p.left+' × '+p.right,p.count,(p.partial?'至少 ':'')+pct(p.overlap),currency(p.matched)]));
      html+='<p class="sub">逐只取两基金中较小的成分权重相加。金额按账户实际持有市值折算后逐只取较小值，两两结果不可累加。部分明细只给出已知下限。</p>';
    } else html+=hint('只有一只在持基金匹配，至少需要两只才能比较。');
    if (d.shared.length) html+='<h3 class="details">共同证券合并敞口 · 前 10 项</h3>'+
      table(['证券','来源基金','合并市值','占全账户'],d.shared.slice(0,10).map(x=>[x.security,x.codes.join('、'),currency(x.amount),pct(x.amount/d.total)]));
    if (d.date!==last().day) html+='<p class="sub">使用披露日权重与最新持仓市值估算，期间成分可能变化。</p>';
    target.innerHTML=html;
  }

  function reset() {
    generation++;
    funds=null;
    el('dxFile').value='';
    el('dxInterval').value='all';
    for (const id of ['pnl','concentration','lookthrough','dxReview','dxError']) el(id).replaceChildren();
  }
  function draw() {
    el('demoDx').hidden=!!local;
    pnl();concentration();overlaps();
    const target=DATA.targets[model];
    const out=Object.keys(account().values).some(k=>!Object.hasOwn(target,k)&&account().values[k]>0);
    el('dxReview').textContent=out?'先核对未分类持仓的风险与用途。保留未分类余额期间不生成过渡金额。':
      '相对'+DATA.series[model].title+'，最大单项偏离 '+number(position.drift*100)+' 个百分点。可固定当前持仓，比较新增资金、一次调整和分批调整的成本及压力损失。';
  }

  function download(name,text) {
    const a=document.createElement('a');
    a.download=name;
    a.href=URL.createObjectURL(new Blob([text],{type:'text/plain;charset=utf-8'}));
    a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  }
  el('dxSave').onclick=()=>download('ETF-diagnosis-'+last().day+'.txt',
    ['ETF 持仓诊断 · '+el('source').textContent,'对照组合 · '+DATA.series[model].title,el('date').textContent,el('dxInterval').selectedOptions[0].text,
     ...['pnl','concentration','lookthrough','dxReview'].map(id=>el(id).innerText)].join('\n\n'));
  el('dxAccount').onclick=()=>download('account-example.csv',sample);
  el('dxHoldings').onclick=()=>download('components-example.csv',demoFunds);
  el('dxLoad').onclick=()=>el('dxFile').click();
  el('dxClear').onclick=()=>{generation++; funds=null; el('dxError').textContent='';overlaps();};
  el('dxFile').onchange=async e=>{
    const file=e.target.files[0]; e.target.value='';
    if (!file) return;
    const token=++generation;
    try {
      if (file.size>5*1024*1024) throw Error('文件须小于 5 MB。');
      const csv=await file.text();
      if (generation!==token) return;
      funds=Diagnosis.constituents(csv,last().day,account().values,Dashboard.splitRow);
      funds.demo=funds.held.some(f=>[...f.weights.keys()].some(k=>k.startsWith('DEMO.')));
      el('dxError').textContent='';
    } catch(error) {
      if (generation!==token) return;
      funds=null;
      el('dxError').textContent=error.message;
    }
    overlaps();
  };
  el('dxInterval').onchange=pnl;
  el('dxPlan').onclick=()=>el('planBtn').click();
  el('demoDx').onclick=()=>{
    local=Dashboard.personal(sample);local.example=true;
    render(true);
    funds=Diagnosis.constituents(demoFunds,last().day,local.values,Dashboard.splitRow);
    funds.demo=true;overlaps();
  };
  return {active,draw,reset};
}
