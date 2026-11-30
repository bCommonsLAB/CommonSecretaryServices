"""
@fileoverview Performance Tracker - Centralized performance tracking for API calls and processors

@description
Performance tracking utility for API calls and processor operations. This module
provides centralized performance tracking functionality to measure and log the
performance of API calls and their underlying processor operations.

Main functionality:
- Track API call performance (duration, tokens, costs)
- Monitor processor operation statistics
- Aggregate performance metrics
- Store performance data in JSON files
- Thread-safe performance tracking

Features:
- LLM metrics tracking (tokens, models, costs)
- Processor statistics (duration, success/error counts)
- Client information tracking (IP, user agent)
- Error tracking and categorization
- JSON-based persistence
- Thread-safe implementation

@module utils.performance_tracker

@exports
- PerformanceTracker: Class - Centralized performance tracking system
- Various TypedDict classes for type safety (ClientInfo, ResourceInfo, etc.)

@usedIn
- Can be integrated into API routes for performance monitoring
- Processor performance tracking

@dependencies
- Standard: threading - Thread-safe implementation
- Standard: json - JSON serialization
- Standard: pathlib - File path handling
- Standard: datetime - Timestamp handling
- Internal: src.core.models.llm - LLMInfo for metrics
"""

import time
from typing import Dict, List, Optional, Any, TypedDict, Protocol, cast
from datetime import datetime
import threading
from contextlib import contextmanager
import logging
from logging import Logger

from src.core.models.llm import LLMInfo as CoreLLMInfo

class LLMMetrics(Protocol):
    """Protocol für grundlegende LLM-Metriken"""
    tokens: int
    model: str

class ClientInfo(TypedDict):
    """Client-Informationen"""
    ip: Optional[str]
    user_agent: Optional[str]

class ResourceInfo(TypedDict):
    """Ressourcen-Informationen.

    ``priced_requests`` und ``unpriced_requests`` zaehlen die LLM-Aufrufe mit und
    ohne Preisangabe. Nur so kann das Dashboard ``total_cost == 0.0`` als
    „kostenlos" von „Preis unbekannt" unterscheiden: OpenAI-Aufrufe und Voyage
    tragen keinen Betrag, OpenRouter und Mistral-OCR schon.
    """
    total_tokens: int
    total_cost: float
    models_used: List[str]
    priced_requests: int
    unpriced_requests: int
    # Je Modell-Aufruf eine Zeile (Zweck, Modell, Menge, Einheit, Kosten) —
    # Quelle fuer den Block ``usage`` (core/llm/usage_block.py). Nur Zahlen
    # und Kennungen, keine Inhalte.
    requests: List[Dict[str, Any]]

class ErrorInfo(TypedDict):
    """Fehler-Informationen"""
    message: str
    type: str

class ProcessorStats(TypedDict):
    """Statistiken für einen Prozessor"""
    total_duration: float
    operation_count: int
    success_count: int
    error_count: int

class OperationInfo(TypedDict, total=False):
    """Informationen über eine Operation"""
    name: str
    start_time: str
    duration: float
    processor: Optional[str]
    status: str
    error: Optional[str]
    end_time: str

class StoredLog(TypedDict):
    """Gespeicherter Log-Eintrag"""
    timestamp: str
    process_id: str
    measurements: Dict[str, Any]

class Measurements(TypedDict):
    """Performance-Messungen"""
    process_id: str
    timestamp: str
    total_duration: float
    status: str
    endpoint: Optional[str]
    client_info: ClientInfo
    operations: List[OperationInfo]
    processors: Dict[str, ProcessorStats]
    resources: ResourceInfo
    error: Optional[ErrorInfo]
    event: Optional[str]
    track: Optional[str]
    session: Optional[str]
    # Kennungen des Aufrufers (z. B. query_id, library_id, chat_id) — nie Inhalte.
    correlation: Dict[str, str]

