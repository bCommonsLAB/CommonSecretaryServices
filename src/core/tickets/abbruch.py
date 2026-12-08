"""
@fileoverview Abbrechen von Ticket-Jobs - haengende Jobs und Abbruch durch das Geraet (Welle T1b)

@description
Ein Ticket-Job wird abgebrochen, wenn

- er laenger als ``TICKET_MAX_LAUFZEIT_SECONDS`` ab dem Anlegen wartet oder laeuft
  (``sweep_hanging``, vom Worker-Monitor aufgerufen), oder
- das Geraet ihn mit ``DELETE /api/jobs/<id>`` loescht, solange er noch laeuft.

Abbrechen heisst: Der Job steht danach auf FAILED mit Fehlercode ``TICKET_JOB_TIMEOUT``
bzw. ``TICKET_JOB_CANCELLED`` und traegt die Markierung ``ticket_abbruch``. Sein
Arbeitsordner wird geloescht. Ein Worker-Thread, der noch rechnet, laesst sich in Python
nicht von aussen beenden. Er laeuft bis zum Ende seines Schritts weiter, aber:

- ``update_job_status`` aendert markierte Jobs nicht mehr (kein Fortschritt, kein Ergebnis,
  kein COMPLETED);
- am Ende des Laufs loescht der Worker den Arbeitsordner noch einmal
  (``finish_worker_run``), weil der Thread bis dahin hineingeschrieben haben kann.

Danach gilt der Job wie jeder gescheiterte Ticket-Job: Endstatus abholen loescht ihn
(bei ``loeschen_nach_abholen``), sonst die Abholfrist.

@module core.tickets.abbruch
"""
from __future__ import annotations

import datetime
from typing import Dict, Tuple

from src.core.models.job_models import Job, JobError, JobStatus
from src.core.tickets import pickup, store
from src.utils.logger import get_logger

_logger = get_logger(process_id="tickets", processor_name="tickets")

# Grund -> (Fehlercode, Meldung). Unbekannte Gruende sind ein Programmfehler (KeyError).
GRUENDE: Dict[str, Tuple[str, str]] = {
    "zeitueberschreitung": (
        "TICKET_JOB_TIMEOUT",
        "Der Ticket-Auftrag hat die hoechste Laufzeit (TICKET_MAX_LAUFZEIT_SECONDS) ueberschritten.",
    ),
    "vom_aufrufer": (
        "TICKET_JOB_CANCELLED",
        "Der Ticket-Auftrag wurde vom Aufrufer abgebrochen.",
    ),
}

RUNNING_STATES = (JobStatus.PENDING, JobStatus.PROCESSING)


def abort_job(job_id: str, grund: str) -> bool:
    """Bricht einen wartenden oder laufenden Ticket-Job ab. False, wenn er schon fertig war."""
    code, message = GRUENDE[grund]
    now = datetime.datetime.now(datetime.timezone.utc)
    aborted = pickup.job_repository().abort_running_job(
        job_id,
        JobError(code=code, message=message, details={}),
        {"grund": grund, "at": now},
    )
    if not aborted:
        return False
    removed = pickup.purge_workspace(job_id)
    record = store.get_job(job_id)
    _logger.info(
        "Ticket-Auftrag abgebrochen",
        job_id=job_id,
        grund=grund,
        lib=record.lib if record else None,
        auftrag=record.auftrag if record else None,
        arbeitsordner_geloescht=bool(removed),
    )
    return True


def _created_at(job: Job) -> datetime.datetime:
    created = job.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.timezone.utc)
    return created


def sweep_hanging(now: datetime.datetime, max_laufzeit_seconds: int) -> int:
    """Bricht Ticket-Jobs ab, die laenger als die Grenze ab dem Anlegen warten oder laufen."""
    repo = pickup.job_repository()
    aborted = 0
    for record in list(store.all_jobs()):
        job = repo.get_job(record.job_id)
        if job is None or job.status not in RUNNING_STATES:
            continue
        if _created_at(job) + datetime.timedelta(seconds=max_laufzeit_seconds) <= now:
            if abort_job(record.job_id, "zeitueberschreitung"):
                aborted += 1
    return aborted


def should_skip_run(job_id: str) -> bool:
    """Vor dem Lauf im Worker: Job wurde schon abgebrochen oder geloescht."""
    repo = pickup.job_repository()
    return repo.get_job(job_id) is None or repo.is_aborted(job_id)


def finish_worker_run(job_id: str) -> None:
    """Nach dem Lauf eines Ticket-Jobs: War er abgebrochen oder geloescht, Arbeitsordner weg."""
    if not should_skip_run(job_id):
        return
    if pickup.purge_workspace(job_id):
        _logger.info("Arbeitsordner eines abgebrochenen Ticket-Auftrags nach dem Lauf geloescht", job_id=job_id)
