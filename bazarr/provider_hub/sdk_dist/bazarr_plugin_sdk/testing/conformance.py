"""The conformance suite a plugin runs against its own class.

``run_conformance(MyPlugin, kind_api="bazarr.translator.v1")`` serves the
class over the real runner and protocol and checks what the host relies on.
Without samples it checks the structure: the class derives from the kind's
base, starts without arguments, completes the handshake, describes itself,
answers unknown operations and bad arguments with an error instead of a crash,
and heartbeats. Give it samples to also run real requests and the cancel check::

    run_conformance(
        MyPlugin,
        kind_api="bazarr.translator.v1",
        samples={
            "validate": {"args": {"config": {...}}},
            "translate": {"args": {"request": {...}}, "secrets": {...}},
        },
    )

A sample may carry ``expect_error`` (an error code) when the request is meant
to fail. A primary work sample (such as ``translate``, ``process``, or ``run``)
also drives the cancel check.
"""

from __future__ import annotations

import base64
import binascii
import inspect
import time

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .. import __version__
from .._protocol import frames
from ..contributions import validate_contributions
from ..egress_proxy.v1 import EGRESS_MODES
from ..errors import ERROR_CODES
from ..kinds import LIFECYCLE_METHOD_NAMES, get_kind
from .host import HostCallHandler, HostFailure, LoopbackHost, ProcessHost, Response

CANCEL_GRACE = 5.0
_SPENDING_CALLS = ("reserve", "checkpoint")
_CANCEL_OPERATIONS = (
    "translate",
    "transcribe",
    "process",
    "sync",
    "recognize",
    "send",
    "list_items",
    "run",
    "search",
    "download",
    "resolve_route",
    "test",
)
_EGRESS_PROXY_KIND_API = "bazarr.egress_proxy.v1"
_EXTENSION_KIND_API = "bazarr.extension.v1"
_MEDIA_SOURCE_KIND_API = "bazarr.media_source.v1"
_NOTIFIER_KIND_API = "bazarr.notifier.v1"
_OCR_ENGINE_KIND_API = "bazarr.ocr_engine.v1"
_POST_PROCESSOR_KIND_API = "bazarr.post_processor.v1"
_SUBTITLE_PROVIDER_KIND_API = "bazarr.subtitle_provider.v1"
_SYNC_ENGINE_KIND_API = "bazarr.sync_engine.v1"
_WORKFLOW_KIND_API = "bazarr.workflow.v1"
_CONTRIBUTIONS_KIND_APIS = frozenset(
    {
        _EXTENSION_KIND_API,
        _MEDIA_SOURCE_KIND_API,
        _NOTIFIER_KIND_API,
        _OCR_ENGINE_KIND_API,
        _POST_PROCESSOR_KIND_API,
        _SYNC_ENGINE_KIND_API,
        _WORKFLOW_KIND_API,
    }
)
_LIFECYCLE_KIND_APIS = frozenset(
    {
        _EGRESS_PROXY_KIND_API,
        _EXTENSION_KIND_API,
        _MEDIA_SOURCE_KIND_API,
        _NOTIFIER_KIND_API,
        _OCR_ENGINE_KIND_API,
        _POST_PROCESSOR_KIND_API,
        _SUBTITLE_PROVIDER_KIND_API,
        _SYNC_ENGINE_KIND_API,
        _WORKFLOW_KIND_API,
    }
)


