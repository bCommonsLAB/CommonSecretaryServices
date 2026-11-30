"""Audio-Job-Handler: Abschluss-Webhook ohne Ergebnisblock und Ablehnung nicht unterstuetzter Modi."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from src.api.audio_completed_data import MISSING_RESULT_DATA_LOG


class _Repo:
    def __init__(self) -> None:
        self.logs: List[str] = []

    def update_job_status(self, *, job_id: str, status: str, progress: Any = None, results: Any = None, error: Any = None) -> bool:
        return True

    def add_log_entry(self, job_id: str, level: str, message: str) -> bool:
        self.logs.append(message)
        return True


class _Params:
    filename = "/tmp/diskussion.mp3"
    source_language = "de"
    target_language = "de"
    template = None
    use_cache = False
    context: Dict[str, Any] = {}
    webhook = {"url": "http://client/webhook", "token": "t", "jobId": "ext-9"}
    extra: Dict[str, Any] = {}


class _Job:
    job_id = "job-9"
    parameters = _Params()


def _job_with_mode(mode: str) -> Any:
    class _ModeParams(_Params):
        extra = {"mode": mode}

    class _ModeJob:
        job_id = "job-10"
        parameters = _ModeParams()

    return _ModeJob()


def _patch_post(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    posted: List[Dict[str, Any]] = []

    def _fake_post(*, url: str, json: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Any:  # noqa: A002
        posted.append(json)

        class _Resp:
            status_code = 200
            ok = True

        return _Resp()

    monkeypatch.setattr("src.core.processing.handlers.audio_handler.post_webhook", _fake_post)
    return posted


def _patch_processor(monkeypatch: pytest.MonkeyPatch, result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ersetzt den AudioProcessor; liefert die Liste der process()-Aufrufe."""
    calls: List[Dict[str, Any]] = []

    class _Processor:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def process(self, **kwargs: Any) -> Any:
            calls.append(kwargs)

            class _Res:
                status = "success"

                def to_dict(self) -> Dict[str, Any]:
                    return result

            return _Res()

    monkeypatch.setattr("src.core.processing.handlers.audio_handler.AudioProcessor", _Processor)
    return calls


@pytest.mark.asyncio
async def test_missing_data_block_sends_text_only_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.core.processing.handlers.audio_handler import handle_audio_job

    _patch_processor(monkeypatch, {"status": "success"})
    posted = _patch_post(monkeypatch)
    repo = _Repo()

    await handle_audio_job(_Job(), repo, object())  # type: ignore[arg-type]

    completed = [item for item in posted if item.get("phase") == "completed"]
    assert len(completed) == 1
    assert completed[0]["data"] == {"transcription": {"text": ""}}
    assert MISSING_RESULT_DATA_LOG in repo.logs


@pytest.mark.asyncio
async def test_explicit_plain_mode_runs_the_normal_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.core.processing.handlers.audio_handler import handle_audio_job

    calls = _patch_processor(monkeypatch, {"status": "success", "data": {"transcription": {"text": "Text"}}})
    posted = _patch_post(monkeypatch)

    await handle_audio_job(_job_with_mode("plain"), _Repo(), object())  # type: ignore[arg-type]

    assert len(calls) == 1
    completed = [item for item in posted if item.get("phase") == "completed"]
    assert completed[0]["data"]["transcription"]["text"] == "Text"


@pytest.mark.asyncio
async def test_removed_diarized_mode_fails_with_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """mode=diarized (am 30.11.2026 entfernt) laeuft NICHT still als plain, sondern scheitert."""
    from src.core.processing.handlers.audio_handler import handle_audio_job

    calls = _patch_processor(monkeypatch, {"status": "success", "data": {"transcription": {"text": "Text"}}})
    posted = _patch_post(monkeypatch)

    with pytest.raises(ValueError, match="'diarized' wird nicht mehr unterstuetzt"):
        await handle_audio_job(_job_with_mode("diarized"), _Repo(), object())  # type: ignore[arg-type]

    assert calls == [], "mode=diarized darf nicht den normalen AudioProcessor ausfuehren"
    assert [item for item in posted if item.get("phase") == "completed"] == []
    errors = [item for item in posted if item.get("phase") == "error"]
    assert len(errors) == 1
    assert errors[0]["error"]["code"] == "ValueError"
    assert "nicht mehr unterstuetzt" in errors[0]["error"]["message"]
    assert errors[0]["job"] == {"id": "ext-9"}


@pytest.mark.asyncio
async def test_unknown_mode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.core.processing.handlers.audio_handler import handle_audio_job

    calls = _patch_processor(monkeypatch, {"status": "success"})
    _patch_post(monkeypatch)

    with pytest.raises(ValueError, match="Unbekannter Audio-Modus"):
        await handle_audio_job(_job_with_mode("irgendwas"), _Repo(), object())  # type: ignore[arg-type]

    assert calls == []
