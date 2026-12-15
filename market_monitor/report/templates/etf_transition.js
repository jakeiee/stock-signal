'use strict';
// All cash flows, market values and fees inside the simulator are integer fen.
const Transition = (() => {
  const CASH = '003003';
  const sum = values => values.reduce((a,b) => a+b, 0);
  const total = book => sum(Object.values(book));
  const strategies = {add:'只用新增资金', once:'一次调整', phased:'分批调整'};

  function status(book, target, config) {
    const capital = total(book);
    const value = group => sum(config.groups[group].map(k=>book[k]));
    const loss = Math.round(-sum(Object.keys(config.groups).map(k=>value(k)*config.shock[k]))/100);
    return {capital, loss, risk:loss/capital, cash:book[CASH],
      equity:(value('domestic')+value('us'))/capital,
      drift:Math.max(...Object.keys(target).map(k=>Math.abs(book[k]/capital-target[k])))};
  }

  function trade(book, deposit, target, bps, remaining) {
    const rate = bps/10000;
    const keys = Object.keys(target).filter(k=>k!==CASH);
    const assets = total(book)+deposit;
    // Allocate the inflow without spending old cash. Keep the reserve first.
    const reserve = Math.min(deposit,Math.max(0,Math.round(assets*target[CASH])-book[CASH]));
    const gaps = keys.map(k=>Math.max(0,assets*target[k]-book[k]));
    const gap = sum(gaps);
    const invest = (deposit-reserve)/(1+rate);
    const anchor = keys.map((k,i)=>book[k]+(gap>0 ? invest*gaps[i]/gap : 0));
    // The final target depends on the cost of net ETF changes. Solve before rounding.
    const fraction = remaining ? 1/remaining : 0;
    const desired = fee=>keys.map((k,i)=>
      anchor[i]+fraction*((assets-fee)*target[k]-anchor[i]));
    let fee = 0;
    for (let i=0; i<10; i++) {
      const values = desired(fee);
      fee = rate*sum(keys.map((k,j)=>Math.abs(values[j]-book[k])));
    }
    const values = desired(fee);
    const next = {}, changes = {};
    let buys=0, sales=0;
    keys.forEach((k,i)=>{
      // Retain sub-cent residuals in cash, never manufacture an ETF sale to pay a fee.
      next[k]=Math.floor(values[i]+1e-7);
      changes[k]=next[k]-book[k];
      buys+=Math.max(0,changes[k]);
      sales+=Math.max(0,-changes[k]);
    });
    fee=Math.round((buys+sales)*bps/10000);
    next[CASH]=book[CASH]+deposit+sales-buys-fee;
    changes[CASH]=next[CASH]-book[CASH];
    if (Object.values(next).some(v=>!Number.isSafeInteger(v)||v<0) ||
        total(next)+fee!==assets || (!remaining && (sales || changes[CASH]<0)))
      throw Error('金额无法对账，请检查输入。');
    return {next, changes, buys, sales, fee};
  }

  function compare(holdings, target, config, options) {
    const {upfront,monthly,months,bps,limit}=options;
    if (![upfront,monthly].every(x=>Number.isSafeInteger(x)&&x>=0) ||
        ![3,6,12].includes(months) || !Number.isInteger(bps) || bps<0 || bps>200 ||
        !(limit===null || (Number.isFinite(limit) && limit>=0 && limit<=1)))
      throw Error('请检查资金、分批月数、费率和风险参数。');
    if (Object.entries(holdings).some(([k,v])=>!Number.isFinite(v)||v<0||(v>0&&!Object.hasOwn(target,k))))
      throw Error('存在未分类资产或无效市值，暂停测算。请先核对范围，未分类资产不会被自动视为可卖出。');
    const initial = Object.fromEntries(Object.keys(target).map(k=>[k,Math.round((holdings[k]||0)*100)]));
    const original = total(initial);
    if (original<=0 || original+upfront+12*monthly>1e13) throw Error('期初须有资产，合计金额不能超过 1,000 亿元。');
    const plans = {};
    for (const key of Object.keys(strategies)) {
      const duration = key==='add'?0:key==='once'?1:months;
      let book=initial, costs=0, sales=0, buys=0, above=0;
      const rows=[];
      for (let i=0;i<12;i++) {
        const deposit=monthly+(i===0?upfront:0);
        const tx=trade(book,deposit,target,bps,Math.max(0,duration-i));
        const s=status(tx.next,target,config);
        costs+=tx.fee;
        sales+=tx.sales;
        buys+=tx.buys;
        if (limit!==null && s.risk>limit+1e-10) above++;
        rows.push({...s,...tx,deposit});
        book=tx.next;
      }
      const end=rows.at(-1);
      if (end.capital+costs!==original+upfront+12*monthly) throw Error('全年资金无法对账。');
      plans[key]={rows,costs,sales,buys,end,above:limit===null?null:above};
    }
    return {initial:status(initial,target,config),plans};
  }
  return {compare,strategies};
})();
if (typeof module!=='undefined') module.exports=Transition;
