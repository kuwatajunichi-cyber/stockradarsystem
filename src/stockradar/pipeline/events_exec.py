"""イベント段の実行器。本番は子プロセス、テストは同一プロセスで動かす。

どちらも、実行の異常終了と時間切れを EventsFailed にする。enrich が正常に返した結果は、
失敗であってもそのまま返す。保存層への書込みは呼び出し側が行う。
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from stockradar.core import interrupt
from stockradar.pipeline import events_child
from stockradar.pipeline.context import cfg, error_outcome

log = logging.getLogger("stockradar.pipeline")

# 子プロセスへ渡す環境変数。イベント用（EVENTS_）と、OS・Python の動作に要るものだけ。
ENV_PREFIX = "EVENTS_"
ENV_ALLOWED = frozenset({
    "PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
    "PYTHONUNBUFFERED", "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE", "PYTHONHASHSEED",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "STOCKRADAR_ROOT",
})
ENV_FIXED = {"PYTHON_DOTENV_DISABLED": "1", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
             "MKL_NUM_THREADS": "1", "MALLOC_ARENA_MAX": "2"}
POLL_SECONDS = 0.2


class EventsFailed(Exception):
    """イベント段の異常終了か時間切れ。呼び出し側は代替で続行する。"""


class Executor(Protocol):
    def run(self, deps: Any, frame: Any, day: date, cache: bytes | None, timeout: float) -> Any: ...


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    out = {k: v for k, v in env.items() if k.upper() in ENV_ALLOWED or k.upper().startswith(ENV_PREFIX)}
    out.update(ENV_FIXED)
    out["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    return out


class InProcess:
    """deps.events.enrich を同じプロセスで呼ぶ。"""

    def run(self, deps: Any, frame: Any, day: date, cache: bytes | None, timeout: float) -> Any:
        ctl = interrupt.active()
        try:
            if ctl is None:
                return deps.events.enrich(frame, day, sources=deps.sources, cache=cache, today=deps.today)
            with ctl.soft_limit("events", timeout):
                return deps.events.enrich(frame, day, sources=deps.sources, cache=cache, today=deps.today)
        except interrupt.StageExpired:
            raise EventsFailed(f"timed out after {timeout:g}s") from None
        except Exception as exc:
            raise EventsFailed(str(error_outcome(exc).detail.get("error"))) from exc


# ---------------------------------------------------------------- プロセスの後始末

class _WinJob:
    """Windows のジョブオブジェクト。閉じると配下のプロセスがすべて終わる。"""

    def __init__(self, proc: subprocess.Popen[bytes], memory_mb: int):
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("flags", wintypes.DWORD),
                        ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                        ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("p1", ctypes.c_size_t), ("p2", ctypes.c_size_t)]

        k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k = k
        self.handle = k.CreateJobObjectW(None, None)
        info = Extended()
        info.basic.flags = 0x2000 | 0x200  # KILL_ON_JOB_CLOSE | JOB_MEMORY
        info.job_memory = memory_mb * 1024 * 1024
        if not (self.handle and k.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info))
                and k.AssignProcessToJobObject(self.handle, int(proc._handle))):  # type: ignore[attr-defined]
            self.close()
            raise OSError("cannot assign the child to a job object")

    def close(self) -> None:
        if self.handle:
            self._k.CloseHandle(self.handle)
            self.handle = None


def _rss_mb(pid: int) -> float:
    """Linux での常駐メモリ。読めなければ 0。"""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return 0.0
    return 0.0


def _kill(proc: subprocess.Popen[bytes], job: _WinJob | None) -> None:
    """子とそのプロセスグループを止める。"""
    if job is not None:
        job.close()
    if hasattr(os, "killpg"):  # 子が先に終わっていても、残った孫を止める
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # type: ignore[attr-defined]
        except (ProcessLookupError, PermissionError):
            log.debug("process group %s is already gone", proc.pid)
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        log.error("events child %s did not exit", proc.pid)
    if proc.stdin is not None:
        proc.stdin.close()


@dataclass
class Subprocess:
    """events_child を別プロセスで動かす。"""

    memory_mb: int
    env: Mapping[str, str] | None = None
    command: Sequence[str] | None = None  # 差し替え用。末尾に受け渡し先のディレクトリが付く
    clock: Callable[[], float] = time.monotonic
    tmp: str | None = None

    @classmethod
    def from_config(cls) -> "Subprocess":
        return cls(int(cfg()["events_process"]["memory_mb"]))

    def run(self, deps: Any, frame: Any, day: date, cache: bytes | None, timeout: float) -> Any:
        if deps.sources is not None:
            raise EventsFailed("injected sources cannot be passed to a child process")
        with tempfile.TemporaryDirectory(prefix="stockradar-events-", dir=self.tmp,
                                         ignore_cleanup_errors=True) as name:
            d = Path(name)
            try:
                events_child.write_request(d, events_child.Request(frame, day, deps.today, cache), self.memory_mb)
                self._spawn(d, timeout)
                return events_child.read_result(d)
            except EventsFailed:
                raise
            except Exception as exc:
                raise EventsFailed(str(error_outcome(exc).detail.get("error"))) from exc

    def _spawn(self, d: Path, timeout: float) -> None:
        cmd = [*(self.command or (sys.executable, "-m", "stockradar.pipeline.events_child")), str(d)]
        kw: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
                              if os.name == "nt" else {"start_new_session": True})
        proc: subprocess.Popen[bytes] | None = None
        job: _WinJob | None = None
        deadline = self.clock() + timeout
        interrupt.checkpoint()
        try:
            with interrupt.hold():  # 起動と登録の間で中断されると子が残る
                proc = subprocess.Popen(cmd, env=child_env(os.environ if self.env is None else self.env),
                                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, **kw)
                if os.name == "nt":
                    try:
                        job = _WinJob(proc, self.memory_mb)
                    except (OSError, AttributeError) as exc:
                        log.warning("events child runs without a memory limit: %s", exc)
            while True:
                interrupt.checkpoint()
                left = deadline - self.clock()
                if left <= 0:
                    raise EventsFailed(f"timed out after {timeout:g}s")
                try:
                    code = proc.wait(timeout=min(POLL_SECONDS, left))
                    break
                except subprocess.TimeoutExpired:
                    if _rss_mb(proc.pid) > self.memory_mb:
                        raise EventsFailed(f"memory limit {self.memory_mb}MB exceeded") from None
        finally:
            if proc is not None:
                with interrupt.hold():
                    _kill(proc, job)
        interrupt.checkpoint()
        if code != 0:
            raise EventsFailed(f"child exited with {code}")
