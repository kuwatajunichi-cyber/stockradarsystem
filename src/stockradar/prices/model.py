"""ストア内部の不変データ型。配列は生成後に書き換えない。"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

SPLIT = "split"
DIVIDEND = "dividend"
SPINOFF = "spinoff"  # 値は分割と同じ比率。価格だけを調整し出来高は変えない
KINDS = (SPLIT, DIVIDEND, SPINOFF)

# 上場判定（初回取込時に一度だけ決める）
LISTED = "listed"                # 開始日より後に始まる
TRIMMED = "trimmed"              # 上場前の埋め草を除去した
BOUNDARY = "boundary"            # 開始日の境界から始まる
TRIMMED_BOUNDARY = "trimmed_boundary"  # 開始日の境界から続く埋め草を除去した


@dataclass(frozen=True, order=True)
class Action:
    day: int
    kind: str
    revision: int
    value: float
    first_seen: int

    @property
    def key(self) -> tuple[int, str]:
        return (self.day, self.kind)


def effective_actions(ledger: tuple[Action, ...]) -> dict[tuple[int, str], float]:
    """各 (権利落ち日, 種別) の最新改訂。値 0 は取消。"""
    latest: dict[tuple[int, str], Action] = {}
    for a in ledger:
        cur = latest.get(a.key)
        if cur is None or a.revision > cur.revision:
            latest[a.key] = a
    return {k: a.value for k, a in sorted(latest.items()) if a.value > 0}


def close_enough(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol * max(abs(a), abs(b))


def revise(ledger: tuple[Action, ...], changes: dict[tuple[int, str], float], seen: int,
           tol: float) -> tuple[tuple[Action, ...], list[Action]]:
    """changes を新しい改訂として追記する。変化がなければ元の台帳を返す。"""
    latest: dict[tuple[int, str], Action] = {}
    for a in ledger:
        cur = latest.get(a.key)
        if cur is None or a.revision > cur.revision:
            latest[a.key] = a
    added: list[Action] = []
    for k in sorted(changes):
        v = float(changes[k])
        cur = latest.get(k)
        if cur is None:
            if v > 0:
                added.append(Action(k[0], k[1], 0, v, seen))
        elif not close_enough(cur.value, v, tol):
            added.append(Action(k[0], k[1], cur.revision + 1, v, cur.first_seen))
    if not added:
        return ledger, []
    return tuple(sorted((*ledger, *added))), added


def frozen(a: np.ndarray) -> np.ndarray:
    a.flags.writeable = False
    return a


@dataclass(frozen=True, eq=False)
class SeriesData:
    """1 銘柄の提供元由来データ（補正前）。"""
    code: str
    days: np.ndarray                      # int32 epoch 日数
    values: np.ndarray                    # float64 (n, 5) OHLCV
    ledger: tuple[Action, ...] = ()
    legacy: bool = False
    listing: str = BOUNDARY
    trim_before: int = 0                  # この日より前は取り込まない（0 は無し）
    filled: frozenset[int] = frozenset()  # 旧キャッシュから補った日
    actions: dict[tuple[int, str], float] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", effective_actions(self.ledger))

    def __len__(self) -> int:
        return len(self.days)

    def evolve(self, **kw) -> "SeriesData":
        return replace(self, **kw)

    def pos(self, day: int) -> int:
        """day の位置。無ければ -1。"""
        i = int(np.searchsorted(self.days, day))
        return i if i < len(self.days) and self.days[i] == day else -1

    def upto(self, day: int) -> int:
        return int(np.searchsorted(self.days, day, side="right"))


def make_series(code: str, days: np.ndarray, values: np.ndarray, **kw) -> SeriesData:
    d = np.ascontiguousarray(days, dtype=np.int32)
    v = np.ascontiguousarray(values, dtype=np.float64).reshape(len(d), 5)
    return SeriesData(code, frozen(d), frozen(v), **kw)


@dataclass(frozen=True)
class Quarantine:
    code: str
    day: int
    kind: str          # moderate / large / absurd / split_misaligned / operator_hold
    ratio: float
    since: int         # 隔離開始日
    stable_since: int  # 比が最後に変わった日
    state: str         # active / long_hold / auto_released / released / accepted
    closed: int = 0
    note: str = ""

    @property
    def blocking(self) -> bool:
        return self.state in ("active", "long_hold")


@dataclass(frozen=True, order=True)
class Finding:
    code: str
    day: int
    kind: str
    detail: str = ""


@dataclass(frozen=True, order=True)
class Exclusion:
    code: str
    day: int
    reason: str
    late: str = ""     # late_no_trade / late_arrival


@dataclass(frozen=True)
class Mismatch:
    """解消していない食い違い（未照合）と、運用者が保存値を採った記録。"""
    code: str
    id: str            # 食い違い 1 件の識別子。補正表の判断はこれを指す
    kind: str          # price_mismatch / action_mismatch / no_overlap / rejected
    first: int         # 最初の食い違い日
    last: int          # 最後の食い違い日
    since: int         # 検出した実行日
    state: str         # open / long_hold / kept
    cause: str = ""    # 取り直しを受け入れられなかった理由
    observed: str = ""  # 観測した食い違い（JSON）

    @property
    def blocking(self) -> bool:
        return self.state in ("open", "long_hold")

    @property
    def affects_from(self) -> int:
        """この日以降の読み出しを止める。価格以外の食い違いは全期間に及ぶ。"""
        return self.first if self.kind == "price_mismatch" else 0


@dataclass(frozen=True)
class LegacyBasis:
    """旧データ扱いにした根拠。"""
    code: str
    delisted: int      # 上場廃止日
    reason: str        # empty / error / truncated / extreme_split
    source: str        # 根拠にした上場廃止一覧


@dataclass(frozen=True)
class Exemption:
    code: str
    since: int
    kind: str          # split_delay / approval
