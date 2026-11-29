"""
Copyright (C) 2025 Peter Aichner (B*commonsLAB)

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.

@fileoverview Main Flask Application - Central app initialization and lifecycle management

@description
Central Flask application for Common Secretary Services. This file creates and configures
the Flask app instance and manages the entire application lifecycle:
- Registers all blueprints (API, Dashboard, Config, Logs, Docs)
- Initializes MongoDB connection and cache setup
- Starts worker managers for asynchronous job processing
- Manages signal handlers for clean shutdown (SIGINT, SIGTERM)
- Configures request handlers for lazy initialization

The app is initialized on the first request (lazy loading) and manages worker managers
for session and secretary job processing.

@module dashboard.app

@exports
- app: Flask - Main Flask application instance

@usedIn
- src.main.py: Imports app and starts server
- Docker container: Loaded as main module

@dependencies
- External: flask - Flask web framework
- External: dotenv - Loading environment variables
- Internal: src.api.routes - API route blueprint
- Internal: src.utils.logger - Logging system
- Internal: src.core.mongodb - MongoDB connection and worker managers
- Internal: src.dashboard.routes.* - Dashboard route blueprints
"""
import os
import signal
import sys
import atexit
from types import FrameType
from typing import NoReturn, Optional, Union

from flask import Flask, Response
from werkzeug.exceptions import RequestEntityTooLarge
from dotenv import load_dotenv
from typing import Dict, Any, Tuple

# .env früh laden (Projektroot), damit z. B. OPENAI_API_KEY aus .env verwendet wird.
# override=True: .env überschreibt bereits gesetzte Umgebungsvariablen (vermeidet veraltete Keys).
try:
    _env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '.env'))
    load_dotenv(_env_path, override=True)
except Exception:
    pass

from src.api.routes import blueprint as api_blueprint
from src.utils.logger import get_logger, logger_service
from src.core.mongodb import get_worker_manager, get_secretary_worker_manager, close_mongodb_connection
from src.core.mongodb.cache_setup import setup_mongodb_caching
from src.utils.logger import ProcessingLogger

from .routes.log_routes import logs
from .routes.main_routes import main
from .routes.docs_routes import docs
from .routes.llm_config_routes import llm_config as llm_config_dashboard

# Reset Logger beim Start
logger_service.reset()

app = Flask(__name__)

# Konfiguriere die App
# Maximale Größe des kompletten Request-Bodys (Upload-Limit)
# Über MAX_UPLOAD_SIZE_MB (z.B. 500) in .env konfigurierbar; Default 100 MB
_max_upload_mb = int(os.environ.get('MAX_UPLOAD_SIZE_MB', '100') or '100')
_max_upload_bytes = _max_upload_mb * 1024 * 1024
app.config['MAX_CONTENT_LENGTH'] = _max_upload_bytes
# Maximale Größe der im Speicher gehaltenen Form-/Multipart-Daten
# WICHTIG: Dieses Limit greift bei multipart/form-data unabhängig von MAX_CONTENT_LENGTH
app.config['MAX_FORM_MEMORY_SIZE'] = _max_upload_bytes
app.config['PREFERRED_URL_SCHEME'] = 'http'

# Nur Logger initialisieren, wenn es nicht der Reloader-Prozess ist
app_logger: ProcessingLogger = get_logger(process_id="flask-app")
if os.environ.get('WERKZEUG_RUN_MAIN'):
    app_logger = get_logger(process_id="flask-app-reloader")

# Sicherheit (AP-01/AP-02): Proxy-Header nur bei TRUSTED_PROXY_COUNT > 0 auswerten,
# Dashboard-Anmeldung und CSRF-Schutz als erste before_request-Funktion registrieren.
from src.core.security import apply_proxy_fix
from src.dashboard.auth import init_dashboard_auth, dashboard_security_summary
from src.api.auth import api_security_summary

apply_proxy_fix(app)
init_dashboard_auth(app)

