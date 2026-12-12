import datetime
import json
import traceback
from pathlib import Path
import sys

import pytest

from provider_hub.worker import ProviderWorkerClient, WorkerError, worker_command
from subliminal.exceptions import (
    AuthenticationError,
    ConfigurationError,
    DownloadLimitExceeded,
    ServiceUnavailable,
)
from subliminal_patch.exceptions import APIThrottled, TooManyRequests


@pytest.fixture
def error_worker(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "provider.py").write_text(
        """
import builtins

class ErrorProvider:
    def search(self, video, languages, config):
        self._raise(config)

    def download(self, provider_payload, language, config):
        self._raise(config)

    def _raise(self, config):
        if config.get("builtin"):
            raise getattr(builtins, config["builtin"])(*config.get("args", []))
        raise type(config["failure"], (RuntimeError,), {})(config["message"])
""",
        encoding="utf-8",
    )
    runner = Path(__file__).parents[2] / "bazarr/provider_hub/worker_runner.py"
    client = ProviderWorkerClient(
        worker_command(sys.executable, runner),
        cwd=bundle,
        env={
            "BAZARR_PROVIDER_HUB_BUNDLE": str(bundle),
            "BAZARR_PROVIDER_HUB_MANIFEST": json.dumps(
                {"entry_module": "provider", "entry_class": "ErrorProvider"}
            ),
        },
    )
    yield client
    client.stop()


@pytest.fixture
def throttle_state(monkeypatch, tmp_path):
    from app.get_args import args
    from types import SimpleNamespace

    for name in ("config", "db", "cache", "log", "backup"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(args, "config_dir", str(tmp_path))
    from app import get_providers

    monkeypatch.setattr(get_providers, "tp", {})
    monkeypatch.setattr(get_providers, "throttle_count", {})
    names = ["opensubtitlescom", "examplehub"]
    monkeypatch.setattr(
        get_providers,
        "settings",
        SimpleNamespace(general=SimpleNamespace(enabled_providers=names)),
    )
    monkeypatch.setattr(
        get_providers, "provider_registry", SimpleNamespace(names=lambda: names)
    )
    monkeypatch.setattr(get_providers, "event_stream", lambda **kwargs: None)
    return get_providers


@pytest.mark.parametrize("operation", ["search", "download"])
@pytest.mark.parametrize(
    "remote_name,provider,host_type,seconds",
    [
        ("DownloadLimitExceeded", "opensubtitlescom", DownloadLimitExceeded, 21600),
        ("DownloadLimitExceeded", "examplehub", DownloadLimitExceeded, 10800),
        ("RateLimited", "opensubtitlescom", TooManyRequests, 60),
        ("TooManyRequests", "examplehub", TooManyRequests, 3600),
        ("ServiceUnavailable", "examplehub", ServiceUnavailable, 1200),
        ("APIThrottled", "examplehub", APIThrottled, 600),
        ("AuthenticationRequired", "opensubtitlescom", AuthenticationError, 43200),
        ("AuthenticationError", "examplehub", AuthenticationError, 43200),
        ("ConfigurationError", "examplehub", ConfigurationError, 43200),
        ("RuntimeError", "opensubtitlescom", WorkerError, 600),
    ],
)
def test_worker_failure_reaches_persisted_provider_throttle(
    error_worker,
    throttle_state,
    operation,
    remote_name,
    provider,
    host_type,
    seconds,
):
    # The message deliberately looks like quota exhaustion even for unknown errors.
    # Classification must come from the fixed semantic names, never message parsing.
    with pytest.raises(Exception) as raised:
        error_worker.request(
            operation,
            {
                "config": {
                    "failure": remote_name,
                    "message": "download limit exceeded",
                },
            },
            timeout=5,
        )

    # Counted transient errors throttle on their fifth failure. Keep the real
    # counter and persistence path while avoiding four retry sleeps in this test.
    before = datetime.datetime.now()
    throttle_state.throttle_count[provider] = {
        "count": 4,
        "time": before + datetime.timedelta(seconds=120),
    }
    throttle_state.provider_throttle(provider, raised.value)
    after = datetime.datetime.now()

    reason, until, _description = throttle_state.get_throttled_providers()[provider]
    expected_delay = datetime.timedelta(seconds=seconds)
    assert before + expected_delay <= until <= after + expected_delay
    assert reason == host_type.__name__
    assert type(raised.value) is host_type
    remote_error = raised.value if host_type is WorkerError else raised.value.__cause__
    assert isinstance(remote_error, WorkerError)
    assert remote_error.remote_class_name == remote_name
    assert remote_error.code == "provider"
    assert remote_error.retryable is False
    assert str(raised.value) == "download limit exceeded"
    assert error_worker.request("health", timeout=5).payload == {"initialized": True}


@pytest.fixture
def response_worker(tmp_path):
    clients = []

    def start(response):
        script = tmp_path / f"response-{len(clients)}.py"
        script.write_text(
            "import json, sys\n"
            f"response = json.loads({json.dumps(response)!r})\n"
            "for line in sys.stdin:\n"
            "    request = json.loads(line)\n"
            "    if isinstance(response, dict):\n"
            "        response.setdefault('abi', request['abi'])\n"
            "        response.setdefault('id', request['id'])\n"
            "    print(json.dumps(response), flush=True)\n",
            encoding="utf-8",
        )
        client = ProviderWorkerClient(worker_command(sys.executable, script))
        clients.append(client)
        return client

    yield start
    for client in clients:
        client.stop()


@pytest.mark.parametrize("error", [None, [], ["DownloadLimitExceeded"], "failure", 5])
def test_malformed_error_metadata_stays_worker_error(response_worker, error):
    with pytest.raises(WorkerError):
        response_worker({"ok": False, "error": error}).request("search", timeout=5)


@pytest.mark.parametrize(
    "remote_name,code",
    [
        ("builtins.PermissionError", "provider"),
        ("SystemExit", "provider"),
        ("DownloadLimitExceeded", "transport"),
        ("DownloadLimitExceeded", None),
        ("DownloadLimitExceeded", []),
        (["DownloadLimitExceeded"], "provider"),
        ({"class": "DownloadLimitExceeded"}, "provider"),
    ],
)
def test_unknown_or_invalid_semantic_metadata_stays_worker_error(
    response_worker, remote_name, code
):
    with pytest.raises(WorkerError, match="failure") as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "message": "failure",
                    "class_name": remote_name,
                    "code": code,
                    "retryable": True,
                },
            }
        ).request("search", timeout=5)
    assert type(raised.value) is WorkerError
    assert raised.value.remote_class_name == (
        remote_name if isinstance(remote_name, str) else None
    )
    assert raised.value.code == (code if isinstance(code, str) else None)
    assert raised.value.retryable is True


