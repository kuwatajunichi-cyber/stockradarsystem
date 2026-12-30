"""Stock Radar の実行入口。workflow と手元の操作はすべてここを通す。

python scripts/stockradar.py --help
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockradar.pipeline.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
