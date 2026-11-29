"""
@fileoverview Request Metrics Usage - Verbrauch aus request_metrics lesen und summieren

@description
Reine Funktionen (ohne DB-Zugriff) fuer die Lese-Route ``GET /api/metrics``:
Filter aus Query-Parametern bauen, Metrik-Dokumente zu Summen je Prozessor
und Modell verdichten und einzelne Eintraege nach aussen abbilden.

Zwei Regeln gelten durchgehend:

- **Nur Kennungen und Zahlen.** Kein Dateiname, kein Text, keine Fehlermeldung,
  keine IP verlaesst diese Schicht.
- **Kein Preis wird geschaetzt.** ``0.0`` heisst in den Metriken oft „Preis
  unbekannt". Deshalb traegt jede Summe ihren Kostenstatus; ist kein Preis
  bekannt, ist der Betrag ``None`` und nicht ``0``.

@module core.mongodb.metrics_usage

@exports
- UsageFilterError: Exception - ungueltiger Filter (HTTP 400)
- build_usage_query(): Dict - Mongo-Filter aus den Parametern der Route
- summarize_usage(): Dict - Summen gesamt und je Prozessor + Modell
- map_usage_entry(): Dict - ein Eintrag in der nach aussen gegebenen Form
- USAGE_PROJECTION: Dict - Felder, die aus MongoDB geladen werden
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple, cast

from src.utils.correlation import is_valid_correlation_id, sanitize_correlation

from src.core.llm.usage_block import usage_rows

from .metrics_repository import (
    COST_CACHE,
    COST_FREE,
    COST_KNOWN,
    COST_PARTIAL,
    COST_UNKNOWN,
    cost_status,
)

COST_CURRENCY = "USD"

# Nur diese Felder werden geladen — Inhalte (operations, error, client_ip, ...)
# kommen gar nicht erst aus der Datenbank.
USAGE_PROJECTION: Dict[str, int] = {
    "_id": 0,
    "created_at": 1,
    "process_id": 1,
    "processor": 1,
    "status": 1,
    "async_processing": 1,
    "from_cache": 1,
    "no_model": 1,
    "total_duration": 1,
    "endpoint": 1,
    "correlation": 1,
    "measurements.resources": 1,
}


class UsageFilterError(ValueError):
    """Ein Parameter der Lese-Route ist ungueltig. ``code`` ist maschinenlesbar."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _parse_moment(name: str, value: str) -> datetime:
    """ISO-8601-Zeitpunkt; ohne Zeitzone gilt UTC. Wirft UsageFilterError."""
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise UsageFilterError(
            "INVALID_TIME",
            f"Parameter '{name}' ist kein ISO-8601-Zeitpunkt (z. B. 2026-11-01 oder 2026-11-01T00:00:00Z).",
        ) from exc
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _require_id(name: str, value: str) -> str:
    cleaned = value.strip()
    if not is_valid_correlation_id(cleaned):
        raise UsageFilterError(
            "INVALID_ID",
            f"Parameter '{name}' ist keine gueltige Kennung (1-128 Zeichen aus A-Z a-z 0-9 . _ : -).",
        )
    return cleaned


