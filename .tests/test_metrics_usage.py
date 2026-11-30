"""
Welle K1: Lese-Route GET /api/metrics und ihre reine Summen-Logik
(src/core/mongodb/metrics_usage.py, src/api/routes/metrics_routes.py).

Laeuft ohne MongoDB: Die Route bekommt ein nachgebildetes Repository.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest

from auth_test_support import TOKEN, clear_security_env, make_app
from src.core.mongodb.metrics_usage import (
    UsageFilterError,
    build_usage_query,
    map_usage_entry,
    summarize_usage,
)


def _doc(
    processor: str,
    tokens: int,
    cost: float,
    models: Optional[List[str]] = None,
    priced: Optional[int] = None,
    unpriced: Optional[int] = None,
    from_cache: Optional[bool] = None,
    correlation: Optional[Dict[str, str]] = None,
    day: int = 1,
) -> Dict[str, Any]:
    resources: Dict[str, Any] = {"total_tokens": tokens, "total_cost": cost, "models_used": models or []}
    if priced is not None:
        resources["priced_requests"] = priced
    if unpriced is not None:
        resources["unpriced_requests"] = unpriced
    return {
        "created_at": datetime(2026, 11, day, 12, 0, 0),
        "process_id": f"p-{processor}-{day}",
        "processor": processor,
        "status": "success",
        "async_processing": True,
        "from_cache": from_cache,
        "total_duration": 1.23456,
        "endpoint": f"/jobs/{processor}",
        "correlation": correlation or {"library_id": "lib-1", "job_id": "ks-1"},
        "measurements": {"resources": resources},
        # Darf nie nach aussen: Inhalte und Herkunft.
        "error": {"message": "geheimer Dateiname.pdf"},
        "client_ip": "203.0.113.5",
    }


# --- Filter ---------------------------------------------------------------

def test_query_from_all_filters() -> None:
    query, applied = build_usage_query({
        "library_id": "lib-1", "job_id": "ks-1", "processor": "pdf",
        "from": "2026-11-01", "to": "2026-12-01T00:00:00Z",
    })
    assert query["correlation.library_id"] == "lib-1"
    assert query["correlation.job_id"] == "ks-1"
    assert query["processor"] == "pdf"
    assert query["created_at"]["$gte"] == datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert query["created_at"]["$lt"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert applied["from"] == "2026-11-01T00:00:00+00:00"


@pytest.mark.parametrize("params,code", [
    ({}, "FILTER_REQUIRED"),
    ({"processor": "pdf"}, "FILTER_REQUIRED"),
    ({"library_id": "Mein Archiv"}, "INVALID_ID"),
    ({"library_id": "lib-1", "from": "gestern"}, "INVALID_TIME"),
    ({"library_id": "lib-1", "from": "2026-12-01", "to": "2026-11-01"}, "INVALID_RANGE"),
])
def test_invalid_filters_are_rejected(params: Dict[str, str], code: str) -> None:
    with pytest.raises(UsageFilterError) as info:
        build_usage_query(params)
    assert info.value.code == code


# --- Summen ---------------------------------------------------------------

def test_empty_result_has_no_cost_and_no_status() -> None:
    result = summarize_usage([])
    assert result["groups"] == []
    assert result["totals"]["requests"] == 0
    assert result["totals"]["cost"] is None
    assert result["totals"]["cost_status"] is None


def test_groups_by_processor_and_models() -> None:
    docs = [
        _doc("pdf", 0, 0.012, ["mistral-ocr-latest"], priced=1, unpriced=0),
        _doc("pdf", 0, 0.008, ["mistral-ocr-latest"], priced=1, unpriced=0, day=2),
        _doc("transformer", 1000, 0.02, ["b", "a"], priced=2, unpriced=0),
    ]
    result = summarize_usage(docs)
    assert [(g["processor"], g["models"], g["requests"]) for g in result["groups"]] == [
        ("pdf", ["mistral-ocr-latest"], 2),
        ("transformer", ["a", "b"], 1),
    ]
    assert result["groups"][0]["cost"] == pytest.approx(0.02)
    assert result["groups"][0]["cost_status"] == "known"
    assert result["totals"]["total_tokens"] == 1000
    assert result["totals"]["cost"] == pytest.approx(0.04)


def test_unknown_price_is_null_not_zero() -> None:
    result = summarize_usage([_doc("rag", 500, 0.0, ["voyage-3-large"], priced=0, unpriced=1)])
    assert result["totals"]["cost"] is None
    assert result["totals"]["cost_status"] == "unknown"
    assert result["totals"]["total_tokens"] == 500


def test_mixed_prices_are_a_marked_lower_bound() -> None:
    docs = [
        _doc("audio", 100, 0.05, ["m"], priced=1, unpriced=0),
        _doc("audio", 100, 0.0, ["m"], priced=0, unpriced=1, day=2),
    ]
    totals = summarize_usage(docs)["totals"]
    assert totals["cost_status"] == "partial"
    assert totals["cost"] == pytest.approx(0.05)
    assert totals["cost_status_counts"] == {"known": 1, "partial": 0, "unknown": 1, "cache": 0, "free": 0}


def test_cache_hits_count_as_zero_cost() -> None:
    only_cache = summarize_usage([_doc("transformer", 0, 0.0, [], from_cache=True)])["totals"]
    assert only_cache["cost_status"] == "cache"
    assert only_cache["cost"] == 0.0
    with_known = summarize_usage([
        _doc("transformer", 0, 0.0, [], from_cache=True),
        _doc("transformer", 10, 0.01, ["m"], priced=1, unpriced=0, day=2),
    ])["totals"]
    assert with_known["cost_status"] == "known"


# --- Eintrag --------------------------------------------------------------

def test_entry_carries_ids_and_numbers_only() -> None:
    entry = map_usage_entry(_doc("pdf", 0, 0.012, ["mistral-ocr-latest"], priced=1, unpriced=0))
    assert entry["timestamp"] == "2026-11-01T12:00:00+00:00"
    assert entry["correlation"] == {"library_id": "lib-1", "job_id": "ks-1"}
    assert entry["cost"] == pytest.approx(0.012)
    assert entry["duration_seconds"] == 1.235
    assert "error" not in entry and "client_ip" not in entry
    assert "geheim" not in repr(entry)


def test_entry_without_price_and_without_counters() -> None:
    entry = map_usage_entry(_doc("rag", 500, 0.0, ["voyage-3-large"]))
    assert entry["cost"] is None
    assert entry["cost_status"] == "unknown"
    assert entry["priced_requests"] is None


# --- Route ----------------------------------------------------------------

class _FakeRepo:
    def __init__(self, docs: List[Dict[str, Any]], fail: bool = False) -> None:
        self.docs = docs
        self.fail = fail
        self.queries: List[Dict[str, Any]] = []

    def find_usage(self, query: Dict[str, Any], projection: Dict[str, int], skip: int = 0, limit: int = 0) -> List[Dict[str, Any]]:
        if self.fail:
            raise RuntimeError("keine Verbindung")
        self.queries.append(query)
        return list(self.docs)


@pytest.fixture
def client(monkeypatch: Any) -> Any:
    clear_security_env(monkeypatch)
    monkeypatch.setenv("SECRETARY_SERVICE_API_KEY", TOKEN)
    test_client = make_app().test_client()
    test_client.environ_base["REMOTE_ADDR"] = "203.0.113.5"
    return test_client


def _use_repo(monkeypatch: Any, repo: _FakeRepo) -> None:
    from src.api.routes import metrics_routes

    monkeypatch.setattr(metrics_routes, "get_metrics_repository", lambda: repo)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_route_requires_token(client: Any, monkeypatch: Any) -> None:
    _use_repo(monkeypatch, _FakeRepo([]))
    assert client.get("/api/metrics/?library_id=lib-1").status_code == 401
    assert client.get("/api/metrics?library_id=lib-1").status_code == 401
    assert client.get("/api/metrics?library_id=lib-1", headers=AUTH).status_code == 200


def test_route_returns_sums_without_entries(client: Any, monkeypatch: Any) -> None:
    repo = _FakeRepo([_doc("pdf", 0, 0.012, ["mistral-ocr-latest"], priced=1, unpriced=0)])
    _use_repo(monkeypatch, repo)
    resp = client.get("/api/metrics/?library_id=lib-1&job_id=ks-1", headers=AUTH)
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert repo.queries == [{"correlation.library_id": "lib-1", "correlation.job_id": "ks-1"}]
    assert data["filter"]["library_id"] == "lib-1"
    assert data["totals"]["requests"] == 1
    assert data["groups"][0]["processor"] == "pdf"
    assert "entries" not in data


def test_route_pages_entries(client: Any, monkeypatch: Any) -> None:
    docs = [_doc("pdf", 0, 0.01, ["m"], priced=1, unpriced=0, day=d) for d in (3, 2, 1)]
    _use_repo(monkeypatch, _FakeRepo(docs))
    resp = client.get("/api/metrics/?library_id=lib-1&include_entries=true&limit=2", headers=AUTH)
    data = resp.get_json()["data"]
    assert [e["process_id"] for e in data["entries"]] == ["p-pdf-3", "p-pdf-2"]
    assert data["paging"] == {"offset": 0, "limit": 2, "next_offset": 2}
    assert data["totals"]["requests"] == 3  # Summen gelten fuer alle, nicht fuer die Seite
    last = client.get("/api/metrics/?library_id=lib-1&include_entries=true&limit=2&offset=2", headers=AUTH)
    assert last.get_json()["data"]["paging"]["next_offset"] is None
    assert "geheim" not in resp.get_data(as_text=True)


@pytest.mark.parametrize("query,code", [
    ("", "FILTER_REQUIRED"),
    ("library_id=lib-1&limit=0", "INVALID_NUMBER"),
    ("library_id=lib-1&limit=501", "INVALID_NUMBER"),
    ("library_id=lib-1&include_entries=vielleicht", "INVALID_FLAG"),
    ("library_id=nicht%20gueltig", "INVALID_ID"),
])
def test_route_rejects_bad_parameters(client: Any, monkeypatch: Any, query: str, code: str) -> None:
    _use_repo(monkeypatch, _FakeRepo([]))
    resp = client.get(f"/api/metrics/?{query}", headers=AUTH)
    assert resp.status_code == 400
    assert resp.get_json()["error"]["code"] == code


def test_route_reports_unreadable_metrics_instead_of_empty(client: Any, monkeypatch: Any) -> None:
    _use_repo(monkeypatch, _FakeRepo([], fail=True))
    resp = client.get("/api/metrics/?library_id=lib-1", headers=AUTH)
    assert resp.status_code == 503
    assert resp.get_json()["error"]["code"] == "METRICS_UNAVAILABLE"
