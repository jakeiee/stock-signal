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