def build_usage_query(params: Mapping[str, Optional[str]]) -> Tuple[Dict[str, Any], Dict[str, Optional[str]]]:
    """
    Baut den Mongo-Filter aus ``library_id``, ``job_id``, ``from``, ``to``, ``processor``.

    ``from`` ist einschliesslich, ``to`` ausschliesslich; beide filtern auf den
    Zeitpunkt der Speicherung (``created_at``, UTC). Mindestens einer der
    Filter ``library_id``, ``job_id`` oder ``from`` ist Pflicht, damit niemand
    versehentlich den ganzen Bestand liest.

    Returns:
        (Mongo-Filter, angewandter Filter in der Form der Antwort).

    Raises:
        UsageFilterError: bei ungueltigem oder fehlendem Filter.
    """
    def given(name: str) -> Optional[str]:
        raw = params.get(name)
        return raw if raw is not None and raw.strip() else None

    query: Dict[str, Any] = {}
    applied: Dict[str, Optional[str]] = {
        "library_id": None, "job_id": None, "from": None, "to": None, "processor": None,
    }

    library_id = given("library_id")
    if library_id is not None:
        applied["library_id"] = _require_id("library_id", library_id)
        query["correlation.library_id"] = applied["library_id"]

    job_id = given("job_id")
    if job_id is not None:
        applied["job_id"] = _require_id("job_id", job_id)
        query["correlation.job_id"] = applied["job_id"]

    processor = given("processor")
    if processor is not None:
        applied["processor"] = _require_id("processor", processor)
        query["processor"] = applied["processor"]

    start_raw, end_raw = given("from"), given("to")
    created: Dict[str, datetime] = {}
    if start_raw is not None:
        created["$gte"] = _parse_moment("from", start_raw)
        applied["from"] = created["$gte"].isoformat()
    if end_raw is not None:
        created["$lt"] = _parse_moment("to", end_raw)
        applied["to"] = created["$lt"].isoformat()
    if "$gte" in created and "$lt" in created and created["$gte"] >= created["$lt"]:
        raise UsageFilterError("INVALID_RANGE", "'from' muss vor 'to' liegen.")
    if created:
        query["created_at"] = created

    if applied["library_id"] is None and applied["job_id"] is None and applied["from"] is None:
        raise UsageFilterError(
            "FILTER_REQUIRED",
            "Mindestens einer der Parameter 'library_id', 'job_id' oder 'from' ist noetig.",
        )
    return query, applied


def _resources(doc: Mapping[str, Any]) -> Dict[str, Any]:
    measurements = cast(Dict[str, Any], doc.get("measurements") or {})
    return cast(Dict[str, Any], measurements.get("resources") or {})


def _models(resources: Mapping[str, Any]) -> List[str]:
    raw = cast(List[Any], resources.get("models_used") or [])
    return sorted({str(m) for m in raw if m})


def _count_or_none(resources: Mapping[str, Any], key: str) -> Optional[int]:
    return int(resources.get(key) or 0) if key in resources else None


def _iso_utc(value: Any) -> Optional[str]:
    """created_at als ISO-Zeit in UTC; pymongo liefert naive UTC-Zeiten."""
    if not isinstance(value, datetime):
        return None
    moment = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return moment.isoformat()


def _empty_sum() -> Dict[str, Any]:
    return {
        "requests": 0,
        "total_tokens": 0,
        "amount": 0.0,
        "counts": {COST_KNOWN: 0, COST_PARTIAL: 0, COST_UNKNOWN: 0, COST_CACHE: 0, COST_FREE: 0},
    }


def _add(total: Dict[str, Any], doc: Mapping[str, Any]) -> None:
    resources = _resources(doc)
    total["requests"] += 1
    total["total_tokens"] += int(resources.get("total_tokens", 0) or 0)
    status = cost_status(dict(doc))
    # Ein Betrag an einem Eintrag ohne bekannten Preis ist keiner (alte Eintraege
    # trugen dort eine Schaetzung): er darf in keine Untergrenze einfliessen.
    if status in (COST_KNOWN, COST_PARTIAL):
        total["amount"] += float(resources.get("total_cost", 0.0) or 0.0)
    total["counts"][status] += 1


