"""
@fileoverview Log-Schutz fuer Ticket-Anfragen (Welle T1b)

@description
Bei einer Anfrage mit Ticket stehen im Anwendungslog keine Inhalte von Formularfeldern,
Dateinamen oder Adressen, nur die Namen der Felder. Ohne Ticket bleibt das Log wie bisher.

Die Routen, die Tickets annehmen, rufen ``fuer_log`` bzw. ``formular_fuer_log`` auf, wo sie
bisher Werte aus der Anfrage protokolliert haben.

@module core.tickets.log_schutz
"""
from __future__ import annotations

from typing import Any, Iterable, List, Mapping, Union

from src.core.tickets.scope import active_scope

VERBORGEN = "<ticket: verborgen>"


def fuer_log(value: Any) -> Any:
    """Der Wert selbst, im Ticket-Bereich nur ein Platzhalter."""
    return VERBORGEN if active_scope() is not None else value


def formular_fuer_log(form: Union[Mapping[str, Any], Iterable[str]]) -> Any:
    """Formular wie bisher, im Ticket-Bereich nur die sortierten Feldnamen."""
    if active_scope() is None:
        return form
    names: List[str] = sorted({str(name) for name in (form.keys() if isinstance(form, Mapping) else form)})
    return {"felder": names}
