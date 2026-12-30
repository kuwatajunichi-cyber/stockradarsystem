"""価格の提供元。取得結果は ok / empty / error を区別する。"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

import numpy as np
import pandas as pd

from stockradar.core.outcome import PipelineError
from stockradar.prices.adjust import cum_future, normalize_frame, to_provider_frame
from stockradar.prices.config import index_to_days, load_settings, to_date, to_day, to_symbol
from stockradar.prices.model import DIVIDEND, SPLIT

log = logging.getLogger(__name__)

OK, EMPTY, ERROR = "ok", "empty", "error"


@dataclass(frozen=True)
class FetchResult:
    """frame は分割調整済みの Open/High/Low/Close/Volume と Dividends/Stock Splits。
    足のない日のイベントは価格が NaN の行で表す。"""
    status: str
    frame: pd.DataFrame | None = None
    detail: str = ""
    attempts: int = 1

    def __post_init__(self) -> None:
        if self.status not in (OK, EMPTY, ERROR):
            raise ValueError(f"unknown fetch status: {self.status}")
        if self.status == OK and self.frame is None:
            raise ValueError("ok result requires a frame")


class Provider(Protocol):
    def fetch(self, symbols: list[str], start: date) -> dict[str, FetchResult]:
        """start から現在までを取得する。"""
        ...


def safe_fetch(provider: Provider, symbols: list[str], start: date) -> dict[str, FetchResult]:
    """提供元の例外や応答漏れを銘柄単位の error にそろえる。"""
    if not symbols:
        return {}
    try:
        got = provider.fetch(list(symbols), start)
    except (ImportError, PipelineError):
        raise
    except Exception as e:
        log.warning("provider fetch failed for %d symbols: %s", len(symbols), e)
        return {s: FetchResult(ERROR, None, f"{type(e).__name__}: {e}") for s in symbols}
    out = {}
    for s in symbols:
        r = got.get(s) if isinstance(got, Mapping) else None
        if r is None:
            r = FetchResult(ERROR, None, "no_response")
        elif r.status == OK and len(r.frame) == 0:  # type: ignore[arg-type]
            r = FetchResult(EMPTY, None, r.detail or "empty", r.attempts)
        out[s] = r
    return out


# ---------------------------------------------------------------- yfinance

def classify_yf_error(msg: str) -> str:
    """yfinance のエラー文を empty と error に分ける。"""
    m = msg.lower()
    if "status_code" in m or "too many requests" in m or "rate limit" in m:
        return ERROR
    if "no timezone found" in m or "yftzmissingerror" in m:
        return EMPTY
    if "delisted" in m and ("yahoo error" in m or "doesn't exist" in m or "not found" in m):
        return EMPTY
    if "quote not found" in m or "no data found" in m:
        return EMPTY
    return ERROR


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


_LINE = re.compile(r"^\[('.*?')\]: (.*)$", re.S)


def _parse_log(lines: Iterable[str]) -> dict[str, str]:
    out = {}
    for ln in lines:
        m = _LINE.match(ln.strip())
        if m:
            for s in re.findall(r"'([^']+)'", m.group(1)):
                out[s] = m.group(2)
    return out


class YFinanceProvider:
    """yf.download をまとめて呼ぶ本番用の提供元。"""

    def __init__(self, config: dict | None = None, *, sleep: Callable[[float], Any] = time.sleep,
                 download: Callable[..., pd.DataFrame] | None = None,
                 errors: Callable[[], Mapping[str, str]] | None = None):
        if config and "provider" not in config and "history" not in config:
            config = {"provider": config}
        self.cfg = load_settings(config)["provider"]
        self._sleep = sleep
        if download is None:
            try:
                import yfinance as yf
            except ImportError as e:
                raise PipelineError("preflight_failed", f"yfinance import failed: {e}") from e
            download = yf.download
            if errors is None:
                shared = getattr(yf, "shared", None)
                errors = (lambda: dict(getattr(shared, "_ERRORS", {}) or {}))
        self._download = download
        self._errors = errors or (lambda: {})

    def _backoff(self, i: int) -> None:
        b = list(self.cfg["backoff_sec"]) or [0]
        self._sleep(b[min(i, len(b) - 1)])

    def _once(self, syms: list[str], start: date) -> dict[str, FetchResult]:
        cap = _Capture()
        lg = logging.getLogger("yfinance")
        lg.addHandler(cap)
        try:
            df = self._download(syms, start=start.isoformat(), auto_adjust=False, actions=True,
                                group_by="ticker", threads=int(self.cfg["threads"]) or False,
                                progress=False, multi_level_index=True, timeout=self.cfg["timeout_sec"])
            errs = {**_parse_log(cap.lines), **{str(k).upper(): str(v) for k, v in self._errors().items()}}
        except Exception as e:
            return {s: FetchResult(ERROR, None, f"{type(e).__name__}: {e}") for s in syms}
        finally:
            lg.removeHandler(cap)
        if df is None:
            return {s: FetchResult(ERROR, None, "no_response") for s in syms}
        multi = isinstance(df.columns, pd.MultiIndex)
        have = set(df.columns.get_level_values(0)) if multi else set()
        out: dict[str, FetchResult] = {}
        for s in syms:
            if s in errs:
                out[s] = FetchResult(classify_yf_error(errs[s]), None, errs[s][:300])
                continue
            if multi and s not in have or not multi and len(syms) != 1:
                out[s] = FetchResult(EMPTY if len(df) == 0 else ERROR, None, "missing_in_response")
                continue
            try:
                f = normalize_frame(df[s] if multi else df)
            except (ValueError, TypeError, KeyError) as e:
                out[s] = FetchResult(ERROR, None, f"bad_frame: {e}")
                continue
            a = f.to_numpy()
            keep = ~np.isnan(a[:, :4]).all(axis=1) | (a[:, 5] > 0) | (a[:, 6] > 0)
            f = f[keep]
            out[s] = FetchResult(OK, f) if len(f) else FetchResult(EMPTY, None, "empty")
        n_empty = sum(r.status == EMPTY for r in out.values())
        if n_empty >= self.cfg["mass_empty_min"] and n_empty / len(syms) >= self.cfg["mass_empty_share"]:
            out = {s: FetchResult(ERROR, None, f"mass_empty: {r.detail}") if r.status == EMPTY else r
                   for s, r in out.items()}
        return out

    def _batch(self, syms: list[str], start: date) -> dict[str, FetchResult]:
        done: dict[str, FetchResult] = {}
        todo = list(syms)
        retries, eretries = int(self.cfg["retries"]), int(self.cfg["empty_retries"])
        i = 0
        while todo:
            if i:
                self._backoff(i - 1)
            res = self._once(todo, start)
            nxt = []
            for s in todo:
                r = res[s]
                done[s] = FetchResult(r.status, r.frame, r.detail, i + 1)
                if (r.status == ERROR and i < retries) or (r.status == EMPTY and i < eretries):
                    nxt.append(s)
            todo = nxt
            i += 1
        return done

    def fetch(self, symbols: list[str], start: date) -> dict[str, FetchResult]:
        start = to_date(start)
        mapping = {s: to_symbol(s) for s in symbols}
        uniq = sorted(set(mapping.values()))
        size = max(1, int(self.cfg["batch_size"]))
        got: dict[str, FetchResult] = {}
        dead = 0
        for i in range(0, len(uniq), size):
            part = uniq[i:i + size]
            if dead >= int(self.cfg["abort_after_failed_batches"]):
                # 全面障害で待ち時間を積み上げない。残りも error として返す
                got.update({s: FetchResult(ERROR, None, "provider_unavailable", 0) for s in part})
                continue
            if i and self.cfg["batch_wait_sec"]:
                self._sleep(self.cfg["batch_wait_sec"])
            res = self._batch(part, start)
            dead = dead + 1 if all(r.status == ERROR for r in res.values()) else 0
            got.update(res)
        return {s: got[t] for s, t in mapping.items()}


# ---------------------------------------------------------------- fake

class FakeProvider:
    """テスト用の提供元。

    data: {銘柄: 提供元形式の DataFrame}。銘柄は '7203' でも '7203.T' でもよい。
    now: この日までのデータだけを、この日時点の尺度で返す（None なら全期間）。
    errors / empty: 障害注入。値は残りの失敗回数（None は無期限）。
    truncate: {銘柄: 返す末尾の本数}。
    hook: (symbol, start, frame) -> frame | FetchResult。
    """

    realtime = False

    def __init__(self, data: Mapping[str, pd.DataFrame] | None = None, *, now: date | None = None,
                 errors: Iterable[str] | Mapping[str, int | None] = (),
                 empty: Iterable[str] | Mapping[str, int | None] = (),
                 truncate: Mapping[str, int] | None = None,
                 hook: Callable[[str, date, pd.DataFrame], Any] | None = None,
                 missing: str = EMPTY):
        self.data = {to_symbol(k): normalize_frame(v) for k, v in (data or {}).items()}
        self.now = to_date(now) if now is not None else None
        self.errors = self._inj(errors)
        self.empty = self._inj(empty)
        self.truncate = {to_symbol(k): v for k, v in (truncate or {}).items()}
        self.hook = hook
        self.missing = missing
        self.calls: list[tuple[tuple[str, ...], date]] = []

    @staticmethod
    def _inj(x: Iterable[str] | Mapping[str, int | None]) -> dict[str, int | None]:
        return {to_symbol(k): v for k, v in x.items()} if isinstance(x, Mapping) else {to_symbol(k): None for k in x}

    @classmethod
    def from_raw(cls, raw: Mapping[str, pd.DataFrame],
                 actions: Mapping[str, Iterable[tuple[Any, str, float]]] | None = None, **kw) -> "FakeProvider":
        """未調整 OHLCV と [(権利落ち日, 'split'|'dividend', 値)] から作る。"""
        data = {}
        for k, df in raw.items():
            acts = {(to_day(d), kind): float(v) for d, kind, v in (actions or {}).get(k, ())}
            if any(kind not in (SPLIT, DIVIDEND) for _, kind in acts):
                raise ValueError("action kind must be split or dividend")
            vals = df[["Open", "High", "Low", "Close", "Volume"]].to_numpy(dtype=float)
            data[k] = to_provider_frame(index_to_days(df.index), vals, acts)
        return cls(data, **kw)

    def set(self, code: str, df: pd.DataFrame) -> None:
        self.data[to_symbol(code)] = normalize_frame(df)

    def _take(self, inj: dict[str, int | None], s: str) -> bool:
        if s not in inj:
            return False
        n = inj[s]
        if n is not None:
            if n <= 0:
                return False
            inj[s] = n - 1
        return True

    def view(self, code: str, start: date | None = None) -> pd.DataFrame:
        f = self.data[to_symbol(code)]
        if self.now is not None:
            n = int(f.index.searchsorted(pd.Timestamp(self.now), side="right"))
            if n < len(f):
                sp = f["Stock Splits"].to_numpy()[n:]
                k = float(np.prod(np.where(sp > 0, sp, 1.0)))
                f = f.iloc[:n]
                if k != 1.0:
                    a = f.to_numpy().copy()
                    a[:, :4] *= k
                    a[:, 4] /= k
                    a[:, 5] *= k
                    f = pd.DataFrame(a, index=f.index, columns=f.columns)
        if start is not None:
            f = f.iloc[int(f.index.searchsorted(pd.Timestamp(start))):]
        return f

    def fetch(self, symbols: list[str], start: date) -> dict[str, FetchResult]:
        self.calls.append((tuple(symbols), start))
        out = {}
        for req in symbols:
            s = to_symbol(req)
            if self._take(self.errors, s):
                out[req] = FetchResult(ERROR, None, "injected_error")
                continue
            if self._take(self.empty, s):
                out[req] = FetchResult(EMPTY, None, "injected_empty")
                continue
            if s not in self.data:
                out[req] = FetchResult(self.missing, None, "unknown_symbol")
                continue
            f = self.view(s, start)
            if s in self.truncate:
                f = f.iloc[len(f) - min(len(f), self.truncate[s]):]
            if self.hook is not None:
                r = self.hook(s, start, f)
                if isinstance(r, FetchResult):
                    out[req] = r
                    continue
                f = r
            out[req] = FetchResult(OK, f) if len(f) else FetchResult(EMPTY, None, "empty")
        return out


def hide_actions(df: pd.DataFrame, hidden: Iterable[tuple[Any, str]]) -> pd.DataFrame:
    """提供元がまだ反映していないイベントを隠した応答を作る（検証用）。"""
    f = normalize_frame(df)
    a = f.to_numpy().copy()
    sp = np.where(a[:, 6] > 0, a[:, 6], 1.0)
    fut = cum_future(sp)
    a[:, :4] *= fut[:, None]
    a[:, 4] /= fut
    a[:, 5] *= fut
    for d, kind in hidden:
        i = f.index.get_loc(pd.Timestamp(to_date(d)))
        if kind == SPLIT:
            sp[i] = 1.0
        else:
            a[i, 5] = 0.0
    fut = cum_future(sp)
    a[:, :4] /= fut[:, None]
    a[:, 4] *= fut
    a[:, 5] /= fut
    a[:, 6] = np.where(sp != 1.0, sp, 0.0)
    return pd.DataFrame(a, index=f.index, columns=f.columns)
