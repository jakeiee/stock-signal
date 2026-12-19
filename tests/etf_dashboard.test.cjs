const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const D = require('../market_monitor/report/templates/etf_dashboard_core.js');
const policy = require('../config/etf_v33.json');
const shock = require('../config/etf_v32.json').joint_stress_pct;
const groups = {domestic:['510300','512890'],us:['513500'],bond:['511010','511020'],
                gold:['518880'],cash:['003003']};
const sample = file => fs.readFileSync(__dirname+'/../docs/examples/'+file,'utf8');
const close = (x,y) => assert.ok(Math.abs(x-y)<1e-9, x+' != '+y);
const csv = 'date,code,value,external\n';

test('V3.4 single snapshot merges cash and does not invent returns or spending',()=>{
  const a=D.personal('\ufeff'+sample('etf_v34.csv'));
  const h=D.timeline(a);
  assert.equal(a.values['003003'],7000);
  assert.equal(h[0].gain,null);
  assert.equal(h[0].dd,null);
  assert.equal(h[0].paid,null);
  assert.equal(D.budget(h,4000,7000).remaining,null);
  assert.equal(D.budget(h,4000,7000,3000).remaining,1000);
  assert.equal(D.budget(h,4000,7000,0).years,1.75);
});

test('V3 multi-date cash flows give time-weighted return and actual net transfers',()=>{
  const h=D.timeline(D.personal(sample('etf_account.csv')));
  close(h[2].gain,97890/100000*100885/96890-1);
  close(h[2].worst,.0211);
  assert.equal(D.budget(h,3000,0).paid,2000);
});

test('external contributions and withdrawals do not generate investment returns',()=>{
  const h=D.timeline(D.personal(csv+'2026-11-01,CASH,100,0\n2026-12-01,CASH,250,150\n2027-01-01,CASH,200,-50'));
  assert.equal(h[2].gain,0);
  assert.equal(h[2].dd,0);
  close(h[2].balanceDD,.2);
  assert.equal(D.budget(h,30,200).remaining,-20);
  assert.equal(D.budget(h,null,200).years,null);
});

test('multiple balance-only snapshots never assume zero transfers',()=>{
  const h=D.timeline(D.personal('date,code,value\n2026-01-01,CASH,5\n2026-01-31,CASH,10'));
  assert.equal(h[1].gain,null);
  assert.equal(h[1].worst,null);
  assert.equal(h[1].balance,10);
});

test('invalid inputs and inconsistent holdings fail closed',()=>{
  for(const row of ['2026-02-29,CASH,100,0','2026-01-01,CASH,100,-1','2026-05-01,510300,1,0',
    '2026-04-01,CASH,-1,0','2026-04-01,CASH,NaN,0','2026-05-01,CASH,10.123,0',
    '2026-01-01,CASH,10,0\n2026-01-01,CASH,10,0','2026-01-01,CASH,10,0\n2026-01-01,510300,0,1',
    '2026-01-01,CASH,10,0\n2026-01-02,CASH,10,0\n2026-01-02,510300,1,0',
    '2026-01-01,CASH,10,0\n2026-01-01,<img>,1,0','2026-01-01,CASH,10,0\n2026-01-02,CASH,5,5'])
      assert.throws(()=>D.personal(csv+row),row);
});

test('spreadsheet quoting, unordered rows and leading zeros',()=>{
  const a=D.personal('"date",code,description,value\r\n2026-01-01,"003003","x,y",1.02\r\n2026-01-01,CASH,z,0.03');
  close(a.values['003003'],1.05);
});

test('stress uses actual weights and blocks unknown holdings',()=>{
  const target=policy.models.E30_G5_D50;
  const x=D.exposure(target,{groups,shock},target);
  close(x.loss,.1575);
  close(x.drift,0);
  const y=D.exposure({...target,'999999':1},{groups,shock},target);
  assert.equal(y.loss,null);
  assert.equal(y.amount.other,1);
  close(y.drift,.5);
});

test('simulation includes opening fee and history peak',()=>{
  const h=D.timeline({points:[['2026-10-01',99730,.9973,0],['2026-11-01',99480,.9973,250]]});
  close(h[1].gain,-.0027);
  close(h[1].dd,.0027);
  close(h[1].worst,.0027);
  assert.equal(D.budget(h,3000,5000).remaining,2750);
});

