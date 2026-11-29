"""
@fileoverview OpenAI Provider - OpenAI implementation of LLMProvider protocol

@description
OpenAI provider implementation. Provides access to OpenAI's API including
Whisper transcription, GPT chat completion, and Vision API.

@module core.llm.providers.openai_provider

@exports
- OpenAIProvider: Class - OpenAI provider implementation
"""

from typing import List, Optional, Dict, Any, Union
from pathlib import Path
import io
import time

from openai import OpenAI
from openai.types.chat import ChatCompletion

from ...exceptions import ProcessingError
from ...models.audio import TranscriptionResult, TranscriptionSegment
from ...models.llm import LLMRequest
from ..protocols import LLMProvider
from ..use_cases import UseCase
from ..transcription_context import TranscriptionContext, build_context_params
from ..transcription_cost import (
    billed_seconds,
    estimate_transcription_cost,
    estimate_transcription_token_cost,
    token_split,
)
from ..transcription_quality import (
    audio_duration,
    plan_transcription_request,
    reported_languages,
    segments_from_response,
)
from src.utils.logger import get_logger

logger = get_logger(process_id="openai-provider")

# ``transcriptions.create()`` des OpenAI-SDK kennt nur einen festen Parametersatz.
# Neuere Felder der API — ``languages`` und ``keywords`` bei 'gpt-transcribe' und
# 'gpt-live-transcribe' — wuerden als "unexpected keyword argument" schon lokal
# scheitern, bevor ueberhaupt ein Request rausgeht. ``extra_body`` reicht sie
# unveraendert an die API durch.
PARAMS_VIA_EXTRA_BODY = frozenset({"languages", "keywords"})



def _usage_int(usage: Any, field_name: str) -> Optional[int]:
    """Liest ein Token-Feld aus usage. None, wenn der Provider es nicht meldet."""
    raw: Any = getattr(usage, field_name, None) if usage is not None else None
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None