class PerformanceResult(TypedDict):
    """Ergebnis eines Performance-Trackings"""
    tokens: int
    model: str

def request_row(req: Any) -> Dict[str, Any]:
    """
    Ein Modell-Aufruf als Zeile fuer Metrik und Block ``usage``.

    ``cost`` ist None, wenn kein Preis bekannt ist (LLMRequest.cost == 0.0).
    Felder ohne Meldung des Anbieters fehlen bzw. sind None — nichts wird
    geschaetzt.
    """
    cost = float(getattr(req, "cost", 0.0) or 0.0)
    pages = getattr(req, "pages", None)
    seconds = getattr(req, "seconds", None)
    row: Dict[str, Any] = {
        "purpose": str(getattr(req, "purpose", "") or ""),
        "model": str(getattr(req, "model", "") or ""),
        "unit": "pages" if pages is not None else "seconds" if seconds is not None else "tokens",
        "tokens": int(getattr(req, "tokens", 0) or 0),
        "prompt_tokens": getattr(req, "prompt_tokens", None),
        "completion_tokens": getattr(req, "completion_tokens", None),
        "cost": cost if cost > 0.0 else None,
    }
    if pages is not None:
        row["pages"] = int(pages)
    if seconds is not None:
        row["seconds"] = float(seconds)
    if getattr(req, "failed", False) is True:
        row["failed"] = True
    return row


