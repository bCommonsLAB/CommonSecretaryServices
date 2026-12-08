"""
@fileoverview Abholen ohne Dienst-Schluessel - Abholschluessel, Abholstand, Loeschen

@description
Legt eine Ticket-Anfrage einen Job an, bekommt das Geraet einen zufaelligen
Abholschluessel. Mit ``X-Secretary-Job-Key`` darf es genau diesen Job lesen
(Status, SSE, Downloads) und loeschen. Gespeichert wird nur der SHA-256-Pruefwert.

Abholstand (nur bei ``loeschen_nach_abholen``):
- Der Endstatus (completed/failed) gilt als geliefert, sobald ``GET /api/jobs/<id>``
  oder der SSE-Stream ihn mit dem Abholschluessel ausgeliefert hat. Dabei wird
  festgehalten, welche Downloads es zu diesem Job gibt (``teile``); die Liste steht
  auch in der Antwort (``abholung.teile``).
- Jeder Download aus ``teile``, der einmal vollstaendig gesendet wurde, ist geliefert.
- Sind Endstatus und alle Teile geliefert, werden Eingabe, Ergebnis, Dateien und
  Job-Eintrag geloescht. Nie (vollstaendig) abgeholte Jobs loescht ``sweep_expired``
  nach ``TICKET_ABHOL_FRIST_SECONDS`` ab Job-Ende. ``DELETE /api/jobs/<id>`` loescht sofort.

@module core.tickets.pickup
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import re
import secrets
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.core.models.job_models import Job, JobStatus
from src.core.tickets import store
from src.core.tickets import scope as _scope
from src.core.tickets.scope import CreatedJob, TicketScope
from src.utils.logger import get_logger

_logger = get_logger(process_id="tickets", processor_name="tickets")

_JOB = r"(?P<job_id>[A-Za-z0-9_-]{1,100})"
# (Methode, Muster, Art). Art "download" zaehlt als Teil, "status"/"stream" liefern den Endstatus.
JOB_KEY_ROUTES: List[Tuple[str, "re.Pattern[str]", str]] = [
    ("GET", re.compile(rf"^/api/jobs/{_JOB}$"), "status"),
    ("GET", re.compile(rf"^/api/jobs/{_JOB}/stream$"), "stream"),
    ("DELETE", re.compile(rf"^/api/jobs/{_JOB}$"), "delete"),
    ("GET", re.compile(rf"^/api/jobs/{_JOB}/download-archive$"), "download"),
    ("GET", re.compile(rf"^/api/pdf/jobs/{_JOB}/download-pages-archive$"), "download"),
    ("GET", re.compile(rf"^/api/pdf/jobs/{_JOB}/mistral-ocr-raw$"), "download"),
    ("GET", re.compile(rf"^/api/pdf/jobs/{_JOB}/mistral-ocr-images$"), "download"),
    ("GET", re.compile(rf"^/api/office/jobs/{_JOB}/markdown$"), "download"),
]

FINAL_STATES = (JobStatus.COMPLETED, JobStatus.FAILED)


def new_pickup_key() -> str:
    return secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def key_matches(record: store.TicketJobRecord, presented: str) -> bool:
    return hmac.compare_digest(record.key_hash, hash_key(presented))


def match_job_key_route(method: str, path: str) -> Optional[Tuple[str, str]]:
    """(job_id, art) fuer eine Route, die der Abholschluessel oeffnen darf, sonst None."""
    effective = "GET" if method == "HEAD" else method
    for route_method, pattern, kind in JOB_KEY_ROUTES:
        if route_method != effective:
            continue
        match = pattern.match(path)
        if match:
            return match.group("job_id"), kind
    return None


# --- Anlegen ---------------------------------------------------------------

def prepare_ticket_job(job: Job, scope: TicketScope) -> None:
    """
    Vor dem Einfuegen eines Jobs aus einer Ticket-Anfrage (SecretaryJobRepository.create_job).

    Der Ticket-Eintrag entsteht VOR dem Job, damit der Worker den Job nie ohne seine
    Regeln (kein Cache, eigener Arbeitsordner) sieht.
    """
    if scope.created_jobs:
        raise RuntimeError("Eine Ticket-Anfrage darf genau einen Job anlegen.")
    if scope.kein_cache:
        job.parameters.use_cache = False
    key = new_pickup_key()
    store.register_job(store.TicketJobRecord(
        job_id=job.job_id,
        key_hash=hash_key(key),
        lib=scope.lib,
        auftrag=scope.auftrag,
        kein_cache=scope.kein_cache,
        loeschen_nach_abholen=scope.loeschen_nach_abholen,
        created_at=datetime.datetime.now(datetime.timezone.utc),
    ))
    scope.created_jobs.append(CreatedJob(job_id=job.job_id, abholschluessel=key))


def scope_for_job(job_id: str) -> Optional[TicketScope]:
    """Bereich fuer den Worker, wenn der Job aus einer Ticket-Anfrage stammt."""
    record = store.get_job(job_id)
    if record is None:
        return None
    return TicketScope(
        scope_id=job_id,
        lib=record.lib,
        auftrag=record.auftrag,
        kein_cache=record.kein_cache,
        loeschen_nach_abholen=record.loeschen_nach_abholen,
    )


# --- Teile eines Ergebnisses -------------------------------------------------

def _exists(directory: Optional[str], name: str) -> bool:
    return bool(directory) and os.path.isfile(os.path.join(str(directory), name))


def _data_section(job: Job) -> Dict[str, Any]:
    structured: Any = job.results.structured_data if job.results else None
    data_any: Any = structured.get("data") if isinstance(structured, dict) else None
    return data_any if isinstance(data_any, dict) else {}


def download_parts(job: Job) -> List[str]:
    """Download-Pfade, die es zu diesem Job wirklich gibt (gleiche Dateien wie die Download-Routen)."""
    results = job.results
    if job.status != JobStatus.COMPLETED or results is None:
        return []
    jid = job.job_id
    target = results.target_dir or results.asset_dir
    parts: List[str] = []
    if job.job_type == "pdf":
        data = _data_section(job)
        if _exists(target, f"mistral_ocr_raw_{jid}.json"):
            parts.append(f"/api/pdf/jobs/{jid}/mistral-ocr-raw")
        pages_name = str(data.get("pages_archive_filename") or f"pages-{jid}.zip")
        if _exists(target, pages_name) or _exists(target, "pages.zip"):
            parts.append(f"/api/pdf/jobs/{jid}/download-pages-archive")
        images_name = str(data.get("images_archive_filename") or f"mistral_ocr_images_{jid}.zip")
        if _exists(target, images_name):
            parts.append(f"/api/pdf/jobs/{jid}/mistral-ocr-images")
        extraction = job.parameters.extraction_method or ""
        if "mistral" not in extraction and results.assets:
            parts.append(f"/api/jobs/{jid}/download-archive")
    elif job.job_type == "office":
        if results.markdown_file and os.path.isfile(results.markdown_file):
            parts.append(f"/api/office/jobs/{jid}/markdown")
        if results.archive_filename and _exists(results.asset_dir, results.archive_filename):
            parts.append(f"/api/jobs/{jid}/download-archive")
    return parts


def pickup_info(job: Job, record: store.TicketJobRecord) -> Dict[str, Any]:
    """Block ``abholung`` fuer Status-Antwort und SSE-Endereignis."""
    return {
        "teile": download_parts(job) if job.status in FINAL_STATES else [],
        "loeschen_nach_abholen": record.loeschen_nach_abholen,
    }


# --- Abholstand --------------------------------------------------------------

def on_status_delivered(job_id: str) -> None:
    """Endstatus ausgeliefert (GET oder SSE). Nicht-finale Stati zaehlen nicht."""
    record = store.get_job(job_id)
    if record is None or not record.loeschen_nach_abholen:
        return
    job = job_repository().get_job(job_id)
    if job is None or job.status not in FINAL_STATES:
        return
    updated = store.mark_status_delivered(job_id, download_parts(job))
    if updated is not None and updated.fully_delivered():
        purge_ticket_job(job_id, "abgeholt")


def on_part_delivered(job_id: str, teil: str) -> None:
    record = store.get_job(job_id)
    if record is None or not record.loeschen_nach_abholen:
        return
    updated = store.mark_part_delivered(job_id, teil)
    if updated is not None and updated.fully_delivered():
        purge_ticket_job(job_id, "abgeholt")


class TicketStreamHook:
    """Fuer ``api.sse.job_event_stream``: Endereignis eines Ticket-Jobs ergaenzen und zaehlen."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id

    def decorate(self, job: Job, event_data: Dict[str, Any]) -> None:
        record = store.get_job(self.job_id)
        if record is not None:
            event_data["abholung"] = pickup_info(job, record)

    def delivered(self, job: Job) -> None:
        # Wird erst aufgerufen, nachdem das Endereignis an den Server uebergeben wurde.
        on_status_delivered(job.job_id)


