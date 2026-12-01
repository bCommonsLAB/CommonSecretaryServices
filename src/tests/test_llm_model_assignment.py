"""Tests fuer "auswaehlen, pruefen, zuordnen" in der Use-Case-Konfiguration.

Anlass: Ein Modell (google/gemini-2.5-flash) verschwand bei OpenRouter und stand
weiter in der Konfiguration; die Maske zeigte nichts davon. Geprueft wird die reine
Logik - Katalog-Abgleich, "anlegen falls fehlt" und "Probe vor dem Speichern" -
ohne MongoDB und ohne Netz.
"""

import unittest
from typing import Any, Dict, List, Optional

from src.core.llm import model_assignment as ma
from src.core.models.llm_models import LLMModel


def _catalog(*ids: str, size: int = 120) -> List[Dict[str, Any]]:
    """Ein Katalog in brauchbarer Groesse, der die genannten Modelle enthaelt."""
    entries: List[Dict[str, Any]] = [{"id": model_id} for model_id in ids]
    entries += [{"id": f"filler/model-{i}"} for i in range(size - len(entries))]
    return entries


class FakeModelRepo:
    def __init__(self, models: Optional[List[LLMModel]] = None) -> None:
        self.models: Dict[str, LLMModel] = {m.model_id: m for m in (models or [])}
        self.updates: List[Dict[str, Any]] = []

    def get_model(self, model_id: str) -> Optional[LLMModel]:
        return self.models.get(model_id)

    def create_model(self, model: LLMModel) -> str:
        self.models[model.model_id] = model
        return model.model_id

    def update_model(self, model_id: str, updates: Dict[str, Any]) -> bool:
        self.updates.append({"model_id": model_id, **updates})
        return True


class FakeUseCaseRepo:
    def __init__(self, ok: bool = True) -> None:
        self.saved: Dict[str, str] = {}
        self.ok = ok

    def set_current_model(self, use_case: str, model_id: str, updated_by: Optional[str] = None) -> bool:
        if self.ok:
            self.saved[use_case] = model_id
        return self.ok


def _model(model_id: str, use_cases: List[str], enabled: bool = True) -> LLMModel:
    provider, name = model_id.split("/", 1)
    return LLMModel(model_id=model_id, provider=provider, model_name=name, use_cases=use_cases, enabled=enabled)


class TestKatalogAbgleich(unittest.TestCase):
    def test_missing_model_is_marked(self) -> None:
        # Der Anlassfall: zugeordnet, aber nicht mehr im Katalog.
        status = ma.compare_with_catalog(
            {"transformer_xxl": "openrouter/google/gemini-2.5-flash"},
            _catalog("deepseek/deepseek-v4.1-flash"),
        )
        self.assertEqual(status["transformer_xxl"], ma.STATUS_MISSING)

    def test_listed_model_is_ok(self) -> None:
        status = ma.compare_with_catalog(
            {"chat_completion": "openrouter/deepseek/deepseek-v4.1-flash"},
            _catalog("deepseek/deepseek-v4.1-flash"),
        )
        self.assertEqual(status["chat_completion"], ma.STATUS_LISTED)

    def test_canonical_slug_counts_as_listed(self) -> None:
        catalog = _catalog()
        catalog.append({"id": "vendor/model", "canonical_slug": "vendor/model-2026-01-01"})
        status = ma.compare_with_catalog({"chat_completion": "openrouter/vendor/model-2026-01-01"}, catalog)
        self.assertEqual(status["chat_completion"], ma.STATUS_LISTED)

    def test_unreachable_catalog_marks_nothing(self) -> None:
        status = ma.compare_with_catalog({"chat_completion": "openrouter/x/y"}, None)
        self.assertEqual(ma.catalog_state(None), ma.CATALOG_UNREACHABLE)
        self.assertEqual(status["chat_completion"], ma.STATUS_UNCHECKED)

    def test_suspiciously_small_catalog_marks_nothing(self) -> None:
        small = [{"id": "a/b"}, {"id": "c/d"}]
        status = ma.compare_with_catalog({"chat_completion": "openrouter/x/y"}, small)
        self.assertEqual(ma.catalog_state(small), ma.CATALOG_TOO_SMALL)
        self.assertEqual(status["chat_completion"], ma.STATUS_UNCHECKED)

    def test_empty_catalog_marks_nothing(self) -> None:
        self.assertEqual(ma.compare_with_catalog({"chat_completion": "openrouter/x/y"}, [])["chat_completion"],
                         ma.STATUS_UNCHECKED)

    def test_other_providers_have_no_catalog(self) -> None:
        # Keine vorgetaeuschte Katalogpruefung fuer OpenAI, Mistral, VoyageAI.
        status = ma.compare_with_catalog(
            {"transcription": "openai/whisper-1", "ocr_pdf": "mistral/mistral-ocr-latest",
             "embedding": "voyageai/voyage-3-large"},
            _catalog(),
        )
        self.assertEqual(set(status.values()), {ma.STATUS_NO_CATALOG})

    def test_openrouter_embedding_is_not_checked(self) -> None:
        # /models listet keine Embedding-Modelle - sonst waere jedes "fehlend".
        status = ma.compare_with_catalog({"embedding": "openrouter/openai/text-embedding-3-small"}, _catalog())
        self.assertEqual(status["embedding"], ma.STATUS_NO_CATALOG)


