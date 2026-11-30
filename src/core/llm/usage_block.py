"""
@fileoverview Usage Block - einheitlicher Block ``usage`` fuer Antworten und Rueckrufe

@description
Eine Quelle fuer den Verbrauch, den der Dienst nach aussen meldet: der
PerformanceTracker der laufenden Anfrage bzw. des laufenden Jobs. Aus ihm
entsteht auch der Metrik-Eintrag (``request_metrics``) und damit die
Kostenanzeige im Dashboard — Block, Metrik und Dashboard koennen deshalb
nicht auseinanderlaufen.

Regeln:

- **Nichts wird geschaetzt.** ``cost: null`` heisst „kein Preis bekannt".
- **Untergrenze statt Mischung.** Hat nur ein Teil der Aufrufe einen Preis,
  ist ``cost`` die Summe der bekannten Betraege und ``cost_incomplete`` true.
- **Nur Zahlen und Kennungen**, keine Inhalte.

@module core.llm.usage_block

@exports
- build_usage(): Dict - Block aus Aufruf-Zeilen
- usage_from_tracker(): Dict - Block aus einem PerformanceTracker
- current_usage(): Optional[Dict] - Block der laufenden Anfrage / des laufenden Jobs
- usage_rows(): List[Dict] - Aufruf-Zeilen in der nach aussen gegebenen Form
"""

from typing import Any, Dict, List, Optional, cast

COST_CURRENCY = "USD"

# Felder einer Aufruf-Zeile, die nach aussen gehen. Alles andere bleibt innen.
_ROW_TEXT_FIELDS = ("purpose", "model", "unit")
_ROW_INT_FIELDS = ("tokens", "prompt_tokens", "completion_tokens", "pages")


def usage_rows(raw: Any) -> List[Dict[str, Any]]:
    """
    Bringt gespeicherte Aufruf-Zeilen in die nach aussen gegebene Form.

    Unbekannte Felder werden verworfen; ein Feld ohne Zahl bleibt None.
    """
    rows: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return rows
    for entry in cast(List[Any], raw):
        if not isinstance(entry, dict):
            continue
        source = cast(Dict[str, Any], entry)
        row: Dict[str, Any] = {name: str(source.get(name) or "") for name in _ROW_TEXT_FIELDS}
        for name in _ROW_INT_FIELDS:
            value = source.get(name)
            if name in ("tokens",):
                row[name] = int(value or 0)
            elif name == "pages":
                if value is not None:
                    row[name] = int(value)
            else:
                row[name] = int(value) if isinstance(value, int) and not isinstance(value, bool) else None
        if source.get("seconds") is not None:
            row["seconds"] = float(source["seconds"])
        cost = source.get("cost")
        row["cost"] = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0 else None
        if source.get("failed") is True:
            row["failed"] = True
        rows.append(row)
    return rows


def _sum_or_none(rows: List[Dict[str, Any]], name: str) -> Optional[int]:
    """Summe eines Token-Felds; None, sobald ein Token-Aufruf es nicht meldet."""
    token_rows = [row for row in rows if row["unit"] == "tokens"]
    if not token_rows or any(row.get(name) is None for row in token_rows):
        return None
    return sum(int(row[name]) for row in token_rows)


def build_usage(
    raw_rows: Any,
    from_cache: Optional[bool] = None,
    no_model: bool = False,
    models_used: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Baut den Block ``usage`` aus den Aufruf-Zeilen eines Laufs.

    Args:
        raw_rows: Zeilen aus ``resources.requests`` des Trackers.
        from_cache: True, wenn das Ergebnis aus dem Speicher kam.
        no_model: True, wenn der Weg ausdruecklich ohne Modell arbeitet.
        models_used: Modelle laut Tracker; ein gemeldetes Modell ohne Zeile
            heisst „Modell lief, Verbrauch nicht erfasst" (unknown).

    Returns:
        Block mit Summen, Kostenstatus und den einzelnen Aufrufen.
    """
    # Lazy: metrics_repository zieht pymongo; der Block soll ohne DB baubar bleiben.
    from src.core.mongodb.metrics_repository import (
        COST_CACHE, COST_FREE, COST_KNOWN, COST_PARTIAL, COST_UNKNOWN,
    )

    rows = usage_rows(raw_rows)
    priced = [row for row in rows if row["cost"] is not None]
    amount = round(sum(float(row["cost"]) for row in priced), 6)
    has_models = bool(models_used)

    if rows:
        if len(priced) == len(rows):
            status = COST_KNOWN
        elif priced:
            status = COST_PARTIAL
        else:
            status = COST_UNKNOWN
    elif from_cache is True and not has_models:
        status = COST_CACHE
    elif no_model and not has_models:
        status = COST_FREE
    else:
        status = COST_UNKNOWN

    cost: Optional[float]
    if status == COST_UNKNOWN:
        cost = None
    elif status in (COST_CACHE, COST_FREE):
        cost = 0.0
    else:
        cost = amount

    return {
        "total_tokens": sum(int(row["tokens"]) for row in rows),
        "prompt_tokens": _sum_or_none(rows, "prompt_tokens"),
        "completion_tokens": _sum_or_none(rows, "completion_tokens"),
        "cost": cost,
        "cost_currency": COST_CURRENCY,
        # known | partial | unknown | cache | free — dieselben Werte wie GET /api/metrics.
        "cost_status": status,
        # true = cost ist eine Untergrenze: ein Teil der Aufrufe hat keinen Preis.
        "cost_incomplete": status == COST_PARTIAL,
        "from_cache": from_cache is True,
        "requests": rows,
    }


def usage_from_tracker(tracker: Any) -> Dict[str, Any]:
    """Block ``usage`` aus dem Stand eines PerformanceTrackers."""
    resources = cast(Dict[str, Any], tracker.measurements.get("resources") or {})
    usage = build_usage(
        resources.get("requests"),
        from_cache=getattr(tracker, "from_cache", None),
        no_model=bool(getattr(tracker, "no_model", False)),
        models_used=[str(m) for m in cast(List[Any], resources.get("models_used") or []) if m],
    )
    # Kennung des Laufs: dieselbe wie ``process_id`` am Metrik-Eintrag. Der
    # Aufrufer erkennt daran einen doppelt zugestellten Rueckruf und findet den
    # Eintrag in GET /api/metrics wieder.
    usage["process_id"] = str(getattr(tracker, "process_id", "") or "")
    return usage


def current_usage() -> Optional[Dict[str, Any]]:
    """
    Block ``usage`` der laufenden Anfrage bzw. des laufenden Jobs.

    None ausserhalb einer Messung (kein Tracker am Thread, z. B. in Tests):
    Dann gibt es keinen Verbrauch zu melden, und der Aufrufer laesst den
    Block weg, statt einen leeren zu erfinden.
    """
    from src.utils.performance_tracker import get_performance_tracker

    tracker = get_performance_tracker()
    if tracker is None:
        return None
    return usage_from_tracker(tracker)


def with_usage(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Haengt den Block ``usage`` an einen Rueckruf (Abschluss oder Fehler).

    Auch ein gescheiterter Job meldet so, was bis dahin angefallen ist. Ohne
    laufende Messung bleibt der Rueckruf unveraendert.
    """
    usage = current_usage()
    if usage is not None:
        payload["usage"] = usage
    return payload
