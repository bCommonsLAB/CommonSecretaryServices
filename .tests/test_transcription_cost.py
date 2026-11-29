"""
Unit-Tests fuer die Abrechnung der Transkription nach Dauer.

Befund 29.11.2026: gpt-transcribe meldet ``usage = {"type": "duration",
"seconds": N}``. Der Provider las nur ``total_tokens`` und verbuchte deshalb
1 Token je Aufruf und keinen Preis.

Ausfuehren:
    venv\\Scripts\\activate; $env:PYTHONPATH = "."; python -m pytest .tests/test_transcription_cost.py -q
"""

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import patch

import pytest

from src.core.llm.providers.openai_provider import OpenAIProvider
from src.core.llm.transcription_cost import (
    billed_seconds,
    estimate_transcription_cost,
    has_transcription_price,
)
from src.core.models.llm import LLMRequest
from src.utils.performance_tracker import PerformanceTracker


class _Client:
    """Antwortet auf jede Transkriptions-Anfrage mit derselben Antwort."""

    def __init__(self, antwort: Any) -> None:
        self.aufrufe: List[Dict[str, Any]] = []
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self._create))
        self._antwort = antwort

    def _create(self, **params: Any) -> Any:
        self.aufrufe.append(params)
        return self._antwort


def _provider(antwort: Any) -> OpenAIProvider:
    with patch("src.core.llm.providers.openai_provider.OpenAI", return_value=_Client(antwort)):
        return OpenAIProvider(api_key="test-key")


# Form der echten Antwort von gpt-transcribe (Probe 29.11.2026, Stueck von 275,4 s).
DAUER_ANTWORT = SimpleNamespace(
    text="Guten Tag und willkommen.",
    languages=[SimpleNamespace(code="de")],
    usage=SimpleNamespace(type="duration", seconds=276, duration=None),
)

TOKEN_ANTWORT = SimpleNamespace(
    text="Guten Tag und willkommen.",
    usage=SimpleNamespace(type="tokens", input_tokens=14, output_tokens=45, total_tokens=59),
)


def test_billed_seconds_reads_duration_usage() -> None:
    assert billed_seconds(DAUER_ANTWORT) == 276.0
    assert billed_seconds({"usage": {"type": "duration", "seconds": 120}}) == 120.0


def test_billed_seconds_is_none_without_duration_usage() -> None:
    assert billed_seconds(TOKEN_ANTWORT) is None
    assert billed_seconds(SimpleNamespace(text="x", usage=None)) is None
    assert billed_seconds({"usage": {"type": "duration", "seconds": 0}}) is None
    assert billed_seconds({"usage": {"type": "duration", "seconds": "276"}}) is None


def test_cost_per_minute_for_known_models() -> None:
    assert estimate_transcription_cost("gpt-transcribe", 60) == pytest.approx(0.0045)
    assert estimate_transcription_cost("gpt-transcribe", 276) == pytest.approx(0.0207)
    assert estimate_transcription_cost("whisper-1", 600) == pytest.approx(0.06)


def test_unknown_model_or_missing_seconds_has_no_price() -> None:
    # Kein Ersatzpreis: 0.0 heisst in der Metrik „Preis unbekannt".
    assert has_transcription_price("gpt-4o-transcribe-diarize") is False
    assert estimate_transcription_cost("gpt-4o-transcribe-diarize", 276) == 0.0
    assert estimate_transcription_cost("gpt-transcribe", None) == 0.0
    assert estimate_transcription_cost("gpt-transcribe", 0) == 0.0


def test_llm_request_accepts_zero_tokens() -> None:
    req = LLMRequest(model="gpt-transcribe", purpose="transcription", tokens=0,
                     duration=1.0, processor="p", cost=0.0207)
    assert req.tokens == 0
    with pytest.raises(ValueError):
        LLMRequest(model="gpt-transcribe", purpose="transcription", tokens=-1,
                   duration=1.0, processor="p")


def test_transcribe_books_seconds_as_cost_and_no_tokens() -> None:
    _result, request = _provider(DAUER_ANTWORT).transcribe(b"audio", model="gpt-transcribe")
    assert request.tokens == 0
    assert request.cost == pytest.approx(0.0207)


def test_transcribe_keeps_tokens_when_provider_reports_them() -> None:
    _result, request = _provider(TOKEN_ANTWORT).transcribe(b"audio", model="gpt-4o-transcribe")
    assert request.tokens == 59
    assert request.cost == 0.0


def test_diarized_duration_usage_without_price_stays_unpriced() -> None:
    antwort = SimpleNamespace(text="A: Hallo.", segments=[],
                              usage=SimpleNamespace(type="duration", seconds=27))
    _response, request, _dropped = _provider(antwort).transcribe_diarized(
        b"audio", model="gpt-4o-transcribe-diarize"
    )
    assert request.tokens == 0
    assert request.cost == 0.0


def test_metric_counts_duration_call_as_priced() -> None:
    _result, request = _provider(DAUER_ANTWORT).transcribe(b"audio", model="gpt-transcribe")
    tracker = PerformanceTracker("test-transcription-cost")
    tracker.add_llm_request_list([request])
    resources = tracker.measurements["resources"]
    assert resources["priced_requests"] == 1
    assert resources["unpriced_requests"] == 0
    assert resources["total_tokens"] == 0
    assert resources["total_cost"] == pytest.approx(0.0207)
