"""
@fileoverview Ticket-Bereich - was fuer die Dauer eines Ticket-Auftrags gilt

@description
Ein Ticket-Auftrag laeuft in einem "Bereich" (ContextVar). Solange er aktiv ist:

- ``cache_forbidden()`` ist True, wenn das Ticket ``kein_cache`` verlangt.
  ``CacheableProcessor.is_cache_enabled()`` und der Uebersetzungsdienst fragen das ab;
  damit lesen und schreiben ALLE Prozessoren keinen Cache-Eintrag, auch verschachtelte.
- ``workspace_root()`` liefert einen eigenen Arbeitsordner unter ``<cache>/tickets/<id>``.
  ``BaseProcessor.get_cache_dir`` legt Temp- und Cache-Ordner der Prozessoren dort an,
  damit nichts mit anderen Auftraegen geteilt wird und alles gesammelt geloescht werden kann.

Wo der Bereich gesetzt wird:
- im Request: ``src.api.ticket_auth`` (before_request bis teardown_request)
- im Worker: ``SecretaryWorkerManager._process_job`` fuer Jobs, die ein Ticket angelegt hat

``asyncio.run`` und ``asyncio.to_thread`` uebernehmen den Bereich. Ein von Hand gestarteter
``threading.Thread`` uebernimmt ihn NICHT; in den Prozessoren, die Tickets annehmen, gibt es
keinen solchen (Stand der Pruefung siehe docs/tickets-web-instanz.md).

@module core.tickets.scope
"""
from __future__ import annotations

import contextlib
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional

_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")


def cache_base_dir() -> Path:
    """Basisordner des Dienstes fuer Cache, Temp und Uploads (config: cache.base_dir)."""
    from src.core.config import Config

    return Path(str(Config().get("cache", {}).get("base_dir", "./cache")))


@dataclass
class TicketScope:
    """Gilt fuer eine Ticket-Anfrage (scope_id = Request-Id) oder einen Ticket-Job (scope_id = Job-Id)."""

    scope_id: str
    lib: str
    auftrag: str
    kein_cache: bool
    loeschen_nach_abholen: bool
    # Im Request angelegte Jobs. Wird ueber Kontext-Kopien hinweg geteilt (gleiches Objekt).
    created_jobs: List["CreatedJob"] = field(default_factory=lambda: [])

    def __post_init__(self) -> None:
        if not _SCOPE_ID_RE.match(self.scope_id):
            raise ValueError(f"Ungueltige Bereichs-Id: {self.scope_id!r}")

    def workspace(self) -> Path:
        return cache_base_dir() / "tickets" / self.scope_id


@dataclass(frozen=True)
class CreatedJob:
    job_id: str
    abholschluessel: str


_current: ContextVar[Optional[TicketScope]] = ContextVar("secretary_ticket_scope", default=None)


def active_scope() -> Optional[TicketScope]:
    return _current.get()


def cache_forbidden() -> bool:
    scope = _current.get()
    return bool(scope and scope.kein_cache)


def workspace_root() -> Optional[Path]:
    scope = _current.get()
    return scope.workspace() if scope else None


def enter_scope(scope: TicketScope) -> "Token[Optional[TicketScope]]":
    return _current.set(scope)


def leave_scope(token: "Token[Optional[TicketScope]]") -> None:
    _current.reset(token)


@contextlib.contextmanager
def ticket_scope(scope: Optional[TicketScope]) -> Iterator[Optional[TicketScope]]:
    """Setzt den Bereich fuer einen Block; ``None`` laesst alles unveraendert."""
    if scope is None:
        yield None
        return
    token = enter_scope(scope)
    try:
        yield scope
    finally:
        leave_scope(token)
