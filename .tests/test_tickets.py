"""
Tests fuer Welle T1: Tickets einer Web-Instanz, Abholschluessel, kein Cache, Loeschen.

Laufen ohne MongoDB (Attrappe in ticket_test_support) und ohne Prozessoren: PDF- und
Office-Route legen nur Jobs an; den Worker ersetzt ein direktes Setzen des Endstatus.

Ausfuehren (aus dem Projektroot, in der venv):
    venv\\Scripts\\activate; $env:PYTHONPATH = "."; python -m pytest .tests/test_tickets.py -q
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import io
import secrets
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from auth_test_support import TOKEN, clear_security_env, make_app
from ticket_test_support import FakeDatabase

from src.api.ticket_auth import JOB_KEY_HEADER, TICKET_HEADER
from src.core.models.base import ProcessingStatus
from src.core.models.job_models import JobResults, JobStatus
from src.core.mongodb import secretary_repository
from src.core.mongodb.secretary_repository import SecretaryJobRepository
from src.core.tickets import pickup
from src.core.tickets import scope as scope_mod
from src.core.tickets import store as ticket_store
from src.core.tickets.scope import TicketScope, cache_forbidden, ticket_scope, workspace_root
from src.core.tickets.ticket import sign_ticket
from src.processors import cacheable_processor
from src.processors.cacheable_processor import CacheableProcessor

TICKET_ENV = ("TICKET_CLOCK_SKEW_SECONDS", "TICKET_MAX_TTL_SECONDS", "TICKET_ABHOL_FRIST_SECONDS",
              "TICKET_SWEEP_INTERVAL_SECONDS", "TICKET_MAX_LAUFZEIT_SECONDS")


@pytest.fixture
def db(monkeypatch: Any, tmp_path: Path) -> FakeDatabase:
    clear_security_env(monkeypatch)
    for name in TICKET_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SECRETARY_SERVICE_API_KEY", TOKEN)
    fake = FakeDatabase()
    monkeypatch.setattr(ticket_store, "_database", lambda: fake)
    monkeypatch.setattr(secretary_repository, "get_mongodb_database", lambda: fake)
    monkeypatch.chdir(tmp_path)  # Routen schreiben Uploads relativ nach ./cache
    monkeypatch.setattr(scope_mod, "cache_base_dir", lambda: tmp_path / "cache")
    return fake


def _client() -> Any:
    client = make_app().test_client()
    client.environ_base["REMOTE_ADDR"] = "203.0.113.5"
    return client


def _ticket(key: str = TOKEN, **override: Any) -> str:
    fields: Dict[str, Any] = {
        "v": 1,
        "lib": "lib-1",
        "auftrag": "auftrag-1",
        "pfad": "/api/pdf/process",
        "max_bytes": 100_000,
        "exp": int(time.time()) + 300,
        "nonce": secrets.token_urlsafe(16),
        "kein_cache": True,
        "loeschen_nach_abholen": True,
    }
    fields.update(override)
    for name in [k for k, v in fields.items() if v is _DROP]:
        del fields[name]
    return sign_ticket(fields, key)


_DROP = object()


def _post_pdf(client: Any, ticket: str, path: str = "/api/pdf/process", **form: Any) -> Any:
    data: Dict[str, Any] = {"file": (io.BytesIO(b"%PDF-1.4 kleiner Test"), "probe.pdf")}
    data.update(form)
    return client.post(path, data=data, headers={TICKET_HEADER: ticket}, content_type="multipart/form-data")


def _code(resp: Any) -> str:
    return str(resp.get_json()["error"]["code"])


def _finish(job_id: str, results: Optional[JobResults] = None, status: JobStatus = JobStatus.COMPLETED) -> None:
    SecretaryJobRepository().update_job_status(job_id, status, results=results)


# --- Ticket pruefen --------------------------------------------------------------

def test_gueltiges_ticket_legt_job_an_und_liefert_abholschluessel(db: FakeDatabase) -> None:
    resp = _post_pdf(_client(), _ticket())
    assert resp.status_code == 202, resp.get_json()
    body = resp.get_json()
    key = body["abholschluessel"]
    job_id = body["job"]["id"]
    job = db["jobs"].find_one({"job_id": job_id})
    assert job is not None
    assert job["parameters"]["use_cache"] is False
    record = db["ticket_jobs"].find_one({"_id": job_id})
    assert record is not None
    assert record["key_hash"] == hashlib.sha256(key.encode()).hexdigest()
    assert key not in str(record)
    assert record["lib"] == "lib-1" and record["auftrag"] == "auftrag-1"


@pytest.mark.parametrize("override, code, status", [
    ({"exp": int(time.time()) - 120}, "TICKET_EXPIRED", 401),
    ({"exp": int(time.time()) + 7200}, "TICKET_TTL_TOO_LONG", 401),
    ({"pfad": "/api/office/process"}, "TICKET_PATH_MISMATCH", 401),
    ({"pfad": "/api/booklet/themes"}, "TICKET_ROUTE_NOT_ALLOWED", 401),
    ({"max_bytes": 10}, "TICKET_TOO_LARGE", 413),
    ({"v": 2}, "TICKET_VERSION_UNKNOWN", 401),
    ({"nonce": _DROP}, "TICKET_INVALID", 401),
    ({"kein_cache": "ja"}, "TICKET_INVALID", 401),
    ({"extra": 1}, "TICKET_INVALID", 401),
])
def test_ungueltige_tickets_werden_abgewiesen(db: FakeDatabase, override: Dict[str, Any], code: str, status: int) -> None:
    resp = _post_pdf(_client(), _ticket(**override))
    assert resp.status_code == status
    assert _code(resp) == code
    assert db["jobs"].docs == []


def test_falsche_signatur(db: FakeDatabase) -> None:
    resp = _post_pdf(_client(), _ticket(key="x" * 40))
    assert resp.status_code == 401
    assert _code(resp) == "TICKET_SIGNATURE_INVALID"
    resp = _post_pdf(_client(), "kein-ticket")
    assert _code(resp) == "TICKET_MALFORMED"


def test_nonce_nur_einmal(db: FakeDatabase) -> None:
    ticket = _ticket()
    client = _client()
    assert _post_pdf(client, ticket).status_code == 202
    resp = _post_pdf(client, ticket)
    assert resp.status_code == 401
    assert _code(resp) == "TICKET_REPLAYED"
    assert len(db["jobs"].docs) == 1


def test_rueckruf_und_dienstschluessel_mit_ticket_abgelehnt(db: FakeDatabase) -> None:
    client = _client()
    resp = _post_pdf(client, _ticket(), callback_url="https://example.org/hook")
    assert resp.status_code == 400 and _code(resp) == "TICKET_OPTION_NOT_ALLOWED"
    resp = client.post("/api/pdf/process", headers={TICKET_HEADER: _ticket(), "X-Secretary-Api-Key": TOKEN})
    assert resp.status_code == 400 and _code(resp) == "TICKET_MIXED_AUTH"


def test_ticket_gilt_nicht_ohne_dienstschluessel_auf_dem_server(db: FakeDatabase, monkeypatch: Any) -> None:
    monkeypatch.delenv("SECRETARY_SERVICE_API_KEY")
    resp = _post_pdf(_client(), _ticket())
    assert resp.status_code == 503


def test_dienstschluessel_funktioniert_unveraendert(db: FakeDatabase) -> None:
    resp = _client().post(
        "/api/pdf/process",
        data={"file": (io.BytesIO(b"%PDF-1.4"), "a.pdf")},
        headers={"X-Secretary-Api-Key": TOKEN},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202
    assert "abholschluessel" not in resp.get_json()
    assert db["ticket_jobs"].docs == []


# --- Abholschluessel -----------------------------------------------------------

def _ticket_job(client: Any, **override: Any) -> tuple[str, str]:
    body = _post_pdf(client, _ticket(**override)).get_json()
    return body["job"]["id"], body["abholschluessel"]


def test_abholschluessel_nur_fuer_den_eigenen_job(db: FakeDatabase) -> None:
    client = _client()
    job_a, key_a = _ticket_job(client, loeschen_nach_abholen=False)
    job_b, _key_b = _ticket_job(client, loeschen_nach_abholen=False)
    assert client.get(f"/api/jobs/{job_a}", headers={JOB_KEY_HEADER: key_a}).status_code == 200
    resp = client.get(f"/api/jobs/{job_b}", headers={JOB_KEY_HEADER: key_a})
    assert resp.status_code == 401 and _code(resp) == "JOB_KEY_INVALID"
    resp = client.get(f"/api/jobs/{job_a}", headers={JOB_KEY_HEADER: "falsch"})
    assert resp.status_code == 401
    resp = client.get("/api/booklet/themes", headers={JOB_KEY_HEADER: key_a})
    assert resp.status_code == 401 and _code(resp) == "JOB_KEY_ROUTE_NOT_ALLOWED"
    resp = client.post("/api/pdf/process", headers={JOB_KEY_HEADER: key_a})
    assert resp.status_code == 401
    # Abholschluessel fuer einen Job ohne Ticket gibt es nicht
    plain_id = SecretaryJobRepository().create_job({"job_type": "pdf", "parameters": {}})
    assert client.get(f"/api/jobs/{plain_id}", headers={JOB_KEY_HEADER: key_a}).status_code == 401


def test_loeschen_mit_abholschluessel(db: FakeDatabase) -> None:
    client = _client()
    job_id, key = _ticket_job(client, loeschen_nach_abholen=False)
    # Laufende Jobs bricht DELETE seit T1b ab (siehe test_tickets_t1b.py); hier ein fertiger Job.
    _finish(job_id, JobResults(structured_data={"data": {"extracted_text": "x"}}))
    resp = client.delete(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key})
    assert resp.status_code == 200
    assert resp.get_json()["data"]["abgebrochen"] is False
    assert db["jobs"].find_one({"job_id": job_id}) is None
    assert db["ticket_jobs"].docs == []


# --- Kein Cache ------------------------------------------------------------------

class _Result:
    status = ProcessingStatus.SUCCESS


class _Probe(CacheableProcessor[Any]):  # type: ignore[type-var]
    def serialize_for_cache(self, result: Any) -> Dict[str, Any]:
        return {"wert": 1}

    def deserialize_cached_data(self, cached_data: Dict[str, Any]) -> Any:
        return cached_data


class _Log:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: None


def _probe(monkeypatch: Any, fake: FakeDatabase) -> _Probe:
    monkeypatch.setattr(cacheable_processor, "_get_mongodb_database", lambda: fake)
    probe = _Probe.__new__(_Probe)
    probe.is_cache_enabled_flag = True
    probe.cache_collection_name = "probe_cache"
    probe.logger = _Log()  # type: ignore[assignment]
    return probe


def _scope(kein_cache: bool = True, loeschen: bool = True, scope_id: str = "req-test") -> TicketScope:
    return TicketScope(scope_id=scope_id, lib="lib-1", auftrag="a-1", kein_cache=kein_cache, loeschen_nach_abholen=loeschen)


def test_kein_cache_schreibt_und_liest_nichts(db: FakeDatabase, monkeypatch: Any) -> None:
    probe = _probe(monkeypatch, db)
    with ticket_scope(_scope(kein_cache=True)):
        assert probe.is_cache_enabled() is False
        probe.save_to_cache("k1", _Result())
    assert db["probe_cache"].docs == []
    probe.save_to_cache("k1", _Result())  # ohne Ticket: normal
    assert len(db["probe_cache"].docs) == 1
    assert probe.get_from_cache("k1")[0] is True
    with ticket_scope(_scope(kein_cache=True)):
        assert probe.get_from_cache("k1") == (False, None)
    with ticket_scope(_scope(kein_cache=False)):
        assert probe.get_from_cache("k1")[0] is True


def test_kein_cache_gilt_auch_in_verschachtelten_aufrufen(db: FakeDatabase) -> None:
    async def nested() -> tuple[bool, bool]:
        in_thread = await asyncio.to_thread(cache_forbidden)
        return cache_forbidden(), in_thread

    with ticket_scope(_scope(kein_cache=True)):
        assert asyncio.run(nested()) == (True, True)
    assert cache_forbidden() is False


def test_ticket_job_traegt_kein_cache_in_den_worker(db: FakeDatabase) -> None:
    job_id, _key = _ticket_job(_client())
    scope = pickup.scope_for_job(job_id)
    assert scope is not None and scope.kein_cache and scope.scope_id == job_id
    assert pickup.scope_for_job("job-ohne-ticket") is None


def test_arbeitsordner_der_prozessoren_liegt_im_ticket_bereich(db: FakeDatabase, tmp_path: Path) -> None:
    from src.processors.base_processor import BaseProcessor

    probe = BaseProcessor.__new__(BaseProcessor)
    with ticket_scope(_scope(scope_id="job-123")):
        temp = probe.get_cache_dir("pdf", {"cache_dir": "/irgendwo"}, subdirectory="temp")
        assert workspace_root() == tmp_path / "cache" / "tickets" / "job-123"
    assert temp == tmp_path / "cache" / "tickets" / "job-123" / "pdf" / "temp"


# --- Loeschen nach Abholen -------------------------------------------------------

def test_loeschen_nach_abholen_ohne_downloads(db: FakeDatabase, tmp_path: Path) -> None:
    client = _client()
    job_id, key = _ticket_job(client)
    upload = Path(db["jobs"].find_one({"job_id": job_id})["parameters"]["filename"])
    assert upload.exists()
    work = tmp_path / "cache" / "tickets" / job_id / "pdf" / "temp" / "pdf" / "x"
    work.mkdir(parents=True)
    (work / "seite.txt").write_text("Inhalt", encoding="utf-8")
    _finish(job_id, JobResults(structured_data={"data": {"extracted_text": "Inhalt"}},
                               asset_dir=str(work), target_dir=str(work)))
    resp = client.get(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key})
    assert resp.status_code == 200
    assert resp.get_json()["abholung"] == {"teile": [], "loeschen_nach_abholen": True}
    resp.close()
    assert db["jobs"].find_one({"job_id": job_id}) is None
    assert db["ticket_jobs"].docs == []
    assert not upload.exists()
    assert not (tmp_path / "cache" / "tickets" / job_id).exists()
    assert (tmp_path / "cache" / "uploads").is_dir()  # gemeinsamer Upload-Ordner bleibt


def test_nicht_finaler_status_loescht_nicht(db: FakeDatabase) -> None:
    client = _client()
    job_id, key = _ticket_job(client)
    resp = client.get(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key})
    resp.close()
    assert db["jobs"].find_one({"job_id": job_id}) is not None


def test_loeschen_erst_nach_allen_teilen(db: FakeDatabase, tmp_path: Path) -> None:
    client = _client()
    body = client.post(
        "/api/office/process",
        data={"file": (io.BytesIO(b"PK docx"), "bericht.docx")},
        headers={TICKET_HEADER: _ticket(pfad="/api/office/process")},
        content_type="multipart/form-data",
    ).get_json()
    job_id, key = body["job"]["id"], body["abholschluessel"]
    upload = Path(db["jobs"].find_one({"job_id": job_id})["parameters"]["filename"]).resolve()
    out = tmp_path / "cache" / "office" / "temp" / job_id
    out.mkdir(parents=True)
    (out / "output.md").write_text("# Bericht", encoding="utf-8")
    with zipfile.ZipFile(out / f"office_{job_id}.zip", "w") as zf:
        zf.writestr("output.md", "# Bericht")
    _finish(job_id, JobResults(markdown_file=str(out / "output.md"), asset_dir=str(out), target_dir=str(out),
                               archive_filename=f"office_{job_id}.zip", structured_data={"data": {}}))

    headers = {JOB_KEY_HEADER: key}
    status = client.get(f"/api/jobs/{job_id}", headers=headers)
    teile = status.get_json()["abholung"]["teile"]
    assert teile == [f"/api/office/jobs/{job_id}/markdown", f"/api/jobs/{job_id}/download-archive"]
    status.close()
    markdown = client.get(teile[0], headers=headers)
    assert markdown.status_code == 200 and markdown.data == b"# Bericht"
    markdown.close()
    assert db["jobs"].find_one({"job_id": job_id}) is not None
    archive = client.get(teile[1], headers=headers)
    assert archive.status_code == 200
    archive.close()
    assert db["jobs"].find_one({"job_id": job_id}) is None
    assert not out.exists()
    assert not upload.exists() and not upload.parent.exists()


def test_sse_endereignis_zaehlt_als_abgeholt(db: FakeDatabase) -> None:
    client = _client()
    job_id, key = _ticket_job(client)
    _finish(job_id, JobResults(structured_data={"data": {"extracted_text": "x"}}))
    resp = client.get(f"/api/jobs/{job_id}/stream", headers={JOB_KEY_HEADER: key})
    text = resp.get_data(as_text=True)
    resp.close()
    assert "event: completed" in text and '"abholung"' in text
    assert db["jobs"].find_one({"job_id": job_id}) is None


def test_synchroner_auftrag_raeumt_arbeitsordner_auf(db: FakeDatabase, monkeypatch: Any, tmp_path: Path) -> None:
    # Audio laeuft mit Ticket seit T1b als Job; Bild-OCR bleibt synchron.
    from types import SimpleNamespace

    from src.api.routes import imageocr_routes

    seen: Dict[str, Any] = {}

    class _FakeOcr:
        async def process(self, *args: Any, **kwargs: Any) -> Any:
            root = workspace_root()
            assert root is not None
            (root / "imageocr" / "temp").mkdir(parents=True)
            (root / "imageocr" / "temp" / "seite_0.txt").write_text("Inhalt", encoding="utf-8")
            seen["root"], seen["kein_cache"] = root, cache_forbidden()
            return SimpleNamespace(to_dict=lambda: {"status": "success", "data": {"text": "Inhalt"}})

    monkeypatch.setattr(imageocr_routes, "get_imageocr_processor", lambda process_id: _FakeOcr())
    resp = _client().post(
        "/api/imageocr/process",
        data={"file": (io.BytesIO(b"\x89PNG...."), "probe.png")},
        headers={TICKET_HEADER: _ticket(pfad="/api/imageocr/process")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.get_json()
    assert seen["kein_cache"] is True
    assert seen["root"].exists()
    resp.close()
    assert not seen["root"].exists()


# --- Loeschen nach Frist ---------------------------------------------------------

def _job_in_scope(loeschen: bool) -> str:
    with ticket_scope(_scope(loeschen=loeschen, scope_id=f"req-{secrets.token_hex(4)}")):
        return SecretaryJobRepository().create_job({"job_type": "pdf", "parameters": {}})


def test_nie_abgeholte_jobs_nach_frist_geloescht(db: FakeDatabase) -> None:
    now = datetime.datetime.now(datetime.UTC)
    alt, frisch, behalten, laeuft = _job_in_scope(True), _job_in_scope(True), _job_in_scope(False), _job_in_scope(True)
    for job_id in (alt, frisch, behalten):
        _finish(job_id, JobResults(structured_data={"data": {}}))
    for job_id in (alt, behalten):
        db["jobs"].update_one({"job_id": job_id}, {"$set": {"completed_at": now - datetime.timedelta(hours=2)}})
    assert pickup.sweep_expired(now, 3600) == 1
    remaining = {d["job_id"] for d in db["jobs"].docs}
    assert remaining == {frisch, behalten, laeuft}
    assert {d["_id"] for d in db["ticket_jobs"].docs} == {frisch, behalten, laeuft}


def test_ungueltige_frist_wird_gemeldet(monkeypatch: Any) -> None:
    from src.api.auth import api_security_problems

    monkeypatch.setenv("SECRETARY_SERVICE_API_KEY", TOKEN)
    monkeypatch.setenv("TICKET_ABHOL_FRIST_SECONDS", "eine Stunde")
    assert any("TICKET_ABHOL_FRIST_SECONDS" in p for p in api_security_problems())
