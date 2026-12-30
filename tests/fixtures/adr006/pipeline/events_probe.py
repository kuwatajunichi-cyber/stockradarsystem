"""イベント段の子プロセスを試すための入口。振る舞いは EVENTS_PROBE で選ぶ。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))


def hang(out: str) -> None:
    """孫を 1 つ作り、両方の PID を書いて待ち続ける。"""
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    tmp = Path(out + ".tmp")
    tmp.write_text(json.dumps([os.getpid(), g.pid]))
    os.replace(tmp, out)
    time.sleep(300)


def enrich(frame, day, *, cache=None, today=None):
    mode = os.environ.get("EVENTS_PROBE", "ok")
    if mode == "env":
        from stockradar.store.blobs import load_env

        load_env()
        Path(os.environ["EVENTS_PROBE_OUT"]).write_text(json.dumps(sorted(os.environ)))

    import tests.conftest  # noqa: F401  運用設定を親と同じ値に固定する
    from stockradar.core.outcome import Outcome
    from stockradar.events import api
    from tests.fixtures.adr006.pipeline import world as w

    if mode == "crash":
        os._exit(3)
    if mode == "raise":
        raise RuntimeError("boom")
    if mode == "hang":
        hang(os.environ["EVENTS_PROBE_OUT"])
    if mode == "memory":
        hold = [bytearray(64 * 1024 * 1024) for _ in range(64)]
        print(len(hold))
    res = api.enrich(frame, day, sources=[w.FakeSource("tdnet", [w.event(w.D0)]), w.FakeSource("kabutan")],
                     cache=cache, today=today)
    if mode == "failed":
        res.outcome = Outcome.of(["events_contract_violation"])
    return res


if __name__ == "__main__":
    from stockradar.pipeline import events_child

    sys.exit(events_child.serve(Path(sys.argv[1]), enrich))
