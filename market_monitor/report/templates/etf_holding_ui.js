function drawHolding() {
  const data=DATA.holding, group=data.results[model], years=Number(el('holdYears').value);
  const start=el('holdStart').value, title=DATA.series[model].title;
  const options=group[start+years], once=options[1], count=once.n;
  const name=k=>k==='1'?'一次投入':'分 '+k+' 个月';
  const wait=n=>n===null?'—':n+' 个月';
  const table=(headers,rows)=>'<table><thead><tr>'+headers.map(h=>'<th>'+h+'</th>').join('')+
    '</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(c=>'<td>'+c+'</td>').join('')+
    '</tr>').join('')+'</tbody></table>';
  el('source').textContent='历史代理研究';
  el('date').textContent=data.first+' 至 '+data.last+' · 人民币 · 无提款';
  el('switchTitle').textContent='研究组合';
  el('holdDesc').textContent=title+' · '+el('holdStart').selectedOptions[0].text+' · 持有 '+years+
    ' 年 · '+count+' 个完整窗口。以下概览为一次投入。';
  el('holdMetrics').innerHTML=metric('期末亏损窗口',once.negative+' / '+count)+
    metric('累计收益中位数',pct(once.median))+metric('最差累计收益',pct(once.worst),once.start+' 开始')+
    metric('最大月末回撤',pct(once.drawdown),'含建仓费用','negative');
  note('holdNote','在 '+count+' 个窗口中，有 '+once.open+' 个在期末仍未收复最深回撤前的高点。'+
    (once.typical===null?'':'其余窗口从前高到恢复的中位时间为 '+wait(once.typical)+'，最长 '+wait(once.longest)+'。'));
  const entries=Object.entries(options);
  const max=Math.max(...entries.map(([,o])=>1+o.median));
  el('holdBars').innerHTML=entries.map(([k,o])=>'<div class="dxBar"><span>'+name(k)+
    '</span><i><i style="width:'+100*(1+o.median)/max+'%"></i></i><b>¥'+Math.round(100000*(1+o.median)).toLocaleString('zh-CN')+'</b></div>').join('');
  el('holdCompare').innerHTML=table(['建仓方式','收益中位数','最差收益','最差起点','最大月末回撤','期末亏损','胜过一次'],
    entries.map(([k,o])=>[name(k),pct(o.median),pct(o.worst),o.start,pct(o.drawdown),o.negative+' / '+count,k==='1'?'—':o.better+' / '+count]));
  el('holdRecovery').innerHTML=table(['建仓方式','首次回本中位时间','从未回本','收复前高中位时间','最长已恢复','未收复前高'],
    entries.map(([k,o])=>[name(k),wait(o.principal),o.below,wait(o.typical),wait(o.longest),o.open+' / '+count]));
  el('holdHorizons').innerHTML=table(['一次投入','完整窗口','期末亏损','最差收益','收益中位数','未收复前高'],[3,5,10].map(n=>{
    const o=group[start+n][1];
    return [n+' 年',o.n,o.negative,pct(o.worst),pct(o.median),o.open];
  }));
  el('holdBasis').textContent='按月末观察，每月投入一份等额初始资金及其利息，首份立即投入，已投入部分每季度再平衡，单边费用 '+data.costBps+' 个基点。';
}
document.getElementById('holdStart').onchange=drawHolding;
document.getElementById('holdYears').onchange=drawHolding;
