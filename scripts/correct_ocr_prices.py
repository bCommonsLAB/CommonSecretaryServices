#!/usr/bin/env python3
"""
Korrigiert den Preis der Mistral-OCR an bestehenden Metriken (``request_metrics``).

Bis Dezember 2026 rechnete der Dienst mit 1 USD je 1000 Seiten; Mistral
berechnet 4 USD. Neue Läufe tragen den richtigen Preis, die alten Einträge
stellt dieses Skript um.

Aufruf im Container des Dienstes (Projektwurzel):
    python scripts/correct_ocr_prices.py            # Vorschau, schreibt nichts
    python scripts/correct_ocr_prices.py --write    # korrigiert

Die URI kommt aus ``MONGODB_URI`` oder ``--uri``; fehlt der Datenbankname
darin, hilft ``--db``.

Idempotent: Geändert wird nur eine Zeile, deren Betrag genau dem alten Satz
entspricht. Einträge aus der Zeit vor den Aufruf-Zeilen nennen keine Seiten;
sie ergeben sich aus dem alten Betrag und werden mitgespeichert, damit ein
zweiter Lauf den Eintrag erkennt. Was zu keinem der beiden Sätze passt, bleibt
unverändert und wird gemeldet.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, cast

# Direkt aus der Datei geladen: ``import src`` zöge den ganzen Dienst samt Konfiguration nach.
_PRICE_FILE = Path(__file__).resolve().parent.parent / "src" / "core" / "llm" / "ocr_cost.py"
_SPEC = importlib.util.spec_from_file_location("ocr_cost", _PRICE_FILE)
if _SPEC is None or _SPEC.loader is None:
    raise RuntimeError(f"Preisdatei nicht ladbar: {_PRICE_FILE}")
_PRICES: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_PRICES)

MISTRAL_OCR_OLD_USD_PER_1000_PAGES: float = _PRICES.MISTRAL_OCR_OLD_USD_PER_1000_PAGES
MISTRAL_OCR_USD_PER_1000_PAGES: float = _PRICES.MISTRAL_OCR_USD_PER_1000_PAGES


def estimate_mistral_ocr_cost(pages: int) -> float:
    """USD für die Seiten, nach dem Satz des Dienstes."""
    return float(_PRICES.estimate_mistral_ocr_cost(pages))


OCR_PURPOSE = "mistral_ocr"
TOLERANCE = 1e-6

UNCHANGED = "unchanged"
CORRECTED = "corrected"
DEVIATING = "deviating"


class Correction(NamedTuple):
    """Ergebnis für einen Eintrag. ``resources`` nur bei ``corrected``."""

    state: str
    pages: int
    before: float
    after: float
    resources: Optional[Dict[str, Any]]


def _old_cost(pages: int) -> float:
    return pages * MISTRAL_OCR_OLD_USD_PER_1000_PAGES / 1000.0


def _near(a: float, b: float) -> bool:
    return abs(a - b) <= TOLERANCE


def _from_placeholder(resources: Dict[str, Any], total: float) -> Correction:
    """Eintrag ohne Aufruf-Zeilen: ein OCR-Lauf, dessen Seiten nur im Betrag stecken."""
    models = [str(m) for m in cast(List[Any], resources.get("models_used") or []) if m]
    if total <= 0.0:
        return Correction(UNCHANGED, 0, total, total, None)
    pages = round(total * 1000.0 / MISTRAL_OCR_OLD_USD_PER_1000_PAGES)
    if len(models) != 1 or pages <= 0 or not _near(total, _old_cost(pages)):
        return Correction(DEVIATING, 0, total, total, None)
    cost = estimate_mistral_ocr_cost(pages)
    row: Dict[str, Any] = {
        "purpose": OCR_PURPOSE, "model": models[0], "unit": "pages", "tokens": 0,
        "prompt_tokens": None, "completion_tokens": None, "cost": cost, "pages": pages,
    }
    # total_tokens war der Platzhalter „1 Token"; OCR hat keine Tokens.
    return Correction(CORRECTED, pages, total, cost,
                      {**resources, "total_cost": cost, "total_tokens": 0, "requests": [row]})


def correct_resources(resources: Dict[str, Any]) -> Correction:
    """Rechnet die OCR-Zeilen eines Eintrags auf den richtigen Satz um (rein, ohne Datenbank)."""
    total = float(resources.get("total_cost") or 0.0)
    raw = resources.get("requests")
    if not isinstance(raw, list):
        return _from_placeholder(resources, total)

    rows: List[Any] = []
    pages_corrected = 0
    delta = 0.0
    deviating = False
    for entry in raw:
        rows.append(entry)
        if not isinstance(entry, dict):
            continue
        row = cast(Dict[str, Any], entry)
        cost = float(row.get("cost") or 0.0)
        pages = int(row.get("pages") or 0)
        if row.get("purpose") != OCR_PURPOSE or cost <= 0.0:
            continue
        target = estimate_mistral_ocr_cost(pages)
        if pages > 0 and _near(cost, target):
            continue
        if pages <= 0 or not _near(cost, _old_cost(pages)):
            deviating = True
            continue
        rows[-1] = {**row, "cost": target}
        pages_corrected += pages
        delta += target - cost

    if deviating:
        # Kein halber Eintrag: Er bleibt ganz, wie er ist, und wird gemeldet.
        return Correction(DEVIATING, 0, total, total, None)
    if pages_corrected == 0:
        return Correction(UNCHANGED, 0, total, total, None)
    after = round(total + delta, 6)
    return Correction(CORRECTED, pages_corrected, total, after,
                      {**resources, "total_cost": after, "requests": rows})


# Neue Einträge an der Aufruf-Zeile, ältere am Modellnamen.
OCR_QUERY: Dict[str, Any] = {
    "$or": [
        {"measurements.resources.requests.purpose": OCR_PURPOSE},
        {
            "measurements.resources.requests": {"$exists": False},
            "measurements.resources.models_used": {"$regex": "mistral-ocr"},
        },
    ]
}


def run(collection: Any, write: bool) -> int:
    """Geht alle OCR-Einträge durch. Rückgabe: Exit-Code (1, wenn etwas gemeldet wurde)."""
    counts: Dict[str, int] = {UNCHANGED: 0, CORRECTED: 0, DEVIATING: 0}
    pages, before, after = 0, 0.0, 0.0
    for doc in list(collection.find(OCR_QUERY, {"process_id": 1, "measurements.resources": 1})):
        resources = cast(Dict[str, Any], (doc.get("measurements") or {}).get("resources") or {})
        result = correct_resources(resources)
        counts[result.state] += 1
        if result.state == DEVIATING:
            print(f"  abweichend, unverändert: {doc.get('process_id')} ({result.before:.6f} USD)")
        if result.resources is None:
            continue
        pages += result.pages
        before += result.before
        after += result.after
        if write:
            collection.update_one({"_id": doc["_id"]}, {"$set": {"measurements.resources": result.resources}})
    print("Geschrieben." if write else "Vorschau: nichts geschrieben (--write korrigiert).")
    print(f"Satz: {MISTRAL_OCR_OLD_USD_PER_1000_PAGES} -> {MISTRAL_OCR_USD_PER_1000_PAGES} USD je 1000 Seiten")
    print(f"Korrigiert: {counts[CORRECTED]} Einträge, {pages} Seiten, {before:.3f} -> {after:.3f} USD")
    print(f"Schon richtig oder ohne Preis: {counts[UNCHANGED]}; abweichend: {counts[DEVIATING]}")
    return 1 if counts[DEVIATING] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="OCR-Preis an alten Metriken korrigieren")
    parser.add_argument("--write", action="store_true", help="schreiben (Vorgabe: nur Vorschau)")
    parser.add_argument("--uri", default=os.environ.get("MONGODB_URI", ""))
    parser.add_argument("--db", default="")
    args = parser.parse_args()
    if not args.uri:
        print("MONGODB_URI fehlt (oder --uri angeben).", file=sys.stderr)
        return 2

    from pymongo import MongoClient

    client: Any = MongoClient(args.uri, serverSelectionTimeoutMS=10000)
    database = client[args.db] if args.db else client.get_default_database()
    return run(database.request_metrics, bool(args.write))


if __name__ == "__main__":
    sys.exit(main())
