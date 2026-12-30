"""子プロセスの出力をファイルに残し、成否にかかわらず表示する（F97）。

python -m stockradar.ops.runlog --log PATH [--stdout PATH] -- CMD ...
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO


@dataclass(frozen=True)
class Logged:
    returncode: int
    log: Path


def run_logged(cmd: Sequence[str], log_path: Path, *, stdout_path: Path | None = None,
               timeout: float | None = None, stream: TextIO | None = None) -> Logged:
    """cmd を実行する。stdout_path を渡すと標準出力をそこへ分け、失敗時だけ表示する。

    タイムアウトは 124、起動できなければ 127。
    """
    out = stream or sys.stderr
    log_path.parent.mkdir(parents=True, exist_ok=True)
    captured = b""
    with log_path.open("wb") as fh:
        try:
            proc = subprocess.run(list(cmd), stdout=subprocess.PIPE if stdout_path else fh,
                                  stderr=fh if stdout_path else subprocess.STDOUT, timeout=timeout, check=False)
            code, captured = proc.returncode, proc.stdout or b""
        except subprocess.TimeoutExpired as exc:
            code, captured = 124, (exc.stdout or b"") if stdout_path else b""
            fh.write(f"\ntimed out after {timeout}s\n".encode())
        except OSError as exc:
            code = 127
            fh.write(f"cannot start {cmd[0]}: {exc.strerror}\n".encode())
    if stdout_path:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stdout_path.write_bytes(captured)
    text = log_path.read_bytes().decode("utf-8", "replace")
    if code and captured:
        text += captured.decode("utf-8", "replace")
    if text:
        out.write(text if text.endswith("\n") else text + "\n")
        out.flush()
    return Logged(code, log_path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stockradar.ops.runlog")
    ap.add_argument("--log", type=Path, required=True)
    ap.add_argument("--stdout", type=Path)
    ap.add_argument("--timeout", type=float)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        ap.error("command is required")
    return run_logged(cmd, args.log, stdout_path=args.stdout, timeout=args.timeout).returncode


if __name__ == "__main__":
    sys.exit(main())