# --- Loeschen ----------------------------------------------------------------

def job_repository() -> Any:
    from src.core.mongodb.secretary_repository import SecretaryJobRepository

    return SecretaryJobRepository()


def _inside(base: Path, target: Path) -> bool:
    try:
        target.relative_to(base)
        return target != base
    except ValueError:
        return False


def _remove_path(raw: Optional[str], base: Path, workspaces: Path) -> int:
    """Loescht eine Datei oder einen Ordner, aber nur innerhalb des Cache-Ordners.

    Ordner ausserhalb eines Ticket-Arbeitsordners muessen mindestens drei Ebenen unter
    dem Cache-Ordner liegen (z. B. office/temp/<job>), damit gemeinsame Wurzeln wie
    ``uploads`` oder ``office/temp`` nie als Ganzes geloescht werden.
    """
    if not raw:
        return 0
    path = Path(raw).resolve()
    if not _inside(base, path):
        _logger.warning("Ticket-Loeschen: Pfad ausserhalb des Cache-Ordners uebersprungen")
        return 0
    if path.is_file() or path.is_symlink():
        path.unlink(missing_ok=True)
        parent = path.parent
        if len(parent.relative_to(base).parts) >= 3 and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
        return 1
    if path.is_dir():
        depth = len(path.relative_to(base).parts)
        if not (_inside(workspaces, path) or depth >= 3):
            _logger.warning("Ticket-Loeschen: gemeinsamer Ordner uebersprungen", depth=depth)
            return 0
        shutil.rmtree(path)
        return 1
    return 0


