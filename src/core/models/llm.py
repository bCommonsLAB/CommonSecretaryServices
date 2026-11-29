"""
@fileoverview LLM Models - Dataclasses for Language Model interactions and tracking

@description
Models for Language Model (LLM) interactions. This file defines dataclasses for tracking
and managing LLM API calls.

Main classes:
- LLModel: Basic information about LLM usage (model, duration, tokens)
- LLMRequest: Detailed information about a single LLM request
- LLMInfo: Central tracking class that collects all LLM requests

Features:
- Validation of all fields in __post_init__
- Serialization to dictionary (to_dict)
- Request aggregation (merge, add_request)
- Calculation of total tokens, duration, request count

@module core.models.llm

@exports
- LLModel: Dataclass - Basic LLM information
- LLMRequest: Dataclass - Detailed request information
- LLMInfo: Dataclass - Central tracking class for LLM usage

@usedIn
- src.core.models.base: ProcessInfo uses LLMInfo for LLM tracking
- src.processors.*: All processors use LLMRequest/LLMInfo for tracking
- src.utils.transcription_utils: Creates LLMRequest for Whisper transcription
- All modules using LLM APIs: Track usage via LLMInfo

@dependencies
- Standard: dataclasses - Dataclass definitions
- Standard: datetime - Timestamps
- Internal: src.core.validation - Validation functions
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Dict, Any, Optional, Union, cast

from ..validation import (
    is_non_empty_str, is_non_negative,
    is_positive, is_valid_iso_date
)

# Abrechnungseinheiten eines Aufrufs (LLMRequest.unit, Block ``usage``).
UNIT_TOKENS = "tokens"
UNIT_PAGES = "pages"
UNIT_SECONDS = "seconds"


@dataclass(frozen=True)
class LLModel:
    """
    Informationen über die Nutzung eines Language Models.
    
    Attributes:
        model: Name des verwendeten Modells (z.B. 'gpt-4')
        duration: Verarbeitungsdauer in Millisekunden
        tokens: Anzahl der verarbeiteten Tokens
        timestamp: Zeitstempel der LLM-Nutzung (ISO 8601)
    """
    model: str
    duration: float
    tokens: int
    timestamp: str = field(
        default_factory=lambda: datetime.now().isoformat()
    )

    def __post_init__(self) -> None:
        """Validiert die Felder nach der Initialisierung."""
        if not self.model.strip():
            raise ValueError("Model name must not be empty")
        if self.duration < 0:
            raise ValueError("Duration must be non-negative")
        if self.tokens <= 0:
            raise ValueError("Tokens must be positive")
        if not is_valid_iso_date(self.timestamp):
            raise ValueError("timestamp muss ein gültiges ISO 8601 Datum sein")

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert das Model in ein Dictionary."""
        return {
            "model": self.model,
            "duration": self.duration,
            "tokens": self.tokens,
            "timestamp": self.timestamp
        }

