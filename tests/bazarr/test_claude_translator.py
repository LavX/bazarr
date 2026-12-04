# coding=utf-8

"""The Claude translator engine.

It shares the Gemini engine's file handling and partial-translation contract,
so these tests cover what is its own: the settings it reads, the request it
sends through the Anthropic SDK, and how it treats the reply (a short answer,
an answer cut off at the output budget, a refusal, and errors that a retry
cannot fix).
"""

import json
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from subtitles.tools.translate.services import claude_translator
from subtitles.tools.translate.services.translator_factory import TranslatorFactory


def _build_service():
    return claude_translator.ClaudeTranslatorService(
        source_srt_file="input.srt",
        dest_srt_file="output.srt",
        to_lang="fin",
        media_type="series",
        sonarr_series_id=1,
        sonarr_episode_id=1,
        radarr_id=1,
        forced=False,
        hi=False,
        video_path="/tmp/video.mkv",
        from_lang="en",
        orig_to_lang="fin",
    )


def _three_cue_batch():
    batch = [
        {"index": "0", "content": "one"},
        {"index": "1", "content": "two"},
        {"index": "2", "content": "three"},
    ]
    translated = [SimpleNamespace(content="one"), SimpleNamespace(content="two"), SimpleNamespace(content="three")]
    return batch, translated


def _reply(lines, stop_reason="end_turn"):
    return stop_reason, json.dumps({"translations": lines})


@pytest.fixture
def service(mocker):
    service = _build_service()
    service.job_id = "job-1"
    service.current_api_key = "fixture-key"
    service.model_name = "claude-haiku-5-5"
    service.target_language = "Finnish"
    mocker.patch.object(claude_translator.jobs_queue, "update_job_progress")
    mocker.patch.object(service, "_wait")
    return service


def _api_error(cls, status):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("fixture failure", response=httpx2.Response(status, request=request), body=None)


# ---- settings ------------------------------------------------------------

def test_the_factory_builds_the_claude_engine():
    service = TranslatorFactory.create_translator(
        "claude", source_srt_file="a.srt", dest_srt_file="b.srt", to_lang="fin", media_type="movie",
        sonarr_series_id=None, sonarr_episode_id=None, radarr_id=1, forced=False, hi=False,
        video_path="/tmp/video.mkv", from_lang="en", orig_to_lang="fin")
    assert isinstance(service, claude_translator.ClaudeTranslatorService)
    assert service.ENGINE_LABEL == "Claude"


@pytest.mark.parametrize("stored, expected", [
    (" claude-haiku-5-5 ", "claude-haiku-5-5"),
    ("", claude_translator.DEFAULT_CLAUDE_MODEL),
    (None, claude_translator.DEFAULT_CLAUDE_MODEL),
])
def test_the_model_setting_is_trimmed_and_falls_back_to_the_default(mocker, stored, expected):
    mocker.patch.object(claude_translator.settings.translator, "claude_model", stored, create=True)
    assert claude_translator.ClaudeTranslatorService._configured_model() == expected


@pytest.mark.parametrize("stored, expected", [(" fixture-key ", ["fixture-key"]), ("", []), (None, [])])
def test_the_api_key_setting_is_one_trimmed_key(mocker, stored, expected):
    mocker.patch.object(claude_translator.settings.translator, "claude_api_key", stored, create=True)
    assert _build_service()._get_configured_api_keys() == expected


@pytest.mark.parametrize("stored, expected", [(40, 40), ("invalid", claude_translator.DEFAULT_CLAUDE_BATCH_SIZE), (0, 1)])
def test_the_batch_size_setting(mocker, stored, expected):
    mocker.patch.object(claude_translator.settings.translator, "claude_batch_size", stored, create=True)
    assert _build_service()._get_batch_size() == expected


# ---- the request ---------------------------------------------------------

class _FakeStream:
    def __init__(self, calls, kind, kwargs, message):
        calls.append((kind, kwargs))
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


def _fake_client(calls, text):
    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text=text)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    return SimpleNamespace(
        messages=SimpleNamespace(stream=lambda **kw: _FakeStream(calls, "messages", kw, message)),
        beta=SimpleNamespace(messages=SimpleNamespace(
            stream=lambda **kw: _FakeStream(calls, "beta", kw, message))),
    )


def test_a_batch_is_sent_as_json_with_a_schema_and_low_effort(service, mocker):
    calls = []
    mocker.patch.object(service, "_client", return_value=_fake_client(calls, '{"translations": []}'))
    batch, _ = _three_cue_batch()

    stop_reason, text = service._request_batch(batch)

    assert (stop_reason, text) == ("end_turn", '{"translations": []}')
    [(kind, request)] = calls
    assert kind == "messages"
    assert request["model"] == "claude-haiku-5-5"
    assert json.loads(request["messages"][0]["content"]) == batch
    assert "Finnish" in request["system"]
    assert request["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": claude_translator.TRANSLATION_SCHEMA},
    }
    assert "fallbacks" not in request
    assert "fixture-key" not in json.dumps(request)


def test_a_model_with_a_server_side_fallback_asks_for_it(service, mocker):
    calls = []
    mocker.patch.object(service, "_client", return_value=_fake_client(calls, '{"translations": []}'))
    service.model_name = "claude-opus-5-5"

    service._request_batch([{"index": "0", "content": "one"}])

    [(kind, request)] = calls
    assert kind == "beta"
    assert request["betas"] == [claude_translator.CLAUDE_FALLBACK_BETA]
    assert request["fallbacks"] == "default"