# Effektive Sicherheitskonfiguration loggen (ohne Geheimnisse und ohne Rohwerte)
try:
    app_logger.info(
        "Auth-Startup-Konfiguration",
        **api_security_summary(),
        **dashboard_security_summary(),
    )
except Exception:
    pass

# Error-Handler für RequestEntityTooLarge (HTTP 413)
@app.errorhandler(RequestEntityTooLarge)
def handle_request_entity_too_large(error: RequestEntityTooLarge) -> Tuple[Response, int]:
    """
    Behandelt RequestEntityTooLarge-Fehler und gibt eine strukturierte Fehlerantwort zurück.
    
    Args:
        error: Die RequestEntityTooLarge-Exception
        
    Returns:
        Tuple mit Fehlerantwort-Dict und HTTP-Statuscode 413
    """
    max_content_length: int | None = app.config.get('MAX_CONTENT_LENGTH', None)
    max_content_length_str: str
    if max_content_length:
        max_content_length_str = f"{max_content_length} Bytes ({max_content_length / (1024 * 1024):.1f} MB)"
    else:
        max_content_length_str = "unbekannt"
    
    # Versuche Content-Length aus dem Request zu extrahieren
    from flask import request
    content_length: int | None = request.content_length if hasattr(request, 'content_length') else None
    
    # Prüfe, ob das Limit wirklich überschritten wurde (für Debugging)
    is_really_too_large: bool = False
    if max_content_length and content_length:
        is_really_too_large = content_length > max_content_length
    
    # Logge die Fehlermeldung für Debugging mit allen Details
    app_logger.error(
        'RequestEntityTooLarge Error-Handler aufgerufen',
        error=error,
        error_str=str(error),
        content_length=content_length,
        content_length_kb=round(float(content_length) / 1024, 2) if content_length else None,
        max_content_length=max_content_length,
        max_content_length_mb=round(float(max_content_length) / (1024 * 1024), 2) if max_content_length else None,
        max_content_length_formatted=max_content_length_str,
        is_really_too_large=is_really_too_large,
        app_config_max_content_length=app.config.get('MAX_CONTENT_LENGTH'),
        request_method=request.method if hasattr(request, 'method') else None,
        request_path=request.path if hasattr(request, 'path') else None
    )
    
    error_response: Dict[str, Any] = {
        'status': 'error',
        'error': {
            'code': 'RequestEntityTooLarge',
            'message': f'Request zu groß (HTTP 413). Content-Length: {content_length} Bytes, Max-Content-Length: {max_content_length_str}',
            'details': {
                'content_length': content_length,
                'max_content_length': max_content_length,
                'max_content_length_formatted': max_content_length_str,
                'http_status': 413
            }
        }
    }
    
    from flask import jsonify
    response: Response = jsonify(error_response)
    # Füge Max-Content-Length Header hinzu, damit der Client es extrahieren kann
    if max_content_length is not None:
        max_content_length_bytes: str = str(int(max_content_length))
        response.headers['X-Max-Content-Length'] = max_content_length_bytes
        response.headers['X-Max-Content-Length-Formatted'] = max_content_length_str
    return response, 413

# Register blueprints
app.register_blueprint(main)
app.register_blueprint(logs)
app.register_blueprint(api_blueprint, url_prefix='/api')
app.register_blueprint(docs)
app.register_blueprint(llm_config_dashboard)


# Flag für den ersten Request
_first_request = True
# Worker-Manager-Instanz (Typ: SessionWorkerManager oder None)
_worker_manager = None
# Neuer Secretary Worker
_secretary_worker = None
# Cache-Setup durchgeführt
_cache_setup_done = False

