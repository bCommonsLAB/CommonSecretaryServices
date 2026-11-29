"""
Welle K3: einheitlicher Block ``usage`` (src/core/llm/usage_block.py) und was
dazugehoert — Aufruf-Zeilen im Tracker, Kostenstatus „free", Einheiten,
Token-Aufteilung der Transkription, laengere Quell-Kennung, ``translate`` bei
Video.

Laeuft ohne MongoDB und ohne Netz.
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from src.core.exceptions import ProcessingError
from src.core.llm import transcription_cost
from src.core.llm.transcription_cost import estimate_transcription_token_cost, token_split
from src.core.llm.usage_block import build_usage, current_usage, usage_from_tracker, with_usage
from src.core.llm.usage_cost import extract_usage_split
from src.core.models.base import BaseResponse
from src.core.models.llm import LLMRequest
from src.core.mongodb.metrics_repository import compute_stats, cost_status, map_recent_entry
from src.core.mongodb.metrics_usage import map_usage_entry, summarize_usage
from src.utils.correlation import correlation_from_headers, rejected_correlation_headers
from src.utils.performance_tracker import (
    PerformanceTracker,
    clear_performance_tracker,
    get_performance_tracker,
    mark_no_model,
    request_row,
)


def _req(**kwargs: Any) -> LLMRequest:
    base: Dict[str, Any] = {
        "model": "m", "purpose": "chat_completion", "tokens": 100,
        "duration": 1.0, "processor": "P",
    }
    base.update(kwargs)
    return LLMRequest(**base)


# --- Aufruf-Zeilen ---------------------------------------------------------------

def test_unit_follows_billing_size() -> None:
    assert _req().unit == "tokens"
    assert _req(tokens=0, pages=12).unit == "pages"
    assert _req(tokens=0, seconds=276.0).unit == "seconds"


def test_request_row_keeps_unit_and_marks_missing_price_as_none() -> None:
    row = request_row(_req(tokens=0, pages=12, cost=0.012, purpose="mistral_ocr"))
    assert row == {
        "purpose": "mistral_ocr", "model": "m", "unit": "pages", "tokens": 0,
        "prompt_tokens": None, "completion_tokens": None, "cost": 0.012, "pages": 12,
    }
    assert request_row(_req())["cost"] is None
    assert request_row(_req(failed=True))["failed"] is True


def test_llm_request_roundtrip_keeps_new_fields() -> None:
    original = _req(tokens=0, seconds=30.5, failed=True)
    restored = LLMRequest.from_dict(original.to_dict())
    assert restored.seconds == 30.5 and restored.failed is True and restored.pages is None


# --- Block ---------------------------------------------------------------------

def test_all_prices_known() -> None:
    tracker = PerformanceTracker("t")
    tracker.add_llm_request_list([
        _req(cost=0.01, prompt_tokens=80, completion_tokens=20),
        _req(tokens=0, pages=12, cost=0.012, purpose="mistral_ocr"),
    ])
    usage = usage_from_tracker(tracker)
    assert usage["cost_status"] == "known"
    assert usage["cost"] == pytest.approx(0.022)
    assert usage["cost_incomplete"] is False
    assert usage["total_tokens"] == 100
    # Aufteilung nur ueber Token-Aufrufe; die OCR-Zeile stoert sie nicht.
    assert usage["prompt_tokens"] == 80 and usage["completion_tokens"] == 20
    assert [r["unit"] for r in usage["requests"]] == ["tokens", "pages"]


def test_mixed_prices_are_a_marked_lower_bound() -> None:
    tracker = PerformanceTracker("t")
    tracker.add_llm_request_list([_req(cost=0.01), _req()])
    usage = usage_from_tracker(tracker)
    assert usage["cost_status"] == "partial"
    assert usage["cost"] == pytest.approx(0.01)
    assert usage["cost_incomplete"] is True
    # Ein Aufruf ohne gemeldete Aufteilung: keine Summe, statt einer halben.
    assert usage["prompt_tokens"] is None


def test_no_price_is_null_not_zero() -> None:
    tracker = PerformanceTracker("t")
    tracker.add_llm_request_list([_req()])
    usage = usage_from_tracker(tracker)
    assert usage["cost_status"] == "unknown" and usage["cost"] is None


def test_cache_hit_reports_no_cost() -> None:
    tracker = PerformanceTracker("t")
    tracker.set_from_cache(True)
    usage = usage_from_tracker(tracker)
    assert usage["from_cache"] is True
    assert usage["cost_status"] == "cache" and usage["cost"] == 0.0 and usage["requests"] == []


def test_run_without_model_is_free_only_when_marked() -> None:
    plain = PerformanceTracker("t")
    assert usage_from_tracker(plain)["cost_status"] == "unknown"

    marked = PerformanceTracker("t")
    marked.set_no_model()
    usage = usage_from_tracker(marked)
    assert usage["cost_status"] == "free" and usage["cost"] == 0.0

    # Ein gemeldetes Modell ohne verbuchten Aufruf ist kein kostenloser Lauf.
    with_model = PerformanceTracker("t")
    with_model.set_no_model()
    with_model.set_model("gpt-x")
    assert usage_from_tracker(with_model)["cost_status"] == "unknown"

    # Laeuft nach dem Vermerk doch ein Modell, zaehlen dessen Aufrufe.
    marked.add_llm_request_list([_req(cost=0.02)])
    assert usage_from_tracker(marked)["cost_status"] == "known"


def test_failed_call_keeps_model_and_usage() -> None:
    tracker = PerformanceTracker("t")
    tracker.add_llm_request_list([_req(cost=0.004, failed=True, purpose="template_transform")])
    row = usage_from_tracker(tracker)["requests"][0]
    assert row["failed"] is True and row["model"] == "m" and row["cost"] == pytest.approx(0.004)


def test_build_usage_ignores_unknown_fields() -> None:
    usage = build_usage([{"purpose": "x", "model": "m", "unit": "tokens", "tokens": 5, "prompt": "geheim"}])
    assert "prompt" not in usage["requests"][0]


# --- Antworten und Rueckrufe ---------------------------------------------------

def test_response_and_callback_carry_the_block_only_while_measuring() -> None:
    clear_performance_tracker()
    assert current_usage() is None
    assert "usage" not in BaseResponse().to_dict()
    assert with_usage({"phase": "error"}) == {"phase": "error"}

    tracker = get_performance_tracker("usage-test")
    assert tracker is not None
    try:
        tracker.add_llm_request_list([_req(cost=0.01)])
        assert BaseResponse().to_dict()["usage"]["cost"] == pytest.approx(0.01)
        assert with_usage({"phase": "error"})["usage"]["cost_status"] == "known"
        # Kennung des Laufs: dieselbe wie process_id am Metrik-Eintrag.
        assert current_usage()["process_id"] == "usage-test"  # type: ignore[index]
        mark_no_model()
        assert tracker.no_model is True
    finally:
        clear_performance_tracker()


# --- Metrik und Dashboard zeigen dasselbe --------------------------------------

def _metric(tracker: PerformanceTracker, processor: str = "office") -> Dict[str, Any]:
    return {
        "processor": processor, "status": "success", "from_cache": tracker.from_cache,
        "no_model": tracker.no_model, "timestamp": "2026-11-29T12:00:00",
        "measurements": {"resources": tracker.measurements["resources"]},
    }


def test_metric_dashboard_and_block_agree_on_free() -> None:
    tracker = PerformanceTracker("t")
    tracker.set_no_model()
    doc = _metric(tracker)
    assert cost_status(doc) == usage_from_tracker(tracker)["cost_status"] == "free"
    assert map_recent_entry(doc)["cost_text"] == "$0"
    assert map_usage_entry(doc)["cost"] == 0.0
    stats = compute_stats([doc])["processor_stats"]["office"]
    assert stats["unknown_cost_count"] == 0 and stats["avg_cost"] == 0.0


def test_metric_dashboard_and_block_agree_on_amounts() -> None:
    tracker = PerformanceTracker("t")
    tracker.add_llm_request_list([_req(cost=0.01), _req()])
    doc = _metric(tracker, "transformer")
    usage = usage_from_tracker(tracker)
    entry = map_usage_entry(doc)
    assert cost_status(doc) == usage["cost_status"] == entry["cost_status"] == "partial"
    assert entry["cost"] == usage["cost"]
    assert entry["requests"] == usage["requests"]


def test_old_metric_without_rows_reports_none() -> None:
    doc = {"processor": "pdf", "measurements": {"resources": {"total_tokens": 1, "total_cost": 0.01}}}
    assert map_usage_entry(doc)["requests"] is None


def test_sum_of_free_and_known_is_known_free_and_unknown_is_unknown() -> None:
    free = PerformanceTracker("a")
    free.set_no_model()
    known = PerformanceTracker("b")
    known.add_llm_request_list([_req(cost=0.01)])
    unknown = PerformanceTracker("c")
    unknown.add_llm_request_list([_req()])

    assert summarize_usage([_metric(free), _metric(known)])["totals"]["cost_status"] == "known"
    assert summarize_usage([_metric(free)])["totals"]["cost_status"] == "free"
    mixed = summarize_usage([_metric(free), _metric(unknown)])["totals"]
    assert mixed["cost_status"] == "unknown" and mixed["cost"] is None


# --- Token-Aufteilung ------------------------------------------------------------

def test_usage_split_reads_only_reported_numbers() -> None:
    assert extract_usage_split({"prompt_tokens": 7, "completion_tokens": 3}) == (7, 3)
    assert extract_usage_split({"total_tokens": 10}) == (None, None)
    assert extract_usage_split(None) == (None, None)


def test_transcription_token_split_and_price(monkeypatch: pytest.MonkeyPatch) -> None:
    response = {"usage": {
        "type": "tokens", "input_tokens": 110, "output_tokens": 40,
        "input_token_details": {"text_tokens": 10, "audio_tokens": 100},
    }}
    assert token_split(response) == (10, 100, 40)
    assert token_split({"usage": {"type": "duration", "seconds": 5}}) is None
    assert token_split({"usage": {"type": "tokens", "input_tokens": 110, "output_tokens": 40}}) is None

    # Ohne hinterlegten Preis: kein Betrag (0.0 = „unbekannt"), keine Schaetzung.
    assert estimate_transcription_token_cost("some-model", (10, 100, 40)) == 0.0
    monkeypatch.setitem(
        transcription_cost.TRANSCRIPTION_USD_PER_MILLION_TOKENS,
        "some-model", {"text_input": 1.0, "audio_input": 2.0, "output": 4.0},
    )
    assert estimate_transcription_token_cost("some-model", (10, 100, 40)) == pytest.approx(370 / 1_000_000)
    assert estimate_transcription_token_cost("some-model", None) == 0.0


# --- Kennung der Quelldatei ------------------------------------------------------

def test_source_item_id_may_be_long_other_ids_not() -> None:
    long_id = "b64u:" + "A" * 300
    headers = {"X-Source-Item-Id": long_id, "X-Job-Id": "j" * 300, "X-Library-Id": "lib-1"}
    assert correlation_from_headers(headers) == {"source_item_id": long_id, "library_id": "lib-1"}
    assert rejected_correlation_headers(headers) == ["X-Job-Id"]
    too_long = {"X-Source-Item-Id": "A" * 513}
    assert correlation_from_headers(too_long) == {}
    assert correlation_from_headers({"X-Source-Item-Id": "a/b="}) == {}


# --- translate bei Video -------------------------------------------------------

def test_translate_flag_is_read_strictly() -> None:
    from src.api.routes.video_routes import read_translate_flag

    assert read_translate_flag(None) is True
    assert read_translate_flag(False) is False
    assert read_translate_flag("false") is False and read_translate_flag("TRUE") is True
    with pytest.raises(ProcessingError):
        read_translate_flag("vielleicht")


def test_video_job_reads_translate_from_extra_parameters() -> None:
    """Der Video-Job las ``translate`` aus einer nicht gesetzten Variable (Befund der Durchsicht)."""
    import inspect

    from src.core.models.job_models import JobParameters
    from src.core.processing.handlers import video_handler

    params = JobParameters.from_dict({"url": "https://example.org/v.mp4", "translate": False})
    assert getattr(params, "translate", None) is None
    assert (getattr(params, "extra", {}) or {}).get("translate") is False
    # Der Handler darf ``extra`` nicht nur im Zweig „weder filename noch url" kennen.
    source = inspect.getsource(video_handler.handle_video_job)
    assert 'extra_any.get("translate", True)' in source