@pytest.mark.parametrize("retryable", [True, False, "false", 1, None, []])
def test_retryable_metadata_accepts_only_booleans(response_worker, retryable):
    with pytest.raises(DownloadLimitExceeded) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "DownloadLimitExceeded",
                    "code": "provider",
                    "message": "quota",
                    "retryable": retryable,
                },
            }
        ).request("download", timeout=5)
    assert raised.value.__cause__.retryable is (
        retryable if isinstance(retryable, bool) else False
    )


@pytest.mark.parametrize(
    "response,diagnostic",
    [
        ([], "response must be an object"),
        (
            {
                "abi": "unsupported",
                "ok": False,
                "error": {"class_name": "DownloadLimitExceeded"},
            },
            "unsupported ABI",
        ),
        (
            {
                "id": "wrong-id",
                "ok": False,
                "error": {"class_name": "DownloadLimitExceeded"},
            },
            "mismatched request id",
        ),
    ],
)
def test_invalid_envelope_is_not_promoted_to_provider_error(
    response_worker, response, diagnostic
):
    with pytest.raises(WorkerError, match=diagnostic):
        response_worker(response).request("search", timeout=5)


@pytest.mark.parametrize(
    "output,diagnostic",
    [("not-json", "malformed JSON"), (None, "closed stdout")],
)
def test_worker_transport_failure_keeps_generic_error(output, diagnostic):
    script = "import sys; sys.stdin.readline(); "
    script += "sys.exit(1)" if output is None else f"print({output!r}, flush=True)"
    client = ProviderWorkerClient([sys.executable, "-I", "-B", "-c", script])
    try:
        with pytest.raises(WorkerError, match=diagnostic) as raised:
            client.request("download", timeout=5)
        assert raised.value.remote_class_name is None
        assert raised.value.code is None
        assert raised.value.retryable is False
    finally:
        client.stop()


