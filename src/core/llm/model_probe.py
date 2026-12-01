"""
@fileoverview Modell-Probe - kurze Rueckfrage beim Anbieter, bevor ein Modell zugeordnet wird

@description
Eine Probe ist ein einziger, kleiner Aufruf mit genau dem Modell, das zugeordnet
werden soll. Sie geht direkt an den Anbieter und aendert keine Zuordnung.

Nicht jeder Use-Case hat eine Probe. PROBE_KINDS nennt fuer JEDEN Use-Case, ob und
welche es gibt (None = keine) - mit Begruendung in NO_PROBE_REASONS. Ein neuer
Use-Case ohne Eintrag laesst den Test in test_llm_model_probe.py rot werden.

@module core.llm.model_probe
"""
from __future__ import annotations

import io
import re
import time
from typing import Any, Callable, Dict, Optional

from .model_assignment import ProbeResult
from .use_cases import UseCase

PROBE_CHAT = "chat"
PROBE_EMBEDDING = "embedding"
PROBE_VISION = "vision"

# Fuer jeden Use-Case: Art der Probe oder None.
PROBE_KINDS: Dict[str, Optional[str]] = {
    UseCase.CHAT_COMPLETION.value: PROBE_CHAT,
    UseCase.TRANSFORMER_XXL.value: PROBE_CHAT,
    UseCase.EMBEDDING.value: PROBE_EMBEDDING,
    UseCase.IMAGE2TEXT.value: PROBE_VISION,
    UseCase.IMAGE_ANALYSIS.value: PROBE_VISION,
    UseCase.TRANSCRIPTION.value: None,
    UseCase.LIVE_TRANSCRIPTION.value: None,
    UseCase.OCR_PDF.value: None,
    UseCase.TEXT2IMAGE.value: None,
}

# Warum es keine Probe gibt - die Maske zeigt den Text an.
NO_PROBE_REASONS: Dict[str, str] = {
    UseCase.TRANSCRIPTION.value: "Braucht eine Audio-Probedatei; im Dienst liegt keine.",
    UseCase.LIVE_TRANSCRIPTION.value: "Läuft über eine Live-Verbindung mit Mikrofon; das lässt sich hier nicht nachstellen.",
    UseCase.OCR_PDF.value: "Braucht ein Probe-PDF; im Dienst liegt keines.",
    UseCase.TEXT2IMAGE.value: "Eine Probe würde ein Bild erzeugen und kostet jedes Mal Geld.",
}

# Kurze Beschreibung der Probe fuer die Maske.
PROBE_LABELS: Dict[str, str] = {
    PROBE_CHAT: "kurze Textfrage",
    PROBE_EMBEDDING: "ein Satz wird eingebettet",
    PROBE_VISION: "kleines Testbild wird beschrieben",
}

_MAX_ERROR_LENGTH = 400


def short_error(exc: BaseException) -> str:
    """
    Der Kern einer Anbieter-Fehlermeldung fuer die Maske.

    Die Anbieter-Clients haengen die ganze Antwort an (samt Konto-Kennung). Steht
    darin eine 'message', zeigen wir nur die; sonst den gekuerzten Text.
    """
    text = str(exc).strip() or type(exc).__name__
    found = re.search(r"""['"]message['"]:\s*(['"])(.+?)\1""", text)
    if found:
        text = found.group(2)
    return text[:_MAX_ERROR_LENGTH]


def probe_kind(use_case: str) -> Optional[str]:
    """Art der Probe fuer den Use-Case. Unbekannter Use-Case: Fehler statt stillem None."""
    if use_case not in PROBE_KINDS:
        raise ValueError(f"Fuer Use-Case '{use_case}' ist nicht festgelegt, ob es eine Probe gibt")
    return PROBE_KINDS[use_case]


def _test_image_png() -> bytes:
    """Ein kleines Testbild: schwarzes Quadrat auf weissem Grund."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (96, 96), "white")
    ImageDraw.Draw(image).rectangle((24, 24, 72, 72), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _call_chat(provider: Any, model_name: str) -> str:
    # 64 Token: Modelle, die erst "nachdenken", liefern mit sehr wenigen Token gar nichts.
    content, _ = provider.chat_completion(
        messages=[{"role": "user", "content": "Antworte nur mit dem Wort OK."}],
        model=model_name,
        temperature=0.0,
        max_tokens=64,
    )
    return "" if content is None else str(content)


def _call_embedding(provider: Any, model_name: str) -> str:
    vectors, _ = provider.embedding(texts=["Probe"], model=model_name)
    if not vectors or not vectors[0]:
        raise RuntimeError("Der Anbieter hat keinen Vektor geliefert")
    return f"Vektor mit {len(vectors[0])} Werten"


def _call_vision(provider: Any, model_name: str) -> str:
    content, _ = provider.vision(
        image_data=_test_image_png(),
        prompt="Welche Form ist auf dem Bild? Antworte mit einem Wort.",
        model=model_name,
        max_tokens=64,
    )
    return "" if content is None else str(content)


_CALLS: Dict[str, Callable[[Any, str], str]] = {
    PROBE_CHAT: _call_chat,
    PROBE_EMBEDDING: _call_embedding,
    PROBE_VISION: _call_vision,
}


def run_probe(
    use_case: str,
    model_name: str,
    get_provider: Callable[[], Any],
) -> ProbeResult:
    """
    Fuehrt die Probe fuer den Use-Case mit genau diesem Modell aus.

    Args:
        use_case: Der Use-Case (muss eine Probe haben)
        model_name: Modellname ohne Anbieter-Praefix
        get_provider: liefert die Anbieter-Instanz; ein Fehler dabei (kein Schluessel,
            Anbieter abgeschaltet) zaehlt als gescheiterte Probe

    Returns:
        ProbeResult mit Dauer; bei Fehler steht der Text des Anbieters in `message`
    """
    kind = probe_kind(use_case)
    if kind is None:
        raise ValueError(f"Fuer Use-Case '{use_case}' gibt es keine Probe")
    start = time.time()
    try:
        # Bewusst KEINE Vorabfrage ueber is_use_case_supported(): Die Listen der
        # Anbieter sind unvollstaendig (OpenRouter nennt dort z. B. transformer_xxl
        # und image_analysis nicht, obwohl beide darueber laufen). Der echte Aufruf
        # ist der Beleg.
        answer = _CALLS[kind](get_provider(), model_name)
    except Exception as exc:  # jede Stoerung ist ein Befund fuer die Maske
        return ProbeResult(False, int((time.time() - start) * 1000), short_error(exc))
    return ProbeResult(True, int((time.time() - start) * 1000), answer.strip()[:120])
