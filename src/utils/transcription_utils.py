"""
@fileoverview Transcription Utilities - Whisper transcription and text transformation

@description
Utilities for transcription and transformation of text. This file provides the
WhisperTranscriber class used for transcribing audio files with the OpenAI Whisper API.

Main functionality:
- WhisperTranscriber: Transcribes audio segments with Whisper API
- Segment-based transcription for large audio files
- LLM request tracking for transcription operations
- Integration with BaseProcessor for hierarchical tracking

Features:
- Asynchronous transcription of multiple segments
- Automatic segmentation of large audio files
- LLM tracking per segment
- Error handling and retry logic
- Debug mode for transcription details

@module utils.transcription_utils

@exports
- WhisperTranscriber: Class - Whisper transcription class
- AudioSegmentProtocol: Protocol - Protocol for audio segments
- TemplateFieldDefinition: Dataclass - Template field definition

@usedIn
- src.processors.audio_processor: Uses WhisperTranscriber for audio transcription
- src.processors.video_processor: Uses WhisperTranscriber for video audio transcription
- src.processors.transformer_processor: Uses WhisperTranscriber for template processing

@dependencies
- External: openai - OpenAI Whisper API
- External: pydantic - Data validation
- Internal: src.utils.logger - ProcessingLogger
- Internal: src.processors.base_processor - BaseProcessor for LLM tracking
- Internal: src.core.models.audio - Audio models (TranscriptionResult, etc.)
- Internal: src.core.models.llm - LLMRequest for tracking
"""
from typing import (
    Dict, 
    List, 
    Optional, 
    Union, 
    Any,
    cast as type_cast,
    Protocol,
    Coroutine,
    Tuple
)
from pathlib import Path
import time
import io
import json
import asyncio
import traceback
from datetime import datetime
import re
from dataclasses import dataclass
import dataclasses

from openai import OpenAI
from openai.types.audio.transcription_verbose import TranscriptionVerbose
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from pydantic import Field

from src.utils.logger import ProcessingLogger
from src.core.models.transformer import (
    TranslationResult, TransformationResult, TemplateField, TemplateFields
)
from src.core.models.llm import LLMRequest
from src.core.models.enums import OutputFormat
from src.core.models.audio import (
    AudioSegmentInfo, Chapter, ChunkTranslation, TranscriptionResult, TranscriptionSegment
)
from src.core.exceptions import ProcessingError
from src.processors.base_processor import BaseProcessor
from src.core.llm import LLMConfigManager, UseCase
from src.core.llm.transcription_context import TranscriptionContext
from src.core.llm.transcription_quality import reported_language, segments_from_response
from src.core.llm.protocols import LLMProvider

# Type-Definitionen
FieldType = tuple[Union[type[str], type[None]], Field]

class AudioSegmentProtocol(Protocol):
    """Protocol für AudioSegment Typisierung."""
    @classmethod
    def from_file(
        cls,
        file: Union[str, io.BytesIO],
        format: Optional[str] = None,
        codec: Optional[str] = None,
        parameters: Optional[List[str]] = None,
        start_second: Optional[float] = None,
        duration: Optional[float] = None,
        **kwargs: Any
    ) -> Any: ...
    
    def export(self, out_f: Union[str, io.BytesIO], format: str, parameters: Optional[List[str]] = None, **kwargs: Any) -> Any: ...
    def __len__(self) -> int: ...

# Typ-Alias für AudioSegment
AudioSegmentType = AudioSegmentProtocol

@dataclass
class TemplateFieldDefinition:
    """Definition eines Template-Feldes."""
    description: str
    max_length: int = 5000
    default: Optional[str] = None


def translation_decision(
    source_language: str,
    target_language: str,
    translate: bool,
    expected_languages: List[str],
) -> Tuple[bool, str]:
    """
    Entscheidet, ob ein Stueck nach dem Transkribieren uebersetzt wird.

    Fuer ein Transkript als Abbild der Wirklichkeit ist eine Uebersetzung falsch.
    Am Pruef-Transkript (de/it gemischt) liess der Dienst ganze Stuecke uebersetzen,
    sobald das Modell fuer sie genau eine fremde Sprache meldete. Deshalb:

    - ``translate=False``: nie uebersetzen.
    - Sprache steht in ``expected_languages`` (Feld ``languages``): nicht uebersetzen —
      wer Deutsch und Italienisch erwartet, will die italienischen Teile italienisch.
    - Sonst wie bisher: uebersetzen, wenn Quelle und Ziel verschieden sind.

    Returns:
        (uebersetzen, Grund) — der Grund steht im Log, wenn nicht uebersetzt wird
    """
    if source_language == target_language:
        return False, "Quelle gleich Ziel"
    if not translate:
        return False, "translate=false"
    if source_language in expected_languages:
        return False, f"'{source_language}' steht in languages"
    return True, "Quelle weicht vom Ziel ab"