test('review calendar rolls into next year every three months',()=>{
  const dates=D.calendar('2026-11-30','2026-12');
  assert.equal(dates.length,12);
  assert.deepEqual(dates.filter(x=>x.review).map(x=>x.month),['2026-12','2027-03','2027-06','2027-09']);
});

const T = require('../market_monitor/report/templates/etf_transition.js');
const book = D.personal(sample('etf_v34.csv')).values;
const settings = {upfront:0,monthly:100000,months:6,bps:30,limit:.18};
const compare = (options={},values=book,target=policy.models.E30_G5_D50) =>
  T.compare(values,target,{groups,shock},{...settings,...options});

test('transition compares identical deposits and counts post-adjustment breaches',()=>{
  const {initial,plans}=compare();
  assert.equal(initial.capital,10000000);
  assert.equal(initial.loss,2045000);
  assert.equal(plans.add.end.loss,2087373);
  assert.ok(plans.add.end.risk<initial.risk && plans.add.end.loss>initial.loss);
  assert.deepEqual(Object.values(plans).map(p=>p.above),[12,0,2]);
  assert.deepEqual(Object.values(plans).map(p=>p.costs),[2331,9943,9063]);
  assert.equal(plans.add.sales,0);
  assert.equal(plans.once.rows.slice(1).some(r=>r.sales>0),false);
  assert.equal(plans.phased.rows.slice(6).some(r=>r.sales>0),false);
});

test('flat prices and no flows yield a straight transition at zero costs',()=>{
  for (const months of [3,6,12]) {
    const {plans,initial}=compare({monthly:0,bps:0,months,limit:null});
    assert.equal(plans.add.end.capital,initial.capital);
    assert.equal(plans.add.end.equity,initial.equity);
    assert.equal(plans.phased.above,null);
    assert.equal(plans.phased.costs,0);
    assert.equal(plans.once.rows[0].equity,.30);
    plans.phased.rows.forEach((r,i)=>{
      const goal=.43-.13*Math.min(i+1,months)/months;
      assert.ok(Math.abs(r.equity-goal)<.00001);
    });
  }
});

test('upfront applies once and cash reserve gets priority',()=>{
  const {plans}=compare({upfront:10000,monthly:10});
  assert.equal(plans.add.rows[0].buys,0);
  assert.equal(plans.add.rows[0].fee,0);
  assert.equal(plans.add.rows[0].deposit,10010);
  assert.equal(plans.add.rows[1].deposit,10);
  assert.equal(plans.add.end.cash,710120);
});

test('unknown positions, invalid amounts and out-of-bounds parameters stop projections',()=>{
  for (const arg of [{months:0},{months:7},{bps:201},{bps:-1},{upfront:1.5},
                      {monthly:Infinity},{limit:1.01},{limit:NaN}])
    assert.throws(()=>compare(arg));
  for (const a of [{...book,'999999':1},{...book,'510300':-10},{'003003':NaN},{}])
    assert.throws(()=>compare({},a));
  assert.doesNotThrow(()=>compare({},{...book,'999999':0}));
});

test('transition fees are two-sided and based on actual ETF changes',()=>{
  const {plans}=compare({monthly:0});
  const r=plans.once.rows[0];
  assert.ok(r.sales>0 && r.buys>0);
  assert.equal(r.fee,Math.round(.003*(r.buys+r.sales)));
  assert.equal(r.changes['003003'],r.sales-r.buys-r.fee);
  assert.equal(plans.once.costs,r.fee);
});