class OpenAIProvider:
    """
    OpenAI Provider-Implementierung.
    
    Implementiert das LLMProvider-Protocol für OpenAI-Services.
    Unterstützt Transcription, Chat-Completion und Vision API.
    """
    
    def __init__(
        self,
        api_key: str,
        base_url: Optional[str] = None,
        available_models: Optional[Dict[str, List[str]]] = None,
        **kwargs: Any
    ) -> None:
        """
        Initialisiert den OpenAI Provider.
        
        Args:
            api_key: OpenAI API-Key
            base_url: Optional, benutzerdefinierte Base-URL
            available_models: Optional, Dictionary mit Use-Case -> Liste von Modell-Namen aus Config
            **kwargs: Zusätzliche Parameter (werden ignoriert)
        """
        if not api_key:
            raise ValueError("OpenAI API-Key darf nicht leer sein")
        
        if base_url:
            self.client = OpenAI(api_key=api_key, base_url=base_url)
        else:
            self.client = OpenAI(api_key=api_key)
        
        self._api_key = api_key
        self._available_models = available_models or {}
    
    def get_provider_name(self) -> str:
        """Gibt den Namen des Providers zurück."""
        return "openai"
    
    def get_client(self) -> OpenAI:
        """Gibt den OpenAI-Client zurück."""
        return self.client

    def health_check(self) -> Dict[str, Any]:
        """
        Billige Erreichbarkeits-/Auth-Probe über ``GET /v1/models``.
        Listet Modelle (kostet kein Guthaben) und validiert damit Key + Netz.

        Returns:
            Dict mit reachable, latency_ms, detail, credit (None – OpenAI bietet
            keinen zuverlässigen Guthaben-Endpoint über dieses Interface).
        """
        start = time.time()
        try:
            client: Any = self.client
            try:
                client = client.with_options(timeout=8.0)
            except Exception:
                pass
            client.models.list()
            return {
                "reachable": True,
                "latency_ms": int((time.time() - start) * 1000),
                "detail": "models.list ok",
                "credit": None,
            }
        except Exception as exc:
            return {
                "reachable": False,
                "latency_ms": int((time.time() - start) * 1000),
                "detail": f"{type(exc).__name__}: {str(exc)[:160]}",
                "credit": None,
            }

    def transcribe(
        self,
        audio_data: bytes | Path,
        model: str,
        language: Optional[str] = None,
        context: Optional[TranscriptionContext] = None,
        **kwargs: Any
    ) -> tuple[TranscriptionResult, LLMRequest]:
        """
        Transkribiert Audio-Daten mit Whisper.
        
        Args:
            audio_data: Audio-Daten als Bytes oder Pfad zur Datei
            model: Zu verwendendes Modell (z.B. 'whisper-1')
            language: Optional, Sprache des Audios (ISO 639-1)
            context: Optional, Kontext zur Aufnahme (Thema, Begriffe, Sprachen).
                Welche Felder ankommen, entscheidet das Modell — siehe
                core/llm/transcription_context.py
            **kwargs: Zusätzliche Parameter: ``response_format`` (Wunsch; was das
                Modell nicht kann, wird vorab angepasst, siehe
                core/llm/transcription_quality.py) und ``audio_duration`` (Dauer der
                Aufnahme in Sekunden, falls der Aufrufer sie kennt — fuer das Ende des
                einzelnen Segments, wenn die Antwort keine Zeiten traegt)

        Returns:
            tuple[TranscriptionResult, LLMRequest]: Transkriptionsergebnis und LLM-Request-Info.
            Die Segmente tragen ``avg_logprob``, ``compression_ratio``, ``no_speech_prob``
            und ``quality_source`` („whisper", „logprobs" oder „none").

        Raises:
            ProcessingError: Bei Fehlern während der Transkription
        """
        start_time = time.time()

        try:
            # Bereite Datei vor
            if isinstance(audio_data, Path):
                audio_file = open(audio_data, 'rb')
                file_tuple = ("audio.mp3", audio_file, "audio/mpeg")
            else:
                audio_file = io.BytesIO(audio_data)
                file_tuple = ("audio.mp3", audio_file, "audio/mpeg")

            # Format und include vorab je Modell: whisper-1 bekommt verbose_json (Segmente
            # mit Werten), die GPT-Modelle json plus logprobs. Kein blinder Versuch mit
            # verbose_json mehr, der die Datei bei GPT-Modellen zweimal hochlud.
            # Wort-Zeitmarken nur auf ausdruecklichen Wunsch: sie kosten bei whisper-1 Text
            # (siehe plan_transcription_request).
            plan = plan_transcription_request(
                model, kwargs.get("response_format"), word_timestamps=bool(kwargs.get("word_timestamps", False))
            )
            api_params: Dict[str, Any] = {
                "model": model,
                "file": file_tuple,
                "response_format": plan.response_format,
            }
            if plan.include:
                api_params["include"] = list(plan.include)
            if plan.timestamp_granularities:
                # whisper-1: Wort-Zeitmarken fuer „Absatz anklicken, Stelle hoeren" in KS.
                api_params["timestamp_granularities"] = list(plan.timestamp_granularities)

            # Kontext anwenden: Sprache(n), Thema und Begriffe, soweit das Modell sie
            # annimmt. Verworfene Felder werden gemeldet, damit eine Fehlkonfiguration
            # (z.B. Begriffsliste an einem Modell ohne Unterstuetzung) auffaellt.
            effective_context = context or TranscriptionContext(language=language)
            if context is not None and language and not context.language:
                effective_context = TranscriptionContext(
                    language=language,
                    languages=context.languages,
                    prompt=context.prompt,
                    keywords=context.keywords,
                )
            applied = build_context_params(model, effective_context)
            api_params.update(applied.params)
            for note in applied.dropped:
                logger.warning(f"Transkriptions-Kontext teilweise verworfen — {note}")

            extra_body = {
                name: api_params.pop(name)
                for name in list(api_params)
                if name in PARAMS_VIA_EXTRA_BODY
            }
            if extra_body:
                api_params["extra_body"] = extra_body
            
            # API-Aufruf mit automatischem Retry bei bekannten Fehlern
            response: Any
            try:
                response = self.client.audio.transcriptions.create(**api_params)
            except Exception as first_error:
                error_str = str(first_error).lower()
                needs_retry = False
                
                # Retry-Grund 1: Sprache nicht unterstuetzt -> ohne language-Parameter
                if "unsupported_language" in error_str:
                    # Je nach Modell heisst das Feld "language" oder "languages".
                    api_params.pop("language", None)
                    retry_extra_body = api_params.get("extra_body")
                    if isinstance(retry_extra_body, dict):
                        retry_extra_body.pop("languages", None)
                        if not retry_extra_body:
                            api_params.pop("extra_body", None)
                    needs_retry = True
                
                # Retry-Grund 2: response_format nicht kompatibel (unbekanntes Modell,
                # das kein verbose_json kann)
                if "response_format" in error_str and "not compatible" in error_str:
                    api_params["response_format"] = "json"
                    needs_retry = True

                # Retry-Grund 3: include=["logprobs"] abgewiesen (z.B. Sprecher-Modelle:
                # "Logprobs are not supported for diarization models"). Dann ohne Werte,
                # und das Ergebnis sagt es: quality_source "none".
                if "include" in api_params and ("logprobs" in error_str or "include" in error_str):
                    api_params.pop("include", None)
                    logger.warning(
                        f"Modell '{model}' nimmt include=logprobs nicht an — Transkription ohne Verlässlichkeitswerte"
                    )
                    needs_retry = True

                if needs_retry:
                    # File-Handle resetten (wurde bereits gelesen)
                    if isinstance(audio_data, Path):
                        audio_file.close()
                        audio_file = open(audio_data, 'rb')
                    else:
                        audio_file = io.BytesIO(audio_data)
                    api_params["file"] = ("audio.mp3", audio_file, "audio/mpeg")
                    response = self.client.audio.transcriptions.create(**api_params)
                else:
                    raise
            
            # Datei schließen falls nötig
            if isinstance(audio_data, Path) and hasattr(audio_file, 'close'):
                audio_file.close()
            
            # Dauer berechnen
            duration = (time.time() - start_time) * 1000
            
            # Verbrauch: Modelle mit Abrechnung nach Dauer (gpt-transcribe, whisper-1)
            # melden Sekunden statt Tokens. Dann gibt es keine Tokens (0, nicht
            # erfunden) und der Preis kommt aus den Sekunden.
            seconds_billed = billed_seconds(response)
            cost = estimate_transcription_cost(model, seconds_billed)
            # Token-Abrechnung: Preis aus der Aufteilung, die der Anbieter nennt.
            split = token_split(response)
            if seconds_billed is None:
                cost = estimate_transcription_token_cost(model, split)
            tokens = 0
            if seconds_billed is None:
                if hasattr(response, 'usage') and response.usage:
                    tokens = int(getattr(response.usage, 'total_tokens', 0) or 0)
                else:
                    # Schätzung basierend auf Textlänge
                    text = response.text if hasattr(response, 'text') else ""
                    tokens = int(len(text.split()) * 1.5)
                # Ohne Dauer-Abrechnung bleibt der bisherige Mindestwert.
                if tokens <= 0:
                    tokens = 1

            # TranscriptionResult erstellen
            transcription_text = response.text if hasattr(response, 'text') and response.text else "[Keine Sprache erkannt]"

            # Vom Modell gemeldete Sprachen (whisper: "german", gpt-transcribe: languages[].code,
            # bei gemischter Rede mehrere ohne Rangfolge). ``model_language`` nur, wenn es
            # genau eine war: sonst wuerde ein gemischtes Stueck als eine Sprache gefuehrt
            # und spaeter komplett in die Zielsprache uebersetzt (Pruef-Transkript 09.10.2026).
            model_languages: List[str] = []
            for raw_code in reported_languages(response):
                iso = self._convert_to_iso_code(raw_code)
                if iso != "auto" and iso not in model_languages:
                    model_languages.append(iso)
            model_language: Optional[str] = model_languages[0] if len(model_languages) == 1 else None

            # Arbeitssprache: Vorgabe des Aufrufers, bei "auto" die erkannte.
            source_language = language or "auto"
            if source_language == "auto" and model_language:
                source_language = model_language

            # Segmente mit Werten: whisper-1 liefert sie je Abschnitt, GPT-Modelle als
            # Token-Logprobs ueber den ganzen Text (ein Segment), Sprecher-Modelle gar nicht.
            # Ende des einzelnen Segments: Dauer laut Antwort, sonst laut Aufrufer, sonst
            # (letzter Ausweg, wie bisher) die Antwortzeit.
            known_duration = audio_duration(response)
            caller_duration = kwargs.get("audio_duration")
            if known_duration is None and isinstance(caller_duration, (int, float)) and caller_duration > 0:
                known_duration = float(caller_duration)
            end_seconds = known_duration if known_duration is not None else duration / 1000.0
            segments, quality_source = segments_from_response(
                response, text=transcription_text, end_seconds=end_seconds,
                language=model_language, languages=model_languages or None,
            )
            logger.info(
                f"Transkription mit '{model}': {len(segments)} Segment(e), Verlässlichkeitswerte aus '{quality_source}'"
            )

            transcription_result = TranscriptionResult(
                text=transcription_text,
                source_language=source_language,
                segments=segments,
                detected_language=model_language,
            )
            
            # LLMRequest erstellen
            llm_request = LLMRequest(
                model=model,
                purpose="transcription",
                tokens=tokens,
                duration=duration,
                processor="OpenAIProvider",
                cost=cost,
                seconds=seconds_billed,
                # Eingabe = Text + Audio; die Aufteilung nennt nur der Anbieter.
                prompt_tokens=(split[0] + split[1]) if split is not None else None,
                completion_tokens=split[2] if split is not None else None,
            )

            return transcription_result, llm_request
            
        except Exception as e:
            duration = (time.time() - start_time) * 1000
            raise ProcessingError(
                f"Fehler bei der OpenAI-Transkription: {str(e)}",
                details={'error_type': 'TRANSCRIPTION_ERROR', 'duration_ms': duration}
            ) from e
    
    def transcribe_diarized(
        self,
        audio_data: bytes | Path,
        model: str,
        context: Optional[TranscriptionContext] = None,
        chunking_strategy: Any = "auto",
    ) -> tuple[Any, LLMRequest, List[str]]:
        """
        Transkribiert EIN Stueck mit Sprecher-Erkennung (``response_format=diarized_json``).

        Anders als ``transcribe`` gibt es hier keinen Retry auf ``json``: ohne
        ``diarized_json`` gaebe es keine Sprecher, und genau die sind der Zweck.
        Der Aufrufer schneidet die Stuecke (hoechstens 25 MB und 1500 s je Anfrage)
        und liest die Antwort mit ``core.llm.diarization.read_diarized_segments``.

        Args:
            audio_data: Audio-Daten als Bytes oder Pfad
            model: Modell aus der Maske (Use-Case ``diarized_transcription``)
            context: Kontext zur Aufnahme; Sprache geht durch, ``prompt`` und
                ``keywords`` nimmt das Modell nicht — sie werden gemeldet, nicht
                verschluckt
            chunking_strategy: ``"auto"`` (Anbieter schneidet serverseitig an
                Sprechpausen) oder ein ``server_vad``-Dict; ab 30 s Pflicht

        Returns:
            (rohe Antwort, LLMRequest, verworfene Kontextfelder)
        """
        start_time = time.time()
        audio_file: Any = None
        try:
            if isinstance(audio_data, Path):
                audio_file = open(audio_data, "rb")
            else:
                audio_file = io.BytesIO(audio_data)

            api_params: Dict[str, Any] = {
                "model": model,
                "file": ("audio.mp3", audio_file, "audio/mpeg"),
                "response_format": "diarized_json",
                "chunking_strategy": chunking_strategy,
            }
            applied = build_context_params(model, context or TranscriptionContext())
            # Nur die Sprache ist hier zulaessig; alles andere hat build_context_params
            # fuer dieses Modell bereits als verworfen gemeldet.
            if "language" in applied.params:
                api_params["language"] = applied.params["language"]
            for note in applied.dropped:
                logger.warning(f"Sprecher-Transkription: Kontext verworfen — {note}")

            response: Any = self.client.audio.transcriptions.create(**api_params)

            duration = (time.time() - start_time) * 1000
            # Wie in transcribe(): Sekunden-Abrechnung heisst 0 Tokens. Einen Preis
            # gibt es nur fuer Modelle mit Listenpreis je Minute.
            seconds_billed = billed_seconds(response)
            cost = estimate_transcription_cost(model, seconds_billed)
            # Token-Abrechnung: Preis aus der Aufteilung, die der Anbieter nennt.
            split = token_split(response)
            if seconds_billed is None:
                cost = estimate_transcription_token_cost(model, split)
            tokens = 0
            if seconds_billed is None:
                usage = getattr(response, "usage", None)
                if usage is not None:
                    tokens = int(getattr(usage, "total_tokens", 0) or 0)
                if tokens <= 0:
                    text = getattr(response, "text", "") or ""
                    tokens = max(1, int(len(str(text).split()) * 1.5))

            llm_request = LLMRequest(
                model=model,
                purpose="diarized_transcription",
                tokens=tokens,
                duration=duration,
                processor="OpenAIProvider",
                cost=cost,
                seconds=seconds_billed,
                # Eingabe = Text + Audio; die Aufteilung nennt nur der Anbieter.
                prompt_tokens=(split[0] + split[1]) if split is not None else None,
                completion_tokens=split[2] if split is not None else None,
            )
            return response, llm_request, list(applied.dropped)

        except Exception as e:
            duration = (time.time() - start_time) * 1000
            raise ProcessingError(
                f"Fehler bei der OpenAI-Sprecher-Transkription: {str(e)}",
                details={"error_type": "TRANSCRIPTION_ERROR", "duration_ms": duration},
            ) from e
        finally:
            if isinstance(audio_data, Path) and audio_file is not None:
                audio_file.close()

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0.7,
        max_tokens: Optional[int] = None,
        **kwargs: Any
    ) -> tuple[str, LLMRequest]:
        """
        Führt eine Chat-Completion-Anfrage durch.
        
        Args:
            messages: Liste von Nachrichten im Format [{"role": "user", "content": "..."}]
            model: Zu verwendendes Modell
            temperature: Temperature für die Antwort (0.0-2.0)
            max_tokens: Optional, maximale Anzahl Tokens
            **kwargs: Zusätzliche Parameter (functions, function_call, etc.)
            
        Returns:
            tuple[str, LLMRequest]: Antwort-Text und LLM-Request-Info
            
        Raises:
            ProcessingError: Bei Fehlern während der Chat-Completion
        """
        start_time = time.time()
        
        try:
            # API-Parameter vorbereiten
            api_params: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature
            }
            
            if max_tokens:
                api_params["max_tokens"] = max_tokens
            
            # Zusätzliche Parameter hinzufügen (functions, function_call, etc.)
            for key, value in kwargs.items():
                if key not in ['model', 'messages', 'temperature', 'max_tokens']:
                    api_params[key] = value
            
            # API-Aufruf
            response: ChatCompletion = self.client.chat.completions.create(**api_params)
            
            # Dauer berechnen
            duration = (time.time() - start_time) * 1000
            
            # Antwort extrahieren
            if not response.choices or not response.choices[0].message:
                raise ProcessingError("Keine gültige Antwort von OpenAI erhalten")
            
            content = response.choices[0].message.content or ""
            
            # Tokens extrahieren
            tokens = 0
            if response.usage:
                tokens = response.usage.total_tokens if hasattr(response.usage, 'total_tokens') else 0
            
            # Stelle sicher, dass tokens mindestens 1 ist (eine API-Anfrage verbraucht immer Tokens)
            if tokens <= 0:
                tokens = 1  # Mindestwert für eine API-Anfrage
            
            # LLMRequest erstellen
            llm_request = LLMRequest(
                model=model,
                purpose="chat_completion",
                tokens=tokens,
                duration=duration,
                processor="OpenAIProvider",
                prompt_tokens=_usage_int(response.usage, "prompt_tokens"),
                completion_tokens=_usage_int(response.usage, "completion_tokens"),
            )
            
            return content, llm_request
            
        except Exception as e:
            duration = (time.time() - start_time) * 1000
            raise ProcessingError(
                f"Fehler bei der OpenAI Chat-Completion: {str(e)}",
                details={'error_type': 'CHAT_COMPLETION_ERROR', 'duration_ms': duration}
            ) from e
    
    def vision(
        self,
        image_data: Union[bytes, List[bytes]],
        prompt: str,
        model: str,
        max_tokens: Optional[int] = None,
        **kwargs: Any
    ) -> tuple[str, LLMRequest]:
        """
        Verarbeitet ein Bild mit Vision API.

        Hinweis: Diese Implementierung unterstützt aktuell **nur Einzelbilder**.
        Wird eine Liste mit mehr als einem Bild übergeben, wird ein
        `ProcessingError` geworfen (siehe Protocol). Für Multi-Image-Calls
        bitte den OpenRouter-Provider nutzen.

        Args:
            image_data: Bild-Daten als Bytes oder 1-elementige Liste.
            prompt: Text-Prompt für die Bildanalyse
            model: Zu verwendendes Modell (z.B. 'gpt-4o')
            max_tokens: Optional, maximale Anzahl Tokens
            **kwargs: Zusätzliche Parameter

        Returns:
            tuple[str, LLMRequest]: Extrahierter Text und LLM-Request-Info

        Raises:
            ProcessingError: Bei Fehlern während der Vision-API-Verarbeitung
                oder wenn Multi-Image angefordert wird.
        """
        start_time = time.time()

        # Eingabe normalisieren: nur Einzelbild zugelassen.
        if isinstance(image_data, (bytes, bytearray)):
            img_bytes: bytes = bytes(image_data)
        else:
            if len(image_data) != 1:
                raise ProcessingError(
                    "OpenAI-Provider: Multi-Image-Vision wird nicht unterstützt. "
                    "Bitte nur ein Bild pro Aufruf übergeben.",
                    details={'error_type': 'VISION_MULTI_IMAGE_NOT_SUPPORTED'}
                )
            img_bytes = image_data[0]

        try:
            import base64

            image_base64 = base64.b64encode(img_bytes).decode('utf-8')
            
            # API-Parameter vorbereiten
            api_params: Dict[str, Any] = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": prompt
                            },
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{image_base64}",
                                    "detail": kwargs.get("detail", "high")
                                }
                            }
                        ]
                    }
                ]
            }
            
            if max_tokens:
                api_params["max_tokens"] = max_tokens
            
            if "temperature" in kwargs:
                api_params["temperature"] = kwargs["temperature"]
            
            # API-Aufruf
            response: ChatCompletion = self.client.chat.completions.create(**api_params)
            
            # Dauer berechnen
            duration = (time.time() - start_time) * 1000
            
            # Antwort extrahieren
            if not response.choices or not response.choices[0].message:
                raise ProcessingError("Keine gültige Antwort von OpenAI Vision API erhalten")
            
            content = response.choices[0].message.content or ""
            
            # Tokens extrahieren
            tokens = 0
            if response.usage:
                tokens = response.usage.total_tokens if hasattr(response.usage, 'total_tokens') else 0
            
            # Stelle sicher, dass tokens mindestens 1 ist (eine API-Anfrage verbraucht immer Tokens)
            if tokens <= 0:
                tokens = 1  # Mindestwert für eine API-Anfrage
            
            # LLMRequest erstellen
            llm_request = LLMRequest(
                model=model,
                purpose="vision",
                tokens=tokens,
                duration=duration,
                processor="OpenAIProvider"
            )
            
            return content, llm_request
            
        except Exception as e:
            duration = (time.time() - start_time) * 1000
            raise ProcessingError(
                f"Fehler bei der OpenAI Vision API: {str(e)}",
                details={'error_type': 'VISION_ERROR', 'duration_ms': duration}
            ) from e
    
    def get_available_models(self, use_case: UseCase) -> List[str]:
        """
        Gibt die verfügbaren Modelle für einen Use-Case zurück.
        Lädt Modelle ausschließlich aus Config (config.yaml).
        
        Args:
            use_case: Der Use-Case für den Modelle abgerufen werden sollen
            
        Returns:
            List[str]: Liste der verfügbaren Modell-Namen
            
        Raises:
            ProcessingError: Wenn keine Modelle in der Config für diesen Use-Case konfiguriert sind
        """
        use_case_str = use_case.value
        
        # Lade ausschließlich aus Config
        if self._available_models and use_case_str in self._available_models:
            models = self._available_models[use_case_str]
            if models:
                return models
        
        # Wenn keine Modelle in Config gefunden wurden, Fehler werfen
        raise ProcessingError(
            f"Keine Modelle für Use-Case '{use_case_str}' in der Config konfiguriert. "
            f"Bitte konfigurieren Sie 'available_models.{use_case_str}' für Provider '{self.get_provider_name()}' in config.yaml"
        )
    
    def embedding(
        self,
        texts: List[str],
        model: str,
        input_type: str = "document",
        dimensions: Optional[int] = None,
        **kwargs: Any
    ) -> tuple[List[List[float]], LLMRequest]:
        """
        OpenAI unterstützt keine direkte Embedding-API über dieses Interface.
        Verwenden Sie den OpenAI Embeddings-Endpoint direkt oder VoyageAI für Embeddings.
        
        Raises:
            ProcessingError: OpenAI unterstützt keine Embeddings über dieses Interface
        """
        raise ProcessingError(
            "OpenAI unterstützt keine Embeddings über dieses Interface. "
            "Verwenden Sie VoyageAI für Embeddings oder den OpenAI Embeddings-Endpoint direkt."
        )
    
    def text2image(
        self,
        prompt: str,
        model: str,
        size: str = "1024x1024",
        quality: str = "standard",
        n: int = 1,
        **kwargs: Any
    ) -> tuple[bytes, LLMRequest]:
        """
        OpenAI unterstützt Text2Image über eine separate Images API.
        Diese Implementierung nutzt OpenRouter für Text2Image.
        
        Raises:
            ProcessingError: OpenAI Provider unterstützt Text2Image nicht über dieses Interface
        """
        raise ProcessingError(
            "OpenAI Provider unterstützt Text2Image nicht über dieses Interface. "
            "Verwenden Sie OpenRouter Provider für Text2Image oder die OpenAI Images API direkt."
        )
    
    def is_use_case_supported(self, use_case: UseCase) -> bool:
        """
        Prüft, ob der Provider einen bestimmten Use-Case unterstützt.
        
        Args:
            use_case: Der zu prüfende Use-Case
            
        Returns:
            bool: True wenn unterstützt, False sonst
        """
        return use_case in [
            UseCase.TRANSCRIPTION,
            # Live-Transkription laeuft nicht ueber diesen Provider-Client, sondern ueber eine
            # Realtime-Session beim gleichen Anbieter (siehe core/llm/realtime_transcription.py).
            # Der Use-Case gehoert trotzdem hierher, damit die Konfigurationsmaske ihn anbietet.
            UseCase.LIVE_TRANSCRIPTION,
            # Datei-Transkription mit Sprechern (transcribe_diarized).
            UseCase.DIARIZED_TRANSCRIPTION,
            UseCase.IMAGE2TEXT,
            UseCase.CHAT_COMPLETION,
            UseCase.OCR_PDF
        ]
    
    def _convert_to_iso_code(self, language: str) -> str:
        """
        Konvertiert Whisper Sprachbezeichnung in ISO 639-1 Code.
        
        Args:
            language: Sprachbezeichnung von Whisper (z.B. 'english')
            
        Returns:
            str: ISO 639-1 Sprachcode (z.B. 'en')
        """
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
        
        normalized = language.lower().strip()
        
        # "auto" oder leerer String bleiben erhalten
        if not normalized or normalized == "auto":
            return "auto"
        
        if len(normalized) == 2:
            return normalized
        
        # Unbekannte Sprache: "auto" statt falschem 'en'-Fallback
        mapped = language_map.get(normalized)
        return mapped if mapped else "auto"