def signal_handler(sig: int, frame: Optional[FrameType]) -> NoReturn:
    """Handler für System-Signale (SIGINT, SIGTERM)
    
    Args:
        sig: Signal-Nummer
        frame: Stack-Frame (wird nicht verwendet)
    """
    if not os.environ.get('WERKZEUG_RUN_MAIN'):
        app_logger.info(f"Signal {sig} empfangen, beende Anwendung...")
        
        # Worker-Manager beenden
        global _worker_manager
        if _worker_manager is not None:
            try:
                _worker_manager.stop()
                app_logger.info("Worker-Manager beendet")
            except Exception as e:
                app_logger.error(f"Fehler beim Beenden des Worker-Managers: {str(e)}")
        
        # MongoDB-Verbindung schließen
        close_mongodb_connection()
    
    sys.exit(0)

# Variante 3: Namespaces, die NICHT auf Request-Ebene erfasst werden sollen.
# 'doc'/'swagger.json'/'health' sind keine Verarbeitung. Async-Submissions
# (HTTP 202) werden zusätzlich in after_request verworfen (Worker erfasst sie).
_METRICS_DENY_NAMESPACES: set[str] = {'doc', 'swagger.json', 'health'}


def _derive_processor_from_path(path: str) -> Optional[str]:
    """
    Leitet den Processor-Namen aus einem API-Pfad ab.

    Beispiel: '/api/rag/embed-text' -> 'rag', '/api/transformer/x' -> 'transformer'.
    Gibt None zurück, wenn der Pfad nicht zu einem erfassbaren Namespace gehört.
    """
    if not path.startswith('/api/'):
        return None
    parts = [p for p in path.split('/') if p]  # ['api', 'rag', 'embed-text']
    if len(parts) < 2:
        return None
    namespace = parts[1]
    if namespace in _METRICS_DENY_NAMESPACES:
        return None
    return namespace


def _maybe_start_request_tracker() -> None:
    """
    Legt für synchrone API-POST-Requests einen PerformanceTracker an und setzt
    den Processor-Namen aus dem Namespace (Variante 3). So werden auch Routen
    erfasst, die selbst keinen Tracker starten (z. B. /api/rag/embed-text).

    Bewusst nur POST: GET-Status-/Download-/Polling-Aufrufe sollen das Dashboard
    nicht mit Rauschen füllen. Fehler dürfen den Request nie stören.
    """
    from flask import request
    import uuid
    from src.utils.performance_tracker import get_performance_tracker

    if request.method != 'POST':
        return
    processor = _derive_processor_from_path(request.path)
    if processor is None:
        return
    # Falls eine Route später selbst einen Tracker erwartet, nutzt sie denselben
    # Thread-lokalen Tracker weiter (get_performance_tracker() ohne Neuanlage).
    tracker = get_performance_tracker() or get_performance_tracker(str(uuid.uuid4()))
    if tracker is not None and not tracker.processor_name:
        tracker.set_processor_name(processor)
    if tracker is not None:
        _apply_correlation_headers(tracker)


def _apply_correlation_headers(tracker: Any) -> None:
    """
    Uebernimmt die Korrelations-Header des Aufrufers (X-Query-Id, X-Library-Id,
    X-Chat-Id, X-Job-Id, ...) an den Metrik-Eintrag. Nur Kennungen; ein Wert,
    der nicht wie eine Kennung aussieht, wird verworfen und hier gemeldet.
    """
    from flask import request
    from src.utils.correlation import (
        correlation_from_headers,
        rejected_correlation_headers,
    )

    correlation = correlation_from_headers(request.headers)
    if correlation:
        tracker.set_correlation(correlation)
    rejected = rejected_correlation_headers(request.headers)
    if rejected:
        app_logger.warning(
            f"Korrelations-Header verworfen (keine gueltige Kennung): {', '.join(rejected)}"
        )


