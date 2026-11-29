"""
Welle K1: Die Kennungen der Start-Anfrage muessen an der Metrik des Job-Laufs
ankommen.

Vorher gingen sie verloren: Die 202-Antwort verwirft den Tracker der Anfrage,
und der Worker legte einen neuen Tracker ohne Kennungen an. Jetzt legt
create_job sie am Job ab, und der Worker gibt sie an seinen Tracker.

Laeuft ohne MongoDB (nachgebildete Collection bzw. nachgebildetes Repository).
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
from flask import Flask

from src.core.models.job_models import Job
from src.core.mongodb.secretary_repository import SecretaryJobRepository
from src.utils.correlation import correlation_from_current_request, sanitize_correlation


class _FakeCollection:
    def __init__(self) -> None:
        self.inserted: List[Dict[str, Any]] = []

    def insert_one(self, doc: Dict[str, Any]) -> None:
        self.inserted.append(doc)


def _repo() -> Any:
    """Repository ohne __init__ (keine Datenbank), nur mit nachgebildeter jobs-Collection."""
    repo = SecretaryJobRepository.__new__(SecretaryJobRepository)
    repo.jobs = _FakeCollection()  # type: ignore[assignment]
    return repo


def test_sanitize_keeps_only_known_fields_with_valid_ids() -> None:
    raw = {
        "library_id": "lib-1",
        "job_id": " job:42 ",
        "chat_id": "freier Text mit Leerzeichen",
        "unbekannt": "x",
        "query_id": 7,
    }
    assert sanitize_correlation(raw) == {"library_id": "lib-1", "job_id": "job:42"}
    assert sanitize_correlation(None) == {}
    assert sanitize_correlation("library_id") == {}


def test_no_request_context_gives_empty_correlation() -> None:
    assert correlation_from_current_request() == {}


def test_job_roundtrip_carries_correlation() -> None:
    job = Job.from_dict({"job_type": "pdf", "correlation": {"library_id": "lib-1", "job_id": "ks-1"}})
    stored = job.to_dict()
    assert stored["correlation"] == {"library_id": "lib-1", "job_id": "ks-1"}
    assert Job.from_dict(stored).correlation == {"library_id": "lib-1", "job_id": "ks-1"}
    # Ohne Kennungen entsteht kein leeres Feld am Dokument.
    assert "correlation" not in Job.from_dict({"job_type": "pdf"}).to_dict()


def test_job_from_dict_rejects_free_text() -> None:
    job = Job.from_dict({"job_type": "pdf", "correlation": {"library_id": "Mein Archiv 2026"}})
    assert job.correlation == {}


def test_create_job_stores_headers_of_start_request() -> None:
    repo = _repo()
    app = Flask(__name__)
    headers = {
        "X-Library-Id": "lib-1",
        "X-Job-Id": "ks-job-1",
        "X-Source-Item-Id": "item-9",
        "X-Chat-Id": "kein gueltiger wert",
    }
    with app.test_request_context("/api/pdf/process", method="POST", headers=headers):
        repo.create_job({"job_type": "pdf", "parameters": {}})
    assert repo.jobs.inserted[0]["correlation"] == {
        "library_id": "lib-1",
        "job_id": "ks-job-1",
        "source_item_id": "item-9",
    }


def test_create_job_without_request_stores_no_correlation() -> None:
    repo = _repo()
    repo.create_job({"job_type": "pdf", "parameters": {}})
    assert "correlation" not in repo.jobs.inserted[0]


def test_create_job_keeps_correlation_already_on_job() -> None:
    repo = _repo()
    app = Flask(__name__)
    with app.test_request_context("/api/jobs", method="POST", headers={"X-Library-Id": "aus-header"}):
        repo.create_job(Job(job_type="pdf", correlation={"library_id": "am-job"}))
    assert repo.jobs.inserted[0]["correlation"] == {"library_id": "am-job"}


def test_worker_gives_job_correlation_to_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    """Der Job-Lauf (hier: unbekannter job_type, scheitert sofort) schreibt die Kennungen in die Metrik."""
    import src.core.mongodb as mongodb_pkg
    from src.core.mongodb.secretary_worker_manager import SecretaryWorkerManager
    from src.utils.performance_tracker import clear_performance_tracker

    recorded: List[Dict[str, Any]] = []

    class _FakeMetrics:
        def record(self, doc: Dict[str, Any]) -> None:
            recorded.append(doc)

    monkeypatch.setattr(mongodb_pkg, "get_metrics_repository", lambda: _FakeMetrics())
    clear_performance_tracker()

    manager = SecretaryWorkerManager(job_repo=MagicMock(), resource_calculator=MagicMock())
    job = Job(
        job_id="job-secretary-1",
        job_type="gibt-es-nicht",
        correlation={"library_id": "lib-1", "job_id": "ks-job-1", "source_item_id": "item-9"},
    )
    asyncio.run(manager._process_job(job))

    assert len(recorded) == 1
    assert recorded[0]["process_id"] == "job-secretary-1"
    assert recorded[0]["correlation"] == {
        "library_id": "lib-1",
        "job_id": "ks-job-1",
        "source_item_id": "item-9",
    }
