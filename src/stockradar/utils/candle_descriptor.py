"""
ローソク足の特徴量計算とラベル生成（OHLC descriptor）。

ドキュメント: docs/OHLC_desripter_v1.3.md

単日計算（compute_candle_descriptors）と一括計算（compute_candle_descriptors_batch）は
同じ特徴量計算と同じ判定関数を使う。調整倍率の違いによる浮動小数点誤差で判定が
変わらないよう、比率は小数 9 桁、価格は小数 4 桁に丸めてから比較する。
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from functools import lru_cache

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

RATIO_DECIMALS = 9
PRICE_DECIMALS = 4

# JPX制限値幅テーブルのデフォルト（config/jpx_limit_table.yaml 読み込み失敗時のフォールバック）
_DEFAULT_JPX_LIMIT_TABLE: list[tuple[float, float]] = [
    (100, 30),
    (200, 50),
    (500, 80),
    (700, 100),
    (1000, 150),
    (1500, 300),
    (2000, 400),
    (3000, 500),
    (5000, 700),
    (7000, 1000),
    (10000, 1500),
    (15000, 3000),
    (20000, 4000),
    (30000, 5000),
    (50000, 7000),
    (70000, 10000),
    (100000, 15000),
    (150000, 30000),
    (200000, 40000),
    (300000, 50000),
    (500000, 70000),
    (700000, 100000),
    (1000000, 150000),
    (1500000, 300000),
    (2000000, 400000),
    (3000000, 500000),
    (5000000, 700000),
    (7000000, 1000000),
    (10000000, 1500000),
    (15000000, 3000000),
    (20000000, 4000000),
    (30000000, 5000000),
    (50000000, 7000000),
    (float("inf"), 10000000),  # 50,000,000円以上
]

_JPX_LIMIT_TABLE_CACHE: list[tuple[float, float]] | None = None


def _load_jpx_limit_table() -> list[tuple[float, float]]:
    """config/jpx_limit_table.yaml からJPX制限値幅テーブルを読み込む。

    ファイルが無い場合だけ既定表を使う。内容が壊れている場合は例外にする。
    """
    global _JPX_LIMIT_TABLE_CACHE
    if _JPX_LIMIT_TABLE_CACHE is not None:
        return _JPX_LIMIT_TABLE_CACHE

    from stockradar.core.settings import config_path

    path = config_path("jpx_limit_table.yaml")
    if not path.exists():
        _JPX_LIMIT_TABLE_CACHE = _DEFAULT_JPX_LIMIT_TABLE
        return _DEFAULT_JPX_LIMIT_TABLE

    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    entries = (data or {}).get("table", [])
    table: list[tuple[float, float]] = []
    for e in entries:
        th = e.get("threshold")
        limit = float(e.get("limit_range", 0))
        if th == "inf" or (isinstance(th, str) and th.lower() == "inf"):
            th = float("inf")
        else:
            th = float(th)
        table.append((th, limit))
    if not table:
        raise ValueError(f"empty JPX limit table: {path}")
    _JPX_LIMIT_TABLE_CACHE = table
    return _JPX_LIMIT_TABLE_CACHE


def get_jpx_limit_table() -> list[tuple[float, float]]:
    """JPX制限値幅テーブル（基準値段 -> 制限値幅）を返す。config/jpx_limit_table.yaml から読み込み。"""
    return _load_jpx_limit_table()


def get_limit_range(prev_close: float) -> float:
    """
    前日終値から制限値幅を取得。

    Args:
        prev_close: 前日終値

    Returns:
        制限値幅（円）
    """
    for threshold, limit_range in get_jpx_limit_table():
        if prev_close < threshold:
            return limit_range
    return 10000000  # フォールバック


def _ratio(x: np.ndarray) -> np.ndarray:
    return np.round(x, RATIO_DECIMALS)


def _price(x: np.ndarray) -> np.ndarray:
    return np.round(x, PRICE_DECIMALS)


def _price1(x: float) -> float:
    return float(np.round(float(x), PRICE_DECIMALS))


def _ratio1(x: float) -> float:
    return float(np.round(float(x), RATIO_DECIMALS))


def _arr(s: pd.Series) -> np.ndarray:
    return s.to_numpy(dtype=float)


def _shift1(a: np.ndarray) -> np.ndarray:
    out = np.full(len(a), np.nan)
    out[1:] = a[:-1]
    return out


def _true_range(h: np.ndarray, lo: np.ndarray, prev: np.ndarray | None) -> np.ndarray:
    tr = h - lo
    if prev is None:
        return tr
    # 前日終値が無い足は H-L（fmax は NaN を無視する）
    return np.fmax(tr, np.fmax(np.abs(h - prev), np.abs(lo - prev)))


def _div(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    with np.errstate(all="ignore"):
        return a / np.where(b == 0, np.nan, b)


def _aligned_prev(df: pd.DataFrame, prev_close: pd.Series | None) -> np.ndarray | None:
    if prev_close is None:
        return None
    if prev_close.index.equals(df.index):
        return _arr(prev_close)
    return _arr(prev_close.reindex(df.index))


def compute_true_range(df: pd.DataFrame, prev_close: pd.Series | None = None) -> pd.Series:
    """
    True Range (TR)を計算。

    Args:
        df: DataFrame（Open, High, Low, Close列、date index）
        prev_close: 各行に対応する前日終値（df["Close"].shift(1) のように df と同じ index）

    Returns:
        Series（TR）
    """
    tr = _true_range(_arr(df["High"]), _arr(df["Low"]), _aligned_prev(df, prev_close))
    return pd.Series(tr, index=df.index)


def _features(o: np.ndarray, h: np.ndarray, lo: np.ndarray, c: np.ndarray,
              prev: np.ndarray | None) -> dict[str, np.ndarray]:
    tr = _true_range(h, lo, prev)
    body = np.abs(c - o)
    upper = h - np.fmax(o, c)
    lower = np.fmin(o, c) - lo
    return {
        "TR": tr,
        "B": body,
        "U": upper,
        "D": lower,
        "dir": np.sign(c - o),
        "br": _ratio(_div(body, tr)),
        "ur": _ratio(_div(upper, tr)),
        "dr": _ratio(_div(lower, tr)),
        "gap": (o - prev) if prev is not None else np.full(len(o), np.nan),
    }


def compute_candle_features(df: pd.DataFrame, prev_close: pd.Series | None = None) -> pd.DataFrame:
    """
    ローソク足の特徴量を計算。

    Args:
        df: DataFrame（Open, High, Low, Close列、date index）
        prev_close: 各行に対応する前日終値（df と同じ index）

    Returns:
        DataFrame（追加列: TR, B, U, D, dir, br, ur, dr, gap, close_pos, hit_high, hit_low）
    """
    result = df.copy()
    o, h, lo, c = (_arr(df[k]) for k in ("Open", "High", "Low", "Close"))
    for key, values in _features(o, h, lo, c, _aligned_prev(df, prev_close)).items():
        result[key] = values
    result["close_pos"] = _div(c - lo, h - lo)
    result["hit_high"] = (c == h).astype(int)
    result["hit_low"] = (c == lo).astype(int)
    return result


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    ATR (Average True Range)を計算（EMA）。

    Args:
        df: DataFrame（TR列、date index）
        period: EMA期間（default=14）

    Returns:
        Series（ATR）
    """
    return df["TR"].ewm(span=period, adjust=False).mean()