class TestKatalogSuche(unittest.TestCase):
    CATALOG: List[Dict[str, Any]] = [
        {"id": "deepseek/deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash", "context_length": 1000000,
         "pricing": {"prompt": "0.0000003", "completion": "0.0000025"},
         "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
        {"id": "google/gemini-vision", "name": "Gemini Vision", "context_length": 128000,
         "pricing": {"prompt": "0", "completion": "0"},
         "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}},
        {"id": "openai/image-maker", "name": "Image Maker",
         "architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}},
    ]

    def test_hit_carries_price_and_context(self) -> None:
        hits = ma.search_catalog(self.CATALOG, "deepseek flash", "chat_completion")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context_length"], 1000000)
        self.assertEqual(hits[0]["price_input_per_million"], 0.3)
        self.assertEqual(hits[0]["price_output_per_million"], 2.5)

    def test_missing_price_stays_empty(self) -> None:
        hits = ma.search_catalog(self.CATALOG, "image-maker", "text2image")
        self.assertIsNone(hits[0]["price_input_per_million"])
        self.assertIsNone(hits[0]["context_length"])

    def test_image_use_cases_only_show_image_models(self) -> None:
        self.assertEqual([h["id"] for h in ma.search_catalog(self.CATALOG, "", "image_analysis")],
                         ["google/gemini-vision"])
        self.assertEqual([h["id"] for h in ma.search_catalog(self.CATALOG, "", "text2image")],
                         ["openai/image-maker"])

    def test_variable_price_is_not_shown_as_number(self) -> None:
        summary = ma.catalog_entry_summary({"id": "openrouter/auto", "pricing": {"prompt": "-1", "completion": "-1"}})
        self.assertIsNone(summary["price_input_per_million"])


class TestAnlegenFallsFehlt(unittest.TestCase):
    def test_unknown_model_is_created_with_catalog_data(self) -> None:
        repo = FakeModelRepo()
        model_id, actions = ma.ensure_model(repo, "openrouter", "deepseek/deepseek-v4.1-flash", "chat_completion",
                                            TestKatalogSuche.CATALOG[0])
        self.assertEqual(model_id, "openrouter/deepseek/deepseek-v4.1-flash")
        self.assertEqual(actions, ["created"])
        created = repo.models[model_id]
        self.assertEqual(created.use_cases, ["chat_completion"])
        self.assertTrue(created.enabled)
        self.assertEqual(created.metadata["context_length"], 1000000)
        self.assertEqual(created.description, "DeepSeek V4.1 Flash")

    def test_known_model_gets_the_use_case_added(self) -> None:
        repo = FakeModelRepo([_model("openai/gpt-4o", ["image2text"])])
        _, actions = ma.ensure_model(repo, "openai", "gpt-4o", "image_analysis")
        self.assertEqual(actions, ["use_case_added"])
        self.assertEqual(repo.updates, [{"model_id": "openai/gpt-4o", "use_cases": ["image2text", "image_analysis"]}])

    def test_known_model_with_use_case_is_left_alone(self) -> None:
        repo = FakeModelRepo([_model("openai/gpt-4o", ["image2text"])])
        _, actions = ma.ensure_model(repo, "openai", "gpt-4o", "image2text")
        self.assertEqual(actions, [])
        self.assertEqual(repo.updates, [])

    def test_disabled_model_is_enabled_and_reported(self) -> None:
        repo = FakeModelRepo([_model("openai/gpt-4o", ["image2text"], enabled=False)])
        _, actions = ma.ensure_model(repo, "openai", "gpt-4o", "image2text")
        self.assertEqual(actions, ["enabled"])


class TestProbeVorSpeichern(unittest.TestCase):
    def _assign(self, probe: Any, **kwargs: Any) -> tuple[ma.AssignmentResult, FakeModelRepo, FakeUseCaseRepo]:
        model_repo = kwargs.pop("model_repo", FakeModelRepo())
        use_case_repo = kwargs.pop("use_case_repo", FakeUseCaseRepo())
        result = ma.assign_model(
            use_case=kwargs.pop("use_case", "chat_completion"),
            provider=kwargs.pop("provider", "openrouter"),
            model_name=kwargs.pop("model_name", "deepseek/deepseek-v4.1-flash"),
            model_repo=model_repo, use_case_repo=use_case_repo, probe=probe, **kwargs,
        )
        return result, model_repo, use_case_repo

    def test_passed_probe_creates_and_saves(self) -> None:
        reloaded: List[bool] = []
        result, model_repo, use_case_repo = self._assign(
            lambda: ma.ProbeResult(True, 840, "OK"), after_save=lambda: reloaded.append(True))
        self.assertTrue(result.saved)
        self.assertEqual(result.result, ma.RESULT_SAVED)
        self.assertEqual(result.probe.duration_ms if result.probe else None, 840)
        self.assertEqual(result.actions, ["created"])
        self.assertEqual(use_case_repo.saved, {"chat_completion": "openrouter/deepseek/deepseek-v4.1-flash"})
        self.assertIn("openrouter/deepseek/deepseek-v4.1-flash", model_repo.models)
        self.assertEqual(reloaded, [True])

    def test_failed_probe_saves_nothing_and_creates_nothing(self) -> None:
        reloaded: List[bool] = []
        result, model_repo, use_case_repo = self._assign(
            lambda: ma.ProbeResult(False, 310, "No endpoints found for google/gemini-2.5-flash"),
            model_name="google/gemini-2.5-flash", after_save=lambda: reloaded.append(True))
        self.assertFalse(result.saved)
        self.assertEqual(result.result, ma.RESULT_PROBE_FAILED)
        self.assertIn("No endpoints found", result.message)
        self.assertEqual(use_case_repo.saved, {})
        self.assertEqual(model_repo.models, {})
        self.assertEqual(reloaded, [])

    def test_failed_probe_cannot_be_forced(self) -> None:
        # "Trotzdem speichern" gilt nur, wenn es gar keine Probe gibt.
        result, _, use_case_repo = self._assign(lambda: ma.ProbeResult(False, 5, "kaputt"), force_without_probe=True)
        self.assertFalse(result.saved)
        self.assertEqual(use_case_repo.saved, {})

    def test_no_probe_without_consent_saves_nothing(self) -> None:
        result, model_repo, use_case_repo = self._assign(
            None, use_case="transcription", provider="openai", model_name="whisper-1")
        self.assertEqual(result.result, ma.RESULT_NO_PROBE)
        self.assertFalse(result.saved)
        self.assertEqual(use_case_repo.saved, {})
        self.assertEqual(model_repo.models, {})

    def test_no_probe_with_consent_saves(self) -> None:
        result, _, use_case_repo = self._assign(
            None, use_case="transcription", provider="openai", model_name="whisper-1", force_without_probe=True)
        self.assertTrue(result.saved)
        self.assertIsNone(result.probe)
        self.assertEqual(use_case_repo.saved, {"transcription": "openai/whisper-1"})

    def test_unknown_use_case_is_rejected(self) -> None:
        result, _, use_case_repo = self._assign(lambda: ma.ProbeResult(True, 1), use_case="diarized_transcription")
        self.assertEqual(result.result, ma.RESULT_INVALID)
        self.assertEqual(use_case_repo.saved, {})

    def test_failed_save_is_reported_not_hidden(self) -> None:
        result, _, _ = self._assign(lambda: ma.ProbeResult(True, 1), use_case_repo=FakeUseCaseRepo(ok=False))
        self.assertEqual(result.result, ma.RESULT_SAVE_FAILED)
        self.assertFalse(result.saved)

    def test_provider_prefix_is_not_doubled(self) -> None:
        # Schreibweise der Modell-ID bleibt "anbieter/modell".
        result, _, use_case_repo = self._assign(
            lambda: ma.ProbeResult(True, 1), use_case="ocr_pdf", provider="mistral",
            model_name="mistral/mistral-ocr-latest")
        self.assertEqual(result.model_id, "mistral/mistral-ocr-latest")
        self.assertEqual(use_case_repo.saved, {"ocr_pdf": "mistral/mistral-ocr-latest"})

    def test_openrouter_name_keeps_vendor_part(self) -> None:
        result, _, _ = self._assign(lambda: ma.ProbeResult(True, 1))
        self.assertEqual(result.model_id, "openrouter/deepseek/deepseek-v4.1-flash")


if __name__ == "__main__":
    unittest.main()
