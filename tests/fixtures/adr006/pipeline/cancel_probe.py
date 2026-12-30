"""実プロセスで取消を試す親。CLI の run daily を Fake の環境で動かし、イベント段で子を待たせる。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

import tests.conftest  # noqa: E402, F401  運用設定を固定する
from stockradar.core import interrupt  # noqa: E402
from stockradar.ops import slots  # noqa: E402
from stockradar.pipeline import events_exec  # noqa: E402
from tests.fixtures.adr006.pipeline import world as w  # noqa: E402

PROBE = str(Path(__file__).with_name("events_probe.py"))


def main(tmp: Path) -> int:
    W = w.World()
    W.deps.sources = None
    W.deps.events_executor = events_exec.Subprocess(
        2048, env={**os.environ, "EVENTS_PROBE": "hang", "EVENTS_PROBE_OUT": str(tmp / "pids")}, command=[sys.executable, PROBE])
    c = w.Cli(W, tmp)
    c._controller = interrupt.Controller
    slot = f"daily:{w.D1}"
    code, out = c("run", "daily", f"--slot-id={slot}")
    (tmp / "result").write_text(json.dumps({
        "reasons": out["reasons"], "slot": list(slots.get_slot(W.store, slot).reason_codes),
        "committed": W.store.get("daily_input", str(w.D1)) is not None, "pings": c.pings.sent}))
    return code


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
