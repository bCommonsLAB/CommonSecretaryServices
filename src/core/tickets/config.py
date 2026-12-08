"""
@fileoverview Ticket-Einstellungen aus der Umgebung

@description
Alle Werte in Sekunden. Ungueltige Werte brechen laut ab (kein stiller Rueckfall):
``ticket_config_problems()`` meldet sie beim Serverstart, ``ticket_settings()``
wirft zur Laufzeit.

- TICKET_CLOCK_SKEW_SECONDS  Uhren-Toleranz fuer ``exp`` (Vorgabe 30)
- TICKET_MAX_TTL_SECONDS     wie weit ``exp`` hoechstens in der Zukunft liegen darf (Vorgabe 900)
- TICKET_ABHOL_FRIST_SECONDS nie abgeholte Ticket-Jobs werden so lange nach ihrem Ende geloescht (Vorgabe 3600)
- TICKET_SWEEP_INTERVAL_SECONDS wie oft der Worker nach abgelaufenen Ticket-Jobs sucht (Vorgabe 60)
- TICKET_MAX_LAUFZEIT_SECONDS so lange darf ein Ticket-Job ab dem Anlegen hoechstens laufen; danach
  gilt er als gescheitert (TICKET_JOB_TIMEOUT) und sein Arbeitsordner wird geloescht (Vorgabe 14400)

@module core.tickets.config
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, List, Tuple

_DEFAULTS: Dict[str, Tuple[int, int, int]] = {
    # Name: (Vorgabe, Minimum, Maximum)
    "TICKET_CLOCK_SKEW_SECONDS": (30, 0, 600),
    "TICKET_MAX_TTL_SECONDS": (900, 10, 86400),
    "TICKET_ABHOL_FRIST_SECONDS": (3600, 60, 30 * 86400),
    "TICKET_SWEEP_INTERVAL_SECONDS": (60, 5, 3600),
    "TICKET_MAX_LAUFZEIT_SECONDS": (4 * 3600, 60, 7 * 86400),
}


@dataclass(frozen=True)
class TicketSettings:
    clock_skew: int
    max_ttl: int
    abhol_frist: int
    sweep_interval: int
    max_laufzeit: int


def _read(name: str) -> int:
    default, minimum, maximum = _DEFAULTS[name]
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as error:
        raise ValueError(f"{name} muss eine ganze Zahl (Sekunden) sein, ist aber {raw.strip()!r}.") from error
    if value < minimum or value > maximum:
        raise ValueError(f"{name}={value} liegt ausserhalb von {minimum}..{maximum} Sekunden.")
    return value


def ticket_settings() -> TicketSettings:
    return TicketSettings(
        clock_skew=_read("TICKET_CLOCK_SKEW_SECONDS"),
        max_ttl=_read("TICKET_MAX_TTL_SECONDS"),
        abhol_frist=_read("TICKET_ABHOL_FRIST_SECONDS"),
        sweep_interval=_read("TICKET_SWEEP_INTERVAL_SECONDS"),
        max_laufzeit=_read("TICKET_MAX_LAUFZEIT_SECONDS"),
    )


def ticket_config_problems() -> List[str]:
    problems: List[str] = []
    for name in _DEFAULTS:
        try:
            _read(name)
        except ValueError as error:
            problems.append(str(error))
    return problems