def _sum_status(counts: Mapping[str, int]) -> str:
    """
    Kostenstatus einer Summe:
      known   - jeder Eintrag hat einen feststehenden Betrag (Cache-Treffer und
                kostenlose Wege zaehlen als $0), mindestens einer davon mit Preis
      free    - nur kostenlose Wege (und Cache-Treffer), kein Modell lief
      cache   - nur Cache-Treffer
      unknown - kein Eintrag hat einen Preis
      partial - gemischt: der Betrag ist eine Untergrenze
    """
    known, partial = counts[COST_KNOWN], counts[COST_PARTIAL]
    unknown, cache, free = counts[COST_UNKNOWN], counts[COST_CACHE], counts[COST_FREE]
    if partial == 0 and unknown == 0:
        if known > 0:
            return COST_KNOWN
        return COST_FREE if free > 0 else COST_CACHE
    if known == 0 and partial == 0:
        # Kein Eintrag mit Preis; $0-Eintraege allein ergeben keine Untergrenze.
        return COST_UNKNOWN
    return COST_PARTIAL


def _finish(total: Dict[str, Any]) -> Dict[str, Any]:
    status = _sum_status(total["counts"]) if total["requests"] else None
    # Ohne bekannten Preis gibt es keinen Betrag — None, nicht 0.
    cost: Optional[float] = None if status in (None, COST_UNKNOWN) else round(total["amount"], 6)
    return {
        "requests": total["requests"],
        "total_tokens": total["total_tokens"],
        "cost": cost,
        "cost_currency": COST_CURRENCY,
        "cost_status": status,
        "cost_status_counts": dict(total["counts"]),
    }


def summarize_usage(docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Verdichtet Metrik-Dokumente zu Summen gesamt und je Prozessor + Modell.

    Ein Eintrag ist ein Aufruf bzw. ein Job-Lauf und kann mehrere Modelle
    genutzt haben; seine Tokens und Kosten sind dann nicht je Modell
    getrennt gespeichert. Solche Eintraege bilden eine eigene Gruppe mit
    allen beteiligten Modellen — aufgeteilt wird nichts.

    Returns:
        ``{"totals": {...}, "groups": [...]}``; Gruppen sortiert nach
        Prozessor und Modellen.
    """
    totals = _empty_sum()
    groups: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
    for doc in docs:
        _add(totals, doc)
        key = (str(doc.get("processor") or "unknown"), tuple(_models(_resources(doc))))
        _add(groups.setdefault(key, _empty_sum()), doc)

    group_list: List[Dict[str, Any]] = []
    for (processor, models), total in sorted(groups.items()):
        group_list.append({"processor": processor, "models": list(models), **_finish(total)})
    return {"totals": _finish(totals), "groups": group_list}


def map_usage_entry(doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Ein Metrik-Dokument in der nach aussen gegebenen Form: Kennungen und Zahlen."""
    resources = _resources(doc)
    status = cost_status(dict(doc))
    amount = float(resources.get("total_cost", 0.0) or 0.0)
    return {
        "timestamp": _iso_utc(doc.get("created_at")),
        "process_id": str(doc.get("process_id") or ""),
        "processor": str(doc.get("processor") or "unknown"),
        "endpoint": doc.get("endpoint") if isinstance(doc.get("endpoint"), str) else None,
        "status": str(doc.get("status") or "unknown"),
        "async_processing": doc.get("async_processing") is True,
        "from_cache": doc.get("from_cache") if isinstance(doc.get("from_cache"), bool) else None,
        "duration_seconds": round(float(doc.get("total_duration", 0) or 0), 3),
        "models": _models(resources),
        "total_tokens": int(resources.get("total_tokens", 0) or 0),
        "cost": None if status == COST_UNKNOWN else round(amount, 6),
        "cost_currency": COST_CURRENCY,
        "cost_status": status,
        # Alte Eintraege zaehlen Aufrufe mit/ohne Preis nicht: None statt 0.
        "priced_requests": _count_or_none(resources, "priced_requests"),
        "unpriced_requests": _count_or_none(resources, "unpriced_requests"),
        # Je Modell-Aufruf Zweck, Modell, Menge, Einheit, Kosten; None bei alten
        # Eintraegen, die das nicht gespeichert haben.
        "requests": usage_rows(resources.get("requests")) if "requests" in resources else None,
        "correlation": sanitize_correlation(doc.get("correlation")),
    }