class PerformanceTracker:
    """
    Zentraler Performance-Tracker für API-Aufrufe und Prozessor-Operationen.
    
    Diese Klasse sammelt Performance-Metriken für einen gesamten API-Aufruf,
    einschließlich aller Unterprozesse und Operationen.
    
    Attributes:
        process_id (str): Eindeutige ID des API-Aufrufs
        start_time (float): Zeitstempel des Starts der Messung
        measurements (Dict): Dictionary mit allen Performance-Messungen
        _local = threading.local(): Thread-lokaler Speicher für verschachtelte Messungen
    """
    
    def __init__(self, process_id: str):
        """
        Initialisiert einen neuen Performance-Tracker.
        
        Args:
            process_id (str): Eindeutige ID des API-Aufrufs
        """
        self.process_id: str = process_id
        self.start_time: float = time.time()
        self.logger: Logger = logging.getLogger(f"performance_tracker.{process_id}")
        
        # Standardwerte für Prozessor-Name und async_processing
        self.processor_name: Optional[str] = None
        self.async_processing: bool = False
        # True, wenn das Ergebnis aus dem Cache kam (kein Modell lief). None heisst
        # „nicht gemeldet" — der Processor hat create_response nicht durchlaufen.
        self.from_cache: Optional[bool] = None
        # True, wenn der Weg ausdruecklich OHNE Modell arbeitet (Office, PDF nativ,
        # Laden einer Web-Quelle). Erst damit gilt ein Eintrag ohne Aufruf als
        # „kostenlos" statt „Preis unbekannt" — siehe metrics_repository.cost_status.
        self.no_model: bool = False

        self.measurements: Measurements = {
            'process_id': process_id,
            'timestamp': datetime.now().isoformat(),
            'total_duration': 0.0,
            'status': 'running',
            'endpoint': None,
            'client_info': {
                'ip': None,
                'user_agent': None
            },
            'operations': [],
            'processors': {},
            'resources': {
                'total_tokens': 0,
                'total_cost': 0.0,
                'models_used': [],
                'priced_requests': 0,
                'unpriced_requests': 0,
                'requests': [],
            },
            'error': None,
            'event': None,
            'track': None,
            'session': None,
            'correlation': {}
        }
        self._local = threading.local()

    def set_endpoint_info(self, endpoint: str, ip: str, user_agent: str) -> None:
        """
        Setzt die Endpoint-Informationen für den API-Aufruf.
        
        Args:
            endpoint: Der aufgerufene API-Endpoint
            ip: IP-Adresse des Clients
            user_agent: User-Agent des Clients
        """
        self.measurements['endpoint'] = endpoint
        self.measurements['client_info']['ip'] = ip
        self.measurements['client_info']['user_agent'] = user_agent

    def set_processor_name(self, processor_name: str) -> None:
        """
        Setzt den Namen des Hauptprozessors für diesen API-Aufruf.
        
        Args:
            processor_name: Name des Hauptprozessors (z.B. 'event', 'video', etc.)
        """
        self.processor_name = processor_name

    def set_model(self, model: str) -> None:
        """
        Vermerkt das tatsächlich verwendete Modell für diesen Aufruf.

        Wird im Dashboard pro Anfrage angezeigt. Schreibt dedupliziert in
        resources.models_used (kein Token-/Kosten-Tracking, nur der Modellname).
        Leere Werte werden ignoriert.

        Args:
            model: Modell-Bezeichner (z. B. 'mistral-ocr-2512', 'voyage-3-large')
        """
        if not model:
            return
        models: List[str] = self.measurements['resources']['models_used']
        if model not in models:
            models.append(model)

    def set_event_metadata(self, event: str, track: str, session: str) -> None:
        """
        Setzt Metadaten für Event-Processor-Aufrufe.
        
        Args:
            event: Name des Events (z.B. 'FOSDEM 2025')
            track: Track des Events (z.B. 'Keynotes-13')
            session: Session des Events (z.B. 'Closing FOSDEM 2025')
        """
        self.measurements['event'] = event
        self.measurements['track'] = track
        self.measurements['session'] = session
        
        # Debug-Log hinzufügen, um zu überprüfen, ob die Methode aufgerufen wird
        self.logger.debug(
            f"Event-Metadaten gesetzt: event={event}, track={track}, session={session}",
            extra={
                'process_id': self.process_id,
                'event': event,
                'track': track,
                'session': session
            }
        )

    def set_correlation(self, correlation: Dict[str, str]) -> None:
        """
        Merkt die Kennungen des Aufrufers (aus den Korrelations-Headern).

        Args:
            correlation: Feldname -> Kennung, z. B. {'query_id': '...'}.
                Bereits geprueft (siehe utils/correlation.py); keine Inhalte.
        """
        self.measurements['correlation'] = dict(correlation)

    def set_async_processing(self, is_async: bool = True) -> None:
        """
        Markiert diesen API-Aufruf als asynchrone Verarbeitung.
        
        Args:
            is_async: Ob die Verarbeitung asynchron ist
        """
        self.async_processing = is_async

    def add_resource_usage(self, tokens: int, cost: float, model: str) -> None:
        """
        Fügt Ressourcenverbrauch hinzu (z.B. Token und Kosten von LLM-Aufrufen).
        
        Args:
            tokens: Anzahl der verbrauchten Token
            cost: Kosten des Aufrufs
            model: Name des verwendeten Modells
        """
        resources: ResourceInfo = self.measurements['resources']
        resources['total_tokens'] += max(int(tokens), 0)
        resources['total_cost'] += float(cost) if cost else 0.0
        # Modellname nur einmal merken (sonst wiederholt sich derselbe Name
        # bei mehreren LLM-Calls desselben Requests in der Dashboard-Spalte).
        if model and model not in resources['models_used']:
            resources['models_used'].append(model)

    def add_llm_request_list(self, requests: List[Any]) -> None:
        """
        Übernimmt Token, Kosten und Modell aus LLMRequest-Objekten.

        Wird von BaseProcessor.add_llm_requests aufgerufen, damit die
        Dashboard-Metrik dieselbe Quelle nutzt wie process.llm_info.
        """
        resources: ResourceInfo = self.measurements['resources']
        for req in requests:
            tokens = int(getattr(req, "tokens", 0) or 0)
            cost = float(getattr(req, "cost", 0.0) or 0.0)
            model = str(getattr(req, "model", "") or "")
            self.add_resource_usage(tokens=tokens, cost=cost, model=model)
            # LLMRequest.cost ist 0.0, wenn der Provider keinen Betrag liefert
            # (siehe core/models/llm.py). Ein Aufruf mit 0.0 gilt deshalb als
            # „Preis unbekannt", nicht als kostenlos.
            if cost > 0.0:
                resources['priced_requests'] = resources.get('priced_requests', 0) + 1
            else:
                resources['unpriced_requests'] = resources.get('unpriced_requests', 0) + 1
            resources.setdefault('requests', []).append(request_row(req))

    def set_no_model(self, no_model: bool = True) -> None:
        """Vermerkt, dass dieser Weg ohne Modell arbeitet (dann: kostenlos, nicht unbekannt)."""
        self.no_model = bool(no_model)

    def set_from_cache(self, from_cache: bool) -> None:
        """Vermerkt, ob das Ergebnis aus dem Cache kam (wird im Dashboard gezeigt)."""
        self.from_cache = bool(from_cache)

    def eval_result(self, result: Any) -> None:
        """
        Evaluiert das Ergebnis eines Prozessors und fügt die Ressourcennutzung hinzu.
        
        Args:
            result: Das Ergebnis des Prozessors (AudioProcessingResult, TranscriptionResult, etc.)
        """
        try:
            # A1: Token/Kosten kommen über add_llm_requests. eval_result ist der
            # alte Schätzpfad und darf nicht zusätzlich addieren.
            existing: ResourceInfo = self.measurements['resources']
            if existing['total_tokens'] > 0 or existing['total_cost'] > 0.0:
                return
            # Für AudioProcessingResult
            if hasattr(result, 'audio_result') and hasattr(result.audio_result, 'transcription') and hasattr(result.audio_result.transcription, 'requests'):
                requests = result.audio_result.transcription.requests
                total_tokens = sum(req.tokens for req in requests)
                # Verwende das erste Modell als Hauptmodell
                model = requests[0].model if requests else 'unknown'
                cost = 0.0  # kein Preis bekannt: nichts schaetzen (frueher 0.0001 USD je Token)
                self.add_resource_usage(
                    tokens=total_tokens,
                    cost=cost,
                    model=model
                )
            # Für TransformerResponse mit LLMInfo
            elif hasattr(result, 'llm_info') and result.llm_info is not None:
                llm_info: CoreLLMInfo = result.llm_info
                total_tokens = sum(req.tokens for req in llm_info.requests)
                # Verwende das erste Modell als Hauptmodell
                model = llm_info.requests[0].model if llm_info.requests else 'unknown'
                cost = 0.0  # kein Preis bekannt: nichts schaetzen (frueher 0.0001 USD je Token)
                self.add_resource_usage(
                    tokens=total_tokens,
                    cost=cost,
                    model=model
                )
            # Für TranslationResult/TransformationResult mit requests
            elif hasattr(result, 'requests') and result.requests is not None:
                requests = result.requests
                total_tokens = sum(req.tokens for req in requests)
                # Verwende das erste Modell als Hauptmodell
                model = requests[0].model if requests else 'unknown'
                cost = 0.0  # kein Preis bekannt: nichts schaetzen (frueher 0.0001 USD je Token)
                self.add_resource_usage(
                    tokens=total_tokens,
                    cost=cost,
                    model=model
                )
            # Für alte Dictionary-Struktur (Abwärtskompatibilität)
            elif isinstance(result, dict) and 'tokens' in result:
                perf_result = cast(PerformanceResult, result)
                cost = 0.0  # kein Preis bekannt: nichts schaetzen (frueher 0.0001 USD je Token)
                self.add_resource_usage(
                    tokens=perf_result['tokens'],
                    cost=cost,
                    model=perf_result.get('model', 'unknown')
                )
        except Exception as e:
            self.logger.error(f"Fehler beim Evaluieren des Ergebnisses: {str(e)}")
            # Fehler nicht weiterwerfen, da dies eine optionale Operation ist

    def set_error(self, error: str, error_type: Optional[str] = None) -> None:
        """
        Setzt Fehlerinformationen für den API-Aufruf.
        
        Args:
            error: Fehlermeldung
            error_type: Typ des Fehlers
        """
        self.measurements['status'] = 'error'
        self.measurements['error'] = {
            'message': str(error),
            'type': error_type or type(error).__name__
        }

    @contextmanager
    def measure_operation(self, operation_name: str, processor_name: Optional[str] = None):
        """
        Context Manager zum Messen der Ausführungszeit einer Operation.
        
        Args:
            operation_name: Name der zu messenden Operation
            processor_name: Name des Prozessors, falls zutreffend
            
        Yields:
            None
        """
        start_time: float = time.time()
        operation: OperationInfo = {
            'name': operation_name,
            'start_time': datetime.now().isoformat(),
            'duration': 0.0,
            'processor': processor_name,
            'status': 'running',
            'error': None,
            'end_time': ''
        }
        self.measurements['operations'].append(operation)
        
        try:
            yield
            operation['status'] = 'success'
        except Exception as e:
            operation['status'] = 'error'
            operation['error'] = str(e)
            raise
        finally:
            duration = time.time() - start_time
            operation['duration'] = duration
            operation['end_time'] = datetime.now().isoformat()
            
            if processor_name:
                if processor_name not in self.measurements['processors']:
                    self.measurements['processors'][processor_name] = {
                        'total_duration': 0.0,
                        'operation_count': 0,
                        'success_count': 0,
                        'error_count': 0
                    }
                proc_stats: ProcessorStats = self.measurements['processors'][processor_name]
                proc_stats['total_duration'] += duration
                proc_stats['operation_count'] += 1
                if operation['status'] == 'success':
                    proc_stats['success_count'] += 1
                else:
                    proc_stats['error_count'] += 1

    def complete_tracking(self) -> Measurements:
        """
        Schließt die Performance-Messung ab und speichert die Ergebnisse.
        
        Returns:
            Die gesammelten Performance-Metriken
        """
        self.measurements['total_duration'] = time.time() - self.start_time
        if not self.measurements.get('error'):
            self.measurements['status'] = 'success'
        
        # Konvertiere set zu list für JSON-Serialisierung
        resources: ResourceInfo = self.measurements['resources']
        resources['models_used'] = resources['models_used']
        
        # Persistiere die Messung in MongoDB (Variante B). Löst die frühere
        # JSON-Datei logs/performance.json ab, die nie zuverlässig befüllt wurde.
        # Die Aufbewahrung wird über einen TTL-Index im Repository geregelt.
        try:
            # Erstelle einen neuen Log-Eintrag mit flacher Struktur
            new_log = {
                'timestamp': self.measurements['timestamp'],
                'process_id': self.measurements['process_id'],
                'processor': self.processor_name,  # Wichtig: Flache Struktur für den Prozessor-Namen
                'status': self.measurements['status'],
                'async_processing': self.async_processing,  # Wichtig: Flache Struktur für async_processing
                'from_cache': self.from_cache,
                'no_model': self.no_model,
                
                # Event-Metadaten, falls vorhanden
                'event': self.measurements.get('event', ''),
                'track': self.measurements.get('track', ''),
                'session': self.measurements.get('session', ''),
                # Kennungen des Aufrufers; leeres Dict, wenn keine gesendet wurden.
                'correlation': dict(self.measurements.get('correlation') or {}),
                
                'total_duration': self.measurements['total_duration'],
                'endpoint': self.measurements['endpoint'],
                # Wichtige Felder direkt in der Hauptebene
                'client_ip': self.measurements['client_info']['ip'],
                'client_user_agent': self.measurements['client_info']['user_agent'],
                # Verschachtelte Daten werden als measurements gespeichert
                'measurements': {
                    'operations': self.measurements['operations'],
                    'processors': self.measurements['processors'],
                    'resources': self.measurements['resources'],
                },
                'error': self.measurements['error']
            }
            
            # Debug-Log für die Event-Metadaten hinzufügen
            self.logger.debug(
                f"Event-Metadaten in Logs geschrieben: event={self.measurements.get('event')}, "
                f"track={self.measurements.get('track')}, session={self.measurements.get('session')}",
                extra={
                    'process_id': self.process_id
                }
            )
            
            # Lazy-Import vermeidet Import-Zyklen und hält den Tracker nutzbar,
            # auch wenn MongoDB (noch) nicht verfügbar ist (record() wirft nie).
            from src.core.mongodb import get_metrics_repository
            get_metrics_repository().record(new_log)
        except Exception as e:
            self.logger.error(f"Fehler beim Speichern der Performance-Messung: {e}")
        
        return self.measurements

    def _calculate_llm_cost(self, llms: List[LLMMetrics]) -> float:
        """
        Berechnet die Kosten für LLM-Nutzung.
        
        Args:
            llms: Liste von LLM-Informationen
            
        Returns:
            Berechnete Kosten
        """
        total_tokens = sum(llm.tokens for llm in llms)
        return total_tokens * 0.0001  # Standardkosten pro Token

    def _calculate_llm_cost_from_result(self, result: Any) -> float:
        """
        Berechnet die LLM-Kosten aus einem Ergebnis.
        
        Args:
            result: Ergebnis eines LLM-Aufrufs
            
        Returns:
            Berechnete Kosten
        """
        if hasattr(result, 'requests') and result.requests is not None:
            total_tokens = sum(req.tokens for req in result.requests)
            return total_tokens * 0.0001
        elif hasattr(result, 'llm_info') and result.llm_info is not None:
            total_tokens = sum(req.tokens for req in result.llm_info.requests)
            return total_tokens * 0.0001
        elif isinstance(result, dict) and 'tokens' in result:
            perf_result = cast(PerformanceResult, result)
            cost = float(perf_result['tokens']) * 0.0001
            self.logger.info(
                "LLM-Kosten berechnet",
                extra={
                    'process_id': self.process_id,
                    'processor_name': 'cost_calculator',
                    'tokens': perf_result['tokens'],
                    'cost': cost
                }
            )
            return cost
        return 0.0