test('every month reconciles for varied holdings, costs and targets',()=>{
  let seed=36;
  const rand=n=>{seed=(1664525*seed+1013904223)>>>0; return seed%n;};
  for (const target of Object.values(policy.models)) {
    for (let i=0; i<120; i++) {
      const values=Object.fromEntries(Object.keys(target).map(code=>[code,rand(1000000)/100]));
      const months=[3,6,12][i%3], bps=i%2?200:rand(201);
      const monthly=rand(200000),upfront=rand(500000);
      const {initial,plans}=compare({months,bps,monthly,upfront},values,target);
      for (const [key,plan] of Object.entries(plans)) {
        assert.equal(plan.rows.length,12);
        let balance=initial.capital;
        plan.rows.forEach((r,j)=>{
          assert.ok(Object.values(r.next).every(v=>Number.isSafeInteger(v)&&v>=0));
          assert.equal(r.capital+r.fee,balance+r.deposit);
          assert.equal(r.deposit,j===0?upfront+monthly:monthly);
          assert.equal(Object.values(r.changes).reduce((x,y)=>x+y,0),r.deposit-r.fee);
          assert.equal(r.fee,Math.round((r.sales+r.buys)*bps/10000));
          balance=r.capital;
        });
        if (key==='add') assert.equal(plan.sales,0);
        else assert.ok(plan.end.drift<.0001);
      }
    }
  }
});

const Dx = require('../market_monitor/report/templates/etf_diagnosis.js');
const ledger = sample('etf_v37.csv');
const components = sample('etf_v37_components.csv');

test('diagnosis reconciles transactions, distributions and external flows in cents',()=>{
  const a=D.personal(ledger);
  const p=Dx.profit(a,{},'all');
  assert.deepEqual([p.net,p.fees,p.flow],[-491600,1600,50000]);
  assert.equal(p.parts.reduce((s,x)=>s+x.net,0),p.net);
  assert.equal(p.parts[0].code,'510300');
  assert.equal(p.parts[0].net,-500500);
  assert.equal(p.parts.find(x=>x.code==='512890').net,29500);
  const low=Dx.profit(a,{},'worst');
  assert.deepEqual([low.first,low.last,low.net],['2025-11-28','2026-03-31',-951000]);
  close(low.gain,-.0951);
  assert.equal(Dx.profit(a,{},'last').net,p.net-low.net);
  const legacy=Dx.profit(D.personal(sample('etf_account.csv')),{},'all');
  assert.deepEqual([legacy.net,legacy.fees],[188500,1500]);
});

test('diagnosis refuses unreconciled cash and avoids invented performance',()=>{
  assert.throws(()=>D.personal(ledger.replace('10284','10284.01')),/无法对账/);
  assert.throws(()=>D.personal(ledger.replace('30000,0','30000,1')),/首期/);
  assert.throws(()=>D.personal(ledger.replace('10284,0','10284,1')),/CASH/);
  assert.equal(Dx.profit(D.personal(sample('etf_v34.csv')),{},'all'),null);
  assert.equal(Dx.profit(D.personal('date,code,value\n2026-01-01,CASH,10\n2026-01-02,CASH,9'),{},'last'),null);
  const a=D.personal(csv+'2026-01-01,CASH,100,0\n2026-01-02,CASH,80,-20');
  assert.equal(Dx.profit(a,{},'worst'),null);
  const p=Dx.profit(a,{},'all');
  assert.equal(p.net,0);
  assert.equal(p.fees,null);
  assert.deepEqual(p.parts,[]);
});

test('simulated losses start before initial fees and exclude withdrawals',()=>{
  const a={points:[['2025-01-01',99,.99,0],['2025-01-02',80,.9,10],['2025-01-03',86,.9675,0]],
    attribution:[[100,0],[200,-800],[200,-200]]};
  const config={initial:100,assetOrder:['510300']};
  const p=Dx.profit(a,config,'worst');
  assert.deepEqual([p.first,p.net,p.fees,p.parts[0].net],['建仓前',-1000,200,-800]);
  assert.equal(Dx.profit(a,config,'last').parts[0].net,600);
});

test('concentration excludes reserves and keeps unmapped exposure visible',()=>{
  const c=Dx.concentration({'003003':40,'510300':20,'512890':20,'123456':20},{groups,shock});
  close(c.top,1/3);
  close(c.effective,3);
  close(c.top3,1);
  assert.equal(c.other,20);
  assert.equal(c.exposures[0].loss,16);
  assert.equal(Dx.concentration({'003003':100},{groups,shock}).effective,null);
});

