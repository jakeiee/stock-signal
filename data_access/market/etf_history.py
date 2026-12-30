import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import List, Optional, Tuple

import pandas as pd
import requests

from data_access.cache import CachedSeries


def _exchange_prefix(symbol: str) -> str:
    code = str(symbol).strip()
    return "sh" if code.startswith(("5", "6")) else "sz"


def _eastmoney_secid(symbol: str) -> str:
    code = str(symbol).strip()
    market = "1" if code.startswith(("5", "6")) else "0"
    return f"{market}.{code}"


def _get_resilient(
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    timeout: int = 15,
    prefer_direct: bool = False,
) -> requests.Response:
    """对国内公开行情域名执行代理容错请求，并确保关闭 Session 避免 ResourceWarning。"""
    order = (False, True) if prefer_direct else (True, False)
    last_exc: Optional[Exception] = None
    for trust_env in order:
        try:
            with requests.Session() as sess:
                sess.trust_env = trust_env
                resp = sess.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                )
                resp.raise_for_status()
                return resp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


@dataclass(frozen=True)
class EtfHistoryResult:
    frame: pd.DataFrame
    source: str
    fetched_at: str
    from_cache: bool
    stale_cache: bool
    adjustment: str

    def to_result(self):
        """转换为数据层统一契约 DataResult。"""
        from data_access.contracts import DataResult

        return DataResult.ok(
            {"df": self.frame, "adjustment": self.adjustment},
            source=self.source,
            fetched_at=self.fetched_at,
            from_cache=self.from_cache,
            stale_cache=self.stale_cache,
            is_stale=self.stale_cache,
            data_date=str(pd.to_datetime(self.frame["date"].iloc[-1]).date())
            if len(self.frame)
            else None,
        )


def _safe_symbol(symbol: str) -> str:
    value = re.sub(r"[^0-9A-Za-z_.-]", "_", symbol)
    if not value:
        raise ValueError("symbol is empty")
    return value