# Globaler Performance-Tracker für den aktuellen Thread
_performance_trackers = threading.local()

def get_performance_tracker(process_id: Optional[str] = None) -> Optional[PerformanceTracker]:
    """
    Gibt den Performance-Tracker für den aktuellen Thread zurück.
    
    Args:
        process_id (str, optional): Process-ID für einen neuen Tracker
        
    Returns:
        Optional[PerformanceTracker]: Der aktuelle Performance-Tracker oder None
    """
    if not hasattr(_performance_trackers, 'tracker'):
        if process_id:
            _performance_trackers.tracker = PerformanceTracker(process_id)
        else:
            return None
    return _performance_trackers.tracker

def mark_no_model() -> None:
    """
    Vermerkt am Tracker des aktuellen Threads, dass dieser Weg ohne Modell arbeitet.

    Nur so gilt ein Lauf ohne Modell-Aufruf als „kostenlos" und nicht als „Preis
    unbekannt". Laeuft spaeter doch ein Modell (z. B. eine Vorlage nach der
    Extraktion), zaehlen dessen Aufrufe — der Vermerk gilt nur fuer Laeufe ganz
    ohne Aufruf. No-op ohne Tracker.
    """
    tracker = get_performance_tracker()
    if tracker is not None:
        tracker.set_no_model(True)


def clear_performance_tracker():
    """Entfernt den Performance-Tracker für den aktuellen Thread."""
    if hasattr(_performance_trackers, 'tracker'):
        delattr(_performance_trackers, 'tracker') 