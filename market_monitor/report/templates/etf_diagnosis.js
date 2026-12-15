'use strict';
const Diagnosis = (() => {
  const sum = values=>values.reduce((a,b)=>a+b,0);
  const CASH='003003';

  function period(a, mode) {
    const points=a.points, end=points.length-1;
    if (a.private && (!end || points[0][2]===null)) return null;
    const start=a.private?0:-1;
    if (mode==='last') return [end-1,end];
    if (mode==='worst') {
      let high=1, peak=start, worst=0, span=null;
      points.forEach(([, ,nav],i)=>{
        if (nav>=high) { high=nav; peak=i; }
        const loss=1-nav/high;
        if (loss>worst) { worst=loss; span=[peak,i]; }
      });
      return span;
    }
    return [start,end];
  }

  // Flows and attribution are in integer cents. End-of-day transfers never create profit.
  function profit(a, config, mode) {
    const span=period(a,mode);
    if (!span) return null;
    const [first,last]=span, pts=a.points, parts=[];
    const opening=Math.round(100*(first<0?config.initial:pts[first][1]));
    const ending=Math.round(100*pts[last][1]);
    const flow=a.private?sum(a.records.slice(first+1,last+1).map(x=>x.flow)):
      -sum(pts.slice(first+1,last+1).map(p=>Math.round(p[3]*100)));
    let fees=null;
    if (a.private && a.detailed) {
      for (const code of Object.keys(a.records[last].values)) {
        const change=a.records[last].values[code]-a.records[first].values[code];
        let buy=0, fee=0, income=0;
        for(let j=first+1;j<=last;j++){
          const trade=a.records[j].trades[code];
          buy+=trade.buy; fee+=trade.fee; income+=trade.income;
        }
        const price=code==='CASH'?0:change-buy;
        parts.push({code,price,buy,fee,income,net:price+income-fee});
      }
      fees=sum(parts.map(p=>p.fee));
      if (sum(parts.map(p=>p.net))!==ending-opening-flow) throw Error('盈亏明细无法对账。');
    } else if (!a.private && a.attribution) {
      const delta=i=>a.attribution[last][i]-(first<0?0:a.attribution[first][i]);
      fees=delta(0);
      config.assetOrder.forEach((code,i)=>parts.push({code,net:delta(i+1)}));
    }
    return {opening,ending,flow,fees,net:ending-opening-flow,parts:parts.sort((x,y)=>x.net-y.net),
      first:first<0?'建仓前':pts[first][0],last:pts[last][0],
      gain:pts[last][2]/(first<0?1:pts[first][2])-1};
  }

  function concentration(values, config) {
    const total=sum(Object.values(values));
    const invested=Object.entries(values).filter(([k,v])=>k!==CASH && v>0).sort((a,b)=>b[1]-a[1]);
    const base=sum(invested.map(([,v])=>v));
    const hhi=base?sum(invested.map(([,v])=>(v/base)**2)):null;
    const exposures=Object.entries(config.groups).map(([key,codes])=>{
      const value=sum(codes.map(code=>values[code]||0));
      return {key,value,weight:value/total,loss:-value*config.shock[key]/100};
    }).filter(x=>x.value>0).sort((x,y)=>y.loss-x.loss);
    const known=new Set(Object.values(config.groups).flat());
    const other=sum(invested.filter(([code])=>!known.has(code)).map(([,v])=>v));
    return {invested,total,base,top:base?invested[0][1]/base:null,
      top3:base?sum(invested.slice(0,3).map(([,v])=>v))/base:null,
      effective:hhi?1/hhi:null,exposures,other};
  }

  function constituents(csv, asof, values, splitRow) {
    const lines=csv.trim().split(/\r?\n/).filter(s=>s.trim());
    if (lines.length<2) throw Error('成分明细为空。');
    const header=splitRow(lines.shift());
    const columns=['as_of','etf','security','weight_pct'].map(k=>header.indexOf(k));
    if (columns.some(i=>i<0)||new Set(header).size!==header.length)
      throw Error('成分表须含 as_of、etf、security、weight_pct 四列。');
    const funds=new Map();
    let date;
    for (const line of lines) {
      const row=splitRow(line);
      const [day,code,id,w]=columns.map(i=>row[i]);
      if (row.length!==header.length || !/^\d{4}-\d{2}-\d{2}$/.test(day) ||
          !Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0,10)!==day ||
          (date && date!==day) || day>asof) throw Error('成分日期必须一致且不晚于最新持仓日。');
      date=day;
      if (!/^\d{6}$/.test(code)||code===CASH||!/^[A-Za-z0-9][A-Za-z0-9.:-]{0,39}$/.test(id)||
          !/^\d{1,3}(\.\d{1,6})?$/.test(w)||Number(w)<=0||Number(w)>100)
        throw Error('请检查六位 ETF 代码、证券标识及百分数权重（0 到 100，最多六位小数）。');
      if (!funds.has(code)) funds.set(code,{code,weights:new Map(),coverage:0});
      const f=funds.get(code), security=id.toUpperCase(), weight=Number(w)/100;
      if (f.weights.has(security)) throw Error('同一 ETF 的证券标识重复。');
      f.weights.set(security,weight);
      f.coverage+=weight;
      if (f.coverage>1+1e-9) throw Error('单只 ETF 的成分合计超过 100%。');
    }
    const held=[...funds.values()].filter(f=>values[f.code]>0);
    if (!held.length) throw Error('成分表中没有当前持有的基金。');
    if (held.length>100) throw Error('一次最多比较 100 只持仓。');
    const pairs=[], aggregate=new Map(),total=sum(Object.values(values));
    for (const [i,f] of held.entries()) {
      for (const [security,w] of f.weights) {
        if (!aggregate.has(security)) aggregate.set(security,{security,amount:0,codes:[]});
        const item=aggregate.get(security);
        item.amount+=values[f.code]*w;
        item.codes.push(f.code);
      }
      for (const g of held.slice(i+1)) {
        let overlap=0, matched=0, count=0;
        for (const [id,w] of f.weights) {
          if (!g.weights.has(id)) continue;
          const other=g.weights.get(id);
          overlap+=Math.min(w,other);
          matched+=Math.min(w*values[f.code],other*values[g.code]);
          count++;
        }
        pairs.push({left:f.code,right:g.code,count,overlap,matched,
                    partial:f.coverage<1-1e-9||g.coverage<1-1e-9});
      }
    }
    const shared=[...aggregate.values()].filter(v=>v.codes.length>1).sort((a,b)=>b.amount-a.amount);
    const mapped=sum(held.map(f=>f.coverage*values[f.code]));
    const missing=Object.keys(values).filter(k=>k!==CASH && values[k]>0 && !funds.has(k));
    return {date,held,missing,mapped,total,shared,pairs:pairs.sort((a,b)=>b.matched-a.matched)};
  }
  return {profit,concentration,constituents};
})();
if (typeof module !== 'undefined') module.exports=Diagnosis;