def _atr(tr: np.ndarray, period: int) -> np.ndarray:
    return pd.Series(tr).ewm(span=period, adjust=False).mean().to_numpy()


def _pct_rank(values: np.ndarray, window: int, pos: np.ndarray) -> np.ndarray:
    """pos の各位置について、直近 window 本の中での百分位順位（同順位は平均）。"""
    out = np.full(len(pos), np.nan)
    if len(pos) == 0:
        return out
    min_periods = min(20, window // 4)
    v = np.where(np.isfinite(values), values, np.nan)
    padded = np.concatenate([np.full(window - 1, np.nan), v])
    view = sliding_window_view(padded, window)
    for s in range(0, len(pos), 512):
        p = pos[s:s + 512]
        w = view[p]
        cur = v[p][:, None]
        n = (~np.isnan(w)).sum(axis=1)
        less = (w < cur).sum(axis=1)
        equal = (w == cur).sum(axis=1)
        ok = (n >= max(min_periods, 1)) & ~np.isnan(cur[:, 0])
        with np.errstate(all="ignore"):
            r = (less + (equal + 1) / 2.0) / n
        out[s:s + 512] = np.where(ok, r, np.nan)
    return out


def compute_percentile_rank(series: pd.Series, window: int = 252) -> pd.Series:
    """
    Percentile rankを計算。

    Args:
        series: Series
        window: 窓サイズ（default=252）

    Returns:
        Series（percentile_rank, 0-1）
    """
    values = _arr(series)
    return pd.Series(_pct_rank(values, window, np.arange(len(values))), index=series.index, name=series.name)


def _limit_label(o: float, h: float, lo: float, c: float, prev_close: float) -> str | None:
    """制限値幅の疑いラベル。入力は小数 4 桁に丸めた価格。下の条件ほど優先。"""
    limit_range = get_limit_range(prev_close)
    limit_high = _price1(prev_close + limit_range)
    limit_low = _price1(prev_close - limit_range)
    hit_high = h >= limit_high
    hit_low = lo <= limit_low
    if not (hit_high or hit_low):
        return None
    label = None
    if hit_high:
        label = "LIMIT_HIGH_TOUCH"
    if hit_low:
        label = "LIMIT_LOW_TOUCH"
    if hit_high and c >= limit_high:
        label = "LIMIT_HIGH_TOUCH_STUCK"
    if hit_low and c <= limit_low:
        label = "LIMIT_LOW_TOUCH_STUCK"
    if hit_high and o >= limit_high and c < limit_high:
        label = "LIMIT_HIGH_OPEN_ONLY"
    if hit_low and o <= limit_low and c > limit_low:
        label = "LIMIT_LOW_OPEN_ONLY"
    if h >= limit_high and o >= limit_high and c >= limit_high and lo >= limit_high:
        label = "LIMIT_HIGH_FULL_STUCK"
    if h <= limit_low and o <= limit_low and c <= limit_low and lo <= limit_low:
        label = "LIMIT_LOW_FULL_STUCK"
    return label


def compute_limit_suspect_labels(
    df: pd.DataFrame,
    prev_close: float,
) -> str | None:
    """
    制限値幅テーブルを使った制限付き値幅の疑いラベルを判定。

    Args:
        df: DataFrame（Open, High, Low, Close列、最新日のみ）
        prev_close: 前日終値

    Returns:
        ラベル文字列（該当なしの場合はNone）
    """
    if len(df) == 0:
        return None
    latest = df.iloc[-1]
    return _limit_label(
        _price1(latest["Open"]), _price1(latest["High"]), _price1(latest["Low"]),
        _price1(latest["Close"]), _price1(prev_close),
    )


def _labels(limit_label: str | None, tr: float, gap_atr: float, gap_pct: float, gap_tr: float,
            q: float, br: float, ur: float, dr: float, direction: float) -> list[str]:
    """1 本分のラベル判定（単日・一括で共通）。比率は丸め済み。"""
    labels: list[str] = []
    # 制限値幅テーブルを使った判定（S高・S安はレンジ0より優先）
    if limit_label:
        labels.append(limit_label)
    elif tr == 0:
        labels.append("INVALID_TR0")

    # INVALID_NAN の出力は無効（仕様 9.2.2）

    has_gap_atr = not math.isnan(gap_atr)
    if (has_gap_atr and gap_atr >= 5) or gap_pct >= 0.30:
        labels.append("ACTION_SUSPECT")
    if has_gap_atr and gap_atr >= 1.0 and tr > 0 and gap_tr >= 0.6:
        labels.append("GAP_DOMINANT")

    if not math.isnan(q):
        if q >= 0.95:
            labels.append("RANGE_VERY_LARGE")
        elif q >= 0.85:
            labels.append("RANGE_LARGE")
        elif q < 0.40:
            labels.append("RANGE_VERY_SMALL" if q < 0.15 else "RANGE_SMALL")

    has_wick = not (math.isnan(ur) or math.isnan(dr))
    doji = False
    if not math.isnan(br):
        if br <= 0.10:
            labels.append("DOJI")
            doji = True
        elif br >= 0.70:
            if has_wick and max(ur, dr) <= 0.15:
                labels.append("BODY_MARUBOZU_LIKE")
        elif br >= 0.55:
            labels.append("BODY_LONG")
        elif br <= 0.25:
            labels.append("BODY_SMALL")
        else:
            labels.append("BODY_MIDDLE")

    if has_wick:
        if ur >= 0.45 and dr >= 0.45:
            labels.append("WICK_BOTH_LONG")
        elif ur >= 0.25 and dr >= 0.25:
            labels.append("WICK_BOTH_PRESENT")
        elif ur >= 0.45:
            labels.append("WICK_UPPER_LONG")
        elif dr >= 0.45:
            labels.append("WICK_LOWER_LONG")
        elif ur >= 0.25:
            labels.append("WICK_UPPER_PRESENT")
        elif dr >= 0.25:
            labels.append("WICK_LOWER_PRESENT")

    if not doji:
        if direction > 0:
            labels.append("DIR_BULL")
        elif direction < 0:
            labels.append("DIR_BEAR")
    return labels


def compute_candle_labels(
    df: pd.DataFrame,
    atr: pd.Series,
    q_sr: pd.Series,
    gap_atr: pd.Series,
    prev_close: float | None = None,
) -> str:
    """
    ローソク足のラベルを計算。

    Args:
        df: DataFrame（特徴量計算済み）
        atr: ATR Series
        q_sr: percentile_rank of sr Series
        gap_atr: gap_atr Series

    Returns:
        ラベル文字列（カンマ区切り）
    """
    if len(df) == 0:
        return ""
    latest_idx = df.index[-1]
    latest = df.iloc[-1]
    tr = float(latest["TR"])
    gap = float(latest["gap"])
    gap_atr_val = float(gap_atr.loc[latest_idx]) if latest_idx in gap_atr.index else math.nan
    limit_label = None
    if prev_close is not None and not pd.isna(prev_close):
        limit_label = compute_limit_suspect_labels(df, prev_close)
    base = float(latest["Open"]) - gap
    gap_pct = _ratio1(abs(gap) / base) if base == base and base != 0 else math.nan
    gap_tr = _ratio1(abs(gap) / tr) if tr > 0 else math.nan
    if isinstance(q_sr, pd.Series):
        q = float(q_sr.iloc[-1]) if len(q_sr) > 0 else math.nan
    else:
        q = float(q_sr)
    return ",".join(_labels(
        limit_label, _price1(tr), _ratio1(gap_atr_val), gap_pct, gap_tr, _ratio1(q),
        _ratio1(latest["br"]), _ratio1(latest["ur"]), _ratio1(latest["dr"]), float(latest["dir"]),
    ))


def compute_price_text(df: pd.DataFrame | None, labels: str, q_sr: float | pd.Series) -> str:
    """
    価格挙動の自然言語テキストを生成。

    Args:
        df: DataFrame（特徴量計算済み）
        labels: ラベル文字列（カンマ区切り）
        q_sr: percentile_rank値

    Returns:
        価格挙動の説明文
    """
    label_set = set(labels.split(",")) if labels else set()
    parts = []

    # 制限値幅ラベル（S高・S安はレンジ0より優先）
    # 優先順位の逆順（下から順）にチェック（最後に見つかったものが優先）
    limit_text = None
    if "LIMIT_LOW_FULL_STUCK" in label_set:
        limit_text = "S安完全張り付き疑い"
    if "LIMIT_HIGH_FULL_STUCK" in label_set:
        limit_text = "S高完全張り付き疑い"
    if "LIMIT_LOW_OPEN_ONLY" in label_set:
        limit_text = "S安寄底疑い"
    if "LIMIT_HIGH_OPEN_ONLY" in label_set:
        limit_text = "S高寄天疑い"
    if "LIMIT_LOW_TOUCH_STUCK" in label_set:
        limit_text = "S安タッチ後張付き疑い"
    if "LIMIT_HIGH_TOUCH_STUCK" in label_set:
        limit_text = "S高タッチ後張付き疑い"
    if "LIMIT_LOW_TOUCH" in label_set:
        limit_text = "S安タッチ疑い"
    if "LIMIT_HIGH_TOUCH" in label_set:
        limit_text = "S高タッチ疑い"

    if limit_text:
        return limit_text

    # 異常ラベル（優先。ただし制限値幅ラベルが既にある場合はスキップ）
    if "INVALID_TR0" in label_set:
        return "レンジ0"
    if "INVALID_NAN" in label_set:
        return "判定不能"
    if "ACTION_SUSPECT" in label_set:
        return "構造要因疑い"
    if "SPLIT_CONFIRMED" in label_set:
        return "分割明示"
    if "GAP_DOMINANT" in label_set:
        parts.append("ギャップ主導")

    # 窓（先頭）
    if "GAP_UP" in label_set:
        parts.append("上窓＋")
    elif "GAP_DOWN" in label_set:
        parts.append("下窓＋")

    # サイズ（RANGE_NORMALは表示しない）— v1.3: 視認用に < > で囲む（極大／大／小／極小）
    if "RANGE_VERY_LARGE" in label_set:
        parts.append("<極大>")
    elif "RANGE_LARGE" in label_set:
        parts.append("<大>")
    elif "RANGE_SMALL" in label_set:
        parts.append("<小>")
    elif "RANGE_VERY_SMALL" in label_set:
        parts.append("<極小>")

    # ヒゲ
    if "WICK_BOTH_LONG" in label_set:
        parts.append("長上下ヒゲ")
    elif "WICK_BOTH_PRESENT" in label_set:
        parts.append("上下ヒゲ")
    elif "WICK_UPPER_LONG" in label_set:
        parts.append("長上ヒゲ")
    elif "WICK_LOWER_LONG" in label_set:
        parts.append("長下ヒゲ")
    elif "WICK_UPPER_PRESENT" in label_set:
        parts.append("上ヒゲ")
    elif "WICK_LOWER_PRESENT" in label_set:
        parts.append("下ヒゲ")

    # 実体
    if "DOJI" in label_set:
        parts.append("十字線")
    elif "BODY_MARUBOZU_LIKE" in label_set:
        parts.append("丸坊主")
    elif "BODY_LONG" in label_set:
        parts.append("長")
    elif "BODY_SMALL" in label_set:
        parts.append("短")
    elif "BODY_MIDDLE" in label_set:
        parts.append("中")

    # 方向（DOJIの場合は付けない）
    if "DOJI" not in label_set:
        if "DIR_BULL" in label_set:
            parts.append("陽線")
        elif "DIR_BEAR" in label_set:
            parts.append("陰線")

    return "".join(parts) if parts else ""

@lru_cache(maxsize=8192)
def _text_for(labels: str) -> str:
    return compute_price_text(None, labels, math.nan)


class CandleFeatures:
    """1 銘柄分の特徴量。1 回だけ計算し、任意の日のラベルを返す。

    scale: 各足 t について「t 時点の価格 = df の価格 × scale[t]」。
           値幅判定と窓判定だけをこの尺度に戻して行う。
    """

    def __init__(self, df: pd.DataFrame, scale: np.ndarray | None = None,
                 atr_period: int = 14, percentile_window: int = 252):
        self.index = df.index
        self._o, self._h, self._l, self._c = (_arr(df[k]) for k in ("Open", "High", "Low", "Close"))
        n = len(self._c)
        self._scale = np.ones(n) if scale is None else np.asarray(scale, dtype=float)
        if len(self._scale) != n:
            raise ValueError("scale length must match df length")
        self._window = percentile_window
        self._prev = _shift1(self._c)
        f = _features(self._o, self._h, self._l, self._c, self._prev)
        self._f = f
        atr = _shift1(_atr(f["TR"], atr_period)) if n else np.empty(0)
        self._sr = _ratio(_div(f["TR"], atr))
        gap = np.abs(f["gap"])
        self._gap_atr = _ratio(_div(gap, atr))
        self._gap_pct = _ratio(_div(gap, self._prev))
        with np.errstate(all="ignore"):
            self._gap_tr = _ratio(np.where(f["TR"] > 0, gap / f["TR"], np.nan))

    def describe(self, positions: Sequence[int] | np.ndarray) -> list[tuple[str, str]]:
        """指定位置の (candle_labels, price_text)。先頭の足は ("", "")。"""
        pos = np.asarray(positions, dtype=np.int64)
        valid = pos[pos >= 1]
        k = self._scale[valid]
        o, h, lo, c, pc, ph, pl, tr = (
            _price(a * k).tolist()
            for a in (self._o[valid], self._h[valid], self._l[valid], self._c[valid],
                      self._prev[valid], self._h[valid - 1], self._l[valid - 1], self._f["TR"][valid])
        )
        q = _ratio(_pct_rank(self._sr, self._window, valid)).tolist()
        gap_atr, gap_pct, gap_tr = (a[valid].tolist() for a in (self._gap_atr, self._gap_pct, self._gap_tr))
        br, ur, dr, direction = (self._f[key][valid].tolist() for key in ("br", "ur", "dr", "dir"))

        done: list[tuple[str, str]] = []
        for i in range(len(valid)):
            limit_label = None if math.isnan(pc[i]) else _limit_label(o[i], h[i], lo[i], c[i], pc[i])
            labels = _labels(limit_label, tr[i], gap_atr[i], gap_pct[i], gap_tr[i],
                             q[i], br[i], ur[i], dr[i], direction[i])
            # 当日レンジが前日より上に完全に離れたら上窓、下なら下窓
            if ph[i] < lo[i]:
                labels.append("GAP_UP")
            elif pl[i] > h[i]:
                labels.append("GAP_DOWN")
            joined = ",".join(labels)
            done.append((joined, _text_for(joined)))
        if len(valid) == len(pos):
            return done
        it = iter(done)
        return [next(it) if p >= 1 else ("", "") for p in pos.tolist()]


def compute_candle_descriptors(
    df: pd.DataFrame,
    atr_period: int = 14,
    percentile_window: int = 252,
) -> tuple[str, str]:
    """
    ローソク足のラベルと価格テキストを計算。

    基準となるATRは「前日まで」の系列で計算し、当日の gap_atr・sr は前日時点のATRで
    正規化する。これにより窓（GAP_UP/GAP_DOWN）とサイズ（RANGE_*）の判定が明確になる。

    Args:
        df: DataFrame（Open, High, Low, Close列、date index）
        atr_period: ATR計算期間（default=14）
        percentile_window: percentile_rank計算窓（default=252）

    Returns:
        (candle_labels, price_text)
    """
    if df.empty or len(df) < 2:
        return "", ""
    return CandleFeatures(df, None, atr_period, percentile_window).describe([len(df) - 1])[0]


def compute_candle_descriptors_batch(
    df: pd.DataFrame,
    scale: np.ndarray | None = None,
    positions: Sequence[int] | np.ndarray | None = None,
    atr_period: int = 14,
    percentile_window: int = 252,
) -> pd.DataFrame:
    """複数日のラベルを一括計算する。index は対象日、列は candle_labels, price_text。

    各日 t の結果は、df.iloc[:t+1] の価格を scale[t] 倍して
    compute_candle_descriptors を呼んだ結果と一致する。
    """
    pos = np.arange(len(df)) if positions is None else np.asarray(positions, dtype=np.int64)
    if len(df) == 0:
        return pd.DataFrame({"candle_labels": [], "price_text": []}, index=df.index, dtype=object)
    rows = CandleFeatures(df, scale, atr_period, percentile_window).describe(pos)
    return pd.DataFrame(
        {"candle_labels": [r[0] for r in rows], "price_text": [r[1] for r in rows]},
        index=df.index[pos],
    )
