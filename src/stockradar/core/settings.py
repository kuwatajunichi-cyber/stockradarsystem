"""リポジトリ内の設定ファイルを読む唯一の入口。"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml


def repo_root() -> Path:
    override = os.environ.get("STOCKRADAR_ROOT", "").strip()
    return Path(override) if override else Path(__file__).resolve().parents[3]


def config_path(name: str) -> Path:
    return repo_root() / "config" / name


@lru_cache(maxsize=None)
def _load(path: str) -> Any:
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text) if path.endswith(".json") else yaml.safe_load(text)


def load_config(name: str) -> dict[str, Any]:
    """config/<name> を読む。存在しない・辞書でない場合は例外。戻り値は変更しないこと。"""
    data = _load(str(config_path(name)))
    if not isinstance(data, dict):
        raise ValueError(f"config/{name} must be a mapping")
    return data


def flag(name: str) -> Any:
    """config/feature_flags.yaml の値。未定義のフラグは例外。"""
    flags = load_config("feature_flags.yaml")["flags"]
    if name not in flags:
        raise KeyError(f"unknown feature flag: {name}")
    return flags[name]["value"]
