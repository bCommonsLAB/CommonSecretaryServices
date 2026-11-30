"""
Kosten fuer Transkriptions-Aufrufe mit Abrechnung nach Dauer.

``gpt-transcribe`` und ``whisper-1`` rechnen nach Minuten Audio ab, nicht nach
Tokens. Die Antwort traegt dann ``usage = {"type": "duration", "seconds": N}``
und keinen USD-Betrag (Probe 29.11.2026: 276 s fuer ein Stueck von 275,4 s).
Der Preis wird deshalb aus dem Listenpreis je Minute gerechnet (wie
embedding_cost.py fuer Voyage und ocr_cost.py fuer Mistral-OCR).

Quelle der Preise: offizielle OpenAI-Preisseite
https://developers.openai.com/api/docs/pricing — Stand 29.11.2026.

Ein Modell ohne Eintrag hat KEINEN Preis: estimate_transcription_cost gibt dann
0.0 zurueck, und der Aufruf zaehlt in der Metrik als ``unpriced_requests``.
Kein Durchschnitts- oder Ersatzpreis. Bewusst NICHT eingetragen sind die Modelle
mit Token-Preis (``gpt-4o-transcribe``, ``gpt-4o-mini-transcribe``,
``gpt-4o-transcribe-diarize``): ihr Minutenwert auf der Preisseite ist dort als
Schaetzung ausgewiesen, nicht als Abrechnungsgroesse.
"""

from typing import Any, Dict, Optional, Tuple

# USD je Minute Audio (Listenpreis).
TRANSCRIPTION_USD_PER_MINUTE: Dict[str, float] = {
    "gpt-transcribe": 0.0045,
    "whisper-1": 0.006,
}


# USD je 1 Mio. Tokens fuer Modelle mit Token-Abrechnung, je Modell:
# {"text_input": .., "audio_input": .., "output": ..}.
# BEWUSST LEER (K3, 29.11.2026): Die Preisseite war beim Bau nicht erreichbar,
# und ein Preis aus dem Gedaechtnis waere eine Schaetzung. Die Aufteilung der
# Tokens wird bereits gelesen und in der Metrik abgelegt (token_split); sobald
# hier ein Listenpreis mit Quelle und Datum steht, tragen die Aufrufe einen
# Preis. Bis dahin bleiben sie „Preis unbekannt".
TRANSCRIPTION_USD_PER_MILLION_TOKENS: Dict[str, Dict[str, float]] = {}


def token_split(response: Any) -> Optional[Tuple[int, int, int]]:
    """
    (Text-Eingabe, Audio-Eingabe, Ausgabe) in Tokens laut Antwort, oder None.

    Nur ``usage.type == "tokens"`` zaehlt. Fehlt die Aufteilung der Eingabe
    (``input_token_details``), gibt es keine Zahl — die Summe allein reicht
    fuer einen Preis nicht, weil Audio und Text verschieden kosten.
    """
    usage = _get(response, "usage")
    if usage is None or _get(usage, "type") != "tokens":
        return None
    details = _get(usage, "input_token_details")
    text_in, audio_in = _get(details, "text_tokens"), _get(details, "audio_tokens")
    output = _get(usage, "output_tokens")
    values = (text_in, audio_in, output)
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
        return None
    return int(text_in), int(audio_in), int(output)


def estimate_transcription_token_cost(model: str, split: Optional[Tuple[int, int, int]]) -> float:
    """
    USD fuer einen Transkriptions-Aufruf mit Token-Abrechnung nach Listenpreis.

    Returns:
        Kosten in USD; 0.0, wenn das Modell keinen Preis hat oder die
        Aufteilung fehlt (0.0 bedeutet in der Metrik „Preis unbekannt").
    """
    price = TRANSCRIPTION_USD_PER_MILLION_TOKENS.get(model)
    if price is None or split is None:
        return 0.0
    text_in, audio_in, output = split
    return (
        text_in * price["text_input"] + audio_in * price["audio_input"] + output * price["output"]
    ) / 1_000_000.0


def has_transcription_price(model: str) -> bool:
    """True, wenn fuer das Modell ein Listenpreis je Minute hinterlegt ist."""
    return model in TRANSCRIPTION_USD_PER_MINUTE


def billed_seconds(response: Any) -> Optional[float]:
    """
    Abgerechnete Sekunden laut Antwort, oder None.

    Nur ``usage.type == "duration"`` zaehlt: das ist die Abrechnungsgroesse des
    Anbieters. Die Dauer aus ``verbose_json`` oder vom Aufrufer ist es nicht.
    """
    usage = _get(response, "usage")
    if usage is None or _get(usage, "type") != "duration":
        return None
    raw = _get(usage, "seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw > 0 else None


def estimate_transcription_cost(model: str, seconds: Optional[float]) -> float:
    """
    USD fuer einen Transkriptions-Aufruf nach Listenpreis je Minute.

    Returns:
        Kosten in USD; 0.0, wenn das Modell keinen Preis hat oder keine
        abgerechneten Sekunden vorliegen (0.0 bedeutet in der Metrik „Preis
        unbekannt", siehe LLMRequest.cost).
    """
    if seconds is None or seconds <= 0:
        return 0.0
    price = TRANSCRIPTION_USD_PER_MINUTE.get(model)
    if price is None:
        return 0.0
    return (float(seconds) / 60.0) * price


def _get(source: Any, name: str) -> Any:
    """Liest ein Feld aus einem Dict oder einem SDK-Objekt."""
    if source is None:
        return None
    if isinstance(source, dict):
        return source.get(name)
    return getattr(source, name, None)
