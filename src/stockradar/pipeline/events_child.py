"""イベント段の子プロセス。

python -m stockradar.pipeline.events_child <dir>

親とは <dir> の JSON・CSV・バイト列だけで受け渡す。保存層には触れず、.env も読まない。
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

VERSION = 1
ARTIFACT_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
MAX_ARTIFACTS = 50
EXIT_CRASHED = 70
log = logging.getLogger("stockradar.pipeline.events")


@dataclass
class Request:
    frame: Any
    day: date
    today: date
    cache: bytes | None = None


@dataclass
class Result:
    frame: Any
    outcome: Any
    manifest: dict[str, Any]
    cache: bytes | None
    artifacts: dict[str, bytes] = field(default_factory=dict)


def _write_json(path: Path, obj: Any) -> None:
    from stockradar.core.codec import jsonable

    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(jsonable(obj), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    d = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(d, dict) or d.get("version") != VERSION:
        raise ValueError(f"{path.name}: unsupported content")
    return d


def _opt(path: Path, present: Any) -> bytes | None:
    return path.read_bytes() if present else None


def write_request(d: Path, req: Request, memory_mb: int) -> None:
    from stockradar.core.codec import csv_bytes

    (d / "input.csv").write_bytes(csv_bytes(req.frame))
    if req.cache is not None:
        (d / "cache_in.bin").write_bytes(req.cache)
    _write_json(d / "request.json", {"version": VERSION, "day": req.day, "today": req.today,
                                     "has_cache": req.cache is not None, "memory_mb": memory_mb})


def read_request(d: Path) -> tuple[Request, int]:
    from stockradar.core.codec import read_csv

    m = _read_json(d / "request.json")
    return Request(read_csv((d / "input.csv").read_bytes()), date.fromisoformat(m["day"]),
                   date.fromisoformat(m["today"]), _opt(d / "cache_in.bin", m["has_cache"])), int(m["memory_mb"])


def write_result(d: Path, res: Any) -> None:
    from stockradar.core.codec import csv_bytes

    (d / "output.csv").write_bytes(csv_bytes(res.frame))
    if res.cache is not None:
        (d / "cache_out.bin").write_bytes(res.cache)
    names = list(getattr(res, "artifacts", None) or {})
    for i, n in enumerate(names):
        (d / f"artifact_{i}.bin").write_bytes(res.artifacts[n])
    _write_json(d / "result.json", {"version": VERSION, "outcome": res.outcome, "manifest": res.manifest,
                                    "has_cache": res.cache is not None, "artifacts": names})


def read_result(d: Path) -> Result:
    from stockradar.core.codec import read_csv
    from stockradar.core.outcome import Outcome

    m = _read_json(d / "result.json")
    o, names = m["outcome"], m["artifacts"]
    out = Outcome.of(list(o["reasons"]), **(o.get("detail") or {}))
    if out.status != o["status"] or not isinstance(m["manifest"], dict):
        raise ValueError("result.json: inconsistent outcome or manifest")
    if not isinstance(names, list) or len(names) > MAX_ARTIFACTS or not all(
            isinstance(n, str) and ARTIFACT_NAME.fullmatch(n) for n in names):
        raise ValueError("result.json: invalid artifact names")
    return Result(read_csv((d / "output.csv").read_bytes()), out, m["manifest"],
                  _opt(d / "cache_out.bin", m["has_cache"]),
                  {n: (d / f"artifact_{i}.bin").read_bytes() for i, n in enumerate(names)})


# ---------------------------------------------------------------- 子プロセス側

def limit_memory(memory_mb: int) -> str:
    """メモリ上限を掛ける。掛けた方式を返す。Windows では親がジョブオブジェクトで掛ける。"""
    try:
        import resource
    except ImportError:
        return "none"
    size = memory_mb * 1024 * 1024
    # RLIMIT_AS は数値計算ライブラリが予約するだけの領域まで数えるので、実割当てに近い RLIMIT_DATA を使う。
    kind = resource.RLIMIT_DATA  # type: ignore[attr-defined]
    try:
        _, hard = resource.getrlimit(kind)  # type: ignore[attr-defined]
        if hard != resource.RLIM_INFINITY:  # type: ignore[attr-defined]
            size = min(size, hard)
        resource.setrlimit(kind, (size, size))  # type: ignore[attr-defined]
    except (ValueError, OSError) as exc:
        if sys.platform.startswith("linux"):
            raise
        log.warning("cannot limit memory: %s", exc)
        return "none"
    return "rlimit_data"


def _forbid_dotenv() -> None:
    """依存先が .env を読もうとしても読ませない。"""
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    try:
        import dotenv
        import dotenv.main
    except ImportError:
        return
    dotenv.load_dotenv = dotenv.main.load_dotenv = lambda *a, **k: False  # type: ignore[assignment]


def _watch_parent() -> None:
    """親が標準入力を握っている。親が消えたら自分のプロセスグループごと終わる。

    Windows では親のジョブオブジェクトが同じ役目を持つ。
    """
    if not hasattr(os, "killpg"):
        return

    def watch() -> None:
        try:
            while os.read(0, 1024):
                pass
        except OSError as exc:
            log.error("lost parent pipe: %s", exc)
        if os.getpgrp() == os.getpid():  # type: ignore[attr-defined]
            os.killpg(os.getpid(), signal.SIGKILL)  # type: ignore[attr-defined]
        os._exit(EXIT_CRASHED)

    threading.Thread(target=watch, daemon=True).start()


def serve(d: Path, enrich: Callable[..., Any] | None = None, *, watch: bool = True) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    _forbid_dotenv()
    if watch:
        _watch_parent()
    try:
        limit_memory(int(_read_json(d / "request.json")["memory_mb"]))
        req, _ = read_request(d)
        if enrich is None:
            from stockradar.events.api import enrich as real
            enrich = real
        write_result(d, enrich(req.frame, req.day, cache=req.cache, today=req.today))
    except BaseException:
        log.exception("events child failed")
        return EXIT_CRASHED
    return 0


if __name__ == "__main__":
    sys.exit(serve(Path(sys.argv[1])))
