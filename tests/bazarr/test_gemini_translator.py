import time
import json
import sys
from pathlib import Path
from threading import Event, Thread
from types import ModuleType, SimpleNamespace

import pytest

from subtitles.tools.translate.services import gemini_translator


def _build_service():
    return gemini_translator.GeminiTranslatorService(
        source_srt_file="input.srt",
        dest_srt_file="output.srt",
        to_lang="eng",
        media_type="series",
        sonarr_series_id=1,
        sonarr_episode_id=1,
        radarr_id=1,
        forced=False,
        hi=False,
        video_path="/tmp/video.mkv",
        from_lang="en",
        orig_to_lang="eng",
    )


def test_get_batch_size_uses_configured_value(mocker):
    service = _build_service()
    mocker.patch.object(
        gemini_translator.settings.translator,
        "gemini_batch_size",
        450,
        create=True,
    )
    assert service._get_batch_size() == 450


def test_get_batch_size_falls_back_to_default_for_invalid_value(mocker):
    service = _build_service()
    mocker.patch.object(
        gemini_translator.settings.translator,
        "gemini_batch_size",
        "invalid",
        create=True,
    )
    assert service._get_batch_size() == gemini_translator.DEFAULT_GEMINI_BATCH_SIZE


def test_get_batch_size_is_clamped_to_minimum_of_one(mocker):
    service = _build_service()
    mocker.patch.object(
        gemini_translator.settings.translator,
        "gemini_batch_size",
        0,
        create=True,
    )
    assert service._get_batch_size() == 1


@pytest.fixture(autouse=True)
def _clear_gemini_key_cooldowns():
    cooldowns = getattr(gemini_translator, "_GEMINI_KEY_COOLDOWNS", None)
    if cooldowns is not None:
        cooldowns.clear()
    yield
    cooldowns = getattr(gemini_translator, "_GEMINI_KEY_COOLDOWNS", None)
    if cooldowns is not None:
        cooldowns.clear()


def test_get_configured_api_keys_trims_and_deduplicates(mocker):
    service = _build_service()
    mocker.patch.object(
        gemini_translator.settings.translator,
        "gemini_keys",
        [" key-1 ", "", "key-2", "key-1"],
        create=True,
    )

    assert service._get_configured_api_keys() == ["key-1", "key-2"]


def test_get_configured_api_keys_returns_empty_when_no_keys(mocker):
    service = _build_service()
    mocker.patch.object(
        gemini_translator.settings.translator,
        "gemini_keys",
        [],
        create=True,
    )

    assert service._get_configured_api_keys() == []


def test_select_next_api_key_skips_keys_on_cooldown():
    service = _build_service()
    service.api_keys = ["key-1", "key-2"]
    service.current_api_index = -1
    gemini_translator._GEMINI_KEY_COOLDOWNS["key-1"] = time.time() + 60

    selected_key = service._select_next_api_key()

    assert selected_key == "key-2"


def test_handle_rate_limited_key_applies_cooldown_and_rotates_key():
    class _RateLimitedResponse:
        status_code = 429
        headers = {"Retry-After": "7"}

    service = _build_service()
    service.api_keys = ["key-1", "key-2"]
    service.current_api_index = 0
    service.current_api_key = "key-1"

    service._handle_rate_limited_key(_RateLimitedResponse())

    assert gemini_translator._GEMINI_KEY_COOLDOWNS["key-1"] > time.time() + 6
    assert service.current_api_key == "key-2"


def test_handle_rate_limited_key_raises_when_all_keys_unavailable():
    class _RateLimitedResponse:
        status_code = 429
        headers = {"Retry-After": "3"}

    service = _build_service()
    service.api_keys = ["key-1"]
    service.current_api_index = 0
    service.current_api_key = "key-1"

    with pytest.raises(
        RuntimeError, match="All Gemini API keys are currently rate limited"
    ):
        service._handle_rate_limited_key(_RateLimitedResponse())


