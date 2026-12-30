"""取消（SIGINT / SIGTERM）と内部期限を扱う唯一の制御。

- 取得・計算の最中は直ちに Interrupted を送出する。
- commit() の中では送出を遅らせ、その 1 件が終わってから送出する。
- 中断の事実は消えない。例外が途中で握りつぶされても、次の checkpoint() で再び送出する。
- decide() で結果を決めた後の取消は結果を変えない。

制御はプロセスに 1 つだけ有効になる。有効な制御がなければ各関数は何もしない。
"""
from __future__ import annotations

import _thread
import logging
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Protocol

from stockradar.core.outcome import Outcome

log = logging.getLogger("stockradar.interrupt")

CANCELLED = "cancelled"
TIMEOUT = "timeout"


class Interrupted(BaseException):
    """実行の中断。`except Exception` に捕まらないよう BaseException を継ぐ。"""

    def __init__(self, reason: str, detail: dict[str, Any] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = dict(detail or {})

    def outcome(self) -> Outcome:
        return Outcome.of([self.reason], **self.detail)


class StageExpired(BaseException):
    """失敗を許容する段だけの期限切れ。その段の実行器が受け止める。"""


class Timer(Protocol):
    def now(self) -> float: ...

    def start(self, seconds: float, fire: Callable[[], None]) -> Callable[[], None]:
        """seconds 後に fire を呼ぶ。取りやめる関数を返す。"""


def _on_main() -> bool:
    return threading.current_thread() is threading.main_thread()


class SystemTimer:
    """POSIX では SIGALRM、それ以外では別スレッドから主スレッドへ知らせる。"""

    def now(self) -> float:
        return time.monotonic()

    def start(self, seconds: float, fire: Callable[[], None]) -> Callable[[], None]:
        if not _on_main():
            return lambda: None  # 期限は checkpoint で判定する
        seconds = max(seconds, 0.001)
        if hasattr(signal, "setitimer"):
            prev = signal.signal(signal.SIGALRM, lambda *_: fire())  # type: ignore[attr-defined]
            signal.setitimer(signal.ITIMER_REAL, seconds)  # type: ignore[attr-defined]

            def stop() -> None:
                signal.setitimer(signal.ITIMER_REAL, 0)  # type: ignore[attr-defined]
                signal.signal(signal.SIGALRM, prev if prev is not None else signal.SIG_DFL)  # type: ignore[attr-defined]
            return stop

        sig = getattr(signal, "SIGBREAK", None)
        if sig is None:
            return lambda: None
        live = [True]
        prev = signal.signal(sig, lambda *_: fire() if live[0] else None)
        t = threading.Timer(seconds, lambda: _thread.interrupt_main(sig) if live[0] else None)
        t.daemon = True
        t.start()

        def stop_thread() -> None:
            live[0] = False
            t.cancel()
            signal.signal(sig, prev if prev is not None else signal.SIG_DFL)
        return stop_thread


class ManualTimer:
    """テスト用。advance で時刻を進め、期限に達した呼出しを実行する。"""

    def __init__(self) -> None:
        self.t = 0.0
        self.pending: tuple[float, Callable[[], None]] | None = None

    def now(self) -> float:
        return self.t

    def start(self, seconds: float, fire: Callable[[], None]) -> Callable[[], None]:
        entry = (self.t + seconds, fire)
        self.pending = entry

        def stop() -> None:
            if self.pending is entry:
                self.pending = None
        return stop

    def advance(self, seconds: float, *, fire: bool = True) -> None:
        self.t += seconds
        if fire and self.pending is not None and self.pending[0] <= self.t:
            _, fn = self.pending
            self.pending = None
            fn()


@dataclass
class _Deadline:
    name: str
    seconds: float
    at: float
    soft: bool = False
    expired: bool = False


class Controller:
    def __init__(self, timer: Timer | None = None, *, signals: bool = True):
        self.timer: Timer = timer or SystemTimer()
        self.signals = signals
        self.reason: str | None = None  # 一度立ったら消えない
        self.detail: dict[str, Any] = {}
        self.stage = ""
        self.decided = False
        self._armed = False  # 非同期に送出してよいか
        self._depth = 0  # 保護区間の深さ
        self._raised = False
        self._limits: list[_Deadline] = []
        self._stop: Callable[[], None] | None = None
        self._saved: dict[int, Any] = {}

    # ---- 設置

    def __enter__(self) -> "Controller":
        global _active
        if _active is not None:
            raise RuntimeError("another interruption controller is active")
        if self.signals and _on_main():
            for s in (signal.SIGINT, signal.SIGTERM):
                self._saved[s] = signal.signal(s, self._on_signal)
        _active = self
        return self

    def __exit__(self, *exc: Any) -> None:
        global _active
        self._armed = False
        self._disarm()
        for s, prev in self._saved.items():
            signal.signal(s, prev if prev is not None else signal.SIG_DFL)
        self._saved.clear()
        _active = None

    def _on_signal(self, signum: int, frame: Any) -> None:
        self.request(CANCELLED, signal=signal.Signals(signum).name)

    # ---- 要求と判定

    def request(self, reason: str = CANCELLED, **detail: Any) -> None:
        """中断を要求する。シグナルハンドラから呼ばれるので、ここでは記録の出力をしない。"""
        if self.decided:
            return
        if self.reason is None:
            self.reason = reason
            self.detail = {"interrupted_in": self.stage or "start", **detail}
        if self._armed and not self._depth and not self._raised:
            self._raise()

    def _raise(self) -> None:
        # 非同期の送出は 1 回だけ。後始末を重ねて中断しない。
        self._raised = True
        assert self.reason is not None
        raise Interrupted(self.reason, self.detail)

    def _expire(self) -> None:
        now = self.timer.now()
        for d in self._limits:
            if d.expired or now < d.at:
                continue
            d.expired = True
            if not d.soft and self.reason is None and not self.decided:
                self.reason = TIMEOUT
                self.detail = {"interrupted_in": self.stage or d.name, "deadline": d.name,
                               "limit_seconds": d.seconds}

    def _fire(self) -> None:
        self._stop = None
        self._expire()
        self._arm()
        if not self._armed or self._depth:
            return
        if self.reason is not None:
            if not self._raised:
                self._raise()
        elif any(d.soft and d.expired for d in self._limits):
            raise StageExpired()

    def checkpoint(self) -> None:
        if self.decided or self._depth:
            return
        self._expire()
        if self.reason is not None:
            self._raise()
        if any(d.soft and d.expired for d in self._limits):
            raise StageExpired()

    def enter(self) -> None:
        self.checkpoint()
        self._depth += 1

    def leave(self) -> None:
        self._depth -= 1
        self.checkpoint()

    @contextmanager
    def interruptible(self) -> Iterator[None]:
        """この区間だけ非同期の送出を許す。"""
        self._armed = True
        try:
            self.checkpoint()
            yield
        finally:
            self._armed = False

    def decide(self, outcome: Outcome) -> Outcome:
        """結果を確定する。確定前に届いていた中断は結果より優先する。"""
        self._armed = False
        self._expire()
        self.decided = True
        self._disarm()
        if self.reason is not None:
            log.warning("run interrupted: %s %s", self.reason, self.detail)
            return Outcome.of([self.reason], **self.detail)
        return outcome

    # ---- 期限

    def _disarm(self) -> None:
        stop, self._stop = self._stop, None
        if stop is not None:
            stop()

    def _arm(self) -> None:
        self._disarm()
        live = [d.at for d in self._limits if not d.expired]
        if live and not self.decided and self.reason is None:
            self._stop = self.timer.start(min(live) - self.timer.now(), self._fire)

    def limit(self, name: str, seconds: float | None, *, since: float | None = None, soft: bool = False) -> None:
        """現在の期限を置き換える。seconds が None なら期限なし。"""
        with _Hold(self):
            self._expire()
            self._limits = []
            self.stage = name
            if seconds is not None:
                start = self.timer.now() if since is None else since
                self._limits.append(_Deadline(name, seconds, start + seconds, soft))
            self._arm()
        self.checkpoint()

    @contextmanager
    def soft_limit(self, name: str, seconds: float) -> Iterator[None]:
        """全体の期限を残したまま、この区間だけの期限を足す。"""
        d = _Deadline(name, seconds, self.timer.now() + seconds, soft=True)
        with _Hold(self):
            self._limits.append(d)
            self._arm()
        try:
            yield
            self.checkpoint()
        finally:
            with _Hold(self):
                self._limits = [x for x in self._limits if x is not d]
                self._arm()


class _Hold:
    """制御自身の状態を書き換える間、非同期の送出を止める。"""

    def __init__(self, ctl: Controller):
        self.ctl = ctl

    def __enter__(self) -> None:
        self.ctl._depth += 1

    def __exit__(self, *exc: Any) -> None:
        self.ctl._depth -= 1


class _Commit:
    def __init__(self, ctl: Controller):
        self.ctl = ctl

    def __enter__(self) -> None:
        self.ctl.enter()

    def __exit__(self, *exc: Any) -> None:
        # 書込みが失敗していても、中断が届いていれば中断を優先する。
        self.ctl.leave()


_active: Controller | None = None


def active() -> Controller | None:
    return _active


def checkpoint() -> None:
    if _active is not None:
        _active.checkpoint()


def commit() -> Any:
    """1 件の確定。入る前に中断を確かめ、中では中断を遅らせる。"""
    return _Commit(_active) if _active is not None else nullcontext()


def hold() -> Any:
    """中断の有無にかかわらず最後まで行う短い区間（状態の記録など）。"""
    return _Hold(_active) if _active is not None else nullcontext()


def limit(name: str, seconds: float | None, *, since: float | None = None) -> None:
    if _active is not None:
        _active.limit(name, seconds, since=since)
