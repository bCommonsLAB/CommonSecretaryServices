"""
Tests fuer Welle T1c: Einbettungen fuer den Suchindex (``POST /api/rag/embed-text``) mit Ticket.

Wie test_tickets.py ohne MongoDB (Attrappe) und ohne Anbieter: Der echte RAGProcessor laeuft
(Chunking, Antwort, Log), nur der Voyage-Client und die LLM-Konfiguration sind Attrappen.
Der Schluessel in der Umgebung ist ein Testwert, kein echter.

Ausfuehren (aus dem Projektroot, in der venv):
    venv\\Scripts\\activate; $env:PYTHONPATH = "."; python -m pytest .tests/test_tickets_t1c.py -q
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from auth_test_support import TOKEN
from test_tickets import _client, _code, _ticket, db  # noqa: F401
from ticket_test_support import FakeDatabase

from src.api.routes import rag_routes
from src.api.ticket_auth import TICKET_HEADER
from src.processors import base_processor
from src.processors import rag_processor

PFAD = "/api/rag/embed-text"
_MARKDOWN = "# Vertraulicher Titel\n\nVertraulicher Absatz ueber ein Projekt.\n\nNoch ein Absatz."
_BODY: Dict[str, Any] = {"markdown": _MARKDOWN, "document_id": "doc-geheim-42"}


class _Recorder:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def __getattr__(self, name: str) -> Any:
        return lambda *args, **kwargs: self.lines.append(repr(args) + repr(kwargs))


class _FakeVoyage:
    """Wie voyageai.Client: ein Vektor je Text in der verlangten Dimension, zaehlt Aufrufe."""

    aufrufe: List[Dict[str, Any]] = []

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def embed(self, texts: List[str], model: str, input_type: str, output_dimension: int) -> Any:
        _FakeVoyage.aufrufe.append({"texte": len(texts), "model": model, "dim": output_dimension})
        return SimpleNamespace(embeddings=[[0.5] * output_dimension for _ in texts], total_tokens=7)


class _FakeLlmConfig:
    def get_embedding_defaults(self) -> Any:
        return "voyage-3-large", "voyageai", 2048


@pytest.fixture
def rag(db: FakeDatabase, monkeypatch: Any) -> _Recorder:
    _FakeVoyage.aufrufe = []
    monkeypatch.setenv("VOYAGE_API_KEY", "test-wert-kein-schluessel")
    monkeypatch.setattr(rag_processor, "voyageai", SimpleNamespace(Client=_FakeVoyage))
    monkeypatch.setattr(rag_processor, "LLMConfigManager", _FakeLlmConfig)
    recorder = _Recorder()
    monkeypatch.setattr(rag_routes, "logger", recorder)
    monkeypatch.setattr(base_processor, "get_logger", lambda *args, **kwargs: recorder)
    return recorder


def _post(body: Dict[str, Any], ticket: Optional[str] = None, **headers: str) -> Any:
    if ticket is not None:
        headers[TICKET_HEADER] = ticket
    return _client().post(PFAD, data=json.dumps(body), content_type="application/json", headers=headers)


def _form(resp: Any) -> Dict[str, Any]:
    """Aufbau der Antwort ohne Werte: oberste Ebene, data, ein Abschnitt."""
    data = resp.get_json()
    return {"top": sorted(data), "data": sorted(data["data"]), "chunk": sorted(data["data"]["chunks"][0])}


# --- mit gueltigem Ticket ----------------------------------------------------------

def test_embed_text_mit_ticket_sofort(rag: _Recorder, db: FakeDatabase, tmp_path: Path) -> None:
    resp = _post(_BODY, _ticket(pfad=PFAD))
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["status"] == "success" and "abholschluessel" not in data
    ergebnis = data["data"]
    assert ergebnis["document_id"] == "doc-geheim-42"
    [aufruf] = _FakeVoyage.aufrufe  # Vorgaben aus der Konfiguration (processors.rag)
    assert ergebnis["embedding_model"] == aufruf["model"]
    assert ergebnis["embedding_dimensions"] == aufruf["dim"]
    assert ergebnis["total_chunks"] == len(ergebnis["chunks"]) >= 1
    for chunk in ergebnis["chunks"]:
        assert chunk["text"].strip() and len(chunk["embedding"]) == aufruf["dim"]
    resp.close()
    assert db["jobs"].docs == []
    tickets = tmp_path / "cache" / "tickets"
    assert not tickets.exists() or list(tickets.iterdir()) == []  # Arbeitsordner geloescht


def test_embed_text_mit_ticket_als_formular(rag: _Recorder) -> None:
    form = {"markdown": _MARKDOWN, "embedding_dimensions": "4"}
    resp = _client().post(PFAD, data=form, headers={TICKET_HEADER: _ticket(pfad=PFAD)})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["embedding_dimensions"] == 4


def test_embed_text_antwort_gleich_ohne_ticket(rag: _Recorder) -> None:
    mit = _post(_BODY, _ticket(pfad=PFAD))
    ohne = _post(_BODY, **{"X-Secretary-Api-Key": TOKEN})
    assert mit.status_code == ohne.status_code == 200
    assert _form(mit) == _form(ohne)
    assert mit.get_json()["data"]["chunks"][0]["embedding"] == ohne.get_json()["data"]["chunks"][0]["embedding"]


# --- mit ungueltigem oder abgelaufenem Ticket -------------------------------------

@pytest.mark.parametrize("override, code, status", [
    ({"exp": int(time.time()) - 600}, "TICKET_EXPIRED", 401),
    ({"pfad": "/api/transformer/text"}, "TICKET_PATH_MISMATCH", 401),
    ({"max_bytes": 20}, "TICKET_TOO_LARGE", 413),
    ({"v": 2}, "TICKET_VERSION_UNKNOWN", 401),
    ({"extra": 1}, "TICKET_INVALID", 401),
])
def test_embed_text_ungueltiges_ticket(rag: _Recorder, override: Dict[str, Any], code: str, status: int) -> None:
    fields: Dict[str, Any] = {"pfad": PFAD}
    fields.update(override)
    resp = _post(_BODY, _ticket(**fields))
    assert resp.status_code == status and _code(resp) == code
    assert _FakeVoyage.aufrufe == []


def test_embed_text_falsche_signatur_und_wiederholung(rag: _Recorder) -> None:
    resp = _post(_BODY, _ticket(key="x" * 40, pfad=PFAD))
    assert resp.status_code == 401 and _code(resp) == "TICKET_SIGNATURE_INVALID"
    ticket = _ticket(pfad=PFAD)
    assert _post(_BODY, ticket).status_code == 200
    resp = _post(_BODY, ticket)
    assert resp.status_code == 401 and _code(resp) == "TICKET_REPLAYED"
    assert len(_FakeVoyage.aufrufe) == 1


def test_embed_text_ticket_mit_dienstschluessel(rag: _Recorder) -> None:
    resp = _post(_BODY, _ticket(pfad=PFAD), **{"X-Secretary-Api-Key": TOKEN})
    assert resp.status_code == 400 and _code(resp) == "TICKET_MIXED_AUTH"
    assert _FakeVoyage.aufrufe == []


# --- gesperrte Optionen ----------------------------------------------------------

@pytest.mark.parametrize("option", [
    {"callback_url": "https://example.org/hook"},
    {"wait_ms": 5000},
    {"url": "http://127.0.0.1:8080/intern"},
])
def test_embed_text_gesperrte_option(rag: _Recorder, option: Dict[str, Any]) -> None:
    resp = _post(dict(_BODY, **option), _ticket(pfad=PFAD))
    assert resp.status_code == 400 and _code(resp) == "TICKET_OPTION_NOT_ALLOWED"
    assert _FakeVoyage.aufrufe == []


def test_embed_text_gesperrte_option_im_formular(rag: _Recorder) -> None:
    form = {"markdown": _MARKDOWN, "callback_url": "https://example.org/hook"}
    resp = _client().post(PFAD, data=form, headers={TICKET_HEADER: _ticket(pfad=PFAD)})
    assert resp.status_code == 400 and _code(resp) == "TICKET_OPTION_NOT_ALLOWED"


# --- Log ---------------------------------------------------------------------------

def test_embed_text_log_ohne_inhalte_und_kennungen(rag: _Recorder) -> None:
    assert _post(_BODY, _ticket(pfad=PFAD)).status_code == 200
    log = "\n".join(rag.lines)
    assert "Starte Chunking" in log  # das Log selbst gibt es
    for inhalt in ("doc-geheim-42", "Vertraulich"):
        assert inhalt not in log


def test_embed_text_log_ohne_ticket_unveraendert(rag: _Recorder) -> None:
    # Gegenprobe: Ohne Ticket steht die Kennung wie bisher im Log, die Pruefung oben greift also.
    assert _post(_BODY, **{"X-Secretary-Api-Key": TOKEN}).status_code == 200
    assert "doc-geheim-42" in "\n".join(rag.lines)


# --- ohne Ticket wie bisher ------------------------------------------------------

def test_embed_text_ohne_ticket_wie_bisher(rag: _Recorder) -> None:
    resp = _post(dict(_BODY, embedding_model="voyage-anders"), **{"X-Secretary-Api-Key": TOKEN})
    assert resp.status_code == 200
    assert resp.get_json()["data"]["embedding_model"] == "voyage-anders"
    assert _FakeVoyage.aufrufe[0]["model"] == "voyage-anders"
    resp = _client().post(PFAD, data=json.dumps(_BODY), content_type="application/json")
    assert resp.status_code == 401  # ohne Dienst-Schluessel und ohne Ticket weiter gesperrt
