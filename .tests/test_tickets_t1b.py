"""
Tests fuer Welle T1b: Text-Routen mit Ticket, Audio/Video als Auftrag, haengende und
abgebrochene Ticket-Jobs, Log-Schutz, LLM_JSON_DEBUG_DIR.

Wie test_tickets.py ohne MongoDB (Attrappe) und ohne Sprachmodell: Der Transformer und der
Worker-Handler sind durch Attrappen ersetzt, die genau das tun, was die echten an Dateien
und Cache tun (Arbeitsordner anlegen, Cache schreiben wollen).

Ausfuehren (aus dem Projektroot, in der venv):
    venv\\Scripts\\activate; $env:PYTHONPATH = "."; python -m pytest .tests/test_tickets_t1b.py -q
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from auth_test_support import TOKEN
from test_tickets import _Log, _Result, _client, _code, _finish, _scope, _ticket, db  # noqa: F401
from ticket_test_support import FakeDatabase

from src.api.routes import transformer_routes
from src.api.ticket_auth import JOB_KEY_HEADER, TICKET_HEADER
from src.core.models.base import ProcessingStatus
from src.core.models.job_models import JobResults, JobStatus
from src.core.mongodb import secretary_worker_manager
from src.core.mongodb.secretary_repository import ABORT_FIELD, SecretaryJobRepository
from src.core.tickets import abbruch
from src.core.tickets.scope import cache_forbidden, ticket_scope, workspace_root
from src.processors import cacheable_processor
from src.processors.cacheable_processor import CacheableProcessor


# --- Attrappe fuer den Transformer ----------------------------------------------

class _FakeTransformer(CacheableProcessor[Any]):  # type: ignore[type-var]
    """Wie TransformerProcessor: Ordner beim Anlegen, LLM-Protokoll beim Arbeiten, Cache schreiben."""

    cache_collection_name = "transformer_cache"
    erzeugt: List["_FakeTransformer"] = []

    def __init__(self, resource_calculator: Any, *args: Any, **kwargs: Any) -> None:
        self.is_cache_enabled_flag = True
        self.logger = _Log()  # type: ignore[assignment]
        root = workspace_root()
        self.temp_dir = (root / "transformer" / "temp") if root else Path("ausserhalb")
        self.process_info = SimpleNamespace(is_from_cache=False, cache_key="")
        self.bei_anlage = {"root": root, "kein_cache": cache_forbidden()}
        _FakeTransformer.erzeugt.append(self)

    def serialize_for_cache(self, result: Any) -> Dict[str, Any]:
        return {"wert": 1}

    def deserialize_cached_data(self, cached_data: Dict[str, Any]) -> Any:
        return cached_data

    def _arbeiten(self) -> SimpleNamespace:
        debug = self.temp_dir / "debug" / "llm"
        debug.mkdir(parents=True, exist_ok=True)
        (debug / "aufruf.json").write_text('{"prompt": "Inhalt"}', encoding="utf-8")
        self.save_to_cache("schluessel", _Result())
        return SimpleNamespace(error=None, status=ProcessingStatus.SUCCESS)

    def transformByTemplate(self, **kwargs: Any) -> SimpleNamespace:
        return self._arbeiten()

    def transform(self, **kwargs: Any) -> SimpleNamespace:
        return self._arbeiten()

    def add_llm_requests(self, requests: Any) -> None:
        return None

    def create_response(self, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(to_dict=lambda: {"status": "success", "data": {"text": "fertig"}})


class _FakeLlmConfig:
    def get_model_for_use_case(self, use_case: str) -> str:
        return "openai/test-modell"

    def get_provider_for_use_case(self, use_case: str) -> Any:
        llm_request = SimpleNamespace(model="openai/test-modell", tokens=0, cost=0.0)
        return SimpleNamespace(chat_completion=lambda **kwargs: ("Antwort", llm_request))


@pytest.fixture
def transformer(db: FakeDatabase, monkeypatch: Any) -> FakeDatabase:
    _FakeTransformer.erzeugt = []
    monkeypatch.setattr(transformer_routes, "TransformerProcessor", _FakeTransformer)
    monkeypatch.setattr(transformer_routes, "LLMConfigManager", _FakeLlmConfig)
    monkeypatch.setattr(cacheable_processor, "_get_mongodb_database", lambda: db)
    monkeypatch.setattr(transformer_routes, "_processor_cache", {"transformer": {}, "metadata": {}})
    return db


_TEMPLATE_BODY: Dict[str, Any] = {"text": "Vertraulicher Text", "template_content": "---\ntitel: {{titel}}\n---"}
_CHAT_BODY: Dict[str, Any] = {"messages": [{"role": "user", "content": "Vertrauliche Frage"}]}


def _post_json(path: str, body: Dict[str, Any], ticket: Optional[str] = None, **headers: str) -> Any:
    if ticket is not None:
        headers[TICKET_HEADER] = ticket
    return _client().post(path, data=json.dumps(body), content_type="application/json", headers=headers)


# --- Text-Routen mit Ticket (sofort) ---------------------------------------------

@pytest.mark.parametrize("path, body", [
    ("/api/transformer/template", _TEMPLATE_BODY),
    ("/api/transformer/chat", _CHAT_BODY),
    ("/api/transformer/text", None),
])
def test_text_routen_mit_ticket_ohne_cache_und_ohne_reste(transformer: FakeDatabase, tmp_path: Path,
                                                          path: str, body: Optional[Dict[str, Any]]) -> None:
    ticket = _ticket(pfad=path)
    if body is None:  # /text erwartet Formularfelder
        resp = _client().post(path, data={"text": "Vertraulich", "source_language": "de", "target_language": "en"},
                              headers={TICKET_HEADER: ticket})
    else:
        resp = _post_json(path, body, ticket)
    assert resp.status_code == 200, resp.get_json()
    assert "abholschluessel" not in resp.get_json()
    [instanz] = _FakeTransformer.erzeugt
    root = instanz.bei_anlage["root"]
    assert root is not None and root.parent == tmp_path / "cache" / "tickets" and root.name.startswith("req-")
    assert instanz.bei_anlage["kein_cache"] is True
    assert transformer_routes._processor_cache["transformer"] == {}  # nicht ueber die Anfrage hinaus gehalten
    assert transformer["transformer_cache"].docs == []
    if path != "/api/transformer/chat":  # Chat arbeitet ohne Transformer-Methode
        assert (root / "transformer" / "temp" / "debug" / "llm" / "aufruf.json").exists()
    resp.close()
    assert not root.exists()
    assert transformer["jobs"].docs == []


def test_text_route_ohne_kein_cache_schreibt_den_cache(transformer: FakeDatabase) -> None:
    # Gegenprobe: Ohne kein_cache landet der Eintrag im Cache, die Pruefung oben greift also.
    resp = _post_json("/api/transformer/template", _TEMPLATE_BODY,
                      _ticket(pfad="/api/transformer/template", kein_cache=False))
    assert resp.status_code == 200
    assert len(transformer["transformer_cache"].docs) == 1


def test_text_route_ohne_ticket_unveraendert(transformer: FakeDatabase) -> None:
    resp = _post_json("/api/transformer/template", _TEMPLATE_BODY, **{"X-Secretary-Api-Key": TOKEN})
    assert resp.status_code == 200
    [instanz] = _FakeTransformer.erzeugt
    assert instanz.bei_anlage["root"] is None
    assert len(transformer_routes._processor_cache["transformer"]) == 1


@pytest.mark.parametrize("override, code, status", [
    ({"pfad": "/api/transformer/chat"}, "TICKET_PATH_MISMATCH", 401),
    ({"max_bytes": 20}, "TICKET_TOO_LARGE", 413),
])
def test_text_route_falsches_ticket(transformer: FakeDatabase, override: Dict[str, Any], code: str, status: int) -> None:
    fields: Dict[str, Any] = {"pfad": "/api/transformer/template"}
    fields.update(override)
    resp = _post_json("/api/transformer/template", _TEMPLATE_BODY, _ticket(**fields))
    assert resp.status_code == status and _code(resp) == code
    assert _FakeTransformer.erzeugt == []


def test_text_route_ohne_content_length(transformer: FakeDatabase) -> None:
    # Chunked-Upload: Die Laenge steht nicht vorab fest, request.content_length ist None.
    resp = _client().post(
        "/api/transformer/chat",
        input_stream=io.BytesIO(json.dumps(_CHAT_BODY).encode()),
        content_type="application/json",
        headers={TICKET_HEADER: _ticket(pfad="/api/transformer/chat"), "Transfer-Encoding": "chunked"},
    )
    assert resp.status_code == 411 and _code(resp) == "TICKET_LENGTH_REQUIRED"
    assert _FakeTransformer.erzeugt == []


def test_text_route_nonce_nur_einmal(transformer: FakeDatabase) -> None:
    ticket = _ticket(pfad="/api/transformer/chat")
    assert _post_json("/api/transformer/chat", _CHAT_BODY, ticket).status_code == 200
    resp = _post_json("/api/transformer/chat", _CHAT_BODY, ticket)
    assert resp.status_code == 401 and _code(resp) == "TICKET_REPLAYED"
    assert len(_FakeTransformer.erzeugt) == 1


def test_text_route_ohne_warten_und_rueckruf(transformer: FakeDatabase) -> None:
    body = dict(_TEMPLATE_BODY, wait_ms=5000)
    resp = _post_json("/api/transformer/template", body, _ticket(pfad="/api/transformer/template"))
    assert resp.status_code == 400 and _code(resp) == "TICKET_OPTION_NOT_ALLOWED"


def test_text_route_ohne_adresse_zum_abrufen(transformer: FakeDatabase) -> None:
    body = dict(_TEMPLATE_BODY, url="http://127.0.0.1:8080/intern")
    resp = _post_json("/api/transformer/template", body, _ticket(pfad="/api/transformer/template"))
    assert resp.status_code == 400 and _code(resp) == "TICKET_OPTION_NOT_ALLOWED"
    assert _FakeTransformer.erzeugt == []


# --- Audio und Video mit Ticket als Auftrag -------------------------------------

def _post_media(path: str, name: str, **form: Any) -> Any:
    data: Dict[str, Any] = {"file": (io.BytesIO(b"RIFF....medien"), name)}
    data.update(form)
    return _client().post(path, data=data, headers={TICKET_HEADER: _ticket(pfad=path)},
                          content_type="multipart/form-data")


@pytest.mark.parametrize("path, name, job_type", [
    ("/api/audio/process", "probe.wav", "audio"),
    ("/api/video/process", "probe.mp4", "video"),
])
def test_audio_video_mit_ticket_sind_auftraege(db: FakeDatabase, path: str, name: str, job_type: str) -> None:
    resp = _post_media(path, name)
    assert resp.status_code == 202, resp.get_json()
    body = resp.get_json()
    job_id, key = body["job"]["id"], body["abholschluessel"]
    assert body["status"] == "accepted" and body["webhook"] is None
    job = db["jobs"].find_one({"job_id": job_id})
    assert job is not None and job["job_type"] == job_type
    assert job["parameters"]["use_cache"] is False
    assert job["parameters"].get("webhook") is None
    upload = Path(job["parameters"]["filename"])
    assert upload.exists() and upload.read_bytes() == b"RIFF....medien"

    text = "Transkript der Aufnahme"
    _finish(job_id, JobResults(markdown_content=text, video_transcript=text if job_type == "video" else None,
                               structured_data={"status": "success", "data": {"transcription": {"text": text}}}))
    stream = _client().get(f"/api/jobs/{job_id}/stream", headers={JOB_KEY_HEADER: key})
    events = stream.get_data(as_text=True)
    stream.close()
    assert "event: completed" in events and text in events
    assert '"abholung": {"teile": [], "loeschen_nach_abholen": true}' in events
    assert db["jobs"].find_one({"job_id": job_id}) is None
    assert db["ticket_jobs"].docs == []
    assert not upload.exists()


def test_audio_status_abfrage_liefert_ergebnis_und_loescht(db: FakeDatabase) -> None:
    body = _post_media("/api/audio/process", "probe.mp3").get_json()
    job_id, key = body["job"]["id"], body["abholschluessel"]
    _finish(job_id, JobResults(markdown_content="Hallo", structured_data={"data": {"transcription": {"text": "Hallo"}}}))
    resp = _client().get(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key})
    data = resp.get_json()
    resp.close()
    assert data["abholung"] == {"teile": [], "loeschen_nach_abholen": True}
    assert data["data"]["results"]["structured_data"]["data"]["transcription"]["text"] == "Hallo"
    assert db["jobs"].find_one({"job_id": job_id}) is None


def test_audio_ohne_ticket_bleibt_synchron(db: FakeDatabase, monkeypatch: Any) -> None:
    from src.api.routes import audio_routes

    async def fake_process_file(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        return {"status": "success", "data": {"transcription": {"text": "Inhalt"}}}

    monkeypatch.setattr(audio_routes, "process_file", fake_process_file)
    resp = _client().post("/api/audio/process", data={"file": (io.BytesIO(b"RIFF"), "a.wav")},
                          headers={"X-Secretary-Api-Key": TOKEN}, content_type="multipart/form-data")
    assert resp.status_code == 200
    assert resp.get_json()["data"]["transcription"]["text"] == "Inhalt"
    assert db["jobs"].docs == []


# --- Log-Schutz (3b) ---------------------------------------------------------------

class _Recorder:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self.lines.append(repr(args) + repr(kwargs))


def test_audio_log_ohne_feldinhalte_mit_ticket(db: FakeDatabase, monkeypatch: Any) -> None:
    from src.api.routes import audio_routes

    recorder = _Recorder()
    monkeypatch.setattr(audio_routes, "logger", recorder)
    resp = _post_media("/api/audio/process", "geheimer-name.wav", prompt="Geheimes Thema", keywords="Vorname Nachname")
    assert resp.status_code == 202
    log = "\n".join(recorder.lines)
    assert "prompt" in log and "keywords" in log  # Namen der Felder bleiben
    for inhalt in ("Geheimes Thema", "Vorname Nachname", "geheimer-name"):
        assert inhalt not in log


# --- LLM_JSON_DEBUG_DIR (3c) -----------------------------------------------------------

def test_llm_json_debug_dir_schreibt_mit_ticket_nichts(monkeypatch: Any, tmp_path: Path) -> None:
    from src.utils import json_validation

    debug = tmp_path / "llm-json"
    monkeypatch.setenv(json_validation.LLM_JSON_DEBUG_DIR_ENV, str(debug))
    with ticket_scope(_scope()):
        assert json_validation._dump_raw_response("{kaputt", None, "test", "modell") is None
    assert not debug.exists()
    assert json_validation._dump_raw_response("{kaputt", None, "test", "modell") is not None
    assert debug.exists()


# --- Haengende Jobs (3a) und Abbrechen (3d) --------------------------------------------

def _ticket_job_in_scope() -> str:
    with ticket_scope(_scope(scope_id="req-abbruch")):
        return SecretaryJobRepository().create_job({"job_type": "pdf", "parameters": {}})


def _workspace(tmp_path: Path, job_id: str) -> Path:
    work = tmp_path / "cache" / "tickets" / job_id / "pdf"
    work.mkdir(parents=True)
    (work / "zwischenstand.txt").write_text("Inhalt", encoding="utf-8")
    return work.parent


def test_haengender_job_wird_abgebrochen(db: FakeDatabase, tmp_path: Path) -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    alt, frisch, fertig = _ticket_job_in_scope(), _ticket_job_in_scope(), _ticket_job_in_scope()
    SecretaryJobRepository().update_job_status(alt, JobStatus.PROCESSING)
    _finish(fertig, JobResults(structured_data={"data": {}}))
    for job_id in (alt, fertig):
        db["jobs"].update_one({"job_id": job_id}, {"$set": {"created_at": now - datetime.timedelta(hours=5)}})
    work = _workspace(tmp_path, alt)

    assert abbruch.sweep_hanging(now, 4 * 3600) == 1
    job = SecretaryJobRepository().get_job(alt)
    assert job is not None and job.status == JobStatus.FAILED and job.error is not None
    assert job.error.code == "TICKET_JOB_TIMEOUT"
    assert db["jobs"].find_one({"job_id": alt})[ABORT_FIELD]["grund"] == "zeitueberschreitung"
    assert not work.exists()
    # Der noch rechnende Worker ueberschreibt FAILED nicht
    assert SecretaryJobRepository().update_job_status(alt, JobStatus.COMPLETED) is False
    assert SecretaryJobRepository().get_job(alt).status == JobStatus.FAILED  # type: ignore[union-attr]
    assert SecretaryJobRepository().get_job(frisch).status == JobStatus.PENDING  # type: ignore[union-attr]
    assert SecretaryJobRepository().get_job(fertig).status == JobStatus.COMPLETED  # type: ignore[union-attr]
    assert abbruch.sweep_hanging(now, 4 * 3600) == 0  # zweiter Lauf aendert nichts


def test_ungueltige_laufzeit_blockiert_den_start(monkeypatch: Any) -> None:
    from src.api.auth import api_security_problems
    from src.core.tickets.config import ticket_settings

    monkeypatch.setenv("SECRETARY_SERVICE_API_KEY", TOKEN)
    monkeypatch.delenv("TICKET_MAX_LAUFZEIT_SECONDS", raising=False)
    assert ticket_settings().max_laufzeit == 4 * 3600
    for wert in ("vier Stunden", "10"):
        monkeypatch.setenv("TICKET_MAX_LAUFZEIT_SECONDS", wert)
        assert any("TICKET_MAX_LAUFZEIT_SECONDS" in p for p in api_security_problems())


def test_delete_bricht_laufenden_job_ab(db: FakeDatabase, tmp_path: Path) -> None:
    body = _post_media("/api/audio/process", "probe.wav").get_json()
    job_id, key = body["job"]["id"], body["abholschluessel"]
    upload = Path(db["jobs"].find_one({"job_id": job_id})["parameters"]["filename"])
    SecretaryJobRepository().update_job_status(job_id, JobStatus.PROCESSING)
    work = _workspace(tmp_path, job_id)
    resp = _client().delete(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key})
    assert resp.status_code == 200
    assert resp.get_json()["data"] == {"job_id": job_id, "geloescht": True, "abgebrochen": True}
    assert db["jobs"].find_one({"job_id": job_id}) is None
    assert db["ticket_jobs"].docs == []
    assert not upload.exists() and not work.exists()
    assert _client().get(f"/api/jobs/{job_id}", headers={JOB_KEY_HEADER: key}).status_code == 401


def _manager(monkeypatch: Any, handler: Any) -> Any:
    monkeypatch.setattr(secretary_worker_manager.registry, "get_handler", lambda job_type: handler)
    return secretary_worker_manager.SecretaryWorkerManager(SecretaryJobRepository(), SimpleNamespace())


def test_worker_laesst_abgebrochenen_job_nicht_an(db: FakeDatabase, monkeypatch: Any) -> None:
    calls: List[str] = []

    async def handler(job: Any, repo: Any, calc: Any) -> None:
        calls.append(job.job_id)

    job_id = _ticket_job_in_scope()
    assert abbruch.abort_job(job_id, "vom_aufrufer") is True
    job = SecretaryJobRepository().get_job(job_id)
    asyncio.run(_manager(monkeypatch, handler)._process_job(job))
    assert calls == []
    job = SecretaryJobRepository().get_job(job_id)
    assert job is not None and job.status == JobStatus.FAILED and job.error.code == "TICKET_JOB_CANCELLED"  # type: ignore[union-attr]


def test_abbruch_waehrend_des_laufs(db: FakeDatabase, monkeypatch: Any, tmp_path: Path) -> None:
    seen: Dict[str, Any] = {}

    async def handler(job: Any, repo: Any, calc: Any) -> None:
        root = workspace_root()
        seen["root"], seen["kein_cache"] = root, cache_forbidden()
        assert abbruch.abort_job(job.job_id, "zeitueberschreitung") is True
        # Der Thread laeuft weiter, schreibt in den Arbeitsordner und meldet ein Ergebnis
        assert root is not None
        (root / "pdf").mkdir(parents=True)
        (root / "pdf" / "spaet.txt").write_text("Inhalt", encoding="utf-8")
        repo.update_job_status(job.job_id, JobStatus.PROCESSING, results=JobResults(structured_data={"x": 1}))

    job_id = _ticket_job_in_scope()
    asyncio.run(_manager(monkeypatch, handler)._process_job(SecretaryJobRepository().get_job(job_id)))
    assert seen["root"] == tmp_path / "cache" / "tickets" / job_id and seen["kein_cache"] is True
    job = SecretaryJobRepository().get_job(job_id)
    assert job is not None and job.status == JobStatus.FAILED and job.results is None
    assert not seen["root"].exists()


def test_normaler_ticket_job_laeuft_durch(db: FakeDatabase, monkeypatch: Any) -> None:
    async def handler(job: Any, repo: Any, calc: Any) -> None:
        repo.update_job_status(job.job_id, JobStatus.PROCESSING, results=JobResults(structured_data={"x": 1}))

    job_id = _ticket_job_in_scope()
    asyncio.run(_manager(monkeypatch, handler)._process_job(SecretaryJobRepository().get_job(job_id)))
    job = SecretaryJobRepository().get_job(job_id)
    assert job is not None and job.status == JobStatus.COMPLETED and job.results is not None
