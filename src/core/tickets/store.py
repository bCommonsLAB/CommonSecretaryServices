"""
@fileoverview Ticket-Speicher in MongoDB - Nonces und Ticket-Jobs

@description
Beide Sammlungen gelten ueber alle Worker und Prozesse, die dieselbe Datenbank nutzen.

- ``ticket_nonces``: je verbrauchter Nonce ein Dokument ``{_id: nonce, expires_at}``.
  ``_id`` macht die Nonce eindeutig (zweites Einfuegen scheitert atomar); ein TTL-Index
  raeumt Eintraege nach ``exp`` + Uhren-Toleranz weg.
- ``ticket_jobs``: je Job, den ein Ticket angelegt hat, ``{_id: job_id, key_hash, lib,
  auftrag, kein_cache, loeschen_nach_abholen, created_at, status_geliefert,
  teile_offen, teile_geliefert}``. Der Abholschluessel steht nur als SHA-256-Pruefwert darin.

@module core.tickets.store
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from pymongo import ASCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

NONCE_COLLECTION = "ticket_nonces"
JOB_COLLECTION = "ticket_jobs"

_indexes_ready: set[int] = set()


def _database() -> Database[Any]:
    from src.core.mongodb.connection import get_mongodb_database

    return get_mongodb_database()


def _ensure_indexes(db: Any) -> None:
    marker = id(db)
    if marker in _indexes_ready:
        return
    db[NONCE_COLLECTION].create_index([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_expires_at")
    db[JOB_COLLECTION].create_index([("loeschen_nach_abholen", ASCENDING)], name="loeschen_nach_abholen_1")
    _indexes_ready.add(marker)


def claim_nonce(nonce: str, expires_at: datetime.datetime) -> bool:
    """True, wenn die Nonce neu war und jetzt verbraucht ist; False bei Wiederholung."""
    db = _database()
    _ensure_indexes(db)
    try:
        db[NONCE_COLLECTION].insert_one({"_id": nonce, "expires_at": expires_at})
    except DuplicateKeyError:
        return False
    return True


@dataclass
class TicketJobRecord:
    job_id: str
    key_hash: str
    lib: str
    auftrag: str
    kein_cache: bool
    loeschen_nach_abholen: bool
    created_at: datetime.datetime
    status_geliefert: bool = False
    teile_offen: List[str] = field(default_factory=lambda: [])
    teile_geliefert: List[str] = field(default_factory=lambda: [])

    def to_doc(self) -> Dict[str, Any]:
        return {
            "_id": self.job_id,
            "key_hash": self.key_hash,
            "lib": self.lib,
            "auftrag": self.auftrag,
            "kein_cache": self.kein_cache,
            "loeschen_nach_abholen": self.loeschen_nach_abholen,
            "created_at": self.created_at,
            "status_geliefert": self.status_geliefert,
            "teile_offen": list(self.teile_offen),
            "teile_geliefert": list(self.teile_geliefert),
        }

    @classmethod
    def from_doc(cls, doc: Dict[str, Any]) -> "TicketJobRecord":
        return cls(
            job_id=str(doc["_id"]),
            key_hash=str(doc["key_hash"]),
            lib=str(doc["lib"]),
            auftrag=str(doc["auftrag"]),
            kein_cache=bool(doc["kein_cache"]),
            loeschen_nach_abholen=bool(doc["loeschen_nach_abholen"]),
            created_at=doc["created_at"],
            status_geliefert=bool(doc.get("status_geliefert", False)),
            teile_offen=[str(p) for p in doc.get("teile_offen", [])],
            teile_geliefert=[str(p) for p in doc.get("teile_geliefert", [])],
        )

    def fully_delivered(self) -> bool:
        return self.status_geliefert and set(self.teile_offen) <= set(self.teile_geliefert)


def _jobs() -> Any:
    db = _database()
    _ensure_indexes(db)
    return db[JOB_COLLECTION]


def register_job(record: TicketJobRecord) -> None:
    _jobs().insert_one(record.to_doc())


def get_job(job_id: str) -> Optional[TicketJobRecord]:
    doc = _jobs().find_one({"_id": job_id})
    return TicketJobRecord.from_doc(doc) if doc else None


def remove_job(job_id: str) -> None:
    _jobs().delete_one({"_id": job_id})


def mark_status_delivered(job_id: str, teile: List[str]) -> Optional[TicketJobRecord]:
    doc = _jobs().find_one_and_update(
        {"_id": job_id},
        {"$set": {"status_geliefert": True, "teile_offen": list(teile)}},
        return_document=ReturnDocument.AFTER,
    )
    return TicketJobRecord.from_doc(doc) if doc else None


def mark_part_delivered(job_id: str, teil: str) -> Optional[TicketJobRecord]:
    doc = _jobs().find_one_and_update(
        {"_id": job_id},
        {"$addToSet": {"teile_geliefert": teil}},
        return_document=ReturnDocument.AFTER,
    )
    return TicketJobRecord.from_doc(doc) if doc else None


def all_jobs() -> Iterator[TicketJobRecord]:
    for doc in _jobs().find({}):
        yield TicketJobRecord.from_doc(doc)


def jobs_to_delete() -> Iterator[TicketJobRecord]:
    for doc in _jobs().find({"loeschen_nach_abholen": True}):
        yield TicketJobRecord.from_doc(doc)