@dataclass(frozen=True)
class LLMRequest:
    """
    Informationen über einen einzelnen LLM-Request.
    
    Attributes:
        model: Name des verwendeten Modells
        purpose: Zweck der Anfrage (z.B. 'transcription', 'translation')
        tokens: Anzahl der verwendeten Tokens
        duration: Verarbeitungsdauer in Millisekunden
        processor: Name des aufrufenden Processors
        cost: Kosten in USD (0.0 wenn der Provider keine Zahl liefert)
        timestamp: Zeitstempel der Anfrage (ISO 8601)
        prompt_tokens: Eingabe-Tokens laut Provider-usage (None = nicht gemeldet)
        completion_tokens: Ausgabe-Tokens laut Provider-usage (None = nicht gemeldet)
        pages: Abgerechnete Seiten (OCR); None = der Aufruf rechnet nicht nach Seiten
        seconds: Abgerechnete Sekunden (Transkription nach Dauer); None = nicht nach Dauer
        failed: True = der Aufruf ist gescheitert; der Verbrauch ist trotzdem angefallen
    """
    model: str
    purpose: str
    tokens: int
    duration: float
    processor: str
    # Default 0.0: ältere Aufrufer und Provider ohne Cost-Feld bleiben gültig.
    cost: float = 0.0
    timestamp: str = field(
        default_factory=lambda: datetime.now().isoformat()
    )
    # None heisst „der Provider hat die Aufteilung nicht gemeldet" — nie schätzen.
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    # Abrechnungsgroesse neben den Tokens. None heisst „rechnet nicht so ab".
    pages: Optional[int] = None
    seconds: Optional[float] = None
    failed: bool = False

    @property
    def unit(self) -> str:
        """Abrechnungseinheit des Aufrufs: pages, seconds oder tokens."""
        if self.pages is not None:
            return UNIT_PAGES
        if self.seconds is not None:
            return UNIT_SECONDS
        return UNIT_TOKENS

    def __post_init__(self) -> None:
        """Validiert die Felder nach der Initialisierung."""
        if not is_non_empty_str(self.model):
            raise ValueError("model darf nicht leer sein")
        if not is_non_empty_str(self.purpose):
            raise ValueError("purpose darf nicht leer sein")
        # 0 ist gueltig: Modelle mit Abrechnung nach Dauer oder Seiten melden keine
        # Tokens. Eine erfundene 1 stand sonst als Verbrauch in der Metrik.
        if not is_non_negative(self.tokens):
            raise ValueError("tokens muss nicht-negativ sein")
        if not is_non_negative(self.duration):
            raise ValueError("duration muss nicht-negativ sein")
        if not is_non_negative(self.cost):
            raise ValueError("cost muss nicht-negativ sein")
        if not is_valid_iso_date(self.timestamp):
            raise ValueError("timestamp muss ein gültiges ISO 8601 Datum sein")
        if self.prompt_tokens is not None and self.prompt_tokens < 0:
            raise ValueError("prompt_tokens muss nicht-negativ sein")
        if self.completion_tokens is not None and self.completion_tokens < 0:
            raise ValueError("completion_tokens muss nicht-negativ sein")
        if self.pages is not None and self.pages < 0:
            raise ValueError("pages muss nicht-negativ sein")
        if self.seconds is not None and self.seconds < 0:
            raise ValueError("seconds muss nicht-negativ sein")

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert den Request in ein Dictionary."""
        result: Dict[str, Any] = {
            "model": self.model,
            "purpose": self.purpose,
            "tokens": self.tokens,
            "duration": self.duration,
            "processor": self.processor,
            "cost": self.cost,
            "timestamp": self.timestamp
        }
        # Nur ausgeben, wenn gemeldet: bestehende Verbraucher sehen kein neues Feld
        # mit erfundenem Wert.
        if self.prompt_tokens is not None:
            result["prompt_tokens"] = self.prompt_tokens
        if self.completion_tokens is not None:
            result["completion_tokens"] = self.completion_tokens
        if self.pages is not None:
            result["pages"] = self.pages
        if self.seconds is not None:
            result["seconds"] = self.seconds
        if self.failed:
            result["failed"] = True
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LLMRequest":
        """Stellt einen Request aus einem Dict her. Fehlendes cost -> 0.0."""
        kwargs: Dict[str, Any] = {
            "model": str(data["model"]),
            "purpose": str(data["purpose"]),
            "tokens": int(data["tokens"]),
            "duration": float(data["duration"]),
            "processor": str(data["processor"]),
            "cost": float(data.get("cost", 0.0) or 0.0),
        }
        timestamp = data.get("timestamp")
        if timestamp:
            kwargs["timestamp"] = str(timestamp)
        for key in ("prompt_tokens", "completion_tokens"):
            if data.get(key) is not None:
                kwargs[key] = int(data[key])
        if data.get("pages") is not None:
            kwargs["pages"] = int(data["pages"])
        if data.get("seconds") is not None:
            kwargs["seconds"] = float(data["seconds"])
        if data.get("failed") is True:
            kwargs["failed"] = True
        return cls(**kwargs)

@dataclass(frozen=True)
class LLMInfo:
    """
    Zentrale Tracking-Klasse für LLM-Nutzung.
    Sammelt alle LLM-Requests aus verschiedenen Prozessoren.
    
    Attributes:
        requests: Liste aller LLM-Requests
    """
    requests: List[LLMRequest] = field(default_factory=list)
    
    @property
    def requests_count(self) -> int:
        """Anzahl der Requests."""
        return len(self.requests)
        
    @property
    def total_tokens(self) -> int:
        """Gesamtanzahl der Tokens."""
        return sum(r.tokens for r in self.requests)
        
    @property
    def total_duration(self) -> float:
        """Gesamtdauer in Millisekunden."""
        return sum(r.duration for r in self.requests)

    @property
    def total_cost(self) -> float:
        """Summe der Kosten in USD über alle Requests."""
        return sum(r.cost for r in self.requests)

    def merge(self, other: 'LLMInfo') -> 'LLMInfo':
        """
        Führt zwei LLMInfo Objekte zusammen.
        
        Args:
            other: Anderes LLMInfo Objekt
            
        Returns:
            Neues LLMInfo Objekt mit kombinierten Requests
        """
        return LLMInfo(requests=[*self.requests, *other.requests])

    def add_request(self, request: Union[LLMRequest, List[LLMRequest]]) -> 'LLMInfo':
        """
        Fügt einen oder mehrere Requests hinzu.
        
        Args:
            request: Einzelner Request oder Liste von Requests
            
        Returns:
            Neues LLMInfo Objekt mit hinzugefügten Requests
        """
        if isinstance(request, list):
            merged_requests: List[LLMRequest] = [*self.requests, *request]
        else:
            merged_requests = [*self.requests, request]
            
        return LLMInfo(requests=merged_requests)

    def to_dict(self) -> Dict[str, Any]:
        """Konvertiert die LLM-Info in ein Dictionary."""
        return {
            'requests': [req.to_dict() for req in self.requests],
            'requests_count': self.requests_count,
            'total_tokens': self.total_tokens,
            'total_duration': self.total_duration,
            'total_cost': self.total_cost,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LLMInfo":
        """Stellt LLMInfo aus einem Dict her. Unbekannte Keys werden ignoriert."""
        raw_requests_any: Any = data.get("requests") or []
        requests: List[LLMRequest] = []
        if isinstance(raw_requests_any, list):
            typed_list = cast(List[object], raw_requests_any)
            for entry in typed_list:
                if isinstance(entry, dict):
                    requests.append(LLMRequest.from_dict(cast(Dict[str, Any], entry)))
        return cls(requests=requests) 