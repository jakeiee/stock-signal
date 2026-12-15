'use strict';
// The only external flow is the signed amount on the CASH row, at the close.
const Dashboard = (() => {
  function splitRow(line) {
    const fields = [];
    let quoted = false, value = '';
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (ch === '"') {
        if (quoted && line[i + 1] === '"') { value += '"'; i++; }
        else if (!quoted && !value) quoted = true;
        else if (quoted && (!line[i+1] || line[i+1] === ',')) quoted = false;
        else throw Error('请检查 CSV 引号。');
      } else if (ch === ',' && !quoted) { fields.push(value.trim()); value = ''; }
      else value += ch;
    }
    if (quoted) throw Error('请检查 CSV 引号或单元格内的换行。');
    return [...fields, value.trim()];
  }

  function parseMoney(raw, signed = false) {
    if (!/^-?\d{1,13}(\.\d{1,2})?$/.test(raw) || (!signed && raw.startsWith('-')))
      throw Error('金额请用人民币数字，最多两位小数，市值不能为负。');
    return Math.round(Number(raw) * 100);
  }

  function personal(csv) {
    const lines = csv.trim().split(/\r?\n/).filter(x => x.trim());
    if (lines.length < 2) throw Error('未找到持仓数据。');
    const headers = splitRow(lines.shift());
    const [di, ci, vi, fi] = ['date', 'code', 'value', 'external'].map(k => headers.indexOf(k));
    if (Math.min(di, ci, vi) < 0 || new Set(headers).size !== headers.length)
      throw Error('需要 date、code、value 三列，每个列名只能出现一次。');
    const detail = ['net_buy','fee','income'].map(k=>headers.indexOf(k));
    const detailed = detail.every(i=>i>=0) && fi>=0;
    const dates = new Map(), codes = new Set();
    for (const line of lines) {
      const row = splitRow(line);
      if (row.length !== headers.length) throw Error('列数与表头不符。');
      const day = row[di], code = row[ci];
      if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(Date.parse(day)) ||
          new Date(day).toISOString().slice(0, 10) !== day) throw Error('日期格式应为 YYYY-MM-DD。');
      if (!/^(CASH|\d{6})$/.test(code)) throw Error('请保留六位代码，现金填 CASH。');
      if (!dates.has(day)) dates.set(day, {values:{}, flow:0, trades:{}});
      const record = dates.get(day);
      if (Object.hasOwn(record.values, code)) throw Error('同一天的持仓代码重复。');
      record.values[code] = parseMoney(row[vi]);
      codes.add(code);
      if (detailed) {
        const [buy,fee,income]=detail.map((j,i)=>parseMoney(row[j],i===0));
        if (code==='CASH' && buy!==0) throw Error('CASH 行的 net_buy 必须为零。');
        record.trades[code]={buy,fee,income};
      }
      if (fi >= 0) {
        const flow = parseMoney(row[fi], true);
        if (code !== 'CASH' && flow) throw Error('外部出入金只能填写在 CASH 行。');
        record.flow += flow;
      }
    }
    if (!codes.has('CASH')) throw Error('请列出 CASH 行，余额为零也要保留。');
    const points = [], records = [];
    let last = null, nav = 1, values;
    for (const day of [...dates.keys()].sort()) {
      const record = dates.get(day);
      if (Object.keys(record.values).length !== codes.size)
        throw Error('每个日期都需要完整的代码清单，未持有填零。');
      const total = Object.values(record.values).reduce((a,b) => a+b, 0);
      if (!Number.isSafeInteger(total) || total <= 0 || total <= record.flow)
        throw Error('快照总额或扣除当日净流入后的余额无效。');
      if (last === null && record.flow) throw Error('首日为期初快照，external 须为零。');
      if (detailed) {
        const prior=records.at(-1);
        if (!prior && Object.values(record.trades).some(x=>x.buy||x.fee||x.income))
          throw Error('首期买卖、费用、收入须为零。');
        let cashDelta=record.flow;
        for (const {buy,fee,income} of Object.values(record.trades)) {
          cashDelta+=income-buy-fee;
          if (!Number.isSafeInteger(cashDelta)) throw Error('交易金额超出范围。');
        }
        if (prior && prior.values.CASH+cashDelta!==record.values.CASH)
          throw Error(day+' 现金无法对账，请核对净买入、分红、费用和出入金。');
      }
      records.push(record);
      if (last !== null) nav *= (total - record.flow) / last;
      if (!(nav > 0 && Number.isFinite(nav))) throw Error('净值计算超出范围。');
      points.push([day, total / 100, fi < 0 ? null : nav, fi < 0 ? null : Math.max(0,-record.flow) / 100]);
      last = total;
      values = record.values;
    }
    const holdings = {};
    for (const [k,v] of Object.entries(values)) holdings[k] = v / 100;
    holdings['003003'] = (holdings['003003'] || 0) + holdings.CASH;
    delete holdings.CASH;
    return {title:'个人持仓', points, values:holdings, private:true, records, detailed};
  }

  function timeline(account) {
    let peak = 1, worst = 0, peakBalance = 0;
    const measured = !account.private || (account.points.length > 1 && account.points[0][2] !== null);
    return account.points.map(([day,balance,nav,paid]) => {
      peakBalance = Math.max(peakBalance, balance);
      if (measured) peak = Math.max(peak, nav);
      const dd = measured ? 1 - nav/peak : null;
      if (measured) worst = Math.max(dd, worst);
      return {day,balance,paid, gain:measured ? nav-1 : null, dd,
              worst: measured ? worst : null, balanceDD:1-balance/peakBalance};
    });
  }

  function exposure(values, config, target) {
    const total = Object.values(values).reduce((a,b) => a+b, 0);
    const amount = {};
    const known = new Set();
    let loss = 0, drift = 0;
    for (const [key, codes] of Object.entries(config.groups)) {
      amount[key] = codes.reduce((x,code) => x+(values[code] || 0), 0);
      loss -= amount[key] * config.shock[key] / 100;
      codes.forEach(code => known.add(code));
    }
    amount.other = 0;
    for (const code of new Set([...known, ...Object.keys(values)])) {
      const value = values[code] || 0;
      if (!known.has(code)) amount.other += value;
      drift = Math.max(drift, Math.abs(value / total - (target[code] || 0)));
    }
    return {total, amount, loss:amount.other ? null : loss, drift};
  }

  function budget(history, annual, cash, manual) {
    const year = history.at(-1).day.slice(0,4);
    const recorded = history.filter(p => p.day.startsWith(year));
    const paid = manual ?? (recorded[0].paid === null ? null :
      Math.round(recorded.reduce((n,p) => n + p.paid, 0)*100)/100);
    return {year, paid, remaining:paid === null || !annual ? null : annual-paid,
            years:annual ? cash/annual : null};
  }

  function plusMonths(ym, count) {
    const [year, month] = ym.split('-').map(Number);
    const index = month - 1 + count;
    return (year+Math.floor(index/12)) + '-' + String(index%12+1).padStart(2,'0');
  }
  function calendar(asof, next) {
    const months = Array.from({length:12}, (_,i) => plusMonths(asof.slice(0,7), i+1));
    const start = months.indexOf(next);
    return months.map((month,i) => ({month, review:start >= 0 && i >= start && (i-start)%3===0}));
  }
  return {personal, timeline, exposure, budget, plusMonths, calendar, splitRow};
})();
if (typeof module !== 'undefined') module.exports = Dashboard;