def test_invalid_success_payload_keeps_generic_error(response_worker):
    with pytest.raises(WorkerError, match="payload must be an object"):
        response_worker({"ok": True, "payload": ["candidate"]}).request(
            "search", timeout=5
        )


def test_a_providers_retry_after_survives_the_worker_boundary(response_worker):
    """The envelope carries the class name and the message, so a rate limit the
    provider timed for us was lost here and its backoff fell back to whatever
    the exception class is worth in general. A catalog provider asking for an
    hour was contacted again after ten minutes."""
    with pytest.raises(APIThrottled) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "APIThrottled",
                    "code": "provider",
                    "message": "slow down",
                    "retry_after": 3600,
                    "retryable": False,
                },
            }
        ).request("search", timeout=5)
    assert raised.value.retry_after == 3600


@pytest.mark.parametrize("retry_after", [None, 0, -5, "3600", [], True, float("inf")])
def test_only_a_finite_positive_retry_after_crosses(response_worker, retry_after):
    """A plugin is untrusted code and this number decides how long the host
    stops asking, so anything that is not a usable duration is dropped rather
    than reasoned about later."""
    with pytest.raises(APIThrottled) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "APIThrottled",
                    "code": "provider",
                    "message": "slow down",
                    "retry_after": retry_after,
                    "retryable": False,
                },
            }
        ).request("search", timeout=5)
    assert raised.value.retry_after is None


def test_a_retry_after_is_capped_at_a_day(response_worker):
    with pytest.raises(APIThrottled) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "APIThrottled",
                    "code": "provider",
                    "message": "slow down",
                    "retry_after": 10**9,
                    "retryable": False,
                },
            }
        ).request("search", timeout=5)
    assert raised.value.retry_after == 86400.0


def test_an_exception_that_takes_no_retry_after_is_still_raised(response_worker):
    """TooManyRequests carries no such field. Offering it one must fall back to
    the plain exception rather than take the search down."""
    with pytest.raises(TooManyRequests, match="slow down"):
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "TooManyRequests",
                    "code": "provider",
                    "message": "slow down",
                    "retry_after": 3600,
                    "retryable": False,
                },
            }
        ).request("search", timeout=5)


@pytest.mark.parametrize(
    "value,expected",
    [
        (3600, 3600.0),
        (10**9, 86400.0),
        (None, None),
        (0, None),
        (-1, None),
        ("later", None),
        (float("nan"), None),
        (float("inf"), None),
    ],
)
def test_the_worker_side_only_sends_a_usable_duration(value, expected):
    from provider_hub import worker_runner

    error = APIThrottled("slow down", retry_after=value)
    assert worker_runner._retry_after(error) == expected


def test_an_exception_without_the_field_sends_nothing():
    from provider_hub import worker_runner

    assert worker_runner._retry_after(RuntimeError("upstream returned 500")) is None


# The worker's error reply carries the plugin's own traceback, so the host can
# log the plugin's cause instead of its own transport frame, and the errno of
# an OSError the operating system raised, so a real file fault is not mistaken
# for a plugin's refused login.


def test_an_os_error_round_trips_with_its_errno(error_worker):
    with pytest.raises(WorkerError) as raised:
        error_worker.request(
            "search",
            {
                "config": {
                    "builtin": "PermissionError",
                    "args": [13, "Permission denied"],
                }
            },
            timeout=5,
        )

    error = raised.value
    assert error.remote_class_name == "PermissionError"
    assert error.code == "provider"
    assert error.remote_errno == 13
    # The plugin's own frame, not the host transport's.
    assert error.remote_traceback is not None
    assert "Permission denied" in error.remote_traceback
    assert "provider.py" in error.remote_traceback
    assert "_raise_worker_error" not in error.remote_traceback


def test_a_non_os_error_round_trips_without_an_errno(error_worker):
    with pytest.raises(WorkerError) as raised:
        error_worker.request(
            "search",
            {"config": {"failure": "KeyError", "message": "fixture defect"}},
            timeout=5,
        )

    assert raised.value.remote_class_name == "KeyError"
    assert raised.value.remote_errno is None
    assert raised.value.remote_traceback is not None
    assert "fixture defect" in raised.value.remote_traceback