def test_the_client_gets_the_key_a_timeout_and_sdk_retries(service, mocker):
    constructor = mocker.patch.object(claude_translator.anthropic, "Anthropic")
    service._client()
    constructor.assert_called_once_with(api_key="fixture-key", timeout=claude_translator.CLAUDE_REQUEST_TIMEOUT,
                                        max_retries=claude_translator.CLAUDE_SDK_RETRIES)


# ---- the reply -----------------------------------------------------------

def test_a_complete_batch_is_written_and_not_partial(service, mocker):
    mocker.patch.object(service, "_request_batch", return_value=_reply([
        {"index": "0", "content": "yksi"}, {"index": "1", "content": "kaksi"}, {"index": "2", "content": "kolme"}]))
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["yksi", "kaksi", "kolme"]
    assert service.partial_error is None
    assert service.current_progress == 3
    assert batch == []


def test_a_short_batch_keeps_the_source_text_and_reports_partial(service, mocker):
    mocker.patch.object(service, "_request_batch", return_value=_reply([
        {"index": "0", "content": "yksi"}, {"index": "1", "content": "kaksi"}]))
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["yksi", "kaksi", "three"]
    assert service.partial_error == "Claude returned 2 of 3 cues for one batch; the rest keep the source text."
    assert service.current_progress == 2


def test_an_index_from_outside_the_batch_is_not_written(service, mocker):
    mocker.patch.object(service, "_request_batch", return_value=_reply([
        {"index": "0", "content": "yksi"}, {"index": "7", "content": "vieras"}, {"index": "2", "content": ""}]))
    batch = [{"index": "0", "content": "one"}, {"index": "2", "content": "three"}]
    translated = [SimpleNamespace(content="one"), SimpleNamespace(content="two"), SimpleNamespace(content="three")]

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["yksi", "two", "three"]
    assert service.partial_error


def test_a_batch_cut_off_at_the_output_budget_is_split_in_half(service, mocker):
    sizes = []

    def _request(batch):
        sizes.append(len(batch))
        if len(batch) > 1:
            return "max_tokens", '{"translations": [{"index": "0", "con'
        return _reply([{"index": batch[0]["index"], "content": batch[0]["content"].upper()}])

    mocker.patch.object(service, "_request_batch", side_effect=_request)
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert sizes == [3, 1, 2, 1, 1]
    assert [line.content for line in translated] == ["ONE", "TWO", "THREE"]
    assert service.partial_error is None
    assert batch == []


def test_a_refused_batch_keeps_the_source_text_without_retrying(service, mocker):
    request = mocker.patch.object(service, "_request_batch", return_value=("refusal", ""))
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert request.call_count == 1
    assert [line.content for line in translated] == ["one", "two", "three"]
    assert service.partial_error == "Claude declined to translate 3 cues; they keep the source text."
    assert batch == []


def test_a_sports_batch_still_requires_every_cue(service, mocker):
    service.sports_operation = SimpleNamespace(context=None)
    mocker.patch.object(service, "_request_batch", return_value=_reply([{"index": "0", "content": "yksi"}]))
    batch, translated = _three_cue_batch()

    with pytest.raises(ValueError, match="one usable translation per requested cue"):
        service._process_batch(batch, translated, 3)


# ---- errors --------------------------------------------------------------

@pytest.mark.parametrize("error", [
    _api_error(anthropic.AuthenticationError, 401),
    _api_error(anthropic.PermissionDeniedError, 403),
    _api_error(anthropic.NotFoundError, 404),
    _api_error(anthropic.BadRequestError, 400),
])
def test_an_error_a_retry_cannot_fix_ends_the_job_at_once(service, mocker, error):
    request = mocker.patch.object(service, "_request_batch", side_effect=error)
    batch, translated = _three_cue_batch()

    with pytest.raises(RuntimeError, match="Claude rejected the request: fixture failure"):
        service._process_batch(batch, translated, 3)

    assert request.call_count == 1
    service._wait.assert_not_called()


def test_a_transient_error_is_retried_after_a_wait(service, mocker):
    connection_error = anthropic.APIConnectionError(
        request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    request = mocker.patch.object(service, "_request_batch", side_effect=[
        _api_error(anthropic.RateLimitError, 429),
        connection_error,
        _reply([{"index": "0", "content": "yksi"}, {"index": "1", "content": "kaksi"},
                {"index": "2", "content": "kolme"}]),
    ])
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert request.call_count == 3
    assert service._wait.call_count == 2
    assert [line.content for line in translated] == ["yksi", "kaksi", "kolme"]


def test_a_transient_error_that_persists_fails_the_job(service, mocker):
    mocker.patch.object(service, "_request_batch", side_effect=_api_error(anthropic.InternalServerError, 500))
    batch, translated = _three_cue_batch()

    with pytest.raises(anthropic.InternalServerError):
        service._process_batch(batch, translated, 3)

    assert service._wait.call_count == 2


# ---- availability --------------------------------------------------------

@pytest.mark.parametrize("key, available", [("fixture-key", True), ("  ", False), ("", False)])
def test_the_engine_is_available_only_with_an_api_key(monkeypatch, key, available):
    from subtitles.tools.translate import availability

    translator = SimpleNamespace(translator_type="claude", claude_api_key=key, runtime_v2=False)
    monkeypatch.setattr(availability, "settings", SimpleNamespace(translator=translator))

    answer = availability.translation_available()

    assert answer.available is available
    if not available:
        assert answer.reason == "The Claude engine has no API key configured"
    # Onboarding counts Claude as an AI engine once it can run.
    assert availability.ai_translator_configured() is available
