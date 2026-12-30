"""workflow の `if:` を評価し、1 ジョブのステップを順に動かす小さな模擬。知らない式は失敗にする。"""
from __future__ import annotations

import re
import shlex

import yaml

from stockradar.core.settings import repo_root

WF = repo_root() / ".github" / "workflows"
CLI = "python scripts/stockradar.py"
_TOKEN = re.compile(r"\s*(&&|\|\||==|!=|!|\(|\)|'(?:[^']|'')*'|[A-Za-z_][\w.-]*(?:\(\))?)")
STATUS = ("success()", "failure()", "cancelled()", "always()")


class Unknown(AssertionError):
    pass


def load(name: str) -> dict:
    return yaml.safe_load((WF / name).read_text(encoding="utf-8"))


def defaults(doc: dict) -> dict:
    on = doc.get("on", doc.get(True))
    spec = (on.get("workflow_dispatch") or {}).get("inputs") or {}
    return {k: (str(v.get("default", "")).lower() if v.get("type") == "boolean" else str(v.get("default", "")))
            for k, v in spec.items()}


def command(step: dict) -> str | None:
    """CLI を呼ぶステップなら `exec` を除いたコマンド。"""
    cmd = step.get("run", "").removeprefix("exec ")
    return cmd if cmd.startswith(CLI) else None


def argv(cmd: str, env: dict) -> list[str]:
    return [re.sub(r"\$\{?(\w+)(?::-([^}]*))?\}?", lambda m: env.get(m[1]) or (m[2] or ""), a)
            for a in shlex.split(cmd)[2:]]


def _tokens(text: str) -> list[str]:
    text, out, i = text.strip(), [], 0
    while i < len(text):
        m = _TOKEN.match(text, i)
        if not m:
            raise Unknown(f"cannot parse {text!r}")
        out.append(m[1])
        i = m.end()
    return out


class _Eval:
    """短絡せずに両辺を評価する。どの経路でも未知の式を見逃さない。"""

    def __init__(self, text: str, ctx: dict):
        self.text, self.ctx, self.toks, self.i = text, ctx, _tokens(text), 0
        self.status_used = False

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, want=None):
        t = self.peek()
        if t is None or (want and t != want):
            raise Unknown(f"unexpected {t!r} in {self.text!r}")
        self.i += 1
        return t

    def run(self):
        v = self.either()
        if self.peek() is not None:
            raise Unknown(f"trailing {self.peek()!r} in {self.text!r}")
        return v

    def either(self):
        v = self.both()
        while self.peek() == "||":
            self.take()
            r = self.both()
            v = v if v else r
        return v

    def both(self):
        v = self.compare()
        while self.peek() == "&&":
            self.take()
            r = self.compare()
            v = r if v else v
        return v

    def compare(self):
        v = self.unary()
        if self.peek() in ("==", "!="):
            op, r = self.take(), self.unary()
            same = v.lower() == r.lower() if isinstance(v, str) and isinstance(r, str) else v == r
            return same if op == "==" else not same
        return v

    def unary(self):
        t = self.take()
        if t == "!":
            return not self.unary()
        if t == "(":
            v = self.either()
            self.take(")")
            return v
        if t.startswith("'"):
            return t[1:-1].replace("''", "'")
        if t in ("true", "false"):
            return t == "true"
        if t in self.ctx:
            self.status_used |= t in STATUS
            return self.ctx[t]
        raise Unknown(f"unknown {t!r} in {self.text!r}")


def evaluate(expr: str | None, ctx: dict) -> bool:
    """ステップの `if:`。状態関数を含まなければ success() が暗黙に掛かる。"""
    if expr is None:
        return bool(ctx["success()"])
    text = str(expr).strip()
    m = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.S)
    e = _Eval(m[1] if m else text, ctx)
    v = bool(e.run())
    return v if e.status_used else (bool(ctx["success()"]) and v)


class Job:
    """handler(step, env) が success / failure / cancelled を返す。"""

    def __init__(self, name: str, given: dict | None = None):
        doc = load(name)
        (self.job,) = doc["jobs"].values()
        self.inputs = {**defaults(doc), **(given or {})}
        self.env: dict[str, str] = {}
        self.outcome: dict[str, str] = {}
        self.ran: list[str] = []
        self.failed = self.cancelled = False

    def ctx(self) -> dict:
        c = {"success()": not (self.failed or self.cancelled), "failure()": self.failed,
             "cancelled()": self.cancelled, "always()": True}
        c.update({f"inputs.{k}": v for k, v in self.inputs.items()})
        c.update({f"steps.{k}.outcome": v for k, v in self.outcome.items()})
        return c

    def _value(self, v) -> str:
        m = re.fullmatch(r"\$\{\{\s*([\w.]+)\s*\}\}", str(v))
        if not m:
            if "${{" in str(v):
                raise Unknown(f"unknown value {v!r}")
            return str(v)
        if m[1].startswith(("secrets.", "vars.")):
            return ""
        return str(_Eval(m[1], self.ctx()).run())

    def run(self, handler) -> "Job":
        for n, step in enumerate(self.job["steps"]):
            sid = step.get("id") or step.get("name") or f"step{n}"
            if not evaluate(step.get("if"), self.ctx()):
                self.outcome[sid] = "skipped"
                continue
            env = {**self.env, **{k: self._value(v) for k, v in (step.get("env") or {}).items()}}
            self.ran.append(sid)
            res = handler(sid, step, env)
            self.outcome[sid] = res
            self.failed |= res == "failure"
            self.cancelled |= res == "cancelled"
        return self