class WhisperTranscriber:
    """Klasse für die Interaktion mit GPT-4."""
    
    def __init__(self, config: Dict[str, Any], processor: BaseProcessor[Any], logger: Optional[ProcessingLogger] = None) -> None:
        """
        Initialisiert den WhisperTranscriber.
        
        Args:
            config: Konfiguration für den Transcriber
            processor: BaseProcessor für LLM-Request Tracking
            logger: Optional, Logger für Debug-Ausgaben
        """
        self.config: Dict[str, Any] = config
        self.processor: BaseProcessor[Any] = processor
        self._logger: Optional[ProcessingLogger] = logger
        
        # Verwende konfigurierte Verzeichnisse oder Fallback zu processor-spezifischen Verzeichnissen
        # Anmerkung: In der config.yaml sollten für jeden Prozessor temp_dir und debug_dir definiert sein
        
        # Debugging-Verzeichnis
        debug_dir_str = config.get('debug_dir')
        if debug_dir_str is not None:
            self.debug_dir: Path = Path(str(debug_dir_str))
        else:
            # Fallback zu processor.temp_dir/debug
            temp_dir_str = config.get('temp_dir')
            if temp_dir_str is not None:
                self.debug_dir = Path(str(temp_dir_str)) / "debug"
            else:
                # Letzter Fallback - sollte eigentlich nie auftreten
                from src.core.config import Config
                app_config = Config()
                cache_base = Path(app_config.get('cache', {}).get('base_dir', './cache'))
                self.debug_dir = cache_base / "default" / "debug"
        
        # Temporäres Verzeichnis
        temp_dir_str = config.get('temp_dir')
        if temp_dir_str is not None:
            self.temp_dir: Path = Path(str(temp_dir_str))
        else:
            # Letzter Fallback - sollte eigentlich nie auftreten
            from src.core.config import Config
            app_config = Config()
            cache_base = Path(app_config.get('cache', {}).get('base_dir', './cache'))
            self.temp_dir = cache_base / "default"
        
        # LLM Provider-Konfiguration laden
        self.llm_config_manager = LLMConfigManager()
        self.provider: Optional[LLMProvider] = None
        self.model: str = config.get('model', 'whisper-1')
        
        # Versuche Provider für Transcription zu laden
        try:
            # Config immer frisch laden, damit Dashboard-Aenderungen wirksam werden
            self.llm_config_manager.reload_config()
            self.provider = self.llm_config_manager.get_provider_for_use_case(UseCase.TRANSCRIPTION)
            configured_model = self.llm_config_manager.get_model_for_use_case(UseCase.TRANSCRIPTION)
            if configured_model:
                self.model = configured_model
            if self._logger:
                self._logger.info(f"Transcription-Modell: {self.model} (Provider: {type(self.provider).__name__})")
        except Exception as e:
            # Fallback auf direkten OpenAI-Client wenn Provider nicht verfügbar
            if self._logger:
                self._logger.warning(f"LLM Provider nicht verfügbar, verwende Fallback: {str(e)}")
            self.provider = None
        
        # Initialisiere Client
        if self.provider:
            self.client = self.provider.get_client()
        else:
            # Fallback auf direkten OpenAI-Client
            api_key = config.get('openai_api_key')
            if not api_key:
                raise ValueError("OpenAI API-Key nicht gefunden in Konfiguration")
            self.client: OpenAI = OpenAI(api_key=api_key)
        
        self.batch_size: int = config.get('batch_size', 10)
        self.temperature: float = config.get('temperature', 0.7)
        
        # Stelle sicher dass die Verzeichnisse existieren
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    def _get_model_token_limit(self, model: str) -> int:
        """
        Gibt das Token-Limit für ein Modell zurück.
        
        Args:
            model: Der Modellname (z.B. 'gpt-5.1', 'gpt-4.1', 'gpt-4', 'gpt-3.5-turbo')
            
        Returns:
            Das Token-Limit für das Modell
        """
        # Token-Limits für verschiedene Modelle (in Tokens)
        model_limits: Dict[str, int] = {
            # GPT-5.1 Familie – Kontextfenster laut OpenAI-Doku ~1M Tokens
            # Hinweis: Falls OpenAI die Limits ändert, bitte diesen Wert anpassen.
            'gpt-5.1': 1_047_576,
            # GPT-4.1 Familie
            'gpt-4.1': 1_047_576,
            'gpt-4': 8_192,
            'gpt-4-turbo': 128_000,
            'gpt-4o': 128_000,
            'gpt-3.5-turbo': 16_385,
            'gpt-3.5-turbo-16k': 16_385,
            'gpt-4.1-mini': 1_047_576,
        }
        
        # Prüfe exakte Übereinstimmung
        if model in model_limits:
            return model_limits[model]
        
        # Fallback: Prüfe Präfixe
        if model.startswith('gpt-5.1'):
            return 1_047_576
        if model.startswith('gpt-4.1'):
            return 1_047_576
        elif model.startswith('gpt-4'):
            return 128_000  # Konservativer Fallback für GPT-4 Varianten
        elif model.startswith('gpt-3.5'):
            return 16_385
        
        # Sehr konservativer Fallback
        return 8_192

    def _estimate_tokens(self, text: str) -> int:
        """
        Schätzt die Token-Anzahl für einen Text.
        Verwendet eine verbesserte Schätzung basierend auf Zeichenanzahl.
        
        Args:
            text: Der zu schätzende Text
            
        Returns:
            Geschätzte Token-Anzahl
        """
        if not text:
            return 0
        
        # Konservative Token-Schätzung:
        # - Für englischen Text: ~4 Zeichen pro Token
        # - Für deutschen Text: ~2.5-3 Zeichen pro Token (längere Wörter)
        # - Für JSON/Code: ~2 Zeichen pro Token (mehr Sonderzeichen)
        # WICHTIG:
        # Unsere erste Heuristik hat in der Praxis die Token-Anzahl UNTERschätzt
        # (z.B. 677985 geschätzte Tokens vs. 1175388 gemeldete Tokens vom Modell).
        # Daher bauen wir hier bewusst einen starken Sicherheitsfaktor ein.
        
        # Zähle Wörter und Zeichen für bessere Schätzung
        words = len(text.split())
        chars = len(text)
        
        # Wenn viele Wörter vorhanden sind, verwende Wort-basierte Schätzung
        if words > 100:
            # Basis-Schätzung: ~1.5 Tokens pro Wort
            base_estimate = int(words * 1.5)
        else:
            # Zeichen-basierte Schätzung: ~2.5 Zeichen pro Token
            base_estimate = int(chars / 2.5)
        
        # Sicherheitsfaktor:
        # In der Praxis lagen wir um ca. Faktor 1.7 daneben (untere Schätzung).
        # Wir verdoppeln deshalb die Schätzung, um auf der SICHEREN Seite zu sein.
        safety_factor: float = 2.0
        token_estimate = int(base_estimate * safety_factor)
        
        return max(token_estimate, 1)  # Mindestens 1 Token

    def _truncate_text_to_fit_limit(
        self,
        text: str,
        system_prompt: str,
        user_prompt_template: str,
        model: str,
        logger: Optional[ProcessingLogger] = None
    ) -> Tuple[str, bool, int]:
        """
        Kürzt den Text, damit er in das Token-Limit des Modells passt.
        
        Args:
            text: Der zu kürzende Text
            system_prompt: Der System-Prompt (wird nicht gekürzt)
            user_prompt_template: Der User-Prompt-Template (ohne den Text)
            model: Das verwendete Modell
            logger: Optional, Logger für Debug-Ausgaben
            
        Returns:
            Tuple aus:
            - Gekürzter Text
            - True wenn Text gekürzt wurde, False sonst
            - Anzahl der entfernten Zeichen
        """
        # Token-Limit für das Modell
        model_limit = self._get_model_token_limit(model)
        
        # Schätze Token-Anzahl für System-Prompt und User-Prompt-Template
        system_tokens = self._estimate_tokens(system_prompt)
        template_tokens = self._estimate_tokens(user_prompt_template)
        
        # Reserve für Response (konservativ: 5000 Tokens)
        response_reserve = 5000
        
        # Verfügbare Tokens für den Text
        available_tokens = model_limit - system_tokens - template_tokens - response_reserve
        
        # Sicherheitspuffer (20% statt 10% für mehr Sicherheit)
        # Dies stellt sicher, dass wir definitiv unter dem Limit bleiben
        available_tokens = int(available_tokens * 0.8)
        
        # Schätze Token-Anzahl für den Text
        text_tokens = self._estimate_tokens(text)
        
        if text_tokens <= available_tokens:
            # Text passt, keine Kürzung nötig
            return text, False, 0
        
        # Text muss gekürzt werden
        # Berechne maximale Zeichenanzahl (sehr konservativ: ~2.5 Zeichen pro Token)
        # Dies stellt sicher, dass wir definitiv unter dem Token-Limit bleiben
        max_chars = int(available_tokens * 2.5)  # Sehr konservative Schätzung
        
        # Kürze Text (behalte Anfang)
        truncated_text = text[:max_chars]
        removed_chars = len(text) - len(truncated_text)
        
        # Iterative Anpassung: Prüfe ob gekürzter Text wirklich passt
        # Wenn nicht, kürze weiter (mit größerem Schritt)
        truncated_tokens = self._estimate_tokens(truncated_text)
        iteration = 0
        max_iterations = 10  # Verhindere Endlosschleife
        while truncated_tokens > available_tokens and len(truncated_text) > 100 and iteration < max_iterations:
            # Kürze um weitere 15% (größerer Schritt für schnelleres Konvergieren)
            truncate_factor = 0.85
            max_chars = int(len(truncated_text) * truncate_factor)
            truncated_text = text[:max_chars]
            removed_chars = len(text) - len(truncated_text)
            truncated_tokens = self._estimate_tokens(truncated_text)
            iteration += 1
        
        if logger:
            final_truncated_tokens = self._estimate_tokens(truncated_text)
            total_estimated_tokens = system_tokens + template_tokens + final_truncated_tokens
            logger.warning(
                "Text wurde gekürzt, um Token-Limit einzuhalten",
                model=model,
                model_limit=model_limit,
                original_text_length=len(text),
                original_text_tokens=text_tokens,
                truncated_text_length=len(truncated_text),
                truncated_text_tokens=final_truncated_tokens,
                removed_chars=removed_chars,
                system_tokens=system_tokens,
                template_tokens=template_tokens,
                available_tokens=available_tokens,
                total_estimated_tokens=total_estimated_tokens,
                tokens_under_limit=model_limit - total_estimated_tokens
            )
        
        return truncated_text, True, removed_chars

    def create_llm_request(
        self,
        purpose: str,
        tokens: int,
        duration: float,
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        user_prompt: Optional[str] = None,
        response: Optional[ChatCompletion] = None,
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None,
        cost: float = 0.0,
        source: Optional[LLMRequest] = None,
        failed: bool = False,
    ) -> LLMRequest:
        """
        Zentrale Methode für LLMRequest-Erstellung, Tracking und Debug-Logging.
        
        Args:
            purpose: Zweck des Requests (z.B. 'transcription', 'translation')
            tokens: Anzahl der verwendeten Tokens
            duration: Dauer in Millisekunden
            model: Optional, zu verwendendes Modell (default: self.model)
            system_prompt: Optional, verwendeter System-Prompt
            user_prompt: Optional, verwendeter User-Prompt
            response: Optional, die vollständige ChatCompletion Response
            logger: Optional, Logger für Debug-Ausgaben
            processor: Optional, Name des aufrufenden Processors
            cost: Optional, Kosten in USD (aus Provider-LLMRequest durchreichen)
            source: Optional, der LLMRequest des Providers. Von ihm kommen die
                Aufteilung der Tokens (Eingabe/Ausgabe) und die Abrechnungsgroesse
                (Seiten, Sekunden) — sie gingen sonst auf diesem Weg verloren.
            failed: True = der Aufruf ist gescheitert, der Verbrauch aber angefallen
            
        Returns:
            LLMRequest: Der erstellte Request
        """
        # Falls der Aufrufer cost=0 lässt, aber eine OpenRouter-Response da ist:
        # cost aus usage nachziehen, damit die Zahl nicht verloren geht.
        effective_cost = float(cost or 0.0)
        if effective_cost <= 0.0 and response is not None:
            from src.core.llm.usage_cost import extract_usage_cost
            effective_cost = extract_usage_cost(getattr(response, "usage", None))

        # Aufteilung der Tokens: vom Provider-Request, sonst aus usage der Antwort.
        # None bleibt None — geschaetzt wird nichts.
        prompt_tokens: Optional[int] = source.prompt_tokens if source is not None else None
        completion_tokens: Optional[int] = source.completion_tokens if source is not None else None
        if source is None and response is not None:
            from src.core.llm.usage_cost import extract_usage_split
            prompt_tokens, completion_tokens = extract_usage_split(getattr(response, "usage", None))

        request = LLMRequest(
            model=model or self.model,
            purpose=purpose,
            tokens=tokens,
            duration=duration,
            processor=processor or self.__class__.__name__,
            cost=effective_cost,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            pages=source.pages if source is not None else None,
            seconds=source.seconds if source is not None else None,
            failed=failed or (source.failed if source is not None else False),
        )

        # Tracking im BaseProcessor 
        self.processor.add_llm_requests([request])

        # Debug-Logging der LLM-Interaktion
        if logger:
            logger.debug(f"LLM Request erstellt",
                purpose=purpose,
                tokens=tokens,
                duration=duration,
                model=request.model,
                processor=request.processor)

        # Speichere zusätzliche Debug-Informationen
        if system_prompt or user_prompt or response:
            try:
                # Verwende das konfigurierte Debug-Verzeichnis
                debug_dir = self.debug_dir / "llm"
                debug_dir.mkdir(parents=True, exist_ok=True)
                
                # Erstelle einen eindeutigen Dateinamen
                timestamp: str = datetime.now().strftime('%Y%m%d_%H%M%S')
                filename: str = f"{timestamp}_{purpose}.json"
                
                # Bereite die Interaktionsdaten vor
                interaction_data: Dict[str, Any] = {
                    'timestamp': datetime.now().isoformat(),
                    'purpose': purpose,
                    'system_prompt': system_prompt,
                    'user_prompt': user_prompt,
                    'response': {
                        'content': response.choices[0].message.content if response and response.choices and response.choices[0].message else None,
                        'usage': {
                            'total_tokens': tokens,
                            'duration_ms': duration
                        }
                    }
                }
                
                # Speichere die Interaktionsdaten
                file_path: Path = debug_dir / filename
                with open(file_path, 'w', encoding='utf-8') as f:
                    json.dump(interaction_data, f, indent=2, ensure_ascii=False)
                    
                if logger:
                    logger.debug("LLM Interaktion gespeichert",
                               file=str(file_path),
                               tokens=tokens)
                    
            except Exception as e:
                if logger:
                    logger.warning("LLM Debug-Informationen konnten nicht gespeichert werden",
                                 error=e)

        return request

    def get_structured_data(
        self,
        system_prompt: str,
        user_prompt: str,
        purpose: str,
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Generische Chat-Completion für strukturierte JSON-Daten ohne Template-Logik.
        
        Verwendet Provider-Abstraktion für Chat-Completion und extrahiert JSON aus der Antwort.
        Entfernt automatisch Markdown-Codeblöcke (```json, ```).
        
        Args:
            system_prompt: System-Prompt für das LLM
            user_prompt: User-Prompt mit den Daten/Anweisungen
            purpose: Zweck des Requests (für Tracking, z.B. "extract_selectors")
            logger: Optional Logger für Debug-Ausgaben
            processor: Optional Name des aufrufenden Processors
            
        Returns:
            Dict[str, Any]: Geparstes JSON-Objekt
            
        Raises:
            ValueError: Wenn keine gültige Antwort oder kein JSON erhalten wurde
            json.JSONDecodeError: Wenn JSON-Parsing fehlschlägt
        """
        if logger:
            logger.info(f"Starte strukturierte Datenextraktion: {purpose}")

        # Verwende Provider für Chat-Completion falls verfügbar
        raw_content: str = ""
        duration: float = 0.0
        
        try:
            chat_provider = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
            if not chat_provider:
                raise ValueError("Chat-Completion Provider nicht verfügbar")
            
            chat_model = self.llm_config_manager.get_model_for_use_case(UseCase.CHAT_COMPLETION) or self.model
            
            # Verwende Provider
            raw_content, llm_request = chat_provider.chat_completion(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                model=chat_model,
                temperature=self.temperature
            )
            
            # Setze duration aus llm_request
            if llm_request:
                duration = llm_request.duration
            
            # LLM-Nutzung zentral tracken
            if llm_request:
                self.create_llm_request(
                    purpose=purpose,
                    tokens=llm_request.tokens,
                    duration=llm_request.duration,
                    model=llm_request.model,
                    cost=llm_request.cost,
                    source=llm_request,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    logger=logger,
                    processor=processor
                )
        except Exception as e:
            # Fallback auf direkten Client-Aufruf
            if logger:
                logger.warning(f"Provider nicht verfügbar für strukturierte Datenextraktion, verwende Fallback: {str(e)}")
            
            # Zeitmessung starten
            start_time: float = time.time()

            # OpenAI Client-Aufruf
            response: ChatCompletion = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                temperature=self.temperature
            )

            # Zeitmessung beenden und Dauer in Millisekunden berechnen
            duration = (time.time() - start_time) * 1000
            
            if not response.choices or not response.choices[0].message:
                raise ValueError("Keine gültige Antwort vom LLM erhalten")

            message: ChatCompletionMessage = response.choices[0].message       
            raw_content = message.content or ""
            
            if not raw_content or not raw_content.strip():
                raise ValueError("Leere Antwort vom LLM erhalten")

            # LLM-Nutzung zentral tracken
            tokens = response.usage.total_tokens if response.usage else 0
            if tokens > 0:
                self.create_llm_request(
                    purpose=purpose,
                    tokens=tokens,
                    duration=duration,
                    model=self.model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    logger=logger,
                    processor=processor
                )
        
        # Validiere und bereinige die LLM-Antwort
        if not raw_content or not raw_content.strip():
            raise ValueError("Leere Antwort vom LLM erhalten")

        # Versuche JSON zu extrahieren (entferne ggf. Markdown-Codeblöcke)
        content = raw_content.strip()
        if content.startswith("```json"):
            content = content[7:]
        if content.startswith("```"):
            content = content[3:]
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        # Versuche JSON zu parsen
        try:
            return json.loads(content)
        except json.JSONDecodeError as e:
            # Fallback: Versuche JSON aus dem Text zu extrahieren (z.B. wenn Text davor/nachher)
            import re
            json_match = re.search(r'\{.*\}', content, re.DOTALL)
            if json_match:
                try:
                    return json.loads(json_match.group())
                except json.JSONDecodeError:
                    pass
            
            error_msg = f"Konnte JSON nicht parsen: {str(e)}. Antwort war: {content[:200]}"
            if logger:
                logger.error(error_msg)
            raise ValueError(error_msg) from e

    def translate_text(
        self,
        text: str,
        source_language: str,
        target_language: str,
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None
    ) -> TranslationResult:
        """
        Übersetzt Text in die Zielsprache mit GPT-4.
        
        Args:
            text: Der zu übersetzende Text
            source_language: Quellsprache (ISO 639-1)
            target_language: Zielsprache (ISO 639-1)
            logger: Optional, Logger für Debug-Ausgaben
            
        Returns:
            TranslationResult: Das validierte Übersetzungsergebnis
        """
        try:
            # No-Op: Wenn Quelle und Ziel identisch sind oder die Quelle leer/unbekannt
            # ist, ist eine Übersetzung sinnlos. Wir geben den Originaltext direkt
            # zurück, ohne LLM-Aufruf. Das spart Tokens und vermeidet Edge-Cases wie
            # "Please translate this text to de" auf bereits deutschem Text.
            # Stillschweigend (kein Log), siehe Entscheidung in
            # docs/analysis/audio_unnecessary_translation_with_gpt4o_transcribe.md
            src_norm = (source_language or "").lower().strip()
            tgt_norm = (target_language or "").lower().strip()
            if not src_norm or src_norm == tgt_norm:
                return TranslationResult(
                    text=text,
                    source_language=source_language,
                    target_language=target_language
                )

            if logger:
                logger.info(f"Starte Übersetzung von {source_language} nach {target_language}")

            # System-Prompt definieren
            system_prompt: str = "You are a precise translator."
            instruction: str = f"Please translate this text to {target_language}:"
            user_prompt: str = f"{instruction}\n\n{text}"

            # Verwende Provider für Chat-Completion falls verfügbar
            translated_text: str = ""
            duration: float = 0.0  # Initialisiere duration
            try:
                chat_provider = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
                if not chat_provider:
                    raise ValueError("Chat-Completion Provider nicht verfügbar")
                
                chat_model = self.llm_config_manager.get_model_for_use_case(UseCase.CHAT_COMPLETION) or self.model
                
                # Verwende Provider
                translated_text, llm_request = chat_provider.chat_completion(
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    model=chat_model,
                    temperature=self.temperature
                )
                
                # Setze duration aus llm_request
                duration = llm_request.duration
                
                # LLM-Nutzung zentral tracken
                self.create_llm_request(
                    purpose="translation",
                    tokens=llm_request.tokens,
                    duration=llm_request.duration,
                    model=llm_request.model,
                    cost=llm_request.cost,
                    source=llm_request,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    logger=logger,
                    processor=processor
                )
            except Exception as e:
                # Fallback auf direkten Client-Aufruf
                if logger:
                    logger.warning(f"Provider nicht verfügbar für Übersetzung, verwende Fallback: {str(e)}")
                
                # Zeitmessung starten
                start_time: float = time.time()

                # OpenAI Client-Aufruf
                response: ChatCompletion = self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    temperature=self.temperature
                )

                # Zeitmessung beenden und Dauer in Millisekunden berechnen
                duration = (time.time() - start_time) * 1000
                
                if not response.choices or not response.choices[0].message:
                    raise ValueError("Keine gültige Antwort vom LLM erhalten")

                message: ChatCompletionMessage = response.choices[0].message       
                translated_text = message.content or ""

                # LLM-Nutzung zentral tracken
                tokens = response.usage.total_tokens if response.usage else 0
                if tokens > 0:  # Nur tracken wenn Tokens verbraucht wurden
                    self.create_llm_request(
                        purpose="translation",
                        tokens=tokens,
                        duration=duration,
                        model=self.model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        response=response,
                        logger=logger,
                        processor=processor
                    )

            result = TranslationResult(
                text=translated_text,
                source_language=source_language,
                target_language=target_language
            )

            if logger:
                logger.info("Übersetzung abgeschlossen", duration_ms=duration)
            
            return result
            
        except Exception as e:
            if logger:
                logger.error("Fehler bei der Übersetzung", error=e)
            raise

    def summarize_text(
        self,
        text: str,
        target_language: str,
        max_words: Optional[int] = None,
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None
    ) -> TransformationResult:
        """
        Fasst Text zusammen.
        
        Args:
            text: Der zusammenzufassende Text
            target_language: Zielsprache (ISO 639-1)
            max_words: Optional, maximale Anzahl Wörter
            logger: Optional, Logger für Debug-Ausgaben
            
        Returns:
            TransformationResult: Das Zusammenfassungsergebnis
        """
        try:
            if logger:
                logger.info(f"Starte Zusammenfassung in {target_language}" + (f" (max {max_words} Wörter)" if max_words else ""))

            # System-Prompt definieren
            system_prompt = "You are a precise Writer."
            
            # Instruction basierend auf Modus erstellen
            base_instruction: str = f"Can you summarize this text in {target_language} in a more concise way?"
            summary_instruction: str = base_instruction
            if max_words:
                summary_instruction = f"{base_instruction} Use at most {max_words} words."

            user_prompt: str = f"{summary_instruction}\n\n{text}"

            # Verwende Provider für Chat-Completion falls verfügbar
            summary: str = ""
            duration: float = 0.0  # Initialisiere duration
            try:
                chat_provider = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
                if not chat_provider:
                    raise ValueError("Chat-Completion Provider nicht verfügbar")
                
                chat_model = self.llm_config_manager.get_model_for_use_case(UseCase.CHAT_COMPLETION) or self.model
                
                # Verwende Provider
                summary, llm_request = chat_provider.chat_completion(
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    model=chat_model,
                    temperature=self.temperature
                )
                summary = summary.strip()
                
                # Setze duration aus llm_request
                duration = llm_request.duration
                
                # LLM-Nutzung zentral tracken
                self.create_llm_request(
                    purpose="summarization",
                    tokens=llm_request.tokens,
                    duration=llm_request.duration,
                    model=llm_request.model,
                    cost=llm_request.cost,
                    source=llm_request,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    logger=logger,
                    processor=processor
                )
            except Exception as e:
                # Fallback auf direkten Client-Aufruf
                if logger:
                    logger.warning(f"Provider nicht verfügbar für Zusammenfassung, verwende Fallback: {str(e)}")
                
                # Zeitmessung starten
                start_time: float = time.time()

                # OpenAI Client-Aufruf
                response: ChatCompletion = self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    temperature=self.temperature
                )

                # Zeitmessung beenden und Dauer in Millisekunden berechnen
                duration = (time.time() - start_time) * 1000
                
                if not response.choices or not response.choices[0].message:
                    raise ValueError("Keine gültige Antwort vom LLM erhalten")

                summary = response.choices[0].message.content or ""
                summary = summary.strip()

                # LLM-Nutzung zentral tracken
                tokens = response.usage.total_tokens if response.usage else 0
                if tokens > 0:  # Nur tracken wenn Tokens verbraucht wurden
                    self.create_llm_request(
                        purpose="summarization",
                        tokens=tokens,
                        duration=duration,
                        model=self.model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        response=response,
                        logger=logger,
                        processor=processor
                    )

            result = TransformationResult(
                text=summary,
                target_language=target_language
            )

            if logger:
                logger.info("Zusammenfassung abgeschlossen", duration_ms=duration)
            
            return result
            
        except Exception as e:
            if logger:
                logger.error("Fehler bei der Zusammenfassung", error=e)
            raise
       
       
    def format_text(
        self,
        text: str,
        format: OutputFormat,
        target_language: str,
        logger: Optional[ProcessingLogger] = None
    ) -> TransformationResult:
        """
        Formatiert Text in das gewünschte Format.
        
        Args:
            text: Der zu formatierende Text
            format: Das Zielformat
            target_language: Zielsprache für das Ergebnis
            logger: Optional, Logger für Debug-Ausgaben
            
        Returns:
            TransformationResult: Das Formatierungsergebnis
        """
        if logger:
            logger.debug(f"Formatiere Text als {format.value}")
            
        # TODO: Implementierung der Formatierung
        formatted = f"[Formatted as {format.value}]: {text}"
        
        return TransformationResult(
            text=formatted,
            target_language=target_language
        )

    @staticmethod
    def _extract_json_substring(text: str) -> Optional[str]:
        """Extrahiert den ersten gültigen JSON-Objekt-Substring aus freiem Text.

        - Sucht das erste top-level '{' und matching '}' unter Beachtung von Strings und Escapes.
        - Gibt None zurück, wenn keine balancierte Struktur gefunden wird.
        """
        in_string: bool = False
        escape_next: bool = False
        depth: int = 0
        start_idx: Optional[int] = None

        for idx, ch in enumerate(text):
            if escape_next:
                escape_next = False
                continue

            if ch == "\\":
                if in_string:
                    escape_next = True
                continue

            if ch == '"':
                in_string = not in_string
                continue

            if in_string:
                continue

            if ch == '{':
                if depth == 0:
                    start_idx = idx
                depth += 1
            elif ch == '}':
                if depth > 0:
                    depth -= 1
                    if depth == 0 and start_idx is not None:
                        return text[start_idx: idx + 1]

        return None

    @staticmethod
    def _sanitize_json_for_loading(s: str) -> str:
        """Macht typische LLM-Ausgabe zu validerem JSON.

        Fixes:
        - Ungültige Backslash-Escapes: wandelt \\x (x nicht in JSON-Escape) in \\\\x um
        - Entfernt trailing-Kommas vor } oder ]
        - Trimmt unsichtbare BOM/Whitespace
        """
        # Entferne BOM und trimme
        s = s.lstrip("\ufeff\n\r\t ").rstrip()

        # Entferne Markdown-Codeblöcke, falls vorhanden
        if s.startswith("```json"):
            s = s[7:]
        if s.startswith("```"):
            s = s[3:]
        if s.endswith("```"):
            s = s[:-3]
        s = s.strip()

        # Entferne trailing Commas wie ,} oder ,]
        s = re.sub(r",\s*([}\]])", r"\\1", s)

        # Ersetze ungültige Backslash-Escapes (alles außer gültigen JSON-Escapes)
        s = re.sub(r"\\(?![\\\"/bfnrtu])", r"\\\\", s)

        return s

    def saveDebugOutput(
        self,
        text: str,
        context: Optional[Dict[str, Any]] = None,
        logger: Optional[ProcessingLogger] = None
    ) -> None:
        """
        Speichert Debug-Ausgaben.
        
        Args:
            text: Der zu speichernde Text
            context: Optional, zusätzliche Kontextinformationen
            logger: Optional, Logger für Debug-Ausgaben
        """
        #if logger:
        #    logger.debug("Speichere Debug-Output", context=context)
            
        # TODO: Implementierung der Debug-Ausgabe
        pass

    def _clean_yaml_value(self, value: str) -> str:
        """Bereinigt einen Wert für YAML-Kompatibilität.
        
        Args:
            value: Der zu bereinigende Wert
            
        Returns:
            str: Der bereinigte Wert
        """
        # Entferne Sonderzeichen und problematische Zeichen für YAML
        # Erhalte Bindestriche, Unterstriche und Leerzeichen
        cleaned = re.sub(r'[^a-zA-Z0-9\s\-_]', '', value)
        # Entferne mehrfache Leerzeichen
        cleaned = re.sub(r'\s+', ' ', cleaned)
        return cleaned.strip()

    def transform_by_template(
        self, 
        text: str, 
        target_language: str,
        template: Optional[str] = None, 
        template_content: Optional[str] = None,
        context: Dict[str, Any] | None = None,
        additional_field_descriptions: Optional[Dict[str, str]] = None,
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None,
        use_cache: bool = True,
        model: Optional[str] = None,
        provider: Optional[str] = None
    ) -> TransformationResult:
        """
        Transformiert einen Text anhand eines Templates.
        
        Args:
            text: Der zu transformierende Text
            target_language: Die Zielsprache
            template: Name des Templates
            context: Optionaler Kontext für das Template
            additional_field_descriptions: Zusätzliche Feldbeschreibungen für das Template
            logger: Optional, Logger für Debug-Ausgaben
            processor: Optional, Name des aufrufenden Prozessors
            use_cache: Ob der Cache verwendet werden soll
            
        Returns:
            TransformationResult mit dem transformierten Text
        """
        try:
            if logger:
                logger.info(f"Starte Template-Transformation: {template}")

            # Validierung: Entweder Template-Name oder Template-Inhalt muss angegeben werden
            if not template and not template_content:
                raise ValueError("Entweder template oder template_content muss angegeben werden")

            if template and template_content:
                raise ValueError("Nur entweder template oder template_content darf angegeben werden, nicht beide")

            # 1. Template-Inhalt ermitteln
            template_content_str: str
            if template_content:
                # Direkter Template-Inhalt wurde übergeben
                template_content_str = template_content
                if logger:
                    logger.info(f"Verwende direkt übergebenes Template-Inhalt (Länge: {len(template_content_str)})")
            else:
                # Template-Datei lesen
                if not template:
                    raise ValueError("Template-Name darf nicht leer sein")
                try:
                    template_content_str = self._read_template_file(template, logger)
                except Exception as e:
                    # Spezifischer Fehler für Template-Lesefehler
                    error_msg = f"Template '{template}' konnte nicht gelesen werden: {str(e)}"
                    if logger:
                        logger.error(error_msg)
                    return TransformationResult(
                        text="Fehler bei der Template-Transformation: Template konnte nicht gelesen werden",
                        target_language=target_language,
                        structured_data={
                            "error": error_msg,
                            "error_type": "TemplateReadError",
                            "template": template,
                            "exception": str(e)
                        }
                    )

            # 2. Systemprompt extrahieren
            template_content_str, system_prompt = self._extract_system_prompt(template_content_str, logger)

            # 3. Kontext-Variablen ersetzen (vor LLM) – nur im Body, nicht im FrontMatter
            try:
                fm_split = re.match(r'^---\n(.*?)\n---\n?(.*)$', template_content_str, flags=re.DOTALL)
                if fm_split:
                    fm_head = fm_split.group(1)
                    body_part = fm_split.group(2)
                    body_part = self._replace_context_variables(body_part, context, text, logger)
                    template_content_str = f"---\n{fm_head}\n---\n" + body_part
                else:
                    # Kein FrontMatter – global ersetzen
                    template_content_str = self._replace_context_variables(template_content_str, context, text, logger)
            except ValueError as ve:
                # Detaillierter Fehler bei der Kontextersetzung
                error_msg = str(ve)
                if logger:
                    logger.error(f"Fehler bei Kontext-Transformation: {error_msg}")
                return TransformationResult(
                    text="Fehler bei der Template-Transformation: Kontextvariablen konnten nicht ersetzt werden",
                    target_language=target_language,
                    structured_data={
                        "error": error_msg,
                        "error_type": "ContextVariableError",
                        "template": template,
                        "context_keys": list(context.keys()) if context else []
                    }
                )
            
            # 4. Strukturierte Variablen extrahieren und Model erstellen
            field_definitions: TemplateFields = self._extract_structured_variables(template_content_str, logger)
            
            if not field_definitions.fields:
                # Wenn keine strukturierten Variablen gefunden wurden, erstellen wir eine einfache Response
                return TransformationResult(
                    text=text,
                    target_language=target_language
                )

            # 5. GPT-4 Prompts erstellen
            context_str: str = (
                json.dumps(context, indent=2, ensure_ascii=False)
                if isinstance(context, dict)
                else "No additional context."
            )
            
            # Ersetze nur den expliziten Sprach-Platzhalter im Systemprompt.
            # Wichtig: Kein str.format verwenden, da JSON-Klammern { } im Prompt sonst
            # als Format-Keys interpretiert werden und KeyError auslösen können.
            if "{target_language}" in system_prompt:
                system_prompt = system_prompt.replace("{target_language}", target_language)
            
            # Extrahiere die Feldnamen und Beschreibungen
            field_descriptions = {
                name: field.description 
                for name, field in field_definitions.fields.items()
            }

            # FrontMatter-Kontext-Only-Felder (nicht vom LLM anfordern)
            fm_context_only: set[str] = {
                name for name, field in field_definitions.fields.items()
                if getattr(field, 'isFrontmatter', False) and str(getattr(field, 'description', '')).strip() == "YAML Frontmatter Variable"
            }

            # Nur Felder im Prompt, die nicht reine Kontext-FM-Felder sind
            required_field_descriptions = {
                name: desc for name, desc in field_descriptions.items()
                if name not in fm_context_only
            }
            
            # Füge zusätzliche Feldbeschreibungen hinzu, falls vorhanden
            if additional_field_descriptions:
                field_descriptions.update(additional_field_descriptions)
                
            # Prüfe Token-Limit und kürze Text falls nötig
            # Bestimme das verwendete Modell
            chat_model = self.model
            try:
                chat_provider_check = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
                if chat_provider_check:
                    chat_model = self.llm_config_manager.get_model_for_use_case(UseCase.CHAT_COMPLETION) or self.model
            except Exception:
                pass
            
            # Erstelle User-Prompt-Template (ohne Text) für Token-Schätzung
            user_prompt_template: str = (
                f"Analyze the following text and extract the information as a JSON object:\n\n"
                f"TEXT:\n{{TEXT_PLACEHOLDER}}\n\n"
                f"CONTEXT:\n{context_str}\n\n"
                f"REQUIRED FIELDS:\n"
                f"{json.dumps(required_field_descriptions, indent=2, ensure_ascii=False)}\n\n"
                f"INSTRUCTIONS:\n"
                f"1. Extract all required information from the text\n"
                f"2. Return a single JSON object where each key matches a field name\n"
                f"3. Provide all values in language: {target_language}\n"
                f"4. Ensure the response is valid JSON\n"
                f"5. Do not include any text outside the JSON object"
            )
            
            # Token-Schätzung vor LLM-Aufruf (nur Logging, keine Kürzung)
            if logger:
                estimated_text_tokens = self._estimate_tokens(text)
                estimated_system_tokens = self._estimate_tokens(system_prompt)
                estimated_template_tokens = self._estimate_tokens(user_prompt_template)
                model_limit = self._get_model_token_limit(chat_model)
                logger.info(
                    "Token-Prüfung vor Template-Transformation",
                    model=chat_model,
                    model_limit=model_limit,
                    text_length=len(text),
                    estimated_text_tokens=estimated_text_tokens,
                    estimated_system_tokens=estimated_system_tokens,
                    estimated_template_tokens=estimated_template_tokens,
                    total_estimated_tokens=estimated_text_tokens + estimated_system_tokens + estimated_template_tokens
                )

            # Erstelle finalen User-Prompt mit Text
            user_prompt: str = user_prompt_template.replace("{TEXT_PLACEHOLDER}", text)

            # 6. LLM-Anfrage senden (mit Provider-Abstraktion)
            if logger:
                logger.info("Sende Anfrage an LLM Provider")
            
            # Verwende Provider für Chat-Completion falls verfügbar
            llm_request: Optional[LLMRequest] = None
            response: Optional[ChatCompletion] = None
            raw_content: str = ""
            duration: float = 0.0
            # Initialisiere chat_model VOR dem try-Block, damit es im gesamten Scope verfügbar ist
            chat_model: str = model if model else (self.llm_config_manager.get_model_for_use_case(UseCase.CHAT_COMPLETION) or self.model)
            
            try:
                # Verwende überschriebenes Modell/Provider falls angegeben
                if provider:
                    # Lade Provider mit überschriebenem Namen
                    from src.core.llm.provider_manager import ProviderManager
                    provider_manager = ProviderManager()
                    provider_config = self.llm_config_manager.get_provider_config(provider)
                    if provider_config:
                        chat_provider = provider_manager.get_provider(
                            provider_name=provider,
                            api_key=provider_config.api_key,
                            base_url=provider_config.base_url,
                            **provider_config.additional_config
                        )
                    else:
                        chat_provider = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
                else:
                    chat_provider = self.llm_config_manager.get_provider_for_use_case(UseCase.CHAT_COMPLETION)
                
                if not chat_provider:
                    raise ValueError("Chat-Completion Provider nicht verfügbar")

                # Reparaturstufe 1: JSON-Antwortmodus, wo der Provider ihn durchreicht
                # (OpenRouter -> Gemini response_mime_type). Konfigurierbar je Modell,
                # Vorgabe an; siehe src/core/llm/json_mode.py.
                from src.core.llm.json_mode import (
                    json_response_mode_enabled,
                    looks_like_response_format_rejection,
                    response_format_kwargs,
                )
                provider_name_for_mode: Optional[str] = provider
                if not provider_name_for_mode:
                    get_name = getattr(chat_provider, "get_provider_name", None)
                    if callable(get_name):
                        provider_name_for_mode = str(get_name())
                json_mode_used = json_response_mode_enabled(chat_model, provider_name_for_mode)
                chat_messages: List[Dict[str, str]] = [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ]

                # Verwende Provider (chat_model wurde bereits vor dem try-Block initialisiert)
                try:
                    raw_content, llm_request = chat_provider.chat_completion(
                        messages=chat_messages,
                        model=chat_model,
                        temperature=self.temperature,
                        **(response_format_kwargs() if json_mode_used else {})
                    )
                except Exception as mode_error:
                    # Lehnt Provider oder Modell den JSON-Modus ab, genau einmal ohne
                    # wiederholen; das steht im Log und in json_mode=false der Antwort.
                    if not (json_mode_used and looks_like_response_format_rejection(mode_error)):
                        raise
                    if logger:
                        logger.warning(
                            "JSON-Antwortmodus abgelehnt, wiederhole ohne response_format",
                            model=chat_model,
                            provider=provider_name_for_mode,
                            error=str(mode_error)[:300],
                        )
                    json_mode_used = False
                    raw_content, llm_request = chat_provider.chat_completion(
                        messages=chat_messages,
                        model=chat_model,
                        temperature=self.temperature
                    )

                # Leere Antwort im JSON-Antwortmodus: genau einmal ohne den Modus
                # wiederholen. Befund 29./30.11.2026: dasselbe Dokument lieferte mit
                # demselben Modell mal ein Ergebnis, mal nach ueber 25.000
                # Ausgabe-Tokens einen leeren Text. Der erste Aufruf hat gekostet
                # und wird als gescheitert verbucht; das steht im Log und in
                # json_mode=false der Antwort.
                if json_mode_used and llm_request and not (raw_content or "").strip():
                    self.create_llm_request(
                        purpose="template_transform",
                        tokens=llm_request.tokens,
                        duration=llm_request.duration,
                        model=llm_request.model,
                        cost=llm_request.cost,
                        source=llm_request,
                        logger=logger,
                        processor=processor,
                        failed=True,
                    )
                    if logger:
                        logger.warning(
                            "Leere Antwort im JSON-Antwortmodus, wiederhole ohne response_format",
                            model=chat_model,
                            provider=provider_name_for_mode,
                            completion_tokens=llm_request.completion_tokens,
                        )
                    json_mode_used = False
                    raw_content, llm_request = chat_provider.chat_completion(
                        messages=chat_messages,
                        model=chat_model,
                        temperature=self.temperature
                    )

                if llm_request:
                    duration = llm_request.duration
                response = None  # Für Kompatibilität mit bestehendem Code
            except Exception as e:
                # Kein Fallback - Fehler direkt mit klarer Meldung weiterleiten
                provider_name = provider if provider else "konfigurierter LLM-Provider"
                
                # Erstelle eine verständliche Fehlermeldung für den Client
                error_msg = (
                    f"LLM-Anfrage fehlgeschlagen. "
                    f"Provider: {provider_name}, Modell: {chat_model}. "
                    f"Fehler: {str(e)}"
                )
                
                if logger:
                    logger.error(
                        "LLM-Provider-Anfrage fehlgeschlagen",
                        error=e,
                        provider=provider_name,
                        model=chat_model
                    )
                
                raise ValueError(error_msg)
            
            # Validiere und bereinige die LLM-Antwort (für beide Fälle)
            if not raw_content or not raw_content.strip():
                # Der Aufruf hat stattgefunden und kostet: erst verbuchen, dann
                # abbrechen. Sonst fehlen Modell und Verbrauch in der Metrik.
                if llm_request:
                    self.create_llm_request(
                        purpose="template_transform",
                        tokens=llm_request.tokens,
                        duration=llm_request.duration,
                        model=llm_request.model,
                        cost=llm_request.cost,
                        source=llm_request,
                        logger=logger,
                        processor=processor,
                        failed=True,
                    )
                # Modell und Ausgabe-Tokens nennen: „leer nach 0 Tokens" und „leer
                # nach 25.000 Tokens" sind verschiedene Befunde.
                completion_any = getattr(llm_request, "completion_tokens", None) if llm_request else None
                raise ValueError(
                    "Leere Antwort vom LLM erhalten "
                    f"(Modell {chat_model}, Ausgabe-Tokens: {completion_any if completion_any is not None else 'nicht gemeldet'}, "
                    f"JSON-Antwortmodus zuletzt: {'an' if json_mode_used else 'aus'})"
                )

            # JSON parsen: direkt, bereinigt, sonst Reparaturstufe 2 (json_repair).
            # Scheitert auch die, ist das ein Fehler der Transformation — keine
            # Fehlermeldung als Feldwert mehr (KnowledgeScout musste die bis 08.11.2026
            # an Textmarkern in structured_data erkennen).
            from src.utils.json_validation import JSONParseError, parse_llm_json
            json_repaired: bool = False
            json_repair_info: Optional[Dict[str, Any]] = None
            try:
                parse_outcome = parse_llm_json(
                    raw_content,
                    label=template or "template_content",
                    model=chat_model,
                )
            except JSONParseError as e:
                if logger:
                    logger.error(
                        "Ungültiges JSON vom LLM",
                        error=e,
                        model=chat_model,
                        json_mode=json_mode_used,
                        line=e.line,
                        column=e.column,
                        raw_response_file=e.dump_path,
                        content_chars=len(raw_content),
                    )
                # Kosten des gescheiterten Aufrufs trotzdem verbuchen
                if llm_request:
                    self.create_llm_request(
                        purpose="template_transform",
                        tokens=llm_request.tokens,
                        duration=llm_request.duration,
                        model=llm_request.model,
                        cost=llm_request.cost,
                        source=llm_request,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        logger=logger,
                        processor=processor,
                        failed=True,
                    )
                return TransformationResult(
                    text="Fehler bei der Template-Transformation: LLM lieferte kein gültiges JSON",
                    target_language=target_language,
                    structured_data={
                        "error": f"LLM lieferte kein gültiges JSON. {str(e)}",
                        "error_type": "LLMJSONParseError",
                        "template": template,
                        "model": chat_model,
                        "json_mode": json_mode_used,
                        "line": e.line,
                        "column": e.column,
                        "raw_response_file": e.dump_path,
                    }
                )
            result_json = parse_outcome.data
            json_repaired = parse_outcome.repaired
            if json_repaired:
                json_repair_info = parse_outcome.repair_info()
                json_repair_info["json_mode"] = json_mode_used
                if logger:
                    logger.warning(
                        "LLM-JSON musste repariert werden",
                        model=chat_model,
                        json_mode=json_mode_used,
                        stage=parse_outcome.stage,
                        hints=list(parse_outcome.repair_log)[:5],
                    )

            # LLM-Nutzung tracken mit zentraler Methode
            if llm_request:
                # Verwende bereits erstelltes LLMRequest vom Provider
                self.create_llm_request(
                    purpose="template_transform",
                    tokens=llm_request.tokens,
                    duration=llm_request.duration,
                    model=llm_request.model,
                    cost=llm_request.cost,
                    source=llm_request,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    logger=logger,
                    processor=processor
                )
            elif response:
                # Fallback: Erstelle LLMRequest aus Response (aktuell nicht verwendet, 
                # da kein Fallback mehr existiert - für zukünftige Kompatibilität beibehalten)
                tokens = response.usage.total_tokens if response.usage else 0
                if tokens > 0:  # Nur tracken wenn Tokens verbraucht wurden
                    self.create_llm_request(
                        purpose="template_transform",
                        tokens=tokens,
                        duration=duration,
                        model=chat_model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        response=response,
                        logger=logger,
                        processor=processor
                    )

            # Template mit extrahierten Daten füllen
            # Keys, die zwingend als JSON serialisiert werden müssen (Arrays/Objekte)
            json_frontmatter_keys: set[str] = {
                "chapters", "toc", "confidence", "provenance",
                # zusätzlich häufig genutzte strukturierte Felder
                "slides", "attachments", "speakers", "topics", "tags", "affiliations"
            }

            def _serialize_frontmatter(field: str, val: Any) -> str:
                """Serialisiert Frontmatter-Werte gemäß strikter Parser-Regeln.
                - Für json_frontmatter_keys immer val als gültiges JSON (mit Double-Quotes)
                - Für andere Frontmatter-Felder als explizit gequoteten String
                """
                # JSON-Felder: immer als JSON serialisieren (Double-Quotes, mehrzeilig ok)
                if field in json_frontmatter_keys:
                    try:
                        # default=str sorgt für serielle Darstellung unbekannter Typen
                        return json.dumps(val, ensure_ascii=False, default=lambda o: str(o))
                    except Exception:
                        return json.dumps(str(val), ensure_ascii=False)
                # Einfache Strings: immer in Double-Quotes, ohne Auto-Typisierung
                s = "" if val is None else str(val)
                # Trimme CR/LF ans Ende, ersetze harte Zeilenumbrüche im Frontmatter
                s = s.replace("\r", " ").replace("\n", " ")
                # YAML-sicher: doppelte Anführungszeichen escapen
                s = s.replace('"', '\\"')
                return f'"{s}"'

            for field_name, field_value in result_json.items():
                # Feldnamen defensiv escapen (sollten zwar alphanumerisch sein, ist aber sicherer)
                pattern: str = r'\{\{' + re.escape(str(field_name)) + r'\|[^}]+\}\}'

                field_def: TemplateField | None = field_definitions.fields.get(field_name)
                if field_def and getattr(field_def, 'isFrontmatter', False):
                    value_str: str = _serialize_frontmatter(field_name, field_value)
                else:
                    # Nicht-Frontmatter: Wert direkt, aber sicher ersetzen
                    value_str = "" if field_value is None else str(field_value)

                # Wichtig: Replacement als Funktion, damit Backslashes in value NICHT als Regex-Escape wirken
                template_content_str = re.sub(pattern, (lambda _m, s=value_str: s), template_content_str)

            # Danach: nackte Platzhalter {{field}} aus result_json ersetzen (Frontmatter und Body getrennt)
            try:
                fm_match = re.match(r'^---\n(.*?)\n---\n?', template_content_str, flags=re.DOTALL)
                if fm_match:
                    fm_content = fm_match.group(1)
                    body_content = template_content_str[fm_match.end():]

                    # Im Frontmatter mit strikter Serialisierung ersetzen
                    for k, v in result_json.items():
                        simple_pat = r'\{\{' + re.escape(str(k)) + r'\}\}'
                        replacement = _serialize_frontmatter(str(k), v)
                        fm_content = re.sub(simple_pat, (lambda _m, s=replacement: s), fm_content)

                    # Im Body einfache Werte einsetzen
                    for k, v in result_json.items():
                        simple_pat = r'\{\{' + re.escape(str(k)) + r'\}\}'
                        if isinstance(v, (dict, list)):
                            rep_body = json.dumps(v, ensure_ascii=False)
                        elif v is None:
                            rep_body = ""
                        else:
                            rep_body = str(v)
                        body_content = re.sub(simple_pat, (lambda _m, s=rep_body: s), body_content)

                    template_content_str = f"---\n{fm_content}\n---" + body_content
                else:
                    # Kein Frontmatter, global ersetzen
                    for k, v in result_json.items():
                        simple_pat = r'\{\{' + re.escape(str(k)) + r'\}\}'
                        if isinstance(v, (dict, list)):
                            rep = json.dumps(v, ensure_ascii=False)
                        elif v is None:
                            rep = ""
                        else:
                            rep = str(v)
                        template_content_str = re.sub(simple_pat, (lambda _m, s=rep: s), template_content_str)
            except Exception:
                pass

            # Deterministischer FrontMatter-Rebuild aus Objekten mit Kontext-Override für FM-Kontextfelder
            try:
                fm_match3 = re.match(r'^---\n(.*?)\n---\n?(.*)$', template_content_str, flags=re.DOTALL)
                if fm_match3:
                    fm_block_current = fm_match3.group(1)
                    body_part_current = fm_match3.group(2)

                    # Keys im aktuellen FM bestimmen (linke Seite vor ':')
                    fm_lines_present = [ln for ln in fm_block_current.split('\n') if ln.strip()]
                    fm_keys: list[str] = []
                    for ln in fm_lines_present:
                        if ':' in ln:
                            k = ln.split(':', 1)[0].strip()
                            if k and k not in fm_keys:
                                fm_keys.append(k)

                    # FM-Objekt aus result_json + context aufbauen; Kontext-Felder überschreiben
                    fm_obj: dict[str, Any] = {}
                    for k in fm_keys:
                        val = result_json.get(k)
                        # Kontext-Only FM-Felder strikt aus context ziehen
                        if k in fm_context_only and isinstance(context, dict):
                            val = context.get(k, val)
                        elif val is None and isinstance(context, dict):
                            # allgemeiner Fallback auf context
                            val = context.get(k, val)
                        fm_obj[k] = val

                    # Serialisieren gemäß Regeln
                    json_frontmatter_keys_rebuild: set[str] = {
                        "chapters", "toc", "confidence", "provenance",
                        "slides", "attachments", "speakers", "topics", "tags", "affiliations"
                    }
                    fm_lines_out: list[str] = []
                    for k in fm_keys:
                        v = fm_obj.get(k)
                        if k in json_frontmatter_keys_rebuild:
                            fm_lines_out.append(f"{k}: {json.dumps(v, ensure_ascii=False, default=lambda o: str(o))}")
                        else:
                            s = "" if v is None else str(v)
                            s = s.replace('"','\\"').replace("\r"," ").replace("\n"," ")
                            fm_lines_out.append(f"{k}: \"{s}\"")

                    fm_serialized = "---\n" + "\n".join(fm_lines_out) + "\n---\n"
                    template_content_str = fm_serialized + body_part_current
            except Exception:
                # Im Fehlerfall unverändert lassen
                pass

            # Fallback: verbleibende einfache Platzhalter mit Kontext ersetzen
            # Frontmatter und Body getrennt behandeln, damit FM-Strings korrekt gequotet werden
            try:
                fm_match_2 = re.match(r'^---\n(.*?)\n---\n?', template_content_str, flags=re.DOTALL)
                if fm_match_2:
                    fm_content_2 = fm_match_2.group(1)
                    body_content_2 = template_content_str[fm_match_2.end():]

                    # Ersetze im Frontmatter Kontext-Platzhalter mit strikter Serialisierung
                    if isinstance(context, dict):
                        for k, v in context.items():
                            simple_pat_ctx = r'\{\{' + re.escape(str(k)) + r'\}\}'
                            fm_repl = _serialize_frontmatter(str(k), v)
                            fm_content_2 = re.sub(simple_pat_ctx, (lambda _m, s=fm_repl: s), fm_content_2)

                    # Ersetze im Body verbleibende Kontext-Platzhalter normal
                    body_content_2 = self._replace_context_variables(body_content_2, context, text, logger)

                    template_content_str = f"---\n{fm_content_2}\n---\n" + body_content_2
                else:
                    # Kein Frontmatter – globaler Fallback
                    template_content_str = self._replace_context_variables(template_content_str, context, text, logger)
            except Exception:
                # Falls etwas schief geht, fallback auf globale Ersetzung
                template_content_str = self._replace_context_variables(template_content_str, context, text, logger)
            
            if logger:
                logger.info("Template-Transformation abgeschlossen",
                    duration_ms=duration,
                    model=chat_model)

            # Response erstellen (ohne automatische Kürzungs-Warnung;
            # etwaige Kontextlimit-Fehler sollen direkt vom LLM-Provider kommen)
            final_structured_data: Dict[str, Any] = result_json.copy() if result_json else {}

            return TransformationResult(
                text=template_content_str,
                target_language=target_language,
                structured_data=final_structured_data,
                repaired=json_repaired,
                repair_info=json_repair_info,
            )
            
        except Exception as e:
            # Fehler direkt weiterleiten, damit die API-Route sie als HTTP-Fehler behandelt
            # und der Client einen klaren Fehlercode erhält
            if logger:
                logger.error("Fehler bei der Template-Transformation", error=e)
            # Exception weiterwerfen - kein Verstecken im TransformationResult
            raise

    def _read_template_file(self, template: str, logger: Optional[ProcessingLogger]) -> str:
        """Liest den Inhalt einer Template-Datei. Delegiert an template_utils."""
        from src.utils.template_utils import load_template
        try:
            return load_template(template_name=template)
        except ValueError as e:
            if logger:
                logger.error("Template konnte nicht gelesen werden",
                    error=e,
                    template_path=f"templates/{template}.md")
            raise

    def _replace_context_variables(self, template_content: str, context: Optional[Dict[str, Any]], text: str, logger: Optional[ProcessingLogger]) -> str:
        """Ersetzt einfache Kontext-Variablen im Template. Delegiert an template_utils."""
        from src.utils.template_utils import replace_context_variables
        return replace_context_variables(template_content, context, text)

    def _extract_structured_variables(self, template_content: str, logger: Optional[ProcessingLogger]) -> TemplateFields:
        """Extrahiert strukturierte Variablen aus dem Template. Delegiert an template_utils."""
        from src.utils.template_utils import extract_structured_variables
        return extract_structured_variables(template_content)

    def extract_field_descriptions(
        self,
        template: Optional[str] = None,
        template_content: Optional[str] = None,
        additional_field_descriptions: Optional[Dict[str, str]] = None,
        logger: Optional[ProcessingLogger] = None
    ) -> Dict[str, str]:
        """
        Extrahiert Feldbeschreibungen aus Template ohne vollständige Transformation.
        Delegiert an template_utils für die Kernlogik.
        """
        from src.utils.template_utils import (
            load_template, extract_system_prompt,
            extract_structured_variables, get_required_field_descriptions
        )

        if not template and not template_content:
            return additional_field_descriptions or {}

        try:
            content = load_template(template_name=template, template_content=template_content)
        except ValueError:
            return additional_field_descriptions or {}

        content, _ = extract_system_prompt(content)
        field_definitions = extract_structured_variables(content)

        if not field_definitions.fields:
            return additional_field_descriptions or {}

        required, _ = get_required_field_descriptions(field_definitions, additional_field_descriptions)
        return required

    def _extract_system_prompt(self, template_content: str, logger: Optional[ProcessingLogger] = None) -> Tuple[str, str]:
        """Extrahiert den Systemprompt aus dem Template-Inhalt. Delegiert an template_utils."""
        from src.utils.template_utils import extract_system_prompt
        return extract_system_prompt(template_content, input_type="text")

    async def transcribe_segment(
        self,
        file_path: Union[Path, bytes],
        logger: Optional[ProcessingLogger] = None,
        segment_id: Optional[int] = None,
        segment_title: Optional[str] = None,
        source_language: str = "auto",
        target_language: str = "de",
        processor: Optional[str] = None,
        transcription_context: Optional[TranscriptionContext] = None,
        segment_offset: float = 0.0,
        segment_duration: Optional[float] = None,
    ) -> TranscriptionResult:
        """Transkribiert ein einzelnes Audio-Segment (ein Stueck einer langen Datei).

        Args:
            file_path: Pfad zur Audio-Datei oder Bytes-Objekt
            logger: Optional, Logger für Debug-Ausgaben
            segment_id: Optional, ID des Segments für die Sortierung
            segment_title: Optional, Titel des Segments (z.B. Kapitel-Titel)
            source_language: Quellsprache der Audio-Datei (ISO 639-1)
            target_language: Zielsprache für die Transkription (ISO 639-1)
            transcription_context: Optional, Kontext zur Aufnahme (Thema, Begriffe,
                Sprachen). Verbessert vor allem Eigennamen und Fachbegriffe.
            segment_offset: Beginn dieses Stuecks in der ganzen Datei (Sekunden). Die
                Zeitmarken der zurueckgegebenen Segmente werden darum verschoben,
                damit start/end auf die ganze Datei zeigen.
            segment_duration: Dauer dieses Stuecks (Sekunden), falls bekannt — Ende
                des Segments, wenn die Antwort keine Zeiten traegt.

        Returns:
            TranscriptionResult: Das Transkriptionsergebnis mit den Segmenten des
            Modells samt Verlaesslichkeitswerten (siehe core/llm/transcription_quality.py)
        """
        # Initialisiere Zeitmessung sofort
        start_time: float = time.time()
        
        try:
            if logger:
                logger.info(
                    "Starte Transkription von Segment",
                    segment_id=segment_id,
                    segment_title=segment_title,
                    file_path=str(file_path) if isinstance(file_path, Path) else "bytes"
                )

            # Initialisiere response
            response: Optional[TranscriptionVerbose] = None

            # Async-Funktion für API-Aufruf mit Timeout
            async def call_api_with_timeout():
                # Thread-übergreifende Event-Objekte zur Signalisierung
                import threading
                from typing import Any, List, Optional
                
                operation_completed = threading.Event()
                # Typisierte Listen für Thread-übergreifende Kommunikation
                operation_result: List[Any] = [None]
                operation_error: List[Optional[Exception]] = [None]

                # Definiere die blockierende Funktion, die im Thread ausgeführt wird
                def execute_api_call():
                    try:
                        # Verwende Provider-Abstraktion falls verfügbar
                        if self.provider:
                            # Bereite Audio-Daten vor
                            if isinstance(file_path, Path):
                                with open(file_path, 'rb') as f:
                                    audio_bytes = f.read()
                            else:
                                audio_bytes = file_path
                            
                            # Verwende Provider für Transkription
                            transcription_result, llm_request = self.provider.transcribe(
                                audio_data=audio_bytes if isinstance(file_path, bytes) else file_path,
                                model=self.model,
                                language=source_language if source_language != "auto" else None,
                                context=transcription_context,
                                response_format="verbose_json",
                                audio_duration=segment_duration,
                            )

                            # Konvertiere TranscriptionResult zu TranscriptionVerbose-ähnlichem Objekt.
                            # Die Segmente des Providers (mit Verlaesslichkeitswerten) und die
                            # vom Modell gemeldete Sprache wandern mit — sonst gingen sie hier verloren.
                            class TranscriptionResponse:
                                def __init__(self, result: TranscriptionResult, usage_tokens: int, provider_request: LLMRequest):
                                    # Verbrauch und Preis laut Provider (bei Abrechnung nach
                                    # Dauer: 0 Tokens und ein Betrag aus den Sekunden).
                                    self.llm_request = provider_request
                                    self.text = result.text
                                    self.language = result.source_language
                                    self.detected_language = result.detected_language
                                    self.segments: List[TranscriptionSegment] = list(result.segments)
                                    # Erstelle Usage-Objekt ähnlich TranscriptionVerbose
                                    class Usage:
                                        def __init__(self, tokens: int):
                                            self.total_tokens = tokens
                                    self.usage = Usage(usage_tokens)

                            response = TranscriptionResponse(transcription_result, llm_request.tokens, llm_request)
                        else:
                            # Fallback auf direkten Client-Aufruf
                            if isinstance(file_path, Path):
                                with open(file_path, 'rb') as audio_file:
                                    response = self.client.audio.transcriptions.create(
                                        model=self.model,
                                        file=("audio.mp3", audio_file, "audio/mpeg"),
                                        response_format="verbose_json"
                                    )
                            else:
                                bytes_io = io.BytesIO(file_path)
                                response: TranscriptionVerbose = self.client.audio.transcriptions.create(
                                    model=self.model,
                                    file=("audio.mp3", bytes_io, "audio/mpeg"),
                                    response_format="verbose_json"
                                )
                        
                        # Erfolgreicher Aufruf - speichere Ergebnis
                        operation_result[0] = response
                    
                    except Exception as e:
                        # Fehler - speichere Exception
                        operation_error[0] = e
                    
                    finally:
                        # In jedem Fall signalisieren, dass die Operation abgeschlossen ist
                        operation_completed.set()
                
                # Thread erstellen und starten
                thread = threading.Thread(target=execute_api_call, name=f"API-Thread-{segment_id}")
                thread.daemon = True  # Als Daemon markieren, damit er automatisch beendet wird
                thread.start()
                
                try:
                    # Auf den Thread warten mit Timeout
                    # Verwende asyncio.sleep für asynchrones Warten während der Timeout-Prüfung
                    timeout_seconds = 120.0
                    check_interval = 1.0  # Prüfe jede Sekunde
                    elapsed = 0.0
                    
                    # Asynchroner Timeout-Loop
                    while elapsed < timeout_seconds:
                        # Wenn Thread fertig, breche die Schleife ab
                        if operation_completed.is_set():
                            break
                        
                        # Warte asynchron für ein Intervall
                        await asyncio.sleep(check_interval)
                        elapsed += check_interval
                    
                    # Prüfe, ob die Operation abgeschlossen wurde oder ob ein Timeout aufgetreten ist
                    if operation_completed.is_set():
                        if operation_error[0]:
                            # Fehler aufgetreten – Fehlermeldung fuer Aufrufer bereitstellen
                            error_obj = operation_error[0]
                            if logger:
                                logger.error(
                                    f"API-Fehler für Segment {segment_id}",
                                    error=error_obj,
                                    error_type=type(error_obj).__name__
                                )
                            # Fehler direkt als Exception weiterleiten (nicht verschlucken)
                            raise error_obj
                        else:
                            # Erfolgreicher Abschluss
                            return operation_result[0]
                    else:
                        # Timeout ist aufgetreten
                        if logger:
                            logger.error(f"Timeout bei API-Anfrage für Segment {segment_id} nach {timeout_seconds} Sekunden")
                        return None
                
                except Exception:
                    # Exception nach oben weiterleiten statt verschlucken
                    raise

            # API aufrufen mit Timeout und klarer Fallback
            api_error_message: Optional[str] = None
            try:
                response = await call_api_with_timeout()
            except Exception as e:
                api_error_message = str(e)
                if logger:
                    logger.error(
                        f"API-Fehler bei Transkription für Segment {segment_id}: {api_error_message}",
                        error=e,
                        error_type=type(e).__name__
                    )
                response = None

            # Wenn keine Antwort oder ungültige Antwort, gib Fehler-Ergebnis zurück
            if not response or not hasattr(response, 'text'):
                # Zeitmessung beenden
                duration = (time.time() - start_time) * 1000

                # Aussagekraeftige Fehlermeldung statt generischem Platzhalter
                error_detail = api_error_message or "Keine gültige API-Antwort"
                error_text = f"[Transkription fehlgeschlagen: {error_detail}]"

                if logger:
                    logger.warning(
                        f"Transkription fehlgeschlagen für Segment {segment_id}",
                        error_detail=error_detail,
                        duration_ms=duration
                    )

                # Fehlgeschlagenen Whisper-Aufruf tracken. 0 Tokens: gemeldet wurde nichts,
                # und eine erfundene 1 staende sonst als Verbrauch in der Metrik.
                try:
                    self.create_llm_request(
                        processor=processor,
                        purpose="transcription_failed",
                        tokens=0,
                        duration=duration,
                        model=self.model,
                        failed=True,
                    )
                except (ValueError, Exception):
                    pass

                segment = TranscriptionSegment(
                    text=error_text,
                    segment_id=segment_id or 0,
                    start=0.0,
                    end=max(duration / 1000.0, 0.1),
                    title=segment_title
                )

                return TranscriptionResult(
                    text=error_text,
                    source_language=source_language,
                    segments=[segment]
                )
            
            # Zeitmessung beenden
            duration = (time.time() - start_time) * 1000
            
            # Schätze die Token basierend auf der Textlänge
            estimated_tokens: float = len(response.text.split()) * 1.5 if hasattr(response, 'text') else 0
            
            # Behebe das Usage-Objekt Problem - verwende direkte Attribute statt .get()
            tokens: int = 0
            if hasattr(response, 'usage') and response.usage:
                usage = response.usage
                total_tokens_value = getattr(usage, 'total_tokens', None)
                if total_tokens_value:
                    tokens = int(total_tokens_value)
                else:
                    tokens = int(estimated_tokens)
            else:
                tokens = int(estimated_tokens)
            
            # LLM-Nutzung tracken mit zentraler Methode.
            # Kam die Antwort ueber den Provider, gelten dessen Zahlen: bei Abrechnung
            # nach Dauer sind das 0 Tokens und ein Preis aus den Sekunden. Der Aufruf
            # wird auch mit 0 Tokens gezaehlt — er hat stattgefunden und kostet.
            provider_request: Optional[LLMRequest] = getattr(response, "llm_request", None)
            if provider_request is not None:
                self.create_llm_request(
                    processor=processor,
                    purpose="transcription",
                    tokens=provider_request.tokens,
                    duration=duration,
                    model=self.model,
                    cost=provider_request.cost,
                    source=provider_request,
                )
            # Direkter Client-Aufruf ohne Provider: nur tracken, wenn Tokens da sind.
            elif tokens > 0:
                self.create_llm_request(
                    processor=processor,
                    purpose="transcription",
                    tokens=tokens,
                    duration=duration,
                    model=self.model
                )

            if source_language == "auto":
                # Konvertiere Whisper Sprachcode in ISO 639-1
                source_language = self._convert_to_iso_code(response.language)

            # Vom Modell gemeldete Sprache: der Provider hat sie schon konvertiert; eine
            # rohe SDK-Antwort (Fallback ohne Provider) traegt sie als Wort ("german").
            detected_language: Optional[str] = getattr(response, "detected_language", None)
            if detected_language is None:
                raw_language = reported_language(response)
                if raw_language:
                    converted = self._convert_to_iso_code(raw_language)
                    detected_language = converted if converted != "auto" else None

            # Prüfe ob Text leer ist und setze Fallback
            transcription_text = response.text if hasattr(response, 'text') and response.text.strip() else "[Keine Sprache erkannt]"

            # Segmente des Modells behalten (mit Werten), statt eines einzigen ueber alles.
            # Der Provider liefert sie fertig; eine rohe SDK-Antwort wird hier gelesen.
            provider_segments: Any = getattr(response, "segments", None)
            chunk_segments: List[TranscriptionSegment]
            if isinstance(provider_segments, list) and provider_segments and all(
                isinstance(s, TranscriptionSegment) for s in provider_segments
            ):
                chunk_segments = list(provider_segments)
            else:
                fallback_end = segment_duration if segment_duration and segment_duration > 0 else duration / 1000.0
                chunk_segments, _quality = segments_from_response(
                    response, text=transcription_text, end_seconds=fallback_end,
                    language=detected_language,
                )

            # Zeitmarken auf die ganze Datei verschieben; der Kapiteltitel haengt am
            # ersten Segment des Stuecks. Die IDs vergibt transcribe_segments neu.
            shifted_segments: List[TranscriptionSegment] = []
            for index, segment in enumerate(chunk_segments):
                shifted = segment.shifted(segment_offset, segment_id=index)
                if index == 0 and segment_title and segment_title.strip():
                    shifted = dataclasses.replace(shifted, title=segment_title)
                shifted_segments.append(shifted)

            if logger:
                logger.info(
                    "Transkription erfolgreich",
                    segment_id=segment_id,
                    duration_ms=duration,
                    tokens=tokens,
                    text_length=len(transcription_text),
                    segment_count=len(shifted_segments),
                    quality_source=shifted_segments[0].quality_source if shifted_segments else "none",
                )

            return TranscriptionResult(
                text=transcription_text,
                source_language=source_language,
                segments=shifted_segments,
                detected_language=detected_language,
            )
            
        except Exception as e:
            if logger:
                logger.error(
                    "Fehler bei der Transkription von Segment",
                    error=e,
                    error_type=type(e).__name__,
                    segment_id=segment_id,
                    segment_title=segment_title,
                    traceback=traceback.format_exc()
                )
            
            # Zeitmessung beenden
            duration = (time.time() - start_time) * 1000
            
            # Erstelle Fehler-Segment mit gültigen Werten
            # end muss größer als start sein, daher verwenden wir eine minimale Dauer
            error_text = f"[Transkriptionsfehler: {str(e)}]"
            segment = TranscriptionSegment(
                text=error_text,
                segment_id=segment_id or 0,
                start=0.0,
                end=max(duration / 1000.0, 0.1),  # Mindestens 0.1 Sekunden, damit end > start
                title=segment_title
            )
            
            # Kein LLMRequest erstellen bei Fehlern, da keine Tokens verbraucht wurden
            # Die Dauer wird trotzdem im ProcessInfo getrackt

            return TranscriptionResult(
                text=error_text,
                source_language=source_language,
                segments=[segment]
            )

    def _convert_to_iso_code(self, language: str) -> str:
        """Konvertiert Whisper Sprachbezeichnung in ISO 639-1 Code.
        
        Args:
            language: Sprachbezeichnung von Whisper (z.B. 'english')
            
        Returns:
            str: ISO 639-1 Sprachcode (z.B. 'en')
        """
        # Mapping der häufigsten Sprachen
        language_map: Dict[str, str] = {
            'english': 'en',
            'german': 'de',
            'french': 'fr',
            'spanish': 'es',
            'italian': 'it',
            'portuguese': 'pt',
            'arabic': 'ar',
            'chinese': 'zh',
            'japanese': 'ja',
            'korean': 'ko',
            'russian': 'ru',
            'turkish': 'tr',
            'hindi': 'hi',
            'bengali': 'bn',
            'polish': 'pl',
            'czech': 'cs',
            'dutch': 'nl',
            'amharic': 'am',
            'swahili': 'sw',
            'thai': 'th',
            'vietnamese': 'vi',
            'ukrainian': 'uk',
            'indonesian': 'id',
            'malay': 'ms',
            'persian': 'fa',
            'hebrew': 'he',
            'greek': 'el',
        }
        
        # Konvertiere zu Kleinbuchstaben und entferne Leerzeichen
        normalized = language.lower().strip()
        
        # "auto" oder leerer String bleiben als "auto" erhalten
        if not normalized or normalized == "auto":
            return "auto"
        
        # Wenn der Code bereits im ISO-Format ist (2 Buchstaben), gib ihn direkt zurück
        if len(normalized) == 2:
            return normalized
            
        # Versuche die Sprache im Mapping zu finden
        mapped = language_map.get(normalized)
        if mapped:
            return mapped
        
        # Unbekannte Sprache: "auto" zurueckgeben statt falschem Fallback auf 'en'
        return "auto"

    def _handle_api_error(self, api_error: Exception) -> None:
        """Behandelt spezifische API-Fehler."""
        error_msg = str(api_error)
        if "unrecognized file format" in error_msg.lower():
            raise ProcessingError(
                "Das Audio-Format wird von der Whisper API nicht unterstützt. "
                "Unterstützte Formate sind: FLAC, M4A, MP3, MP4, MPEG, MPGA, OGA, OGG, WAV, WEBM. "
                "Bitte konvertieren Sie die Datei in eines dieser Formate.",
                details={'error_type': 'FORMAT_ERROR', 'original_error': error_msg}
            )
        elif "api_key" in error_msg.lower():
            raise ProcessingError(
                "Fehler bei der API-Authentifizierung. Bitte überprüfen Sie den API-Schlüssel.",
                details={'error_type': 'AUTH_ERROR', 'original_error': error_msg}
            )
        else:
            raise ProcessingError(
                "Fehler bei der Transkription durch die Whisper API.",
                details={'error_type': 'API_ERROR', 'original_error': error_msg}
            )

    async def transcribe_segments(
        self,
        *,  # Erzwinge Keyword-Argumente
        segments: Union[List[AudioSegmentInfo], List[Chapter]],
        source_language: str = "auto",
        target_language: str = "de",
        logger: Optional[ProcessingLogger] = None,
        processor: Optional[str] = None,
        transcription_context: Optional[TranscriptionContext] = None,
        translate: bool = True,
    ) -> TranscriptionResult:
        """Transkribiert mehrere Audio-Segmente parallel (max. 5 gleichzeitig).

        ``translate=False`` uebersetzt kein Stueck nachtraeglich; der Gesamttext bleibt
        in der Originalsprache (siehe translation_decision). ``translated_chunks`` im
        Ergebnis nennt die Stuecke, deren Text uebersetzt wurde.
        
        Args:
            segments: Liste von AudioSegmentInfo oder Chapter Objekten
            source_language: Quellsprache (ISO 639-1)
            target_language: Zielsprache (ISO 639-1)
            logger: Optional, Logger für Debug-Ausgaben
            transcription_context: Optional, Kontext zur Aufnahme. Gilt fuer JEDES
                Segment gleich — die Segmente laufen parallel und kennen einander nicht.
            
        Returns:
            TranscriptionResult: Das Transkriptionsergebnis
        """
        # Logging: Start der Segment-Verarbeitung
        if logger:
            logger.info(f"TRANSKRIPTION-DEBUG: Starte parallele Transkription von {len(segments)} Segmenten/Kapiteln")
            
        combined_text_parts: List[str] = []
        combined_requests: List[LLMRequest] = []
        detected_language: str = source_language
        # Segmente aller Stuecke (Zeiten schon auf die ganze Datei bezogen) und die
        # je Stueck vom Modell gemeldete Sprache.
        combined_segments: List[TranscriptionSegment] = []
        reported_languages: List[str] = []
        translated_chunks: List[ChunkTranslation] = []
        expected_languages: List[str] = list(transcription_context.languages) if transcription_context else []

        # Extrahiere alle Segmente aus der Kapitelstruktur
        all_segments: List[AudioSegmentInfo] = []
        
        # Hilfsfunktion zum Umgang mit Kapiteln
        if segments and isinstance(next(iter(segments)), Chapter):
            chapters: List[Chapter] = type_cast(List[Chapter], segments)
            for chapter in chapters:
                if chapter.title and chapter.title.strip():
                    combined_text_parts.append(f"\n## {chapter.title}\n")
                all_segments.extend(chapter.segments)
        else:
            all_segments = type_cast(List[AudioSegmentInfo], segments)

        # Batch-Größe für parallele Verarbeitung
        BATCH_SIZE = 5
        
        # Verarbeite alle Segmente in Batches
        for batch_start in range(0, len(all_segments), BATCH_SIZE):
            batch_end = min(batch_start + BATCH_SIZE, len(all_segments))
            current_batch = all_segments[batch_start:batch_end]
            
            # Erstelle Tasks für alle Segmente im aktuellen Batch
            segment_tasks: List[Coroutine[Any, Any, TranscriptionResult]] = []
            for i, segment in enumerate(current_batch):
                segment_index = batch_start + i
                segment_tasks.append(self.transcribe_segment(
                    file_path=segment.get_audio_data(),
                    segment_id=segment_index,
                    segment_title=segment.title,
                    source_language=source_language,
                    target_language=target_language,
                    logger=logger,
                    processor=processor,
                    transcription_context=transcription_context,
                    segment_offset=float(segment.start),
                    segment_duration=float(segment.duration) if segment.duration > 0 else None,
                ))
            
            # Führe alle Tasks im Batch parallel aus und warte auf Ergebnisse
            try:
                # Expliziter Typecast für die Ergebnisse
                results = await asyncio.gather(*segment_tasks)
                batch_results: List[TranscriptionResult] = results
                
                # Verarbeite die Ergebnisse des Batches
                for i, result in enumerate(batch_results):
                    segment_index = batch_start + i

                    # Fehlerhafte Transkriptionen nicht uebersetzen
                    is_error = result.text.startswith("[Transkription fehlgeschlagen")
                    if is_error:
                        combined_text_parts.append(result.text)
                        continue

                    # Segmente in Dateireihenfolge sammeln; die Texte bleiben die des
                    # Modells (Originalsprache), auch wenn der Gesamttext uebersetzt wird.
                    for segment_result in result.segments:
                        combined_segments.append(
                            segment_result.shifted(0.0, segment_id=len(combined_segments))
                        )
                    if result.detected_language:
                        reported_languages.append(result.detected_language)

                    # Quellsprache bestimmen:
                    # Wenn die Spracherkennung fehlschlug ("auto"), nehmen wir an,
                    # dass die Sprache bereits der Zielsprache entspricht. Begründung:
                    # Manche Transkriptions-Modelle (z.B. gpt-4o-transcribe mit
                    # response_format="json") liefern keine Sprache zurück. Eine
                    # Übersetzung mit unbekannter Quelle ist nachweislich nutzlos
                    # und kostet nur Tokens. Siehe
                    # docs/analysis/audio_unnecessary_translation_with_gpt4o_transcribe.md
                    effective_source_lang = (
                        target_language
                        if result.source_language == "auto"
                        else result.source_language
                    )

                    # Uebersetzung nur, wenn Quelle und Ziel verschieden sind, der Aufrufer
                    # sie nicht abgeschaltet hat und die Sprache nicht ausdruecklich erwartet ist.
                    needs_translation, reason = translation_decision(
                        effective_source_lang, target_language, translate, expected_languages
                    )
                    chunk_info = current_batch[i]
                    if not needs_translation and effective_source_lang != target_language and logger:
                        logger.info(
                            f"Stück {segment_index + 1}: nicht übersetzt ({reason})",
                            source_language=effective_source_lang,
                            target_language=target_language,
                        )
                    if needs_translation and result.text.strip():
                        translation_result = self.translate_text(
                            text=result.text,
                            source_language=effective_source_lang,
                            target_language=target_language,
                            logger=logger,
                            processor=processor
                        )
                        
                        # Verwende übersetzten Text
                        if translation_result.text.strip():
                            combined_text_parts.append(translation_result.text)
                            translated_chunks.append(ChunkTranslation(
                                index=segment_index + 1,
                                start=float(chunk_info.start),
                                end=float(chunk_info.end),
                                source_language=effective_source_lang,
                                target_language=target_language,
                            ))
                            if logger:
                                logger.info(
                                    f"Stück {segment_index + 1} übersetzt: {effective_source_lang} -> {target_language}",
                                    start_s=round(float(chunk_info.start), 1),
                                    end_s=round(float(chunk_info.end), 1),
                                )
                        else:
                            combined_text_parts.append(result.text if result.text.strip() else "")
                    else:
                        # Verwende Original-Text (Quelle == Ziel oder leer)
                        combined_text_parts.append(result.text if result.text.strip() else "")
                    
                    # Aktualisiere die erkannte Sprache (mit Fallback auf target_language bei "auto")
                    if effective_source_lang and effective_source_lang != detected_language:
                        detected_language = effective_source_lang
                
            except Exception as e:
                if logger:
                    logger.error(
                        f"Fehler bei der Verarbeitung von Batch {batch_start//BATCH_SIZE + 1}",
                        error=e,
                        error_type=type(e).__name__,
                        traceback=traceback.format_exc()
                    )
                # Bei Fehler fahren wir mit dem nächsten Batch fort
        
        # Erstelle das finale Ergebnis
        result_text = "\n".join(combined_text_parts).strip()

        # Vom Modell gemeldete Sprache der ganzen Datei: die haeufigste je Stueck
        # (bei Gleichstand die zuerst gemeldete). None, wenn kein Stueck eine meldete.
        model_language: Optional[str] = None
        if reported_languages:
            model_language = max(
                dict.fromkeys(reported_languages),
                key=lambda code: reported_languages.count(code),
            )

        return TranscriptionResult(
            text=result_text,
            source_language=detected_language,
            segments=combined_segments,
            detected_language=model_language,
            translated_chunks=translated_chunks,
        )