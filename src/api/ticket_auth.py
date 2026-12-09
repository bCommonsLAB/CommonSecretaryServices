"""
@fileoverview Ticket-Anmeldung im API-Blueprint (Welle T1)

@description
Zwei Wege ohne Dienst-Schluessel, beide nur fuer genau benannte Routen:

1. ``X-Secretary-Ticket: <payload>.<signatur>`` (von der Web-Instanz ausgestellt) oeffnet
   genau den Routen-Pfad im Ticket, einmal (Nonce), bis ``exp``, bis ``max_bytes``.
2. ``X-Secretary-Job-Key: <abholschluessel>`` oeffnet Status, SSE, Downloads und Loeschen
   genau des Jobs, den die Ticket-Anfrage angelegt hat.

Der Dienst-Schluessel funktioniert unveraendert. Ticket oder Abholschluessel zusammen mit
dem Dienst-Schluessel werden abgelehnt (400), statt still einen Weg zu bevorzugen.

Format und Fehlercodes fuer die Gegenseite: docs/tickets-web-instanz.md

@module api.ticket_auth
"""
from __future__ import annotations

import datetime
import json
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, Optional, Tuple

from flask import Response, g, request
from flask.typing import ResponseReturnValue

from src.core.tickets import pickup, store
from src.core.tickets.config import ticket_settings
from src.core.tickets.scope import TicketScope, enter_scope, leave_scope
from src.core.tickets.ticket import TicketError, check_expiry, parse_ticket
from src.utils.logger import get_logger

_logger = get_logger(process_id="api-ticket", processor_name="auth")

TICKET_HEADER = "X-Secretary-Ticket"
JOB_KEY_HEADER = "X-Secretary-Job-Key"

# Routen, die ein Ticket annehmen (alle POST). Jobs: PDF, Mistral-OCR, Office, Audio, Video
# (Audio und Video seit T1b). Sofort: Bild-OCR, Bildanalyse, Text (transformer, seit T1b),
# Einbettungen fuer den Suchindex (rag/embed-text, seit T1c; kein Cache, keine Dateien).
# Erweitern erst nach Pruefung von Cache und Dateien.
TICKET_ROUTES: FrozenSet[str] = frozenset({
    "/api/pdf/process",
    "/api/pdf/process-mistral-ocr",
    "/api/office/process",
    "/api/audio/process",
    "/api/video/process",
    "/api/imageocr/process",
    "/api/image-analyzer/process",
    "/api/transformer/template",
    "/api/transformer/chat",
    "/api/transformer/text",
    "/api/rag/embed-text",
})

# Optionen, die das Geraet mit Ticket nicht setzen darf: kein Rueckruf (das Geraet holt ab,
# und der Dienst soll keine vom Geraet gewaehlte Adresse anrufen), kein Warten im Request,
# keine Adresse zum Abrufen (``url`` bei Vorlage, Video, Bild): Mit Ticket schickt das Geraet
# die Datei selbst; sonst liesse es den Dienst beliebige, auch interne Adressen abrufen.
_FORBIDDEN_OPTIONS: Tuple[str, ...] = ("callback_url", "wait_ms", "url")


def _error(code: str, message: str, status: int) -> ResponseReturnValue:
    return ({"status": "error", "error": {"code": code, "message": message}}, status)


def _service_key_presented() -> bool:
    return bool(request.headers.get("Authorization") or request.headers.get("X-Secretary-Api-Key"))


def check_ticket_or_job_key(service_token: Optional[str]) -> Optional[ResponseReturnValue]:
    """Wird von ``check_api_request`` aufgerufen, sobald einer der beiden Header da ist."""
    has_ticket = request.headers.get(TICKET_HEADER) is not None
    has_job_key = request.headers.get(JOB_KEY_HEADER) is not None
    if _service_key_presented() or (has_ticket and has_job_key):
        return _error("TICKET_MIXED_AUTH", "Dienst-Schluessel, Ticket und Abholschluessel nicht zusammen senden.", 400)
    try:
        if has_ticket:
            return _check_ticket(service_token)
        return _check_job_key()
    except TicketError as error:
        _logger.warning("Ticket abgewiesen", code=error.code, path=request.path, status=error.status)
        return _error(error.code, error.message, error.status)


def _forbidden_option_present() -> Optional[str]:
    for name in _FORBIDDEN_OPTIONS:
        value = request.args.get(name) or request.form.get(name)
        if value is None and request.is_json:
            body = request.get_json(silent=True)
            value = body.get(name) if isinstance(body, dict) else None
        if value is not None and str(value).strip() not in ("", "0"):
            return name
    return None