def test_a_worker_error_is_scrubbed_when_the_host_rebuilds_it(error_worker):
    """The runner cannot scrub: it deliberately imports no Bazarr module so it
    can run under a provider venv. The host masks the message and the plugin's
    traceback it rebuilds from the reply, both of which are log-bound and
    API-bound."""
    from secret_store.scrub import register_secret_values, registered_secret_values

    key = "sk-fake-provider-key-0123456789"  # pragma: allowlist secret
    previous = registered_secret_values()
    register_secret_values([key, *previous])
    try:
        with pytest.raises(WorkerError) as raised:
            error_worker.request(
                "search",
                {
                    "config": {
                        "failure": "ValueError",
                        "message": f"login failed for {key}",
                    }
                },
                timeout=5,
            )
    finally:
        register_secret_values(previous)

    error = raised.value
    assert str(error) == "login failed for ***"
    assert key not in str(error)
    # The plugin's own traceback ends in the exception's text, so the key
    # reaches it there too and is masked there too.
    assert error.remote_traceback is not None
    assert "login failed for ***" in error.remote_traceback
    assert key not in error.remote_traceback


def test_the_error_payload_carries_the_traceback_and_the_os_errno():
    from provider_hub import worker_runner

    try:
        raise PermissionError(13, "Permission denied")
    except PermissionError as error:
        payload = worker_runner._error_payload(error)

    assert payload["code"] == "provider"
    assert payload["class_name"] == "PermissionError"
    assert payload["errno"] == 13
    assert "Permission denied" in payload["traceback"]
    assert payload["traceback"].endswith(
        "PermissionError: [Errno 13] Permission denied\n"
    )


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("fixture plugin failure"),
        PermissionError("login refused"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_the_error_payload_omits_the_errno_for_anything_else(error):
    """A plugin raises PermissionError with a message of its own for a refused
    login and never an errno; anything that is not an OSError the operating
    system raised carries none either."""
    from provider_hub import worker_runner

    try:
        raise error
    except Exception as raised:
        payload = worker_runner._error_payload(raised)

    assert "errno" not in payload
    assert payload["message"] == str(error)
    assert str(error) in payload["traceback"]


def test_the_error_payload_cuts_the_traceback_to_its_last_8000_characters():
    """The reply is one line of JSON, so an exception with a message longer
    than the window would otherwise overflow it; the raising frame is at the
    end, which is the part that must survive the cut."""
    from provider_hub import worker_runner

    try:
        raise RuntimeError("x" * 20000)
    except RuntimeError as error:
        payload = worker_runner._error_payload(error)
        full = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )

    assert len(full) > 8000
    assert payload["traceback"] == full[-8000:]


@pytest.mark.parametrize(
    "traceback_value", [None, 5, [], True], ids=lambda value: type(value).__name__
)
def test_only_a_string_traceback_crosses_the_boundary(response_worker, traceback_value):
    with pytest.raises(WorkerError) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "KeyError",
                    "code": "provider",
                    "message": "defect",
                    "traceback": traceback_value,
                },
            }
        ).request("search", timeout=5)
    assert raised.value.remote_traceback is None


def test_a_string_traceback_crosses_the_boundary(response_worker):
    with pytest.raises(WorkerError) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "KeyError",
                    "code": "provider",
                    "message": "defect",
                    "traceback": "plugin fixture frame",
                },
            }
        ).request("search", timeout=5)
    assert raised.value.remote_traceback == "plugin fixture frame"


@pytest.mark.parametrize(
    "errno_value", [None, "13", 13.0, True, []], ids=lambda value: type(value).__name__
)
def test_only_an_integer_errno_crosses_the_boundary(response_worker, errno_value):
    with pytest.raises(WorkerError) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "PermissionError",
                    "code": "provider",
                    "message": "denied",
                    "errno": errno_value,
                },
            }
        ).request("search", timeout=5)
    assert raised.value.remote_errno is None


def test_a_rebuilt_class_keeps_the_worker_error_with_its_fields(response_worker):
    """A rebuilt exception carries the WorkerError as its __cause__, so the
    plugin's traceback stays reachable from the exception the handlers see."""
    with pytest.raises(DownloadLimitExceeded) as raised:
        response_worker(
            {
                "ok": False,
                "error": {
                    "class_name": "DownloadLimitExceeded",
                    "code": "provider",
                    "message": "quota",
                    "traceback": "plugin fixture frame",
                },
            }
        ).request("download", timeout=5)

    cause = raised.value.__cause__
    assert isinstance(cause, WorkerError)
    assert cause.remote_traceback == "plugin fixture frame"
    assert cause.remote_errno is None