def _trace_incoming_api_request() -> None:
    """Schreibt [METRICS-TRACE] http_in für API-POSTs. Kein Verhaltenswechsel."""
    from flask import request
    from src.utils.metrics_trace import (
        log_metrics_event,
        current_thread_name,
        running_job_ids,
    )

    if request.method != "POST":
        return
    if not request.path.startswith("/api/"):
        return
    log_metrics_event(
        "http_in",
        method=request.method,
        path=request.path,
        processor=_derive_processor_from_path(request.path) or "skipped",
        thread=current_thread_name(),
        running_jobs=running_job_ids(),
    )


@app.before_request
def before_request() -> None:
    """Wird vor jedem Request ausgeführt"""
    global _first_request, _worker_manager, _cache_setup_done
    
    if _first_request and not os.environ.get('WERKZEUG_RUN_MAIN'):
        app_logger.info("Erste Anfrage an die Anwendung")
        
        # MongoDB-Cache-Collections einrichten
        if not _cache_setup_done:
            try:
                setup_mongodb_caching(force_recreate=False)
                app_logger.info("MongoDB-Cache-Collections eingerichtet")
                _cache_setup_done = True
            except Exception as e:
                app_logger.error(f"Fehler beim Einrichten der Cache-Collections: {str(e)}")
        
        # Worker-Manager starten
        try:
            _worker_manager = get_worker_manager()
            if _worker_manager is not None:
                _worker_manager.start()
                app_logger.info("Worker-Manager gestartet")
            else:
                app_logger.info("Worker-Manager ist deaktiviert (event_worker.active=False in config.yaml)")
        except Exception as e:
            app_logger.error(f"Fehler beim Starten des Worker-Managers: {str(e)}")
        
        # Neuer Secretary Worker starten (optional separat konfigurierbar)
        try:
            global _secretary_worker
            _secretary_worker = get_secretary_worker_manager()
            if _secretary_worker is not None:
                _secretary_worker.start()
                app_logger.info("SecretaryWorkerManager gestartet")
            else:
                app_logger.info("SecretaryWorkerManager ist deaktiviert (generic_worker.active=False in config.yaml)")
        except Exception as e:
            app_logger.error(f"Fehler beim Starten des SecretaryWorkerManager: {str(e)}")
        
        _first_request = False

    # Variante 3: Tracker für synchrone API-POST-Requests anlegen.
    try:
        _trace_incoming_api_request()
        _maybe_start_request_tracker()
    except Exception as e:
        app_logger.error(f"Fehler beim Starten des Request-Trackers: {str(e)}")


@app.after_request
def discard_async_metric(response: Any) -> Any:
    """
    Verwirft den Request-Tracker bei asynchronen Submissions (HTTP 202).

    Solche Endpunkte legen lediglich einen Job an; die eigentliche Verarbeitung
    (und deren Metrik) passiert im Worker. Ohne dieses Verwerfen würde der
    schnelle 202-Request als zusätzliche, irreführende Zeile erscheinen
    (Doppelzählung mit dem Worker-Eintrag).
    """
    try:
        # Eine Route, die mit 4xx/5xx antwortet, ohne dass eine Ausnahme bis hierher
        # durchschlaegt, stuende sonst als „success" in der Metrik (z. B. die
        # Transformation bei leerer Modell-Antwort: HTTP 400).
        status_code = getattr(response, 'status_code', None)
        if isinstance(status_code, int) and status_code >= 400:
            from src.utils.performance_tracker import get_performance_tracker as _get_tracker
            failed_tracker = _get_tracker()
            if failed_tracker is not None and not failed_tracker.measurements.get('error'):
                failed_tracker.set_error(f"HTTP {status_code}", "HttpError")
    except Exception:
        pass
    try:
        if getattr(response, 'status_code', None) == 202:
            from flask import request as flask_request
            from src.utils.performance_tracker import (
                get_performance_tracker,
                clear_performance_tracker,
            )
            from src.utils.metrics_trace import log_metrics_event, current_thread_name
            had_tracker = get_performance_tracker() is not None
            if had_tracker:
                clear_performance_tracker()
            log_metrics_event(
                "http_202_discard",
                path=getattr(flask_request, "path", ""),
                thread=current_thread_name(),
                had_tracker=had_tracker,
            )
    except Exception:
        pass
    return response