def _check_ticket(service_token: Optional[str]) -> Optional[ResponseReturnValue]:
    ticket = parse_ticket(request.headers.get(TICKET_HEADER, ""), service_token or "")
    settings = ticket_settings()
    check_expiry(ticket, int(time.time()), settings.clock_skew, settings.max_ttl)
    if ticket.pfad not in TICKET_ROUTES:
        raise TicketError("TICKET_ROUTE_NOT_ALLOWED", f"Die Route {ticket.pfad} nimmt keine Tickets an.")
    if request.path != ticket.pfad:
        raise TicketError("TICKET_PATH_MISMATCH", "Das Ticket gilt nicht fuer diesen Pfad.")
    if request.method != "POST":
        raise TicketError("TICKET_METHOD_NOT_ALLOWED", "Tickets gelten nur fuer POST.", 405)
    length = request.content_length
    if length is None:
        raise TicketError("TICKET_LENGTH_REQUIRED", "Anfragen mit Ticket brauchen Content-Length.", 411)
    if length > ticket.max_bytes:
        raise TicketError("TICKET_TOO_LARGE", f"Anfrage ist groesser als max_bytes ({ticket.max_bytes}).", 413)
    option = _forbidden_option_present()
    if option:
        raise TicketError("TICKET_OPTION_NOT_ALLOWED", f"Mit Ticket ist '{option}' nicht erlaubt; Ergebnisse werden abgeholt.", 400)
    expires_at = datetime.datetime.fromtimestamp(ticket.exp + settings.clock_skew, datetime.timezone.utc)
    if not store.claim_nonce(ticket.nonce, expires_at):
        raise TicketError("TICKET_REPLAYED", "Dieses Ticket wurde schon verwendet.")
    scope = TicketScope(
        scope_id=f"req-{uuid.uuid4().hex}",
        lib=ticket.lib,
        auftrag=ticket.auftrag,
        kein_cache=ticket.kein_cache,
        loeschen_nach_abholen=ticket.loeschen_nach_abholen,
    )
    g.ticket_scope = scope
    g.ticket_scope_token = enter_scope(scope)
    _logger.info(
        "Ticket angenommen",
        path=ticket.pfad,
        lib=ticket.lib,
        auftrag=ticket.auftrag,
        kein_cache=ticket.kein_cache,
        loeschen_nach_abholen=ticket.loeschen_nach_abholen,
    )
    return None


def _check_job_key() -> Optional[ResponseReturnValue]:
    matched = pickup.match_job_key_route(request.method, request.path)
    if matched is None:
        raise TicketError("JOB_KEY_ROUTE_NOT_ALLOWED", "Der Abholschluessel gilt nicht fuer diese Route.")
    job_id, kind = matched
    record = store.get_job(job_id)
    if record is None or not pickup.key_matches(record, request.headers.get(JOB_KEY_HEADER, "").strip()):
        raise TicketError("JOB_KEY_INVALID", "Abholschluessel ungueltig oder Job unbekannt.")
    g.ticket_job = (job_id, kind)
    return None


# --- nach der Antwort --------------------------------------------------------

def _with_json(response: Response, change: Callable[[Dict[str, Any]], None]) -> None:
    if response.direct_passthrough or not response.is_json:
        return
    data = response.get_json(silent=True)
    if not isinstance(data, dict):
        return
    change(data)
    response.set_data(json.dumps(data, ensure_ascii=False))


def after_ticket_request(response: Response) -> Response:
    scope: Optional[TicketScope] = getattr(g, "ticket_scope", None)
    if scope is not None:
        created = list(scope.created_jobs)
        if created:
            _with_json(response, lambda data: data.update({"abholschluessel": created[0].abholschluessel}))
        scope_id, loeschen = scope.scope_id, scope.loeschen_nach_abholen

        def _cleanup_request_workspace() -> None:
            # Der Arbeitsordner einer Anfrage enthaelt nur Zwischendateien (Jobs arbeiten in
            # ihrem eigenen Ordner). Nichts darin ist abholbar, also immer weg nach der Antwort.
            removed = pickup.purge_workspace(scope_id)
            if removed:
                _logger.info("Ticket-Arbeitsordner geloescht", scope_id=scope_id, loeschen_nach_abholen=loeschen)

        response.call_on_close(_cleanup_request_workspace)

    ticket_job: Optional[Tuple[str, str]] = getattr(g, "ticket_job", None)
    if ticket_job is not None and request.method == "GET" and response.status_code == 200:
        job_id, kind = ticket_job
        if kind == "status":
            _attach_pickup_info(response, job_id)
            response.call_on_close(lambda: pickup.on_status_delivered(job_id))
        elif kind == "download":
            path = request.path
            response.call_on_close(lambda: pickup.on_part_delivered(job_id, path))
    return response


def _attach_pickup_info(response: Response, job_id: str) -> None:
    record = store.get_job(job_id)
    job = pickup.job_repository().get_job(job_id)
    if record is None or job is None:
        return
    info = pickup.pickup_info(job, record)
    _with_json(response, lambda data: data.update({"abholung": info}))


def teardown_ticket_request(_error: Optional[BaseException]) -> None:
    token = getattr(g, "ticket_scope_token", None)
    if token is not None:
        leave_scope(token)
        g.ticket_scope_token = None


def stream_hook_for_request() -> Optional[pickup.TicketStreamHook]:
    """SSE mit Abholschluessel: Endereignis mit ``abholung`` versehen und als geliefert zaehlen."""
    ticket_job: Optional[Tuple[str, str]] = getattr(g, "ticket_job", None)
    if ticket_job is None or ticket_job[1] != "stream":
        return None
    return pickup.TicketStreamHook(ticket_job[0])
