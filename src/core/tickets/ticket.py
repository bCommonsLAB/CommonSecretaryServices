"""
@fileoverview Ticket - Format, Signatur und Pruefung der Tickets einer Web-Instanz

@description
Eine Web-Instanz von KnowledgeScout haelt den Dienst-Schluessel
(SECRETARY_SERVICE_API_KEY), prueft Rechte und stellt je Auftrag ein kurzlebiges,
unterschriebenes Ticket aus. Ein Geraet schickt damit genau eine Anfrage an genau
eine Route, ohne den Dienst-Schluessel zu kennen.

Format (Header ``X-Secretary-Ticket``)::

    <payload>.<signatur>

- ``payload``  = base64url ohne Padding ueber das UTF-8-JSON des Tickets
- ``signatur`` = base64url ohne Padding ueber HMAC-SHA256(Dienst-Schluessel, ASCII(<payload>))

Dieses Modul kennt weder Flask noch MongoDB. Die Pruefung von Pfad, Groesse und
Nonce-Einmaligkeit macht ``src.api.ticket_auth`` mit den Werten von hier.
Beschreibung fuer die Gegenseite: docs/tickets-web-instanz.md.

@module core.tickets.ticket
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Mapping

TICKET_VERSION = 1

# Pflichtfelder mit erwartetem Typ. Weitere Felder werden abgelehnt.
REQUIRED_FIELDS: Mapping[str, type] = {
    "v": int,
    "lib": str,
    "auftrag": str,
    "pfad": str,
    "max_bytes": int,
    "exp": int,
    "nonce": str,
    "kein_cache": bool,
    "loeschen_nach_abholen": bool,
}

# Obergrenze fuer den Header: schuetzt vor uebergrossen Eingaben vor jeder Rechnung.
MAX_HEADER_LENGTH = 4096
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")


class TicketError(Exception):
    """Ticket abgelehnt. ``code`` ist maschinenlesbar, ``status`` der HTTP-Status."""

    def __init__(self, code: str, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class Ticket:
    """Ein geprueftes Ticket (Signatur gueltig, Felder vollstaendig und typrichtig)."""

    v: int
    lib: str
    auftrag: str
    pfad: str
    max_bytes: int
    exp: int
    nonce: str
    kein_cache: bool
    loeschen_nach_abholen: bool

    def __post_init__(self) -> None:
        if self.v != TICKET_VERSION:
            raise TicketError("TICKET_VERSION_UNKNOWN", f"Ticket-Version {self.v} ist unbekannt; erwartet {TICKET_VERSION}.")
        if not _ID_RE.match(self.lib):
            raise TicketError("TICKET_INVALID", "Feld 'lib' ist leer oder enthaelt unerlaubte Zeichen.")
        if not _ID_RE.match(self.auftrag):
            raise TicketError("TICKET_INVALID", "Feld 'auftrag' ist leer oder enthaelt unerlaubte Zeichen.")
        if not self.pfad.startswith("/api/") or "?" in self.pfad or ".." in self.pfad:
            raise TicketError("TICKET_INVALID", "Feld 'pfad' muss ein Routen-Pfad unter /api/ ohne Abfrageteil sein.")
        if self.max_bytes <= 0:
            raise TicketError("TICKET_INVALID", "Feld 'max_bytes' muss groesser als 0 sein.")
        if self.exp <= 0:
            raise TicketError("TICKET_INVALID", "Feld 'exp' muss eine Unix-Zeit in Sekunden sein.")
        if not _NONCE_RE.match(self.nonce):
            raise TicketError("TICKET_INVALID", "Feld 'nonce' muss 16 bis 128 Zeichen aus [A-Za-z0-9_-] haben.")

    def to_dict(self) -> Dict[str, Any]:
        return {name: getattr(self, name) for name in REQUIRED_FIELDS}


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    if not text or not _B64URL_RE.match(text):
        raise ValueError("kein base64url ohne Padding")
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as error:
        raise ValueError("base64url nicht lesbar") from error


def _signature(payload_b64: str, key: str) -> bytes:
    return hmac.new(key.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()


def sign_ticket(fields: Mapping[str, Any], key: str) -> str:
    """Baut den Header-Wert. Fuer Tests und als Referenz fuer die Web-Instanz."""
    payload_b64 = b64url_encode(json.dumps(dict(fields), separators=(",", ":")).encode("utf-8"))
    return f"{payload_b64}.{b64url_encode(_signature(payload_b64, key))}"


def _check_fields(data: Dict[str, Any]) -> Ticket:
    missing = sorted(name for name in REQUIRED_FIELDS if name not in data)
    if missing:
        raise TicketError("TICKET_INVALID", f"Ticket unvollstaendig, es fehlen: {', '.join(missing)}.")
    unknown: FrozenSet[str] = frozenset(data) - frozenset(REQUIRED_FIELDS)
    if unknown:
        raise TicketError("TICKET_INVALID", f"Ticket enthaelt unbekannte Felder: {', '.join(sorted(unknown))}.")
    for name, expected in REQUIRED_FIELDS.items():
        value = data[name]
        # bool ist in Python eine Unterklasse von int: fuer Zahlenfelder ausdruecklich ausschliessen.
        if expected is int and (isinstance(value, bool) or not isinstance(value, int)):
            raise TicketError("TICKET_INVALID", f"Feld '{name}' muss eine ganze Zahl sein.")
        if expected is not int and not isinstance(value, expected):
            raise TicketError("TICKET_INVALID", f"Feld '{name}' hat den falschen Typ, erwartet {expected.__name__}.")
    return Ticket(**data)


def parse_ticket(header_value: str, key: str) -> Ticket:
    """
    Prueft Form und Signatur und liefert das Ticket.

    Die Signatur wird VOR dem Lesen des JSON geprueft (zeitkonstant), damit
    ungepruefte Daten gar nicht erst ausgewertet werden. Ablauf, Pfad, Groesse und
    Nonce prueft der Aufrufer.
    """
    if not key:
        raise TicketError("SERVICE_TOKEN_NOT_CONFIGURED", "Der Dienst ist nicht konfiguriert: SECRETARY_SERVICE_API_KEY fehlt.", 503)
    value = (header_value or "").strip()
    if not value or len(value) > MAX_HEADER_LENGTH or value.count(".") != 1:
        raise TicketError("TICKET_MALFORMED", "Ticket hat nicht die Form <payload>.<signatur>.")
    payload_b64, signature_b64 = value.split(".", 1)
    try:
        presented = b64url_decode(signature_b64)
        if not _B64URL_RE.match(payload_b64):
            raise ValueError("payload")
    except ValueError as error:
        raise TicketError("TICKET_MALFORMED", "Ticket ist kein base64url ohne Padding.") from error
    if not hmac.compare_digest(presented, _signature(payload_b64, key)):
        raise TicketError("TICKET_SIGNATURE_INVALID", "Ticket-Signatur ist ungueltig.")
    try:
        data_any: Any = json.loads(b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise TicketError("TICKET_MALFORMED", "Ticket-Inhalt ist kein JSON.") from error
    if not isinstance(data_any, dict):
        raise TicketError("TICKET_MALFORMED", "Ticket-Inhalt muss ein JSON-Objekt sein.")
    data: Dict[str, Any] = {str(k): v for k, v in data_any.items()}
    if "v" in data and data["v"] != TICKET_VERSION:
        raise TicketError("TICKET_VERSION_UNKNOWN", f"Ticket-Version {data['v']!r} ist unbekannt; erwartet {TICKET_VERSION}.")
    return _check_fields(data)


def check_expiry(ticket: Ticket, now: int, clock_skew: int, max_ttl: int) -> None:
    """Abgelaufen (mit Uhren-Toleranz) oder zu weit in der Zukunft: ablehnen."""
    if ticket.exp + clock_skew < now:
        raise TicketError("TICKET_EXPIRED", "Ticket ist abgelaufen.")
    if ticket.exp > now + max_ttl + clock_skew:
        raise TicketError("TICKET_TTL_TOO_LONG", f"Ticket gilt laenger als erlaubt ({max_ttl} s).")
