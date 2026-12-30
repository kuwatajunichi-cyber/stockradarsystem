"""2026-12-30 時点の上場廃止一覧（2026-10-01 以降、予定分を含む）。

導入直後に保存済みの一覧がなく、取得にも失敗した場合の代替に使う。
値は「日:コード」を空白で区切ったもの。
"""
from __future__ import annotations

from datetime import date

FETCHED_ON = date(2026, 12, 30)
COVERED_FROM = date(2026, 10, 1)

SEED: dict[str, str] = {
    "2026-10": "01:3670 01:3787 01:4316 01:6147 01:7255 01:7709 01:7851 01:7946 01:7985 09:7183 09:7490 09:9691 19:5484 29:8141",
    "2026-11": "11:7523 25:3544 26:4178 27:6044",
    "2026-12": "01:7878 11:3676 11:8254 11:9246 16:2997 17:4464 21:7743 23:4722 29:3276 30:3297",
    "2027-01": "01:1382 04:4420 06:4413 13:4320 15:5029",
    "2027-03": "01:4760",
    "2027-04": "01:2388 01:4059",
}


def seed_rows() -> list[tuple[date, str]]:
    out = []
    for month, items in SEED.items():
        y, m = map(int, month.split("-"))
        for item in items.split():
            d, code = item.split(":")
            out.append((date(y, m, int(d)), code))
    return out