class ConformanceError(AssertionError):
    """One or more checks failed. ``failures`` lists them."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__("; ".join(failures))
        self.failures = failures


def run_conformance(
    plugin_class: type,
    *,
    kind_api: str,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run every check. Returns the names of the checks that passed; raises :class:`ConformanceError`.

    ``entry`` (``module:Class``) and ``paths`` additionally start a real worker
    process and repeat the handshake and ``describe`` over it.
    """
    samples = samples or {}
    passed: list[str] = []
    failures: list[str] = []

    def check(name: str, func: Callable[[], str | None]) -> None:
        try:
            note = func()
        except (AssertionError, HostFailure) as error:
            failures.append(f"{name}: {error}")
        except Exception as error:  # a crash in the plugin is a failed check, not a crash of the suite
            failures.append(f"{name}: {type(error).__name__}: {error}")
        else:
            passed.append(name if note is None else f"{name} ({note})")

    spec = get_kind(kind_api)
    if spec is None:
        raise ConformanceError([f"this SDK does not serve {kind_api}"])

    def structure() -> None:
        assert isinstance(plugin_class, type) and issubclass(plugin_class, spec.base_class), (
            f"{plugin_class!r} does not derive from {spec.base_class.__name__}"
        )
        assert kind_api in plugin_class.kind_apis, f"kind_apis {plugin_class.kind_apis!r} lacks {kind_api}"
        limit = plugin_class.max_in_flight
        assert isinstance(limit, int) and not isinstance(limit, bool) and limit > 0, (
            "max_in_flight must be a positive int"
        )

    check("structure", structure)
    if failures:
        raise ConformanceError(failures)

    if kind_api == _WORKFLOW_KIND_API:

        def no_secrets() -> None:
            for method in spec.methods.values():
                assert not method.secrets and method.embed_secrets_in is None, (
                    f"{method.name} must not declare worker-side secrets"
                )
                _assert_no_required_secrets(plugin_class, method.name)

        check("no_secrets", no_secrets)
    elif kind_api in (
        _EXTENSION_KIND_API,
        _MEDIA_SOURCE_KIND_API,
        _NOTIFIER_KIND_API,
        _OCR_ENGINE_KIND_API,
        _POST_PROCESSOR_KIND_API,
        _SYNC_ENGINE_KIND_API,
    ):

        def secret_free_methods() -> None:
            for required_secret_free in ("on_webhook", "migrate", *LIFECYCLE_METHOD_NAMES):
                method = spec.methods[required_secret_free]
                assert not method.secrets and method.embed_secrets_in is None, (
                    f"{required_secret_free} must not declare worker-side secrets"
                )
            for method in spec.methods.values():
                if not method.secrets and method.embed_secrets_in is None:
                    _assert_no_required_secrets(plugin_class, method.name)

        check("no_secrets", secret_free_methods)
    elif kind_api == _EGRESS_PROXY_KIND_API:

        def egress_secret_free_methods() -> None:
            for required_secret_free in ("describe", "validate", "migrate", *LIFECYCLE_METHOD_NAMES):
                method = spec.methods[required_secret_free]
                assert not method.secrets and method.embed_secrets_in is None, (
                    f"{required_secret_free} must not declare worker-side secrets"
                )
            for method in spec.methods.values():
                if not method.secrets and method.embed_secrets_in is None:
                    _assert_no_required_secrets(plugin_class, method.name)

        check("no_secrets", egress_secret_free_methods)
    elif kind_api == _SUBTITLE_PROVIDER_KIND_API:

        def provider_secret_free_methods() -> None:
            for required_secret_free in ("describe", "validate", *LIFECYCLE_METHOD_NAMES):
                method = spec.methods[required_secret_free]
                assert not method.secrets and method.embed_secrets_in is None, (
                    f"{required_secret_free} must not declare worker-side secrets"
                )
            for method in spec.methods.values():
                if not method.secrets and method.embed_secrets_in is None:
                    _assert_no_required_secrets(plugin_class, method.name)

        check("no_secrets", provider_secret_free_methods)

    kind_versions = ((spec.major, spec.minor),)
    host = LoopbackHost(
        plugin_class,
        kind=spec.wire_kind,
        kind_versions=kind_versions,
        heartbeat_interval=0.05,
        wait_grace=1.0,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
    )
    try:

        def handshake() -> None:
            welcome = host.wait_ready(timeout)
            assert spec.offer() in host.hello["kinds"], "hello does not offer the kind"
            assert welcome["kind"] == spec.offer(), f"the host settled on {welcome['kind']!r}"
            assert host.hello["protocols"] == [{"major": frames.PROTOCOL_MAJOR, "minor": frames.PROTOCOL_MINOR}]
            assert host.hello["max_in_flight"] == plugin_class.max_in_flight, (
                "hello max_in_flight differs from the class"
            )

        check("handshake", handshake)
        if failures:
            raise ConformanceError(failures)

        def describe() -> None:
            response = host.request("describe", wait=timeout)
            _need_ok(response)
            assert isinstance(response.value, dict), "describe must return an object"

        check("describe", describe)

        def unknown_operation() -> None:
            response = host.request("no_such_operation", wait=timeout)
            assert response.code == frames.Codes.UNKNOWN_OP, "an unknown operation must be an unknown_op error"
            _need_ok(host.request("describe", wait=timeout))

        check("unknown_operation", unknown_operation)

        def bad_arguments() -> None:
            method = next((m for m in spec.methods.values() if m.params), None)
            if method is None:
                return
            response = host.request(method.name, {"unexpected": 1}, wait=timeout)
            assert response.code == frames.Codes.INVALID_REQUEST, "wrong arguments must be an invalid_request error"

        check("bad_arguments", bad_arguments)

        def heartbeat() -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not host.heartbeats:
                time.sleep(0.02)
            assert host.heartbeats, "no heartbeat within 2 seconds of a 50 ms interval"

        check("heartbeat", heartbeat)

        def granted_capabilities_check() -> None:
            assert isinstance(host.granted_capabilities, frozenset), "host.granted_capabilities must be a frozenset"
            assert isinstance(host.recorded_host_calls, list), "host.recorded_host_calls must be a list"
            if granted_capabilities is not None:
                expected = frozenset(cap for cap in granted_capabilities if isinstance(cap, str) and cap)
                assert host.granted_capabilities == expected, (
                    f"expected granted_capabilities {sorted(expected)!r}, got {sorted(host.granted_capabilities)!r}"
                )
            assert host.worker.granted_capabilities == host.granted_capabilities, (
                "worker granted_capabilities must match host granted_capabilities"
            )
            assert host.hello.get("worker", {}).get("sdk_version") == __version__, (
                "hello worker.sdk_version does not match bazarr_plugin_sdk.__version__"
            )

        check("granted_capabilities", granted_capabilities_check)

        for name, sample in samples.items():
            if name not in spec.methods:
                failures.append(f"samples: {name} is not an operation of {kind_api}")
                continue

            def sampled(name: str = name, sample: Mapping[str, Any] = sample) -> None:
                params = dict(sample.get("args") or {})
                if sample.get("budget") is not None:
                    params["budget"] = sample["budget"]
                response = host.request(name, params, sample.get("secrets"), wait=timeout)
                expected = sample.get("expect_error")
                if expected is not None:
                    assert expected in ERROR_CODES, f"expect_error {expected!r} is not an error code"
                    assert response.code == expected, f"expected {expected}, got {response.code or 'a result'}"
                else:
                    _need_ok(response)
                    _check_sample_result(kind_api, name, response.value)

            check(f"request {name}", sampled)

        if kind_api in _CONTRIBUTIONS_KIND_APIS:
            if "contributions" not in samples:
                validate_args = (samples.get("validate") or {}).get("args") or {}
                sample_config = validate_args.get("config") if isinstance(validate_args, Mapping) else None
                probe_config = dict(sample_config) if isinstance(sample_config, Mapping) else {}

                def contributions_check() -> str | None:
                    response = host.request("contributions", {"config": probe_config}, wait=timeout)
                    if not response.ok:
                        return "skipped (contributions did not return a result)"
                    validate_contributions("conformance", response.value, skip_invalid=False)
                    return None

                check("contributions", contributions_check)

            if "migrate" not in samples:

                def migrate_check() -> None:
                    response = host.request("migrate", {"from_version": 1, "settings": {}}, wait=timeout)
                    _need_ok(response)
                    assert isinstance(response.value, dict), "migrate must return an object"

                check("migrate", migrate_check)

        if kind_api == _EGRESS_PROXY_KIND_API and "migrate" not in samples:

            def egress_migrate_check() -> None:
                response = host.request("migrate", {"from_version": 1, "settings": {}}, wait=timeout)
                _need_ok(response)
                assert isinstance(response.value, dict), "migrate must return an object"

            check("migrate", egress_migrate_check)

        if kind_api in _LIFECYCLE_KIND_APIS:

            def lifecycle_hooks_check() -> None:
                canary_secret = {"_conformance_secret": "do-not-pass"}
                for op in LIFECYCLE_METHOD_NAMES:
                    if op in samples:
                        continue
                    params = {"from_version": "0.1.0"} if op == "on_upgrade" else {}
                    response = host.request(op, params, canary_secret, wait=timeout)
                    _need_ok(response)
                    assert response.value is None or isinstance(response.value, dict), (
                        f"{op} must return None or an object"
                    )
                bad_upgrade = host.request("on_upgrade", {}, wait=timeout)
                assert bad_upgrade.code == frames.Codes.INVALID_REQUEST, (
                    "on_upgrade without from_version must be an invalid_request error"
                )

            check("lifecycle_hooks", lifecycle_hooks_check)

        cancel_op = next(
            (
                op
                for op in _CANCEL_OPERATIONS
                if op in spec.methods and op in samples and "expect_error" not in samples[op]
            ),
            None,
        )
        if cancel_op is not None:
            check("cancel", lambda op=cancel_op: _cancel_check(host, op, samples[op], timeout))
    finally:
        host.close()

    if entry:

        def process() -> None:
            with ProcessHost(
                entry,
                paths=paths,
                kind=spec.wire_kind,
                kind_versions=kind_versions,
                host_calls=host_calls,
                granted_capabilities=granted_capabilities,
            ) as process_host:
                welcome = process_host.wait_ready(timeout)
                assert welcome["kind"] == spec.offer()
                assert process_host.granted_capabilities == host.granted_capabilities
                _need_ok(process_host.request("describe", wait=timeout))

        check("process", process)

    if failures:
        raise ConformanceError(failures)
    return passed