class PublicEtfHistory:
    SOURCE = "AkShare fund_etf_hist_em / Eastmoney"
    DIRECT_EM_SOURCE = "Eastmoney push2his direct"
    TENCENT_SOURCE = "Tencent newfqkline / QQ Finance"
    _EM_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    _TENCENT_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    _HEADERS = {"User-Agent": "Mozilla/5.0"}

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(self.cache_dir, max_cache_age_days, self.SOURCE)

    def _key(self, symbol: str, adjustment: str):
        return ("{}_{}".format(_safe_symbol(symbol), adjustment),)

    def _paths(self, symbol: str, adjustment: str):
        return self._cache.paths(*self._key(symbol, adjustment))

    def _load_cache(self, symbol: str, adjustment: str) -> Optional[pd.DataFrame]:
        return self._cache.load(*self._key(symbol, adjustment), validate=self._validate)

    def _cache_is_fresh(self, symbol: str, adjustment: str) -> bool:
        return self._cache.is_fresh(*self._key(symbol, adjustment))

    def _read_cached_source(self, symbol: str, adjustment: str) -> str:
        _, _, metadata_path = self._paths(symbol, adjustment)
        if not metadata_path.is_file():
            return self.SOURCE
        try:
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            src = str(meta.get("source") or "").strip()
            return src or self.SOURCE
        except Exception:  # noqa: BLE001
            return self.SOURCE

    @staticmethod
    def _validate(frame: pd.DataFrame) -> pd.DataFrame:
        required = {"date", "close"}
        missing = required.difference(frame.columns)
        if missing:
            raise ValueError("ETF history missing: " + ", ".join(sorted(missing)))
        clean = frame[["date", "close"]].copy()
        clean["date"] = pd.to_datetime(clean["date"], errors="raise")
        clean["close"] = pd.to_numeric(clean["close"], errors="coerce")
        clean = clean.dropna().loc[lambda value: value["close"] > 0]
        clean = clean.sort_values("date").drop_duplicates("date", keep="last")
        if len(clean) < 2:
            raise ValueError("ETF history has fewer than two valid observations")
        return clean.reset_index(drop=True)

    def _fetch(self, symbol: str, adjustment: str) -> pd.DataFrame:
        import akshare as ak

        raw = ak.fund_etf_hist_em(
            symbol=symbol,
            period="daily",
            start_date="20050101",
            end_date=datetime.now().strftime("%Y%m%d"),
            adjust=adjustment,
        )
        if raw is None or raw.empty:
            raise ValueError("no ETF history for {}".format(symbol))
        if "日期" not in raw.columns or "收盘" not in raw.columns:
            raise ValueError("upstream ETF fields changed")
        return self._validate(raw.rename(columns={"日期": "date", "收盘": "close"}))

    def _fetch_eastmoney_direct(self, symbol: str, adjustment: str) -> pd.DataFrame:
        """对东财 push2his 绕过本机代理直连取数，保持原汁原味复权口径。"""
        fqt = {"": "0", "qfq": "1", "hfq": "2"}[adjustment]
        params = {
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f116",
            "ut": "7eea3edcaed734bea9cbfc24409ed989",
            "klt": "101",
            "fqt": fqt,
            "beg": "20050101",
            "end": datetime.now().strftime("%Y%m%d"),
            "secid": _eastmoney_secid(symbol),
        }
        with requests.Session() as sess:
            sess.trust_env = False
            resp = sess.get(
                self._EM_KLINE_URL,
                params=params,
                headers=self._HEADERS,
                timeout=8,
            )
            resp.raise_for_status()
            payload = resp.json()
        klines = ((payload.get("data") or {}).get("klines")) or []
        if not klines:
            raise ValueError("eastmoney direct returned empty klines for {}".format(symbol))
        rows = []
        for line in klines:
            parts = str(line).split(",")
            if len(parts) >= 3:
                rows.append({"date": parts[0], "close": parts[2]})
        if not rows:
            raise ValueError("eastmoney direct returned no valid rows for {}".format(symbol))
        return self._validate(pd.DataFrame(rows))

    @staticmethod
    def _extract_tencent_rows(node: dict, adjustment: str) -> List[list]:
        """按严格复权口径提取腾讯 newfqkline 节点，绝不用未复权价冒充复权价。"""
        if adjustment == "hfq":
            if "hfqday" in node:
                return list(node.get("hfqday") or [])
            # 腾讯对从未分红/拆分的标的仅返回 day 字段；若存在 qfqday 却缺 hfqday 则存在复权事件，拒绝降级
            if "qfqday" in node:
                raise ValueError("Tencent newfqkline missing hfqday for adjusted ETF")
            return list(node.get("day") or [])
        if adjustment == "qfq":
            if "qfqday" in node:
                return list(node.get("qfqday") or [])
            if "hfqday" in node:
                raise ValueError("Tencent newfqkline missing qfqday for adjusted ETF")
            return list(node.get("day") or [])
        return list(node.get("day") or [])

    def _fetch_tencent_fqkline(
        self,
        symbol: str,
        adjustment: str,
        *,
        start_year: int = 2005,
        today: Optional[date] = None,
    ) -> pd.DataFrame:
        """降级通过腾讯 newfqkline 分段回溯拉取合规后复权/前复权/不复权日线。"""
        sym = _exchange_prefix(symbol) + str(symbol).strip()
        end_dt = today or date.today()
        all_rows: List[Tuple[str, float]] = []
        got_any = False

        y = end_dt.year
        while y >= start_year:
            y_start = max(start_year, y - 1)
            d_start = f"{y_start}-01-01"
            d_end = end_dt.isoformat() if y == end_dt.year else f"{y}-12-31"
            params = {"param": f"{sym},day,{d_start},{d_end},640,{adjustment}"}
            resp = _get_resilient(
                self._TENCENT_KLINE_URL,
                params=params,
                headers=self._HEADERS,
                timeout=12,
                prefer_direct=True,
            )
            payload = resp.json()
            node = ((payload.get("data") or {}).get(sym)) or {}
            rows = self._extract_tencent_rows(node, adjustment)
            if rows:
                got_any = True
                for item in rows:
                    if isinstance(item, (list, tuple)) and len(item) >= 3:
                        try:
                            all_rows.append((str(item[0]), float(item[2])))
                        except (TypeError, ValueError):
                            continue
                earliest = str(rows[0][0])
                if earliest > f"{y_start}-02-01":
                    break
            elif got_any:
                break
            y -= 2

        if not all_rows:
            raise ValueError("Tencent newfqkline returned empty for {}".format(symbol))
        return self._validate(pd.DataFrame(all_rows, columns=["date", "close"]))

    def _fetch_with_fallback(self, symbol: str, adjustment: str) -> Tuple[pd.DataFrame, str]:
        """按 东财主源 → 东财直连绕过代理 → 腾讯 newfqkline 复权源 依次取数，全败则 fail-closed。"""
        errors: List[str] = []
        attempts = (
            (self.SOURCE, lambda: self._fetch(symbol, adjustment)),
            (self.DIRECT_EM_SOURCE, lambda: self._fetch_eastmoney_direct(symbol, adjustment)),
            (self.TENCENT_SOURCE, lambda: self._fetch_tencent_fqkline(symbol, adjustment)),
        )
        for src_name, fn in attempts:
            try:
                return fn(), src_name
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{src_name}: {type(exc).__name__}: {exc}")
        raise RuntimeError(f"ETF history unavailable for {symbol}({adjustment}): " + " | ".join(errors))

    def fetch(
        self,
        symbol: str,
        adjustment: str = "hfq",
        force: bool = False,
    ) -> EtfHistoryResult:
        if adjustment not in {"", "qfq", "hfq"}:
            raise ValueError("adjustment must be empty, qfq, or hfq")
        resolved_source = {"value": self.SOURCE}

        def _do_fetch() -> pd.DataFrame:
            frame, actual_source = self._fetch_with_fallback(symbol, adjustment)
            resolved_source["value"] = actual_source
            return frame

        entry = self._cache.get(
            *self._key(symbol, adjustment),
            fetch=_do_fetch,
            validate=self._validate,
            force=force,
            metadata={"symbol": symbol, "adjustment": adjustment},
        )
        if entry.from_cache:
            actual_source = self._read_cached_source(symbol, adjustment)
        else:
            actual_source = resolved_source["value"]
            if actual_source != self.SOURCE:
                self._cache.save(
                    *self._key(symbol, adjustment),
                    frame=entry.frame,
                    metadata={
                        "symbol": symbol,
                        "adjustment": adjustment,
                        "source": actual_source,
                    },
                )
        return EtfHistoryResult(
            frame=entry.frame,
            source=actual_source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
            adjustment=adjustment,
        )