const checkComponents = text=>Dx.constituents(text,'2026-11-30',D.personal(ledger).values,D.splitRow);
test('partial disclosures keep original weights and distinguish matched from gross exposure',()=>{
  const d=checkComponents(components);
  const [pair]=d.pairs;
  assert.equal(pair.partial,true);
  close(pair.overlap,.25);
  close(pair.matched,5300);
  close(d.shared[0].amount,9200);
  close(d.mapped,25900);
  assert.deepEqual(d.missing.sort(),['511010','513500']);
  const full=checkComponents(components.replace('C,30','C,65').replace('D,15','D,65'));
  assert.equal(full.pairs[0].partial,false);
  close(full.pairs[0].overlap,.25);
});

test('component dates, duplicated securities, malformed and excessive weights fail closed',()=>{
  for(const bad of ['2026-09-29','2026-12-31','2026-02-30'])
    assert.throws(()=>checkComponents(components.replace('2026-09-30',bad)));
  for(const bad of ['demo.a,10','X,80','X,-1','X,NaN','X,0','<img>,20'])
    assert.throws(()=>checkComponents(components.replace('DEMO.B,10',bad)));
});

const G = require('../market_monitor/report/templates/etf_guardrails.js');
function simulateBudget(options={},values={'003003':10000,'511010':55000,'510300':30000,'518880':5000}) {
  const config={groups,shock,targets:policy.models};
  const position=D.exposure(values,config,policy.models.E30_G5_D50);
  return G.evaluate(position,config,'E30_G5_D50',{annual:3000,growth:0,years:2,limit:15000,...options});
}

test('CNY budget separates actual exposure from reference targets and respects the loss ceiling',()=>{
  const r=simulateBudget();
  close(r.current.loss,15750);
  close(r.targets[0].loss,15750);
  close(r.targets[1].loss,17500);
  close(r.cap.share,.278);
  close(r.cap.loss,14980);
  close(r.cap.mix.domestic,.278*.3);
  close(r.cap.mix.us,.278*.7);
  close(r.cap.mix.bond,.572);
  close(r.cap.mix.cash,.1);
  close(Object.values(r.cap.mix).reduce((a,b)=>a+b),1);
  assert.equal(r.needed,6000);
  assert.equal(r.shortMonth,-1);
  assert.equal(simulateBudget({limit:15750}).cap.share,.30);
  assert.equal(simulateBudget({limit:15749.99}).cap.share,.299);
  assert.equal(simulateBudget({limit:100000}).cap.share,.35);
});

test('zero equity boundary and infeasible cash or stress cases remain distinct',()=>{
  assert.equal(simulateBudget({limit:5250}).cap.share,0);
  assert.match(simulateBudget({limit:5249.99}).cap.reason,/权益为零/);
  assert.match(simulateBudget({annual:48000}).cap.reason,/超过本金/);
  const r=simulateBudget({annual:47500,limit:1000});
  close(r.cap.mix.cash,.95);
  close(r.cap.mix.bond,0);
  assert.equal(r.cap.share,0);
});

test('reserve horizon compounds spending once a year and rounds cash up',()=>{
  const r=simulateBudget({annual:4000,growth:5,years:3});
  assert.deepEqual([r.due[12],r.due[24],r.due[36]],[4000,8200,12610]);
  assert.equal(r.needed,12610);
  assert.equal(r.shortMonth,29);
  close(r.cap.mix.cash,.127);
  assert.equal(simulateBudget({annual:4000,growth:5,years:2}).needed,8200);
  assert.equal(simulateBudget({annual:5000}).shortMonth,25);
  assert.equal(simulateBudget({annual:0}).shortMonth,-1);
  assert.equal(G.spending(1000.01,0)[36],3000.03);
});

test('unknown holdings prevent a whole-account loss estimate and do not erase known cash',()=>{
  const r=simulateBudget({annual:3000},{'003003':500,'999999':99500});
  assert.equal(r.current.loss,null);
  assert.equal(r.current.share,null);
  assert.equal(r.shortMonth,3);
  close(r.targets[0].loss,15750);
});

test('loss, growth, withdrawal and horizon input constraints',()=>{
  for(const bad of [{annual:-1},{annual:Infinity},{growth:21},{growth:NaN},{limit:100001},
                    {limit:-1},{limit:null},{years:4}]) assert.throws(()=>simulateBudget(bad));
});