@app.teardown_request
def finalize_performance_tracking(exception: Optional[BaseException] = None) -> None:
    """
    Schließt die Performance-Messung pro Request ab (Variante B).

    Routen/Prozessoren legen den Tracker bei Bedarf lazy an
    (get_performance_tracker(process_id)). Hier wird ein evtl. vorhandener
    Thread-lokaler Tracker mit Endpoint-Infos angereichert, in MongoDB
    persistiert und anschließend entfernt. Ohne dieses Aufräumen würde der
    Tracker am Worker-Thread haften und vom nächsten Request wiederverwendet.

    Fehler werden bewusst verschluckt: Metrik-Erfassung darf eine Response
    niemals stören.
    """
    from flask import request
    from src.utils.performance_tracker import (
        get_performance_tracker,
        clear_performance_tracker,
    )

    tracker = get_performance_tracker()
    if tracker is None:
        return
    try:
        # Endpoint-/Client-Infos nachtragen, falls die Route sie nicht gesetzt hat.
        if not tracker.measurements.get('endpoint'):
            tracker.set_endpoint_info(
                endpoint=request.path,
                ip=request.remote_addr or '',
                user_agent=request.headers.get('User-Agent', ''),
            )
        # Die Ausnahme ist genauer als der Vermerk „HTTP 5xx" aus after_request
        # (der bei einer unbehandelten Ausnahme vorher laeuft) und ersetzt ihn.
        existing_error: Any = tracker.measurements.get('error')
        only_http_note = isinstance(existing_error, dict) and existing_error.get('type') == 'HttpError'
        if exception is not None and (not existing_error or only_http_note):
            tracker.set_error(str(exception), type(exception).__name__)
        from src.utils.metrics_trace import (
            log_metrics_event,
            current_thread_name,
            tracker_resource_fields,
        )
        res = tracker_resource_fields(tracker)
        log_metrics_event(
            "http_out",
            path=request.path,
            processor=tracker.processor_name or "unknown",
            status=tracker.measurements.get("status"),
            tokens=res["tokens"],
            cost=res["cost"],
            models=res["models"],
            priced=res["priced"],
            unpriced=res["unpriced"],
            correlation=tracker.measurements.get("correlation") or {},
            thread=current_thread_name(),
        )
        tracker.complete_tracking()
    except Exception as e:
        app_logger.error(f"Fehler beim Abschluss des Performance-Trackings: {str(e)}")
    finally:
        clear_performance_tracker()


@app.teardown_appcontext
def teardown_app(exception: Optional[Union[Exception, BaseException]] = None) -> None:
    """Wird beim Beenden der Anwendung ausgeführt
    
    Args:
        exception: Optional auftretende Exception
    """
    if not os.environ.get('WERKZEUG_RUN_MAIN'):
        if exception:
            app_logger.error(f"Anwendung wird mit Fehler beendet: {str(exception)}")

# Funktion zum Aufräumen beim Beenden der Anwendung
def cleanup() -> None:
    """Wird beim Beenden der Anwendung ausgeführt"""
    if not os.environ.get('WERKZEUG_RUN_MAIN'):
        app_logger.info("Anwendung wird beendet")
        
        # Worker-Manager stoppen
        if _worker_manager:
            app_logger.info("Worker-Manager wird gestoppt...")
            _worker_manager.stop()
        if _secretary_worker:
            app_logger.info("SecretaryWorkerManager wird gestoppt...")
            _secretary_worker.stop()
        
        # MongoDB-Verbindung schließen
        close_mongodb_connection()

# Registriere Cleanup-Funktion
atexit.register(cleanup)

# Registriere Signal-Handler
signal.signal(signal.SIGINT, signal_handler)   # Ctrl+C
signal.signal(signal.SIGTERM, signal_handler)  # Termination request 