def run_egress_proxy_conformance(
    plugin_class: type,
    *,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run the conformance suite for a ``bazarr.egress_proxy.v1`` plugin."""
    return run_conformance(
        plugin_class,
        kind_api=_EGRESS_PROXY_KIND_API,
        samples=samples,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
        entry=entry,
        paths=paths,
        timeout=timeout,
    )


def run_extension_conformance(
    plugin_class: type,
    *,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run the conformance suite for a ``bazarr.extension.v1`` plugin."""
    return run_conformance(
        plugin_class,
        kind_api=_EXTENSION_KIND_API,
        samples=samples,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
        entry=entry,
        paths=paths,
        timeout=timeout,
    )


def run_post_processor_conformance(
    plugin_class: type,
    *,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run the conformance suite for a ``bazarr.post_processor.v1`` plugin."""
    return run_conformance(
        plugin_class,
        kind_api=_POST_PROCESSOR_KIND_API,
        samples=samples,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
        entry=entry,
        paths=paths,
        timeout=timeout,
    )


def run_sync_engine_conformance(plugin_class: type, **kwargs: Any) -> list[str]:
    """Run the conformance suite for a ``bazarr.sync_engine.v1`` plugin."""
    return run_conformance(plugin_class, kind_api=_SYNC_ENGINE_KIND_API, **kwargs)


def run_ocr_engine_conformance(plugin_class: type, **kwargs: Any) -> list[str]:
    """Run the conformance suite for a ``bazarr.ocr_engine.v1`` plugin."""
    return run_conformance(plugin_class, kind_api=_OCR_ENGINE_KIND_API, **kwargs)


def run_notifier_conformance(plugin_class: type, **kwargs: Any) -> list[str]:
    """Run the conformance suite for a ``bazarr.notifier.v1`` plugin."""
    return run_conformance(plugin_class, kind_api=_NOTIFIER_KIND_API, **kwargs)


def run_media_source_conformance(plugin_class: type, **kwargs: Any) -> list[str]:
    """Run the conformance suite for a ``bazarr.media_source.v1`` plugin."""
    return run_conformance(plugin_class, kind_api=_MEDIA_SOURCE_KIND_API, **kwargs)


def run_workflow_conformance(
    plugin_class: type,
    *,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run the conformance suite for a ``bazarr.workflow.v1`` plugin."""
    return run_conformance(
        plugin_class,
        kind_api=_WORKFLOW_KIND_API,
        samples=samples,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
        entry=entry,
        paths=paths,
        timeout=timeout,
    )


def run_subtitle_provider_conformance(
    plugin_class: type,
    *,
    samples: Mapping[str, Mapping[str, Any]] | None = None,
    host_calls: Mapping[str, HostCallHandler | None] | None = None,
    granted_capabilities: Iterable[str] | None = None,
    entry: str | None = None,
    paths: tuple[str, ...] = (),
    timeout: float = 10.0,
) -> list[str]:
    """Run the conformance suite for a ``bazarr.subtitle_provider.v1`` plugin."""
    return run_conformance(
        plugin_class,
        kind_api=_SUBTITLE_PROVIDER_KIND_API,
        samples=samples,
        host_calls=host_calls,
        granted_capabilities=granted_capabilities,
        entry=entry,
        paths=paths,
        timeout=timeout,
    )


def _assert_no_required_secrets(plugin_class: type, method_name: str) -> None:
    func = getattr(plugin_class, method_name, None)
    if func is not None:
        param = inspect.signature(func).parameters.get("secrets")
        assert param is None or param.default is not inspect.Parameter.empty, (
            f"{method_name} must not require a secrets argument"
        )


def _check_subtitle_candidate(item: Any, idx: int) -> None:
    assert isinstance(item, dict), f"search candidate[{idx}] must be an object"
    raw_id = item.get("id")
    assert isinstance(raw_id, str) and raw_id.strip(), f"search candidate[{idx}] must include a non-empty string id"
    lang = item.get("language")
    if isinstance(lang, str):
        assert lang.strip(), f"search candidate[{idx}].language must be non-empty"
    elif isinstance(lang, dict):
        alpha3 = lang.get("alpha3")
        assert isinstance(alpha3, str) and alpha3.strip(), (
            f"search candidate[{idx}].language object must include a non-empty alpha3"
        )
        for nested_flag in ("hi", "forced"):
            if nested_flag in lang:
                assert isinstance(lang[nested_flag], bool), (
                    f"search candidate[{idx}].language.{nested_flag} must be a boolean"
                )
    else:
        raise AssertionError(f"search candidate[{idx}] must include a language string or object")
    if "provider_payload" in item and item["provider_payload"] is not None:
        assert isinstance(item["provider_payload"], dict), (
            f"search candidate[{idx}].provider_payload must be an object or null"
        )
    for flag in ("forced", "hearing_impaired", "hi"):
        if flag in item:
            assert isinstance(item[flag], bool), f"search candidate[{idx}].{flag} must be a boolean"


def _check_sample_result(kind_api: str, name: str, value: Any) -> None:
    if name in LIFECYCLE_METHOD_NAMES:
        assert value is None or isinstance(value, dict), f"{name} must return None or an object"
        return
    if kind_api == _EGRESS_PROXY_KIND_API:
        if name == "validate":
            assert isinstance(value, dict), "validate must return an object"
            if "valid" in value:
                assert isinstance(value["valid"], bool), "validate valid flag must be a boolean"
            if "errors" in value:
                assert isinstance(value["errors"], (list, dict)), "validate errors must be a list or object"
        elif name == "migrate":
            assert isinstance(value, dict), "migrate must return an object"
        elif name == "resolve_route":
            assert isinstance(value, dict), "resolve_route must return an object"
            mode = value.get("mode")
            assert isinstance(mode, str) and mode in EGRESS_MODES, (
                f"resolve_route mode must be one of {sorted(EGRESS_MODES)!r}"
            )
            if "kill_switch" in value:
                assert isinstance(value["kill_switch"], bool), "resolve_route kill_switch must be a boolean"
            if "bypass_rules" in value:
                assert isinstance(value["bypass_rules"], list) and all(
                    isinstance(r, str) for r in value["bypass_rules"]
                ), "resolve_route bypass_rules must be a list of strings"
            if "runtime_env" in value:
                assert isinstance(value["runtime_env"], dict) and all(
                    isinstance(k, str) and isinstance(v, str) for k, v in value["runtime_env"].items()
                ), "resolve_route runtime_env must be a string-to-string object"
            if "secret_files" in value:
                assert isinstance(value["secret_files"], dict) and all(
                    isinstance(k, str) and isinstance(v, str) for k, v in value["secret_files"].items()
                ), "resolve_route secret_files must be a string-to-string object"
        elif name == "get_status":
            assert isinstance(value, dict), "get_status must return an object"
            state = value.get("state")
            assert isinstance(state, str) and state.strip(), "get_status must include a non-empty string state"
            for flag in ("connected", "kill_switch"):
                if flag in value:
                    assert isinstance(value[flag], bool), f"get_status {flag} must be a boolean"
        elif name == "test":
            assert isinstance(value, dict), "test must return an object"
            assert isinstance(value.get("ok"), bool), "test must include a boolean ok flag"
        elif name == "run_action":
            assert isinstance(value, dict), "run_action must return an object"
        return
    if kind_api == _SUBTITLE_PROVIDER_KIND_API:
        if name == "validate":
            assert isinstance(value, dict), "validate must return an object"
            if "valid" in value:
                assert isinstance(value["valid"], bool), "validate valid flag must be a boolean"
            if "errors" in value:
                assert isinstance(value["errors"], (list, dict)), "validate errors must be a list or object"
        elif name == "test":
            assert isinstance(value, dict), "test must return an object"
            if "ok" in value:
                assert isinstance(value["ok"], bool), "test ok flag must be a boolean"
        elif name == "search":
            if isinstance(value, list):
                candidates = value
            elif isinstance(value, dict) and isinstance(value.get("candidates"), list):
                candidates = value["candidates"]
            else:
                raise AssertionError("search must return a list of objects or {'candidates': [...]}")
            for idx, item in enumerate(candidates):
                _check_subtitle_candidate(item, idx)
        elif name == "download":
            assert isinstance(value, dict), "download must return an object"
            for text_key in ("content_b64", "content", "archive_b64"):
                if text_key in value and value[text_key] is not None:
                    raw_text = value[text_key]
                    assert isinstance(raw_text, str), f"download {text_key} must be a string"
                    if text_key in ("content_b64", "archive_b64"):
                        try:
                            decoded = base64.b64decode(raw_text.encode("ascii"), validate=True)
                        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
                            raise AssertionError(f"download {text_key} must be valid ASCII base64: {exc}") from None
                        if text_key == "archive_b64":
                            assert decoded, "download archive_b64 must not be empty"
            if "empty" in value:
                assert isinstance(value["empty"], bool), "download empty flag must be a boolean"
            has_content = any(isinstance(value.get(key), str) for key in ("content_b64", "content", "archive_b64"))
            assert has_content or value.get("empty") is True, (
                "download must include content_b64, content, or archive_b64, or set empty=True"
            )
        return
    if kind_api not in _CONTRIBUTIONS_KIND_APIS:
        return
    if name == "contributions":
        assert isinstance(value, dict), "contributions must return an object"
        validate_contributions("conformance", value, skip_invalid=False)
    elif name == "migrate":
        assert isinstance(value, dict), "migrate must return an object"
    elif name == "on_event":
        assert isinstance(value, dict), "on_event must return an object"
        if "handled" in value:
            assert isinstance(value["handled"], bool), "on_event handled flag must be a boolean"
    elif name == "on_task":
        assert isinstance(value, dict), "on_task must return an object"
    elif name == "on_webhook":
        assert isinstance(value, dict), "on_webhook must return an object"
        status = value.get("status")
        assert isinstance(status, int) and not isinstance(status, bool), (
            "on_webhook result must include an integer status"
        )
    elif name == "run_action":
        assert isinstance(value, dict), "run_action must return an object"

    if kind_api in {
        _POST_PROCESSOR_KIND_API,
        _SYNC_ENGINE_KIND_API,
        _OCR_ENGINE_KIND_API,
        _NOTIFIER_KIND_API,
        _MEDIA_SOURCE_KIND_API,
    }:
        if name == "validate":
            _check_validate_result(value)
        elif kind_api == _POST_PROCESSOR_KIND_API and name == "process":
            assert isinstance(value, dict), "process must return an object"
            if "warnings" in value:
                assert isinstance(value["warnings"], list), "process warnings must be a list"
        elif kind_api == _SYNC_ENGINE_KIND_API and name == "sync":
            assert isinstance(value, dict), "sync must return an object"
            if "offset_ms" in value and value["offset_ms"] is not None:
                assert isinstance(value["offset_ms"], (int, float)) and not isinstance(value["offset_ms"], bool), (
                    "sync offset_ms must be numeric"
                )
            if "warnings" in value:
                assert isinstance(value["warnings"], list), "sync warnings must be a list"
        elif kind_api == _OCR_ENGINE_KIND_API and name == "recognize":
            assert isinstance(value, dict), "recognize must return an object"
            if "content" in value and value["content"] is not None:
                assert isinstance(value["content"], str), "recognize content must be a string"
            if "cues" in value and value["cues"] is not None:
                assert isinstance(value["cues"], list), "recognize cues must be a list"
            if "warnings" in value:
                assert isinstance(value["warnings"], list), "recognize warnings must be a list"
        elif kind_api == _NOTIFIER_KIND_API and name == "send":
            assert isinstance(value, dict), "send must return an object"
            assert isinstance(value.get("ok"), bool), "send must include a boolean ok flag"
        elif kind_api == _MEDIA_SOURCE_KIND_API and name == "list_items":
            assert isinstance(value, dict), "list_items must return an object"
            items = value.get("items")
            assert isinstance(items, list) and all(isinstance(item, dict) for item in items), (
                "list_items must include an items list of objects"
            )
    else:
        if name == "validate":
            assert isinstance(value, dict), "validate must return an object"
            assert isinstance(value.get("valid"), bool), "validate result must include a boolean valid flag"
            assert isinstance(value.get("errors"), list), "validate result must include an errors list"
            if "contributions" in value:
                assert isinstance(value["contributions"], dict), "validate contributions must be an object"
        elif name == "match" and kind_api == _WORKFLOW_KIND_API:
            assert isinstance(value, dict), "match must return an object"
            assert isinstance(value.get("candidates"), list), "match result must include a candidates list"
        elif name == "run":
            assert isinstance(value, dict), "run must return an object"


def _check_validate_result(value: Any) -> None:
    assert isinstance(value, dict), "validate must return an object"
    if "valid" in value:
        assert isinstance(value["valid"], bool), "validate valid flag must be a boolean"
    if "errors" in value:
        assert isinstance(value["errors"], list), "validate errors must be a list"
    if "contributions" in value:
        assert isinstance(value["contributions"], dict), "validate contributions must be an object"


def _need_ok(response: Response) -> None:
    if response.error is not None:
        tail = response.error.get("traceback") or ""
        raise AssertionError(
            f"the request failed: {response.code}: {response.error.get('message')}{' | ' + tail[-300:] if tail else ''}"
        )


def _cancel_check(host: Any, op: str, sample: Mapping[str, Any], timeout: float) -> str | None:
    params = dict(sample.get("args") or {})
    if sample.get("budget") is not None:
        params["budget"] = sample["budget"]
    seen_calls = len(host.calls)
    response = host.submit(op, params, sample.get("secrets"))
    deadline = time.monotonic() + 0.5
    while (
        time.monotonic() < deadline
        and not response.progress
        and len(host.calls) == seen_calls
        and not response.done.is_set()
    ):
        time.sleep(0.01)
    if response.done.is_set():
        return "finished before it could be cancelled"
    host.cancel(response)
    response.wait(CANCEL_GRACE)
    if response.ok:
        return "finished before the cancel arrived"
    assert response.code == frames.Codes.CANCELLED, f"a cancelled request answered {response.code}, not cancelled"
    time.sleep(0.3)
    late = [
        name for at, name, _ in host.calls if name in _SPENDING_CALLS and at > (response.cancel_sent_at or 0) + 0.05
    ]
    assert not late, "the plugin started new spending or a checkpoint after the cancel"
    return None


__all__ = [
    "CANCEL_GRACE",
    "ConformanceError",
    "run_conformance",
    "run_egress_proxy_conformance",
    "run_extension_conformance",
    "run_media_source_conformance",
    "run_notifier_conformance",
    "run_ocr_engine_conformance",
    "run_post_processor_conformance",
    "run_subtitle_provider_conformance",
    "run_sync_engine_conformance",
    "run_workflow_conformance",
]