def test_translate_with_gemini_does_not_leave_output_file_on_failure(tmp_path, mocker):
    input_file = tmp_path / "input.srt"
    output_file = tmp_path / "output.srt"
    input_file.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nHello world\n\n",
        encoding="utf-8",
    )

    service = _build_service()
    service.input_file = str(input_file)
    service.output_file = str(output_file)
    service.api_keys = ["key-1"]
    service.current_api_key = "key-1"
    service.target_language = "English"
    service.batch_size = 1
    service.job_id = "job-1"

    def _fail_after_output_file_created(*args, **kwargs):
        # Translation output file should be opened before batch processing starts.
        assert output_file.exists()
        raise RuntimeError("boom")

    mocker.patch.object(
        service, "_process_batch", side_effect=_fail_after_output_file_created
    )
    mocker.patch.object(gemini_translator.jobs_queue, "update_job_progress")

    with pytest.raises(RuntimeError, match="boom"):
        service._translate_with_gemini()

    assert not output_file.exists()


@pytest.fixture
def queued_gemini(tmp_path, monkeypatch):
    from app import jobs_queue as queue_module

    monkeypatch.setattr(
        queue_module.JobsQueue, "_flush_progress_loop", lambda self: None
    )
    monkeypatch.setattr(queue_module, "event_stream", lambda **kwargs: None)
    queue = queue_module.JobsQueue()
    monkeypatch.setattr(gemini_translator, "jobs_queue", queue)
    source = tmp_path / "Video.en.srt"
    source.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nSource text\n", encoding="utf-8"
    )
    destination = tmp_path / "Video.hu.srt"
    destination.write_text("Previous destination", encoding="utf-8")
    video = tmp_path / "Video.mkv"
    video.touch()
    service = gemini_translator.GeminiTranslatorService(
        str(source),
        str(destination),
        "hun",
        "movie",
        None,
        None,
        7,
        False,
        False,
        str(video),
        "en",
        "hu",
        arr_instance_id=2,
    )
    monkeypatch.setattr(
        service, "_get_configured_api_keys", lambda: ["fixture-one", "fixture-two"]
    )
    monkeypatch.setattr(service, "_get_batch_size", lambda: 1)
    monkeypatch.setattr(
        gemini_translator, "get_description", lambda *args, **kwargs: ""
    )
    monkeypatch.setattr(
        gemini_translator, "language_from_alpha2", lambda value: "English"
    )
    monkeypatch.setattr(
        gemini_translator, "language_from_alpha3", lambda value: "Hungarian"
    )
    monkeypatch.setattr(
        gemini_translator, "create_process_result", lambda *args, **kwargs: None
    )
    history = []
    monkeypatch.setattr(
        gemini_translator, "history_log_movie", lambda **kwargs: history.append(kwargs)
    )
    dispatch = ModuleType("gemini_cancellation_fixture")
    dispatch.translate = service.translate
    monkeypatch.setitem(sys.modules, dispatch.__name__, dispatch)
    queue.feed_jobs_pending_queue(
        "Translation", dispatch.__name__, "translate", is_progress=True
    )
    job = queue.jobs_pending_queue.popleft()
    queue.jobs_running_queue.append(job)
    worker = Thread(target=queue._run_job, args=(job,))
    release = Event()
    fixture = SimpleNamespace(
        queue=queue,
        job=job,
        service=service,
        source=source,
        destination=destination,
        worker=worker,
        entered=Event(),
        release=release,
        calls=[],
        history=history,
    )
    yield fixture
    release.set()
    if worker.ident:
        worker.join(3)
        assert not worker.is_alive()


def _gemini_response(status=200):
    response = gemini_translator.requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "7"
    content = (
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    [{"index": "0", "content": "Translated text"}]
                                )
                            }
                        ]
                    }
                }
            ]
        }
        if status == 200
        else {"error": {"status": "RESOURCE_EXHAUSTED"}}
    )
    response._content = json.dumps(content).encode()
    return response


def _record_cancellation_state(fixture, record_property):
    record_property("transport_calls", len(fixture.calls))
    record_property(
        "progress_files_remaining", len(list(fixture.source.parent.glob("*.progress")))
    )
    record_property(
        "temporary_files_remaining",
        len(list(fixture.source.parent.glob(".bazarr-write-*"))),
    )
    record_property("job_cancelled", fixture.job.cancelled)
    assert fixture.job.cancelled
    assert fixture.job.status == "cancelled"
    assert fixture.job.progress_message == "Cancelled by user"
    assert fixture.destination.read_text() == "Previous destination"
    assert "Source text" in fixture.source.read_text()
    assert not fixture.history
    assert not list(fixture.source.parent.glob(".bazarr-write-*"))
    assert not list(fixture.source.parent.glob("*.progress"))