def purge_workspace(scope_id: str) -> int:
    base = _scope.cache_base_dir().resolve()
    workspaces = base / "tickets"
    return _remove_path(str(workspaces / scope_id), base, workspaces)


def purge_ticket_job(job_id: str, reason: str) -> None:
    """Eingabe, Ergebnis-Dateien, Arbeitsordner, Job-Eintrag und Ticket-Eintrag loeschen."""
    record = store.get_job(job_id)
    repo = job_repository()
    job: Optional[Job] = repo.get_job(job_id)
    base = _scope.cache_base_dir().resolve()
    workspaces = base / "tickets"
    removed = 0
    if job is not None:
        removed += _remove_path(job.parameters.filename, base, workspaces)
        if job.results is not None:
            removed += _remove_path(job.results.markdown_file, base, workspaces)
            for directory in {job.results.asset_dir, job.results.target_dir}:
                removed += _remove_path(directory, base, workspaces)
        repo.delete_job(job_id)
    removed += _remove_path(str(workspaces / job_id), base, workspaces)
    store.remove_job(job_id)
    _logger.info(
        "Ticket-Auftrag geloescht",
        job_id=job_id,
        grund=reason,
        lib=record.lib if record else None,
        auftrag=record.auftrag if record else None,
        entfernte_pfade=removed,
        job_eintrag=job is not None,
    )


def sweep_expired(now: datetime.datetime, abhol_frist_seconds: int) -> int:
    """Loescht Ticket-Jobs, deren Ende laenger als die Frist zurueckliegt. Liefert die Anzahl."""
    repo = job_repository()
    deleted = 0
    for record in list(store.jobs_to_delete()):
        job: Optional[Job] = repo.get_job(record.job_id)
        if job is None:
            purge_ticket_job(record.job_id, "job_fehlt")
            deleted += 1
            continue
        if job.status not in FINAL_STATES or job.completed_at is None:
            continue
        completed_at = job.completed_at
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=datetime.timezone.utc)
        if completed_at + datetime.timedelta(seconds=abhol_frist_seconds) <= now:
            purge_ticket_job(record.job_id, "frist_abgelaufen")
            deleted += 1
    return deleted
