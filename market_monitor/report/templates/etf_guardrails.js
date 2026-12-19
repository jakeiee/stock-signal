'use strict';
const Guardrails = (() => {
  const equity = shares=>shares.domestic+shares.us;
  const lossRate = (shares,shock)=>Object.entries(shock)
    .reduce((sum,[key,move])=>sum-shares[key]*move/100,0);

  // Cumulative cents avoid a recurring rounding error when a year is split into months.
  function spending(annual, growth) {
    if (!Number.isFinite(annual)||annual<0||annual>1e12||
        !Number.isFinite(growth)||growth<0||growth>20) throw Error('请核对年提款和支出增幅。');
    const due=[0];
    for (let y=0;y<3;y++) {
      const start=due.at(-1), cents=Math.round(annual*100*(1+growth/100)**y);
      for (let m=1;m<=12;m++) due.push(start+Math.round(cents*m/12));
    }
    return due.map(n=>n/100);
  }

  function breakdown(weights, groups) {
    return Object.fromEntries(Object.entries(groups).map(([k,codes])=>
      [k,codes.reduce((sum,c)=>sum+weights[c],0)]));
  }

  // Explore the policy's equity mix in 0.1 percentage point increments.
  // Keep gold fixed and fund any extra cash from bonds before testing equity.
  function boundary(base, upper, needed, total, limit, shock) {
    const cash=Math.max(base.cash,Math.ceil(needed/total*1000-1e-10)/1000);
    if (cash+base.gold>1+1e-12) return {reason:'所需储备与固定黄金合计超过本金'};
    const domesticShare=base.domestic/equity(base);
    let result=null;
    for (let i=0;i<=Math.round(upper*1000);i++) {
      const share=i/1000, bond=1-cash-base.gold-share;
      if (bond < -1e-12) break;
      const mix={cash,gold:base.gold,bond:Math.max(0,bond),
        domestic:share*domesticShare,us:share*(1-domesticShare)};
      const loss=total*lossRate(mix,shock);
      if (loss<=limit+1e-7) result={mix,loss,share};
    }
    return result || {reason:'按此储备与黄金比例，即使权益为零也超出预算'};
  }

  function evaluate(position, config, model, options) {
    const {total,amount,loss}=position;
    const {limit,annual,growth,years}=options;
    if (!Number.isFinite(total)||total<=0||!Number.isFinite(limit)||limit<0||limit>total+1e-7||
        ![2,3].includes(years)) throw Error('请填写不超过账户总额的损失预算，并选择储备年限。');
    const due=spending(annual,growth), needed=due[12*years];
    const targets=Object.entries(config.targets).map(([key,weights])=>{
      const mix=breakdown(weights,config.groups);
      return {key,mix,share:equity(mix),cash:mix.cash*total,loss:total*lossRate(mix,config.shock)};
    });
    const base=targets.find(t=>t.key===model).mix;
    const upper=Math.max(...targets.map(t=>t.share));
    const cap=boundary(base,upper,needed,total,limit,config.shock);
    const current={cash:amount.cash,loss,share:amount.other?null:equity(amount)/total};
    const shortMonth=due.findIndex(v=>v>amount.cash+1e-7);
    return {current,targets,upper,base,cap,due,needed,shortMonth};
  }
  return {evaluate,spending};
})();
if (typeof module !== 'undefined') module.exports=Guardrails;