@pytest.mark.parametrize("response_kind", ["success", "transient-error", "rate-limit"])
def test_cancelled_response_does_not_retry_translation(
    queued_gemini, monkeypatch, record_property, response_kind
):
    fixture = queued_gemini

    def transport(*args, **kwargs):
        fixture.calls.append(True)
        fixture.entered.set()
        assert fixture.release.wait(3)
        if response_kind == "transient-error":
            raise gemini_translator.requests.ConnectionError(
                "synthetic transport failure"
            )
        return _gemini_response(429 if response_kind == "rate-limit" else 200)

    monkeypatch.setattr(gemini_translator.requests, "request", transport)
    fixture.worker.start()
    assert fixture.entered.wait(3)
    assert fixture.queue.cancel_running_job(fixture.job.job_id)
    fixture.release.set()
    fixture.worker.join(3)
    assert not fixture.worker.is_alive()
    _record_cancellation_state(fixture, record_property)
    assert len(fixture.calls) == 1


@pytest.mark.parametrize("phase", ["initial-progress", "final-progress"])
def test_cancellation_at_progress_boundary_clears_progress(
    queued_gemini, monkeypatch, record_property, phase
):
    fixture = queued_gemini
    original = fixture.queue.update_job_progress

    def progress(*args, **kwargs):
        if (phase == "initial-progress" and "progress_max" in kwargs) or (
            phase == "final-progress"
            and "progress_value" in kwargs
            and kwargs.get("progress_message") == str(fixture.source)
        ):
            assert Path(fixture.service.progress_file).is_file()
            assert fixture.queue.cancel_running_job(fixture.job.job_id)
        return original(*args, **kwargs)

    monkeypatch.setattr(fixture.queue, "update_job_progress", progress)
    monkeypatch.setattr(
        gemini_translator.requests,
        "request",
        lambda *args, **kwargs: fixture.calls.append(True) or _gemini_response(),
    )
    fixture.worker.start()
    fixture.worker.join(3)
    assert not fixture.worker.is_alive()
    _record_cancellation_state(fixture, record_property)
    assert len(fixture.calls) == (0 if phase == "initial-progress" else 1)


def test_already_cancelled_batch_does_not_send_request(
    queued_gemini, monkeypatch, record_property
):
    from app.jobs_queue import JobCancelled

    fixture = queued_gemini
    service = fixture.service
    service.job_id = fixture.job.job_id
    service.current_api_key = "fixture"
    service.target_language = "Hungarian"
    assert fixture.queue.cancel_running_job(fixture.job.job_id)
    monkeypatch.setattr(
        gemini_translator.requests,
        "request",
        lambda *args, **kwargs: fixture.calls.append(True) or _gemini_response(),
    )
    batch = [{"index": "0", "content": "Source text"}]
    translated = list(gemini_translator.srt.parse(fixture.source.read_text()))
    with pytest.raises(JobCancelled):
        service._process_batch(batch, translated, 1)
    record_property("transport_calls", len(fixture.calls))
    assert not fixture.calls


@pytest.mark.parametrize("failure", ["transient", "rate-limit", "exhausted"])
def test_ordinary_request_retries_keep_existing_behavior(
    queued_gemini, monkeypatch, failure
):
    fixture = queued_gemini
    keys = []

    def transport(*args, **kwargs):
        fixture.calls.append(True)
        keys.append(fixture.service.current_api_key)
        if failure == "exhausted" or (
            failure == "transient" and len(fixture.calls) == 1
        ):
            raise gemini_translator.requests.ConnectionError(
                "synthetic transport failure"
            )
        return _gemini_response(
            429 if failure == "rate-limit" and len(fixture.calls) == 1 else 200
        )

    monkeypatch.setattr(gemini_translator.requests, "request", transport)
    fixture.worker.start()
    fixture.worker.join(3)
    assert not fixture.worker.is_alive()
    assert len(fixture.calls) == (4 if failure == "exhausted" else 2)
    assert not fixture.job.cancelled
    assert fixture.job.status == ("failed" if failure == "exhausted" else "completed")
    assert len(fixture.history) == (0 if failure == "exhausted" else 1)
    if failure == "exhausted":
        assert fixture.destination.read_text() == "Previous destination"
    else:
        assert "Translated text" in fixture.destination.read_text()
    assert "Source text" in fixture.source.read_text()
    assert not list(fixture.source.parent.glob("*.progress"))
    assert not list(fixture.source.parent.glob(".bazarr-write-*"))
    if failure == "rate-limit":
        assert keys[0] != keys[1]


