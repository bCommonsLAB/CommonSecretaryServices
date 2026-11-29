"""
@fileoverview Metrics API Routes - Verbrauch aus request_metrics lesen

@description
Lese-Route fuer die Metriken der Verarbeitung. Der Aufrufer (KnowledgeScout)
schickt an jedem Aufruf Kennungen mit (``X-Library-Id``, ``X-Job-Id``, ...);
sie liegen am Metrik-Eintrag unter ``correlation``. Diese Route gibt den
Verbrauch zu solchen Kennungen zurueck: Summen je Prozessor und Modell, auf
Wunsch die einzelnen Eintraege.

Nur Kennungen und Zahlen, keine Inhalte. Kein Preis wird geschaetzt: ohne
bekannten Preis ist ``cost`` ``null``, nie ``0``.

Endpoints:
- GET /api/metrics/ - Verbrauch nach library_id, job_id, from, to, processor

Geschuetzt wie alle API-Routen (SECRETARY_SERVICE_API_KEY, siehe src/api/auth.py).

@module api.routes.metrics_routes

@exports
- metrics_ns: Namespace - Flask-RESTX namespace fuer die Metriken
"""

from typing import Any, Dict, Optional, Tuple, Union

from flask import request
from flask_restx import Namespace, Resource  # type: ignore

from src.core.mongodb import get_metrics_repository
from src.core.mongodb.metrics_usage import (
    USAGE_PROJECTION,
    UsageFilterError,
    build_usage_query,
    map_usage_entry,
    summarize_usage,
)
from src.utils.error_responses import public_error_message
from src.utils.logger import get_logger

logger = get_logger(process_id="metrics-api")

metrics_ns = Namespace("metrics", description="Verbrauch der Verarbeitung (Tokens, Kosten) lesen")

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
_TRUE = {"1", "true", "yes"}
_FALSE = {"0", "false", "no"}

_Response = Union[Dict[str, Any], Tuple[Dict[str, Any], int]]


def _error(code: str, message: str, status: int) -> Tuple[Dict[str, Any], int]:
    return {"status": "error", "error": {"code": code, "message": message}}, status


def _flag(name: str) -> bool:
    raw: Optional[str] = request.args.get(name)
    if raw is None or raw.strip() == "":
        return False
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise UsageFilterError("INVALID_FLAG", f"Parameter '{name}' muss true oder false sein.")


def _number(name: str, default: int, minimum: int, maximum: Optional[int]) -> int:
    raw: Optional[str] = request.args.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise UsageFilterError("INVALID_NUMBER", f"Parameter '{name}' muss eine ganze Zahl sein.") from exc
    if value < minimum or (maximum is not None and value > maximum):
        grenze = f"{minimum} bis {maximum}" if maximum is not None else f"mindestens {minimum}"
        raise UsageFilterError("INVALID_NUMBER", f"Parameter '{name}' muss im Bereich {grenze} liegen.")
    return value


@metrics_ns.route("", "/")  # type: ignore
class MetricsUsageEndpoint(Resource):
    @metrics_ns.doc(  # type: ignore
        description=(
            "Verbrauch aus request_metrics: Summen je Prozessor und Modell, auf Wunsch die Eintraege. "
            "Mindestens einer der Filter library_id, job_id oder from ist noetig."
        ),
        params={
            "library_id": "Kennung der Library des Aufrufers (correlation.library_id)",
            "job_id": "Job-Kennung des AUFRUFERS (correlation.job_id), nicht die Job-ID des Secretary",
            "from": "ISO-8601, einschliesslich; filtert auf den Zeitpunkt der Speicherung (UTC)",
            "to": "ISO-8601, ausschliesslich",
            "processor": "Prozessor, z. B. pdf, audio, transformer, rag",
            "include_entries": "true: zusaetzlich die einzelnen Eintraege (neueste zuerst)",
            "limit": f"Eintraege je Seite (1-{MAX_LIMIT}, Standard {DEFAULT_LIMIT})",
            "offset": "Uebersprungene Eintraege (Blaettern), Standard 0",
        },
    )
    def get(self) -> _Response:
        """Summen (und auf Wunsch Eintraege) der Metriken zu den genannten Kennungen."""
        try:
            query, applied = build_usage_query(request.args)
            include_entries = _flag("include_entries")
            limit = _number("limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
            offset = _number("offset", 0, 0, None)
        except UsageFilterError as exc:
            # Eigene, feste Meldungen (UsageFilterError) — erwarteter Fehler des Aufrufers.
            return _error(exc.code, public_error_message(exc, expected=True), 400)

        try:
            docs = get_metrics_repository().find_usage(query, USAGE_PROJECTION)
        except Exception as exc:
            # Nicht als „kein Verbrauch" ausgeben: der Aufrufer muss den Unterschied sehen.
            logger.error(f"Metriken nicht lesbar: {exc}")
            return _error("METRICS_UNAVAILABLE", "Die Metriken sind gerade nicht lesbar.", 503)

        data: Dict[str, Any] = {"filter": applied, **summarize_usage(docs)}
        if include_entries:
            # Die Summen brauchen ohnehin alle Dokumente; geblaettert wird darauf.
            page = docs[offset:offset + limit]
            next_offset = offset + limit if offset + limit < len(docs) else None
            data["entries"] = [map_usage_entry(doc) for doc in page]
            data["paging"] = {"offset": offset, "limit": limit, "next_offset": next_offset}
        return {"status": "success", "data": data}
