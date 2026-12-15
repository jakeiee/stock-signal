"""Local V3.3 ledger. Each date holds both paper accounts in the same transaction."""
from contextlib import closing
from datetime import date
import json
import math
import sqlite3


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def append(path, policy, mode, as_of, levels, sources, advance):
    """Validate the common history, then atomically append all unseen dates."""
    if mode not in ("forward", "replay"):
        raise ValueError("unknown ledger mode")
    frozen = date.fromisoformat(policy["frozen_at"])
    if not levels or max(levels) > as_of or (as_of - max(levels)).days > 7:
        raise ValueError("empty, stale or future common marks")
    if mode == "forward" and max(levels) <= frozen:
        return 0
    if mode == "replay" and max(levels) >= frozen:
        raise ValueError("replay must end before the freeze")
    expected = set(next(iter(policy["models"].values())))
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=20)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS spec(id INTEGER PRIMARY KEY CHECK(id=1), body TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS marks(day TEXT PRIMARY KEY, prices TEXT, states TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS imports(last_day TEXT PRIMARY KEY, as_of TEXT, sources TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, day TEXT, model TEXT,"
                   " recorded_at TEXT DEFAULT CURRENT_TIMESTAMP, decision TEXT, reason TEXT)")
        signature = _encode(dict(mode=mode, policy=policy))
        db.execute("INSERT OR IGNORE INTO spec VALUES(1,?)", (signature,))
        if db.execute("SELECT body FROM spec").fetchone()[0] != signature:
            raise ValueError("ledger policy or mode changed")
        history = db.execute("SELECT day, prices FROM marks ORDER BY day").fetchall()
        last = None
        states = {}
        if history:
            start = date.fromisoformat(history[0][0])
            last = date.fromisoformat(history[-1][0])
            old_dates = [date.fromisoformat(d) for d, _ in history]
            if old_dates != sorted(d for d in levels if start <= d <= last):
                raise ValueError("previous observation dates changed or missing")
            for day, (_, old) in zip(old_dates, history):
                prices = json.loads(old)
                if set(levels[day]) != expected or any(
                        not math.isclose(prices[k], levels[day][k], rel_tol=1e-9) for k in expected):
                    raise ValueError(f"revised history at {day}, review before continuing")
            states = json.loads(db.execute("SELECT states FROM marks ORDER BY day DESC LIMIT 1").fetchone()[0])
        else:
            # No retroactive performance on first use, even if the first run is delayed.
            start = max(levels) if mode == "forward" else min(levels)
        count = 0
        for day in sorted(d for d in levels if d >= start and (last is None or d > last)):
            if last and (day - last).days > 15:
                raise ValueError(f"gap in common observations before {day}")
            prices = levels[day]
            if set(prices) != expected or not all(0 < p < math.inf for p in prices.values()):
                raise ValueError("invalid or incomplete prices")
            gross = {k: prices[k] / levels[last][k] if last else 1. for k in prices}
            states = {m: advance(policy, m, day, gross, states.get(m)) for m in policy["models"]}
            db.execute("INSERT INTO marks VALUES(?,?,?)", (day.isoformat(), _encode(prices), _encode(states)))
            last = day
            count += 1
        if count:
            db.execute("INSERT INTO imports VALUES(?,?,?)", (last.isoformat(), as_of.isoformat(), _encode(sources)))
        return count


def read(path, *, with_prices=False):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
        db.execute("BEGIN")
        spec = json.loads(db.execute("SELECT body FROM spec").fetchone()[0])
        rows = [json.loads(s) for s, in db.execute("SELECT states FROM marks ORDER BY day")]
        if with_prices:
            spec["prices"] = [json.loads(p) for p, in db.execute("SELECT prices FROM marks ORDER BY day")]
        return spec, rows


def record_note(path, model, decision, reason):
    if not decision.strip() or not reason.strip():
        raise ValueError("decision and reason required")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        spec = json.loads(db.execute("SELECT body FROM spec").fetchone()[0])
        if spec["mode"] != "forward" or model not in spec["policy"]["models"]:
            raise ValueError("unknown model or not a forward ledger")
        day = db.execute("SELECT max(day) FROM marks").fetchone()[0]
        if not day:
            raise ValueError("no observations to annotate")
        db.execute("INSERT INTO notes(day,model,decision,reason) VALUES(?,?,?,?)",
                   (day, model, decision, reason))


def notes(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM notes ORDER BY id")]