FAKE_GEMINI_KEY = "AIza" + "SyA-fake_key-0123456789abcdefghijkl"


def _key_windows(key, size=8):
    return {key[start : start + size] for start in range(len(key) - size + 1)}


def _assert_no_key_window(text, key=FAKE_GEMINI_KEY):
    leaked = [window for window in _key_windows(key) if window in text]
    assert not leaked, leaked


def test_request_sends_the_key_in_a_header_and_not_in_the_url(
    queued_gemini, monkeypatch
):
    fixture = queued_gemini
    sent = []
    monkeypatch.setattr(
        fixture.service, "_get_configured_api_keys", lambda: [FAKE_GEMINI_KEY]
    )

    def transport(method, url, **kwargs):
        sent.append((url, kwargs))
        return _gemini_response()

    monkeypatch.setattr(gemini_translator.requests, "request", transport)
    fixture.worker.start()
    fixture.worker.join(3)
    assert not fixture.worker.is_alive()
    assert fixture.job.status == "completed"
    assert len(sent) == 1
    url, kwargs = sent[0]
    assert "key=" not in url and "?" not in url
    _assert_no_key_window(url)
    assert kwargs["headers"]["x-goog-api-key"] == FAKE_GEMINI_KEY
    connect, read = kwargs["timeout"]
    assert 0 < connect <= read < float("inf")


@pytest.mark.parametrize("failure", ["rejected-key", "read-timeout"])
def test_failed_request_ends_the_job_without_the_key(
    queued_gemini, monkeypatch, caplog, failure
):
    fixture = queued_gemini
    timeouts = []
    messages = []
    monkeypatch.setattr(
        fixture.service, "_get_configured_api_keys", lambda: [FAKE_GEMINI_KEY]
    )
    original = fixture.queue.update_job_progress

    def progress(*args, **kwargs):
        if kwargs.get("progress_message"):
            messages.append(kwargs["progress_message"])
        return original(*args, **kwargs)

    def transport(method, url, **kwargs):
        # A hung call would block here forever without a timeout to end it.
        timeouts.append(kwargs.get("timeout"))
        if failure == "read-timeout":
            raise gemini_translator.requests.ReadTimeout(
                f"Read timed out. (read timeout={kwargs.get('timeout')})"
            )
        response = _gemini_response(400)
        response._content = json.dumps(
            {"error": {"status": "INVALID_ARGUMENT", "message": "API key not valid."}}
        ).encode()
        response.reason = "Bad Request"
        response.url = url
        return response

    monkeypatch.setattr(fixture.queue, "update_job_progress", progress)
    monkeypatch.setattr(gemini_translator.requests, "request", transport)
    with caplog.at_level("DEBUG"):
        fixture.worker.start()
        fixture.worker.join(3)
    assert not fixture.worker.is_alive()
    assert fixture.job.status == "failed"
    assert len(timeouts) == 4 and all(timeout for timeout in timeouts)
    failed = [
        message
        for message in messages
        if message.startswith("Gemini translation failed")
    ]
    assert (
        failed
        and ("400 Client Error" if failure == "rejected-key" else "Read timed out")
        in failed[-1]
    )
    assert fixture.destination.read_text() == "Previous destination"
    for text in messages + [
        str(fixture.job.progress_message),
        str(fixture.job.error),
        caplog.text,
    ]:
        _assert_no_key_window(text)


