"""
@fileoverview Base Models - Fundamental dataclasses for API responses and processing info

@description
Base types and interfaces for Common Secretary Services. This file defines the
fundamental dataclasses used by all processors and API routes.

Important classes:
- BaseResponse: Base class for all API responses with standardized format
- ErrorInfo: Structured error information
- RequestInfo: Information about a processing request
- ProcessInfo: Information about a processing process (including LLM tracking)
- ProcessingLogger: Protocol for logger interface

All response classes follow the standardized format:
- status: ProcessingStatus
- request: RequestInfo
- process: ProcessInfo (with LLM tracking)
- error: ErrorInfo (optional)
- data: Processor-specific data

@module core.models.base

@exports
- BaseResponse: Dataclass - Base class for all API responses
- ErrorInfo: Dataclass - Error information
- RequestInfo: Dataclass - Request information
- ProcessInfo: Dataclass - Process information with LLM tracking
- ProcessingLogger: Protocol - Logger interface

@usedIn
- src.processors.*: All processors inherit from BaseResponse
- src.api.routes.*: All API routes use BaseResponse format
- src.core.models.*: Specific response classes inherit from BaseResponse

@dependencies
- Standard: dataclasses - Dataclass definitions
- Standard: typing - Type annotations
- Internal: src.core.models.enums - ProcessingStatus
- Internal: src.core.models.llm - LLMInfo
"""
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional
from datetime import datetime
from .enums import ProcessingStatus
from .llm import LLMInfo

@dataclass
class ProcessingLogger:
    """Logger Interface für die Verarbeitung"""
    def debug(self, message: str, **kwargs: Any) -> None: ...
    def info(self, message: str, **kwargs: Any) -> None: ...
    def warning(self, message: str, **kwargs: Any) -> None: ...
    def error(self, message: str, **kwargs: Any) -> None: ...

# Diagnosefelder, die nie in API-Antworten, Webhooks oder Job-Dokumenten stehen duerfen (AP-05, M3).
INTERNAL_DETAIL_KEYS = frozenset({"traceback", "stack_trace", "stacktrace"})


def strip_internal_details(details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Entfernt Stacktrace-Felder aus Fehlerdetails. Der Stacktrace gehoert ins Log."""
    if not details:
        return {}
    return {key: value for key, value in details.items() if key not in INTERNAL_DETAIL_KEYS}


@dataclass
class ErrorInfo:
    """Fehlerinformationen für API-Responses"""
    code: str
    message: str
    details: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validiert die Felder nach der Initialisierung."""
        if not self.code.strip():
            raise ValueError("Error code must not be empty")
        if not self.message.strip():
            raise ValueError("Error message must not be empty")

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert die Error-Info in ein Dictionary."""
        return {
            'code': self.code,
            'message': self.message,
            'details': strip_internal_details(self.details)
        }

@dataclass
class RequestInfo:
    """Informationen über eine Verarbeitungsanfrage"""
    processor: str
    timestamp: str
    parameters: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validiert die Felder nach der Initialisierung."""
        if not self.processor.strip():
            raise ValueError("Processor must not be empty")
        if not self.timestamp.strip():
            raise ValueError("Timestamp must not be empty")

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert die Request-Info in ein Dictionary."""
        return {
            'processor': self.processor,
            'timestamp': self.timestamp,
            'parameters': self.parameters
        }

@dataclass
class ProcessInfo:
    """Informationen über einen Verarbeitungsprozess"""
    id: str
    main_processor: str
    started: str
    sub_processors: List[str] = field(default_factory=list)
    completed: Optional[str] = None
    duration: Optional[float] = None
    llm_info: Optional[LLMInfo] = field(default_factory=lambda: LLMInfo())
    is_from_cache: bool = False
    cache_key: Optional[str] = None

    def __post_init__(self) -> None:
        """Validiert die Felder nach der Initialisierung."""
        if not self.id.strip():
            raise ValueError("Process ID must not be empty")
        if not self.main_processor.strip():
            raise ValueError("Main processor must not be empty")
        if not self.started.strip():
            raise ValueError("Start timestamp must not be empty")
        if self.completed is not None and not self.completed.strip():
            raise ValueError("Completion timestamp must not be empty if provided")
        if self.duration is not None and self.duration < 0:
            raise ValueError("Duration must be non-negative if provided")

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert die Process-Info in ein Dictionary."""
        # Explizit typisiertes Dictionary
        result: Dict[str, Any] = {
            'id': self.id,
            'main_processor': self.main_processor,
            'started': self.started,
            'sub_processors': self.sub_processors,
            'completed': self.completed,
            'duration': self.duration,
            'is_from_cache': self.is_from_cache,
            'cache_key': self.cache_key
        }
        
        if self.llm_info:
            result['llm_info'] = self.llm_info.to_dict()
            
        return result

@dataclass(frozen=True)
class BaseResponse:
    """Basis-Klasse für alle API-Responses"""
    request: RequestInfo = field(default_factory=lambda: RequestInfo(
        processor="base",
        timestamp=datetime.now().isoformat()
    ))
    process: Optional[ProcessInfo] = None  # Wird automatisch vom BaseProcessor gesetzt
    status: ProcessingStatus = ProcessingStatus.PENDING
    error: Optional[ErrorInfo] = None
    data: Any = None

    def __post_init__(self) -> None:
        """Validiert die Basis-Response."""
        pass
    
    @classmethod
    def create(cls, data: Any = None, **kwargs: Any) -> 'BaseResponse':
        """Erstellt eine neue Response mit automatischer ProcessInfo-Übertragung."""
        # Hole die ProcessInfo vom aktuellen BaseProcessor
        from src.processors.base_processor import BaseProcessor
        if not kwargs.get('process') and hasattr(BaseProcessor, 'get_current_process_info'):
            kwargs['process'] = BaseProcessor.get_current_process_info()
        if data is not None:
            kwargs['data'] = data
        return cls(**kwargs)

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert die Response in ein Dictionary."""
        process_dict = self.process.to_dict() if self.process else None
            
        result: Dict[str, Any] = {
            'status': self.status.value,
            'request': self.request.to_dict() if self.request else None,
            'process': process_dict,
            'error': self.error.to_dict() if self.error else None,
            'data': self.data.to_dict() if hasattr(self.data, 'to_dict') else self.data
        }
        # Verbrauch der laufenden Anfrage bzw. des laufenden Jobs — dieselbe Quelle
        # wie der Metrik-Eintrag. Ohne laufende Messung (Tests, Skripte) fehlt der
        # Block; ein leerer waere eine Behauptung ueber einen Verbrauch.
        from src.core.llm.usage_block import current_usage
        usage = current_usage()
        if usage is not None:
            result['usage'] = usage
        return result

    def set_completed(self) -> None:
        """Markiert den Prozess als abgeschlossen."""
        if self.process:
            object.__setattr__(self.process, 'completed', datetime.now().isoformat())
        object.__setattr__(self, 'status', ProcessingStatus.SUCCESS)

    def set_error(self, error: ErrorInfo) -> None:
        """Setzt die Fehlerinformation."""
        object.__setattr__(self, 'error', error)
        object.__setattr__(self, 'status', ProcessingStatus.ERROR) 