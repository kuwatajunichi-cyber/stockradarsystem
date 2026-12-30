"""除外数による結果判定、分割遅延の特例、一回限りの承認（純関数）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from stockradar.core import calendar as cal
from stockradar.core.outcome import PipelineError
from stockradar.prices.config import from_day, iso, to_day


@dataclass
class Decision:
    reasons: list[str] = field(default_factory=list)
    exempt: dict[str, str] = field(default_factory=dict)  # code -> split_delay | approval
    info: dict[str, Any] = field(default_factory=dict)
    approval_used: bool = False


def parse_approval(approval: dict | None, run: int, used: set[str]) -> int | None:
    if approval is None:
        return None
    try:
        d = to_day(approval["date"])
        n = approval["max_count"]
        if isinstance(n, str) and n.strip().isdigit():
            n = int(n)
        if isinstance(n, bool) or int(n) != n or int(n) < 0:
            raise ValueError(f"max_count={n!r}")
    except (KeyError, TypeError, ValueError) as e:
        raise PipelineError("invalid_request", f"approval must be {{date, max_count}}: {e}") from e
    if d != run:
        raise PipelineError("invalid_request", f"approval date {iso(d)} != run_date {iso(run)}")
    # 使用済みの承認は二度使えない（同日の再実行では既に特例分へ移っている）
    return None if iso(d) in used else int(n)


def decide(counted: dict[str, str], large_started: dict[str, int], fetch_errors: int, n_core: int,
           run: int, today: int, attempt: str, approval: int | None, cfg: dict) -> Decision:
    """counted: 除外数に数える銘柄。large_started: そのうち大幅隔離の銘柄 -> 発生日。"""
    ex, sd = cfg["exclusion"], cfg["split_delay"]
    dec = Decision()
    total = len(counted)
    dec.info = {"counted": total, "fetch_errors": fetch_errors}
    if total >= ex["fail_from"]:
        fail = "price_exclusions_exceeded"
        # 権利落ち日に始まった大幅隔離の集まり
        groups: dict[int, list[str]] = {}
        for c, d in large_started.items():
            if d <= run and cal.is_ex_rights_day(from_day(d)):
                groups.setdefault(d, []).append(c)
        if groups:
            d0 = max(groups, key=lambda d: (len(groups[d]), d))
            grp = sorted(groups[d0])
            other = total - len(grp)
            if other <= sd["max_other"]:
                fail = "price_split_delay_suspected"
                later = attempt in ("retry_late", "recover") or today > d0 or run > d0
                share = len(grp) / max(n_core, 1)
                dec.info["split_delay"] = {"date": iso(d0), "count": len(grp), "share": round(share, 5),
                                           "other": other, "later_attempt": later}
                if later and share <= sd["max_share"]:
                    dec.exempt = {c: "split_delay" for c in grp}
                    dec.reasons.append("price_split_delay_exempted")
                    fail = ""
        if fail:
            if approval is not None and total <= approval:
                dec.exempt = {c: "approval" for c in counted}
                dec.approval_used = True
                dec.info["approval"] = {"max_count": approval, "used": total}
            else:
                if approval is not None:
                    dec.info["approval"] = {"max_count": approval, "rejected": total}
                dec.reasons.append(fail)
                return dec
    rest = {c: r for c, r in counted.items() if c not in dec.exempt}
    dec.info["counted_after_exemption"] = len(rest)
    if len(rest) >= ex["degraded_from"]:
        dec.reasons.append("price_exclusions")
    if fetch_errors >= ex["fetch_error_degraded_from"]:
        dec.reasons.append("price_fetch_error")
    if "unverified" in rest.values():
        dec.reasons.append("price_unverified")
    return dec