def _gemini_batch_response(lines):
    response = gemini_translator.requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {"candidates": [{"content": {"parts": [{"text": json.dumps(lines)}]}}]}
    ).encode()
    return response


def _batch_service(mocker, lines):
    service = _build_service()
    service.job_id = "job-1"
    service.current_api_key = "key-1"
    service.calls = []

    def _request(*args, **kwargs):
        service.calls.append(1)
        return _gemini_batch_response(lines)

    mocker.patch.object(gemini_translator.requests, "request", side_effect=_request)
    mocker.patch.object(gemini_translator.jobs_queue, "update_job_progress")
    return service


def _three_cue_batch():
    batch = [
        {"index": "0", "content": "one"},
        {"index": "1", "content": "two"},
        {"index": "2", "content": "three"},
    ]
    translated = [
        SimpleNamespace(content="one"),
        SimpleNamespace(content="two"),
        SimpleNamespace(content="three"),
    ]
    return batch, translated


def test_a_short_batch_keeps_the_returned_cues_and_reports_partial(mocker):
    """The reported failure: Gemini answers 249 of 252 cues. The cues it did
    return are valid by index, so the batch is kept and the item degrades to a
    partial translation instead of failing."""
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "1", "content": "twee"},
        ],
    )
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["een", "twee", "three"]
    assert service.partial_error == (
        "Gemini returned 2 of 3 cues for one batch; the rest keep the source text."
    )
    assert len(service.calls) == 1
    assert batch == []


def test_an_index_outside_the_batch_is_dropped_instead_of_written(mocker):
    """An invented index must not reach another batch's cue. It is dropped like
    a missing cue, and the rest of the batch is still used."""
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "7", "content": "zeven"},
        ],
    )
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["een", "two", "three"]
    assert "1 of 3 cues" in service.partial_error
    assert len(service.calls) == 1


def test_an_empty_translation_keeps_the_source_cue_and_reports_partial(mocker):
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "1", "content": "   "},
            {"index": "2", "content": "drie"},
        ],
    )
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["een", "two", "drie"]
    assert "2 of 3 cues" in service.partial_error


def test_a_complete_batch_is_not_marked_partial(mocker):
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "1", "content": "twee"},
            {"index": "2", "content": "drie"},
        ],
    )
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["een", "twee", "drie"]
    assert service.partial_error is None


def test_a_sports_batch_still_requires_every_cue(mocker):
    """A sports translation must be complete: a short answer is retried and
    then refused, rather than published as a partial track."""
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
        ],
    )
    service.sports_operation = object()
    batch, translated = _three_cue_batch()

    with pytest.raises(ValueError, match="one usable translation per requested cue"):
        service._process_batch(batch, translated, 3)

    assert len(service.calls) == 4
    assert service.partial_error is None


def test_a_non_list_reply_is_retried_and_then_refused(mocker):
    service = _batch_service(mocker, {"not": "a list"})
    batch, translated = _three_cue_batch()

    with pytest.raises(ValueError, match="did not return a list"):
        service._process_batch(batch, translated, 3)

    assert len(service.calls) == 4


def test_an_in_range_index_from_another_batch_is_not_written(mocker):
    """A cue index can exist in the file while belonging to a later batch.
    Writing it here would overwrite a cue this batch never sent."""
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "2", "content": "drie"},
        ],
    )
    batch = [{"index": "0", "content": "one"}, {"index": "1", "content": "two"}]
    translated = [
        SimpleNamespace(content="one"),
        SimpleNamespace(content="two"),
        SimpleNamespace(content="three"),
    ]

    service._process_batch(batch, translated, 3)

    assert [line.content for line in translated] == ["een", "two", "three"]
    assert "1 of 2 cues" in service.partial_error


def test_a_duplicate_index_counts_once_and_keeps_the_last_text(mocker):
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "0", "content": "nog een"},
        ],
    )
    batch = [{"index": "0", "content": "one"}, {"index": "1", "content": "two"}]
    translated = [SimpleNamespace(content="one"), SimpleNamespace(content="two")]

    service._process_batch(batch, translated, 2)

    assert translated[0].content == "nog een"
    assert translated[1].content == "two"
    assert "1 of 2 cues" in service.partial_error


