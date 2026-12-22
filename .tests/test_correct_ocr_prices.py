"""Unit-Tests für die Korrektur alter OCR-Preise (ohne Datenbank)."""

import importlib.util
from pathlib import Path
from typing import Any, Dict, List

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "correct_ocr_prices.py"
_SPEC = importlib.util.spec_from_file_location("correct_ocr_prices", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
mod: Any = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)


def _row(pages: int, cost: float, purpose: str = "mistral_ocr") -> Dict[str, Any]:
    return {"purpose": purpose, "model": "m", "unit": "pages", "tokens": 0, "cost": cost, "pages": pages}


def _res(rows: List[Dict[str, Any]], total: float) -> Dict[str, Any]:
    return {"total_cost": total, "total_tokens": 0, "models_used": ["m"], "requests": rows}


def test_corrects_only_the_ocr_row() -> None:
    result = mod.correct_resources(_res([_row(540, 0.54), _row(0, 0.1, "other")], 0.64))
    assert result.state == "corrected" and result.pages == 540
    assert result.resources["total_cost"] == 2.26
    assert [r["cost"] for r in result.resources["requests"]] == [2.16, 0.1]


def test_second_run_changes_nothing() -> None:
    first = mod.correct_resources(_res([_row(540, 0.54)], 0.54))
    assert mod.correct_resources(first.resources).state == "unchanged"


def test_old_entry_without_rows_gets_pages_and_stays_stable() -> None:
    old = {"total_cost": 0.012, "total_tokens": 1, "models_used": ["mistral-ocr-latest"], "priced_requests": 1}
    first = mod.correct_resources(old)
    assert first.resources["total_cost"] == 0.048 and first.resources["total_tokens"] == 0
    assert first.resources["requests"][0]["pages"] == 12
    assert mod.correct_resources(first.resources).state == "unchanged"


def test_unknown_price_is_reported_not_changed() -> None:
    result = mod.correct_resources(_res([_row(10, 0.5)], 0.5))
    assert result.state == "deviating" and result.resources is None


def test_failed_run_without_price_stays() -> None:
    assert mod.correct_resources(_res([_row(0, 0.0)], 0.0)).state == "unchanged"


class _Fake:
    def __init__(self, docs: List[Dict[str, Any]]) -> None:
        self.docs, self.updates = docs, []

    def find(self, *_: Any) -> List[Dict[str, Any]]:
        return self.docs

    def update_one(self, key: Any, update: Any) -> None:
        self.updates.append((key, update))


def test_run_writes_only_when_asked() -> None:
    fake: Any = _Fake([{"_id": 1, "process_id": "p", "measurements": {"resources": _res([_row(2, 0.002)], 0.002)}}])
    assert mod.run(fake, write=False) == 0 and fake.updates == []
    assert mod.run(fake, write=True) == 0
    assert fake.updates[0][1]["$set"]["measurements.resources"]["total_cost"] == 0.008