class PublicFundTotalValue:
    SOURCE = "Eastmoney fund cumulative NAV"

    def __init__(self, cache_dir: Path, max_cache_age_days: int = 1):
        self.cache_dir = Path(cache_dir)
        self.max_cache_age_days = max_cache_age_days
        self._cache = CachedSeries(self.cache_dir, max_cache_age_days, self.SOURCE)

    def _key(self, symbol: str):
        return (_safe_symbol(symbol),)

    def _paths(self, symbol: str):
        return self._cache.paths(*self._key(symbol))

    def _load_cache(self, symbol: str) -> Optional[pd.DataFrame]:
        return self._cache.load(
            *self._key(symbol), validate=PublicEtfHistory._validate
        )

    def _cache_is_fresh(self, symbol: str) -> bool:
        return self._cache.is_fresh(*self._key(symbol))

    @staticmethod
    def _parse_payload(text: str) -> pd.DataFrame:
        match = re.search(r"Data_ACWorthTrend = ([^;]*);", text)
        if not match:
            raise ValueError("cumulative NAV field not found")
        rows = json.loads(match.group(1))
        valid = [
            item
            for item in rows
            if isinstance(item, list)
            and len(item) >= 2
            and isinstance(item[0], (int, float))
            and isinstance(item[1], (int, float))
            and item[1] > 0
        ]
        if len(valid) < 2:
            raise ValueError("cumulative NAV has fewer than two valid observations")
        dates = pd.to_datetime(
            [item[0] for item in valid], unit="ms", utc=True
        ).tz_convert("Asia/Shanghai").tz_localize(None)
        return PublicEtfHistory._validate(
            pd.DataFrame(
                {"date": dates, "close": [float(item[1]) for item in valid]}
            )
        )

    def _fetch(self, symbol: str) -> pd.DataFrame:
        url = "https://fund.eastmoney.com/pingzhongdata/{}.js".format(symbol)
        response = _get_resilient(
            url,
            timeout=30,
            headers={"User-Agent": "Mozilla/5.0"},
            prefer_direct=False,
        )
        return self._parse_payload(response.text)

    def fetch(self, symbol: str, force: bool = False) -> EtfHistoryResult:
        entry = self._cache.get(
            *self._key(symbol),
            fetch=lambda: self._fetch(symbol),
            validate=PublicEtfHistory._validate,
            force=force,
            metadata={"symbol": symbol, "adjustment": "cumulative_nav"},
        )
        return EtfHistoryResult(
            frame=entry.frame,
            source=entry.source,
            fetched_at=entry.fetched_at,
            from_cache=entry.from_cache,
            stale_cache=entry.stale_cache,
            adjustment="cumulative_nav",
        )