def test_a_non_string_translation_keeps_the_source_cue(mocker):
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "1", "content": 7},
        ],
    )
    batch, translated = _three_cue_batch()
    batch, translated = batch[:2], translated[:2]

    service._process_batch(batch, translated, 2)

    assert [line.content for line in translated] == ["een", "two"]
    assert "1 of 2 cues" in service.partial_error


def test_the_partial_detail_is_reported_once_across_batches(mocker):
    service = _build_service()
    service.job_id = "job-1"
    service.current_api_key = "key-1"
    responses = [
        _gemini_batch_response([{"index": "0", "content": "een"}]),
        _gemini_batch_response([]),
    ]
    calls = []

    def _request(*args, **kwargs):
        calls.append(1)
        return responses[len(calls) - 1]

    mocker.patch.object(gemini_translator.requests, "request", side_effect=_request)
    mocker.patch.object(gemini_translator.jobs_queue, "update_job_progress")

    first_batch = [{"index": "0", "content": "one"}, {"index": "1", "content": "two"}]
    first = [SimpleNamespace(content="one"), SimpleNamespace(content="two")]
    service._process_batch(first_batch, first, 4)
    second_batch = [
        {"index": "2", "content": "three"},
        {"index": "3", "content": "four"},
    ]
    second = [SimpleNamespace(content="three"), SimpleNamespace(content="four")]
    service._process_batch(second_batch, second, 4)

    assert service.partial_error == (
        "Gemini returned 1 of 2 cues for one batch; the rest keep the source text."
    )
    assert len(calls) == 2


def test_progress_counts_only_the_cues_written(mocker):
    service = _batch_service(
        mocker,
        [
            {"index": "0", "content": "een"},
            {"index": "1", "content": "twee"},
        ],
    )
    batch, translated = _three_cue_batch()

    service._process_batch(batch, translated, 3)

    assert service.current_progress == 2


def test_a_partial_translation_publishes_the_source_cues_and_a_partial_footer(
    queued_gemini, monkeypatch
):
    """The published file carries the source text for the missing cue, and its
    translator footer says partial, not translated."""
    fixture = queued_gemini
    monkeypatch.setattr(
        gemini_translator.settings.translator, "translator_info", True, raising=False
    )
    monkeypatch.setattr(
        gemini_translator.settings.translator,
        "gemini_model",
        "gemini-3.6-flash",
        raising=False,
    )
    monkeypatch.setattr(
        gemini_translator.requests,
        "request",
        lambda *args, **kwargs: (
            fixture.calls.append(True) or _gemini_batch_response([])
        ),
    )

    fixture.service.translate(fixture.job.job_id)

    published = list(
        gemini_translator.srt.parse(fixture.destination.read_text(encoding="utf-8"))
    )
    assert "Source text" in [cue.content for cue in published]
    assert any("partially translated" in cue.content for cue in published)
    assert fixture.service.partial_error == (
        "Gemini returned 0 of 1 cues for one batch; the rest keep the source text."
    )


def test_gemini_fenced_json_reply_handles_pathological_50k_whitespace_quickly(mocker):
    import time

    unclosed = "```json\n" + (" " * 50000) + '[{"index": "0", "content": "ok"}]'
    closed = unclosed + "\n```"

    start = time.perf_counter()
    assert gemini_translator._clean_json_string(unclosed) == unclosed
    assert (
        gemini_translator._clean_json_string(closed)
        == '[{"index": "0", "content": "ok"}]'
    )
    assert (time.perf_counter() - start) * 1000 < 50.0

    service = _build_service()
    service.job_id = "job-redos"
    service.current_api_key = "key-1"

    response = SimpleNamespace(
        text=json.dumps({"candidates": [{"content": {"parts": [{"text": closed}]}}]}),
        raise_for_status=lambda: None,
    )
    mocker.patch.object(gemini_translator.requests, "request", return_value=response)
    mocker.patch.object(gemini_translator.jobs_queue, "update_job_progress")

    batch = [{"index": "0", "content": "one"}]
    translated = [SimpleNamespace(content="one")]
    service._process_batch(batch, translated, 1)
    assert translated[0].content == "ok"
