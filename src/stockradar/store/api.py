"""保存層の契約。実装は store.ledger（本番）と store.fake（テスト）。

非派生の保存物は 1 つの台帳で (kind, slot) ごとに committed を高々 1 件持つ。
kind と slot の規約:
  price_store      "current"            cache/ohlc-store-v3/
  index_store      "current"            cache/index-store-v2/
  daily_input      "YYYY-MM-DD"         derived-inputs/daily/   (gzip CSV)
  quality          "YYYY-MM-DD"         quality/daily/
  history_quality  "YYYY-MM-DD"         quality/history/
  universe_daily   "YYYY-MM-DD"         cache/universe-daily/   (gzip CSV)
  delisted_list    "current"            cache/delisted/
  event_cache      "current"            cache/events/
  monthly          "YYYY-MM"            monthly/                (zip: core/ipo/illiquid/evidence CSV + manifest.json)
  monthly_candidate "YYYY-MM"           monthly-candidates/
  published_csv    "YYYY-MM-DD"         published/
  published_xlsx   "YYYY-MM-DD"         published/
  archive          任意                 archive/originals/
  legacy_input     "YYYY-MM-DD"         derived-inputs/snapshots/
  run_artifact     "<run>/<name>"       runs/
"""
from __future__ import annotations

import builtins
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol

from stockradar.core.outcome import Outcome, PipelineError


class ConflictError(PipelineError):
    def __init__(self, detail: str = "", data: dict[str, Any] | None = None):
        super().__init__("storage_conflict", detail, data)


class StorageError(PipelineError):
    def __init__(self, detail: str = "", data: dict[str, Any] | None = None):
        super().__init__("storage_error", detail, data)


@dataclass(frozen=True)
class StoredObject:
    id: str
    kind: str
    slot: str
    key: str
    sha256: str
    size: int
    status: str
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
    committed_at: datetime | None = None


@dataclass(frozen=True)
class MetricSet:
    id: str
    set_key: str
    fingerprint: str
    lifecycle: str


@dataclass(frozen=True)
class DerivedPart:
    """派生世代を構成する 1 オブジェクト。"""

    object_kind: str  # snapshot | snapshot_manifest | web_asof_bundle | web_asof_manifest
    data: bytes
    logical_digest: str
    content_type: str
    benchmark: str | None = None


@dataclass(frozen=True)
class Generation:
    id: str
    set_id: str
    trade_date: date
    profile: str  # snapshot_only | web_asof
    digest: str
    status: str
    input_id: str | None = None
    objects: tuple[dict[str, Any], ...] = ()  # object_kind, benchmark, key, sha256, size, logical_digest


class Store(Protocol):
    # ---- 台帳
    def get(self, kind: str, slot: str) -> StoredObject | None:
        """committed の 1 件。なければ None。障害は StorageError。"""

    def get_by_id(self, object_id: str) -> StoredObject: ...

    def list(self, kind: str, start: str | None = None, end: str | None = None) -> list[StoredObject]:
        """committed を slot 昇順で全件（内部でページ送り）。start/end は両端を含む。"""

    def read(self, obj: StoredObject) -> bytes:
        """sha256 を照合して返す。不一致は StorageError。"""

    def put(
        self,
        kind: str,
        slot: str,
        data: bytes,
        *,
        meta: dict[str, Any] | None = None,
        expected: str | None = None,
        idempotency_key: str | None = None,
        suffix: str = "",
    ) -> StoredObject:
        """pending 登録 → 実体書込 → 原子的確定。

        expected=None: 新規作成のみ。同じ内容が committed なら何もせずそれを返す。違えば ConflictError。
        expected=<sha256>: 現行がその sha256 のときだけ置換し、旧版は superseded。
        """

    def pin(self, object_id: str, holder: str, until: datetime) -> None: ...

    def unpin(self, holder: str) -> None: ...

    # ---- 派生
    def active_set(self) -> MetricSet: ...

    def metric_set(self, set_id: str) -> MetricSet: ...

    def generation(self, set_id: str, day: date, profile: str) -> Generation | None: ...

    def generations(self, set_id: str, profile: str) -> builtins.list[Generation]:
        """committed を日付昇順で全件。"""

    def read_part(self, gen: Generation, object_kind: str, benchmark: str | None = None) -> bytes: ...

    def write_generation(
        self,
        *,
        set_id: str,
        day: date,
        profile: str,
        mode: str,
        parts: builtins.list[DerivedPart],
        input_fingerprint: str,
        input_id: str | None,
        idempotency_key: str,
        expected_digest: str | None = None,
    ) -> Generation:
        """許可表に従って書く。同じ内容が committed なら既存を返す。"""

    def restore_generation(self, generation_id: str, expected_digest: str) -> Generation: ...

    # ---- 実行
    def start_run(self, workflow: str, github_run_id: int, attempt: int, day: date | None,
                  mode: str, slot_id: str | None) -> str: ...

    def finish_run(self, run_id: str, outcome: Outcome) -> None: ...

    def running_runs(self) -> builtins.list[dict[str, Any]]: ...

    # ---- ミラー
    def record_mirror(self, object_id: str, target: str, ok: bool, detail: str = "") -> None: ...

    def mirrors(self, object_id: str) -> dict[str, bool]: ...

    def failed_mirrors(self) -> builtins.list[dict[str, Any]]:
        """[{object_id, target}] 現行 committed に限る。"""
