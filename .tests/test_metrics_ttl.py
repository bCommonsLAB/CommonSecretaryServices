"""
Unit-Tests für die Aufbewahrung der Request-Metriken
(src/core/mongodb/metrics_repository.py): ein Jahr, und ein bestehender
TTL-Index mit anderer Dauer wird umgestellt statt still beibehalten.

Laufen ohne MongoDB (Attrappen für Collection und Database).

Ausführen (aus dem Projektroot, in der venv):
    venv\\Scripts\\activate; $env:PYTHONPATH = "."; python -m pytest .tests/test_metrics_ttl.py -q
"""

from typing import Any, Dict, List, Tuple

from src.core.mongodb.metrics_repository import (
    METRICS_TTL_SECONDS,
    RequestMetricsRepository,
    existing_ttl_seconds,
)

ALT = 30 * 24 * 60 * 60


class _Collection:
    name = "request_metrics"

    def __init__(self, indexes: Dict[str, Any]) -> None:
        self.indexes = indexes
        self.created: List[Tuple[Any, Dict[str, Any]]] = []

    def index_information(self) -> Dict[str, Any]:
        return self.indexes

    def create_index(self, keys: Any, **kwargs: Any) -> None:
        self.created.append((keys, kwargs))


class _Database:
    def __init__(self) -> None:
        self.commands: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []

    def command(self, *args: Any, **kwargs: Any) -> None:
        self.commands.append((args, kwargs))


def _repo(indexes: Dict[str, Any]) -> RequestMetricsRepository:
    repo = RequestMetricsRepository.__new__(RequestMetricsRepository)
    repo.metrics = _Collection(indexes)  # type: ignore[assignment]
    repo.db = _Database()  # type: ignore[assignment]
    return repo


def _ttl_index(seconds: int) -> Dict[str, Any]:
    return {
        "_id_": {"key": [("_id", 1)]},
        "created_at_1": {"key": [("created_at", 1)], "expireAfterSeconds": seconds},
        "processor_1": {"key": [("processor", 1)]},
    }


def test_aufbewahrung_ist_ein_jahr() -> None:
    assert METRICS_TTL_SECONDS == 365 * 24 * 60 * 60


def test_existing_ttl_seconds_liest_nur_den_index_auf_created_at() -> None:
    assert existing_ttl_seconds(_ttl_index(ALT)) == ALT
    assert existing_ttl_seconds({"_id_": {"key": [("_id", 1)]}}) is None
    # Index auf created_at ohne TTL zaehlt nicht als TTL-Index.
    assert existing_ttl_seconds({"created_at_1": {"key": [("created_at", 1)]}}) is None


def test_ohne_index_wird_er_mit_einem_jahr_angelegt() -> None:
    repo = _repo({"_id_": {"key": [("_id", 1)]}})
    repo._ensure_ttl_index()
    assert repo.metrics.created == [([("created_at", 1)], {"expireAfterSeconds": METRICS_TTL_SECONDS})]  # type: ignore[attr-defined]
    assert repo.db.commands == []  # type: ignore[attr-defined]


def test_alter_index_mit_30_tagen_wird_per_collmod_umgestellt() -> None:
    repo = _repo(_ttl_index(ALT))
    repo._ensure_ttl_index()
    assert repo.metrics.created == []  # type: ignore[attr-defined]
    assert repo.db.commands == [  # type: ignore[attr-defined]
        (
            ("collMod", "request_metrics"),
            {"index": {"keyPattern": {"created_at": 1}, "expireAfterSeconds": METRICS_TTL_SECONDS}},
        )
    ]


def test_passender_index_bleibt_unberuehrt() -> None:
    repo = _repo(_ttl_index(METRICS_TTL_SECONDS))
    repo._ensure_ttl_index()
    assert repo.metrics.created == []  # type: ignore[attr-defined]
    assert repo.db.commands == []  # type: ignore[attr-defined]
