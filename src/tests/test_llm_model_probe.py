"""Tests fuer die Probe vor dem Zuordnen eines Modells.

Die Probe ist die Rueckkontrolle fuer Anbieter ohne Katalog. Deshalb muss fuer
JEDEN Use-Case feststehen, ob es eine gibt - und wenn nicht, warum.
"""

import unittest
from typing import Any, Dict, List

from src.core.llm.model_probe import (
    NO_PROBE_REASONS, PROBE_KINDS, PROBE_LABELS, probe_kind, run_probe,
)
from src.core.llm.use_cases import UseCase


class FakeProvider:
    def __init__(self, supported: bool = True, error: str = "") -> None:
        self.supported = supported
        self.error = error
        self.calls: List[Dict[str, Any]] = []

    def is_use_case_supported(self, use_case: UseCase) -> bool:
        return self.supported

    def _record(self, kind: str, model: str) -> None:
        self.calls.append({"kind": kind, "model": model})
        if self.error:
            raise RuntimeError(self.error)

    def chat_completion(self, messages: Any, model: str, **kwargs: Any) -> tuple[str, None]:
        self._record("chat", model)
        return "OK", None

    def embedding(self, texts: List[str], model: str, **kwargs: Any) -> tuple[List[List[float]], None]:
        self._record("embedding", model)
        return [[0.1, 0.2, 0.3]], None

    def vision(self, image_data: bytes, prompt: str, model: str, **kwargs: Any) -> tuple[str, None]:
        self._record("vision", model)
        assert image_data[:8] == b"\x89PNG\r\n\x1a\n"
        return "Quadrat", None


class TestVollstaendigkeit(unittest.TestCase):
    def test_every_use_case_is_decided(self) -> None:
        fehlend = [uc.value for uc in UseCase if uc.value not in PROBE_KINDS]
        self.assertEqual(fehlend, [], f"Ohne Festlegung, ob es eine Probe gibt: {fehlend}")

    def test_no_probe_always_has_a_reason(self) -> None:
        for use_case, kind in PROBE_KINDS.items():
            with self.subTest(use_case=use_case):
                if kind is None:
                    self.assertTrue(NO_PROBE_REASONS.get(use_case))
                else:
                    self.assertIn(kind, PROBE_LABELS)

    def test_unknown_use_case_raises(self) -> None:
        with self.assertRaises(ValueError):
            probe_kind("diarized_transcription")


class TestProbe(unittest.TestCase):
    def test_chat_probe_uses_exactly_the_given_model(self) -> None:
        provider = FakeProvider()
        result = run_probe("chat_completion", "deepseek/deepseek-v4.1-flash", lambda: provider)
        self.assertTrue(result.ok)
        self.assertEqual(provider.calls, [{"kind": "chat", "model": "deepseek/deepseek-v4.1-flash"}])

    def test_each_use_case_takes_its_own_kind_of_probe(self) -> None:
        erwartet = {"transformer_xxl": "chat", "embedding": "embedding",
                    "image2text": "vision", "image_analysis": "vision"}
        for use_case, kind in erwartet.items():
            with self.subTest(use_case=use_case):
                provider = FakeProvider()
                self.assertTrue(run_probe(use_case, "m", lambda: provider).ok)
                self.assertEqual(provider.calls[0]["kind"], kind)

    def test_provider_error_becomes_the_message(self) -> None:
        provider = FakeProvider(error="No endpoints found for google/gemini-2.5-flash")
        result = run_probe("chat_completion", "google/gemini-2.5-flash", lambda: provider)
        self.assertFalse(result.ok)
        self.assertIn("No endpoints found", result.message)

    def test_missing_api_key_is_a_failed_probe(self) -> None:
        def kein_schluessel() -> Any:
            raise RuntimeError("Für Anbieter 'mistral' ist kein API-Schlüssel hinterlegt")

        result = run_probe("chat_completion", "mistral-small-latest", kein_schluessel)
        self.assertFalse(result.ok)
        self.assertIn("API-Schlüssel", result.message)

    def test_incomplete_provider_list_does_not_block_the_probe(self) -> None:
        # OpenRouter nennt transformer_xxl nicht in is_use_case_supported(), obwohl
        # der Use-Case darueber laeuft. Die Probe fragt deshalb wirklich an.
        provider = FakeProvider(supported=False)
        result = run_probe("transformer_xxl", "google/gemini-3-flash-preview", lambda: provider)
        self.assertTrue(result.ok)
        self.assertEqual(len(provider.calls), 1)

    def test_error_shows_the_providers_message_without_account_id(self) -> None:
        roh = ("Fehler bei der OpenRouter Chat-Completion: Error code: 400 - {'error': {'message': "
               "'x/y is not a valid model ID', 'code': 400}, 'user_id': 'org_geheim'}")
        result = run_probe("chat_completion", "x/y", lambda: FakeProvider(error=roh))
        self.assertEqual(result.message, "x/y is not a valid model ID")

    def test_use_case_without_probe_raises(self) -> None:
        with self.assertRaises(ValueError):
            run_probe("transcription", "whisper-1", lambda: FakeProvider())


if __name__ == "__main__":
    unittest.main()
