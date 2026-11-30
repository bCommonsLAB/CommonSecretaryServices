"""
@fileoverview Cache-Schluessel fuer Audio-Ergebnisse

@description
Der Schluessel entscheidet, ob ein frueheres Ergebnis wiederverwendet wird. Alles, was
das Ergebnis aendert, muss hinein: Quelle, Zielsprache, Template, Kontext und der
Uebersetzungs-Schalter.

Reine Funktion, damit sie ohne Processor-Instanz testbar ist.

Der fruehere Modus-Anteil (``|mode=diarized``) ist mit dem Sprecher-Weg am 30.11.2026
entfallen. Der normale Weg hat nie einen Modus in den Schluessel geschrieben; seine
Schluessel sind unveraendert.

@module processors.audio_cache_key

@exports
- build_audio_cache_key_base: Baut den Klartext-Schluessel (vor dem Hashen)
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional

from src.core.llm.transcription_context import TranscriptionContext


def _source_base(audio_path: str, source_info: Optional[Dict[str, Any]]) -> str:
    """Quelle: Video-ID, sonst Originalname, sonst Pfad (+ Groesse, wenn bekannt)."""
    if source_info:
        if source_info.get("video_id"):
            return str(source_info["video_id"])
        if source_info.get("original_filename"):
            return str(source_info["original_filename"])
    try:
        file_size: Optional[int] = Path(audio_path).stat().st_size
    except OSError:
        file_size = None
    return f"{audio_path}_{file_size}" if file_size else audio_path


def build_audio_cache_key_base(
    audio_path: str,
    source_info: Optional[Dict[str, Any]] = None,
    target_language: Optional[str] = None,
    template: Optional[str] = None,
    transcription_context: Optional[TranscriptionContext] = None,
    translate: bool = True,
) -> str:
    """Baut den Klartext-Schluessel. Der Aufrufer hasht ihn (generate_cache_key)."""
    base_key = _source_base(audio_path, source_info)
    if target_language:
        base_key += f"|lang={target_language}"
    if template:
        base_key += f"|template={template}"
    if transcription_context is not None and not transcription_context.is_empty:
        base_key += f"|context={json.dumps(transcription_context.to_dict(), sort_keys=True)}"
    # Nur der abweichende Wert kommt hinein, damit bestehende Eintraege gueltig bleiben.
    # Ohne ihn bekaeme translate=false das frueher uebersetzte Ergebnis aus dem Cache.
    if not translate:
        base_key += "|translate=0"
    return base_key
