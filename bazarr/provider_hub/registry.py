# coding=utf-8
from __future__ import annotations

import base64
import contextlib
import hashlib
import itertools
import logging
import json
import sys
import threading
import time
import unicodedata
import weakref

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from subliminal.video import Episode, Movie
from subliminal_patch.extensions import provider_registry
from subliminal_patch.providers import Provider

from .bundle import verify_bundle_tree
from .manifest import ManifestValidationError, validate_manifest
from .migration import (
    MIGRATED_BUILT_IN_PROVIDER_IDS,
    RETIRED_BUILT_IN_PROVIDER_IDS,
    can_shadow_built_in_provider,
    validation_built_in_provider_ids,
)
from .protocol import (
    WorkerProtocolError,
    candidate_from_worker,
    language_to_payload,
    video_to_payload,
    worker_download_to_content,
)
from .state import (
    OFFICIAL_CATALOG_REPO,
    OFFICIAL_CATALOG_SOURCE_ID,
    active_installations,
    blocked_installations,
    load_state,
    provider_hub_dir,
)
from . import leases, runtime_status
from .env_registry import env_dir_of
from .traits import traits_from_manifest
from .venv import hold_environment, validated_bundle_path, validated_interpreter
from .worker import (
    ProviderWorkerClient,
    RequestNotAdmitted,
    SourceMediaRefused,
    WorkerBusy,
    WorkerCancelled,
    WorkerError,
    release_when_gone,
    worker_command,
)

logger = logging.getLogger(__name__)

_REGISTERED_PROVIDER_HUB_IDS: set[str] = set()
# Held for every change that puts a plugin's class into the provider registry or takes it out, so a class that
# replaces a built-in is saved in the same step, and a detach gives the built-in its place back in one step.
_REGISTRY_GUARD = threading.RLock()
# The built-in class a plugin of the same id replaced, by provider id, kept so that detaching the plugin restores it.
_SHADOWED_BUILT_INS: dict[str, type] = {}
# Provider ids a plugin was detached from while Bazarr+ ran and nothing has taken the place of: no pool serves them,
# and the pools' admission check says so, so a download that names one is refused quietly.
_WITHDRAWN_PROVIDER_IDS: set[str] = set()
_MAX_WORKER_REQUEST_TIMEOUT = 86400.0
_HOST_TIMEOUT_MARGIN_SECONDS = 30.0
_DEFAULT_GLOBAL_WORKER_TIMEOUT = 120.0
MAX_ALT_TITLE_FALLBACKS = 2
_SKIP_ALT_TITLE_FALLBACK_PROVIDERS = frozenset(
    {
        "autotranslate",
        "whisperai",
        "workflow_provider",
        "embeddedsubtitles",
        "bazarr_peer",
    }
)


def _is_latin_title(value: str) -> bool:
    has_ascii_letter = False
    for char in value:
        if "A" <= char <= "Z" or "a" <= char <= "z":
            has_ascii_letter = True
        elif ord(char) > 0x024F and unicodedata.category(char).startswith("L"):
            return False
    return has_ascii_letter


def _alt_title_key(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value).casefold()
    folded = "".join(
        char
        for char in decomposed
        if not unicodedata.category(char).startswith("M") and char not in "'’ʼ"
    )
    normalized = " ".join(
        "".join(char if char.isalnum() else " " for char in folded).split()
    )
    if normalized:
        return normalized
    return " ".join(value.split()).casefold()


def _fallback_title_fields(video_payload: Mapping[str, Any]) -> tuple[str, str] | None:
    kind = video_payload.get("kind")
    if kind == "movie":
        return ("title", "alternative_titles")
    if kind == "episode":
        return ("series", "alternative_series")
    return None


def _fallback_titles_for_payload(
    video_payload: Mapping[str, Any], *, limit: int = MAX_ALT_TITLE_FALLBACKS
) -> list[str]:
    """Select up to ``limit`` distinct fallback titles, prioritizing Latin/ASCII alternatives."""
    fields = _fallback_title_fields(video_payload)
    if fields is None or limit <= 0:
        return []
    primary_key, alt_key = fields
    primary = video_payload.get(primary_key)
    if not isinstance(primary, str) or not primary.strip():
        return []
    seen = {_alt_title_key(primary.strip())}
    latin_candidates: list[str] = []
    other_candidates: list[str] = []
    raw_alts = video_payload.get(alt_key) or ()
    for raw in raw_alts:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = _alt_title_key(cleaned)
        if key in seen:
            continue
        seen.add(key)
        if _is_latin_title(cleaned):
            latin_candidates.append(cleaned)
        else:
            other_candidates.append(cleaned)
    return (latin_candidates + other_candidates)[:limit]


def _payload_with_fallback_title(
    video_payload: Mapping[str, Any], fallback_title: str
) -> dict[str, Any]:
    """Return a shallow copy of ``video_payload`` swapping primary title to ``fallback_title``."""
    fields = _fallback_title_fields(video_payload)
    if fields is None:
        return dict(video_payload)
    primary_key, alt_key = fields
    updated = dict(video_payload)
    original_primary = video_payload.get(primary_key)
    updated[primary_key] = fallback_title
    seen = {_alt_title_key(fallback_title)}
    preserved_alts: list[str] = []
    for raw in (original_primary, *(video_payload.get(alt_key) or ())):
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = _alt_title_key(cleaned)
        if key in seen:
            continue
        seen.add(key)
        preserved_alts.append(cleaned)
    updated[alt_key] = preserved_alts
    return updated


def _deduplicate_subtitles(subtitles: list[Any]) -> list[Any]:
    seen: set[tuple[str, str, Any]] = set()
    unique: list[Any] = []
    for subtitle in subtitles:
        language = getattr(subtitle, "language", None)
        try:
            hash(language)
        except TypeError:
            language = repr(language)
        key = (
            str(getattr(subtitle, "provider_name", "")),
            str(getattr(subtitle, "id", "")),
            language,
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(subtitle)
    return unique


def _coerce_timeout(value):
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return None
    if timeout <= 0:
        return None
    return timeout


def _consume_runtime_events(
    provider_id, result, request_generation, request_configuration_generation
):
    result_generation = getattr(result, "status_generation", None)
    result_configuration_generation = getattr(
        result, "status_configuration_generation", None
    )
    if (
        type(result_generation) is int
        and type(result_configuration_generation) is int
        and result_configuration_generation == request_configuration_generation
    ):
        request_generation = result_generation
    runtime_status.consume(
        provider_id,
        getattr(result, "events", []),
        expected_generation=request_generation,
    )


def _global_worker_timeout():
    """Backstop host-side worker deadline from settings, with a defensive fallback.

    Runs host-side, so app.config is importable. Falls back to the built-in
    default if settings are unavailable or the value is missing/invalid."""
    try:
        from app.config import settings

        value = _coerce_timeout(
            getattr(settings.general, "provider_hub_worker_timeout", None)
        )
    except Exception:
        return _DEFAULT_GLOBAL_WORKER_TIMEOUT
    return value or _DEFAULT_GLOBAL_WORKER_TIMEOUT


# Guards the retired mark and the operation count of every proxy. The sections
# are a few assignments, so one lock for all of them is enough.
_PROXY_LOCK = threading.Lock()
# Signalled each time an admitted operation ends, for the drain that waits on them.
_PROXY_OPERATIONS_ENDED = threading.Condition(_PROXY_LOCK)


# Names each proxy instance as the holder of the leases its calls take, so a drained instance gives back exactly those.
_LEASE_OWNERS = itertools.count(1)

# The workers that hold a host capability, by provider id, so deactivation or revocation can take it back at once.
_HOST_CALL_CLIENTS: dict[str, "weakref.WeakSet"] = {}


def revoke_inactive_host_calls() -> None:
    """Take the host capabilities back from every running worker whose plugin is no longer active."""
    from .capabilities import live_active

    with _PROXY_LOCK:
        held = {
            provider_id: list(clients)
            for provider_id, clients in _HOST_CALL_CLIENTS.items()
        }
    for provider_id, clients in held.items():
        if clients and not live_active(provider_id):
            for client in clients:
                client.revoke_host_calls()


class HubProxyProvider(Provider):
    provider_name = "providerhub"
    languages = set()
    video_types = (Episode, Movie)
    subtitle_class = None
    # Served through the distribution hub. For hearing-impaired or forced
    # requests the host matches against base manifest languages while
    # preserving forced=True on worker requests; see _hub_search_languages and
    # _resolve_provider_request_languages in custom_libs/subliminal_patch/core.py.
    hub_proxy = True
    _registered_from_official_catalog = False
    #: Set by the pool that owns this instance: a callable answering whether
    #: the pool may still call this provider. Searches and downloads recheck it
    #: once they get their turn on the worker; None sends them ungated.
    admit = None
    #: Set once the pool has dropped this instance for a replacement. A retired
    #: proxy admits no new operation and never starts a worker.
    _retired = False
    _active_operations = 0
    #: Set by whichever path stops this proxy's worker first, so only one does.
    _stopping = False
    #: Names this instance as the holder of the service leases its calls take.
    _lease_owner = None
    pooled_worker = False
    signed_seed = False

    def __init__(self, timeout=None, worker_client=None, **config):
        # An explicit per-instance timeout override is optional; when absent the
        # global default backstop (see _request_timeout) applies instead of a
        # hardcoded value.
        self.timeout = _coerce_timeout(timeout)
        self.worker_client = worker_client or getattr(
            self.__class__, "worker_client", None
        )
        self.pooled_worker = self.pooled_worker and self.worker_client is None
        self.config = config
        self._worker_slot = None
        self._worker_call = threading.local()

    def initialize(self):
        return True

    def retire(self) -> None:
        """Refuse every operation that has not been admitted yet."""
        with _PROXY_LOCK:
            self._retired = True

    def _shutdown_worker(self) -> bool:
        """Stop the worker, if no other path has claimed that. True when this call did the stopping.

        The last admitted call of a retired proxy and the drain both reach for
        the stop; claiming it atomically leaves one owner, and stopping never
        starts a process.
        """
        with _PROXY_LOCK:
            if self._stopping:
                return False
            self._stopping = True
            slot = self._worker_slot
        if slot is not None:
            pool, key = slot
            pool.unregister(key)
        elif self.worker_client:
            self.worker_client.stop()
        return True

    def _call_leases(self):
        """What this call may lease, for the manifest of the release this instance runs. Never raises."""
        from .capabilities import CallLeases

        try:
            with _PROXY_LOCK:
                if self._lease_owner is None:
                    self._lease_owner = f"{self.provider_name}#{next(_LEASE_OWNERS)}"
                owner = self._lease_owner
            return CallLeases.for_provider(
                self.provider_name, getattr(self.__class__, "manifest", None), owner
            )
        except Exception:
            logger.exception(
                "Provider Hub: could not prepare the service leases of %s",
                self.provider_name,
            )
            return CallLeases(self.provider_name, {}, [], "")

    @contextlib.contextmanager
    def _operation(self):
        """One admitted call: it holds the environment against cleanup for as long as it runs.

        A retired proxy refuses it, so the caller asks the pool for the current
        instance. When the last admitted call of a retired proxy ends, the worker
        it may have started is stopped before the hold is released.

        What it yields is the call's service leases: the request's configuration comes from ``call.config`` and the
        leases are given back when the call ends, whatever way it ends.
        """
        from subliminal_patch.core import (
            ProviderCallInterruptedError,
            ProviderRetiredError,
        )

        with _PROXY_LOCK:
            if self._retired:
                raise ProviderRetiredError(self.provider_name)
            env_dir = _instance_environment(self)
            release = hold_environment(env_dir) if env_dir else (lambda: None)
            self._active_operations += 1
        call = None
        try:
            call = self._call_leases()
            if self.pooled_worker:
                with self._borrow_worker():
                    yield call
            else:
                yield call
        except WorkerCancelled as error:
            raise ProviderCallInterruptedError(self.provider_name) from error
        finally:
            if call is not None:
                call.close()
            with _PROXY_LOCK:
                self._active_operations -= 1
                last_of_retired = self._retired and self._active_operations == 0
                _PROXY_OPERATIONS_ENDED.notify_all()
            try:
                if last_of_retired:
                    self._terminate_holding()
            except Exception:
                # The drain holds the environment until the worker has exited,
                # so a failed stop here keeps it pinned rather than freeing it.
                logger.exception(
                    "Provider Hub: could not stop the worker of a replaced %s",
                    self.provider_name,
                )
            finally:
                release()

    def terminate(self):
        self._terminate_holding()

    def _terminate_holding(self, release=None):
        """The one way a proxy's worker is ended.

        The proxy is retired, so nothing new starts on it, its worker is
        stopped, and the environment it runs from stays pinned until the worker
        and everything it started are gone: ``release`` (a hold the caller took
        when it detached the proxy) or one taken here. A survivor keeps the pin
        and is released later by a watcher, so a pool that drops the instance
        never frees an environment that is still in use.
        """
        if release is None:
            env_dir = _instance_environment(self)
            release = hold_environment(env_dir) if env_dir else (lambda: None)
        self.retire()
        try:
            self._shutdown_worker()
        except Exception:
            logger.exception(
                "Provider Hub: could not stop the worker of %s", self.provider_name
            )
        finally:
            # A call that was cut never reached its own release. Nothing of an ended instance keeps a service.
            if self._lease_owner is not None:
                leases.release_owner(self._lease_owner)
        release_when_gone(self.worker_client, release, self.provider_name)

    def outcome_recorded(self):
        """Called by the pool once the outcome of a call is recorded, so the
        next queued request rechecks admission against it."""
        worker = getattr(self._worker_call, "outcome_client", None)
        self._worker_call.outcome_client = None
        recorded = getattr(worker or self.worker_client, "outcome_recorded", None)
        if recorded is not None:
            recorded()

    def _source_media_permission(self):
        """The manifest schema through which this release can request local media."""
        manifest = getattr(self.__class__, "manifest", None)
        if manifest is None:
            return None
        if (
            manifest.schema_version == 1
            and self.provider_name == "embeddedsubtitles"
            and manifest.source_repo.casefold() == OFFICIAL_CATALOG_REPO.casefold()
        ):
            return 1
        if manifest.schema_version == 2 and "media_read" in (
            manifest.raw.get("permissions") or ()
        ):
            return 2
        return None

    def _source_media(self, context):
        """Resolve the live installation's permission before looking up the source file."""
        from .capabilities import live_row
        from .provider_roots import source_media_file

        permission = self._source_media_permission()
        if permission is None:
            return None
        manifest = self.__class__.manifest
        row = live_row(self.provider_name)
        active_manifest = row.get("manifest") if row else None
        if not isinstance(active_manifest, dict) or row.get("enabled") is False:
            return None
        if (
            str(active_manifest.get("bundle_sha256", "")).lower()
            != manifest.bundle_sha256
        ):
            return None
        if permission == 1 and (
            row.get("origin") != "catalog"
            or row.get("source_id") != OFFICIAL_CATALOG_SOURCE_ID
            or not can_shadow_built_in_provider(
                self.provider_name, row.get("trusted") is True
            )
        ):
            return None
        if permission == 2:
            permissions = active_manifest.get("permissions")
            if not isinstance(permissions, list) or "media_read" not in permissions:
                return None
        return source_media_file(context)

    def _gated_request(
        self, op, request, timeout, *, source_context=None, consume_source_reply=None
    ):
        # The worker cannot raise what the pool catches, so its refusals
        # are translated here. Imported late: some suites stub subliminal_patch.
        # Source authorization is resolved after the request gets its turn.
        options = {}
        if source_context is not None and self._source_media_permission() is not None:
            options["source_media"] = lambda: self._source_media(source_context)
            if consume_source_reply is not None:
                options["consume_source_reply"] = consume_source_reply
        from . import host_ops

        try:
            if self.admit is not None:
                options["admit"] = self.admit
            with host_ops.provider_no_subtitle_write():
                return self._worker().request(op, request, timeout=timeout, **options)
        except SourceMediaRefused as error:
            from subliminal_patch.core import ProviderItemExcludedError

            raise ProviderItemExcludedError(self.provider_name, str(error)) from error
        except RequestNotAdmitted as error:
            from subliminal_patch.core import ProviderExcludedWhileQueuedError

            raise ProviderExcludedWhileQueuedError(self.provider_name) from error
        except WorkerBusy as error:
            from subliminal_patch.core import ProviderBusyError

            raise ProviderBusyError(self.provider_name) from error

    @classmethod
    def check(cls, video):
        return isinstance(video, cls.video_types)

    def _worker(self):
        if worker := getattr(self._worker_call, "client", None):
            return worker
        # Check, create and publish in one step under the lock that guards the
        # stop and the retirement: two first calls share one client, and a proxy
        # that is stopping or retired never creates one (the caller moves to the
        # current instance), so the client a stop reaches is the only one there is.
        with _PROXY_LOCK:
            if self._stopping or (self._retired and not self.worker_client):
                from subliminal_patch.core import ProviderRetiredError

                raise ProviderRetiredError(self.provider_name)
            if self.worker_client:
                return self.worker_client
            return self._new_worker()

    def _new_worker(self):
        """Create a worker client under the proxy lock."""
        bundle_path = getattr(self.__class__, "bundle_path", None)
        python_path = getattr(self.__class__, "python_path", None) or sys.executable
        manifest_json = getattr(self.__class__, "manifest_json", None)
        if not (bundle_path and manifest_json):
            raise WorkerError("Provider Hub worker is not configured")
        runner = Path(__file__).with_name("worker_runner.py")
        from types import SimpleNamespace

        from .capabilities import host_call_handlers

        # Host calls require manifest declaration and check live active state per call.
        host_calls = host_call_handlers(
            SimpleNamespace(
                provider_id=self.provider_name,
                manifest=getattr(
                    getattr(self.__class__, "manifest", None), "raw", None
                ),
            )
        )
        self.worker_client = ProviderWorkerClient(
            worker_command(python_path, runner),
            cwd=bundle_path,
            env={
                "BAZARR_PROVIDER_HUB_BUNDLE": str(bundle_path),
                "BAZARR_PROVIDER_HUB_MANIFEST": manifest_json,
                "BAZARR_HOST_CALLS": json.dumps(sorted(host_calls)),
                **getattr(self.__class__, "worker_data_env", {}),
            },
            provider_id=self.provider_name,
            release=getattr(self.__class__, "release_key", None),
            before_start=self._verify_bundle_before_start,
            host_calls=host_calls,
        )
        if host_calls:
            _HOST_CALL_CLIENTS.setdefault(self.provider_name, weakref.WeakSet()).add(
                self.worker_client
            )
        return self.worker_client

    @contextlib.contextmanager
    def _borrow_worker(self):
        from subliminal_patch.core import ProviderBusyError, ProviderRetiredError

        from .resident import ProviderRuntime, provider_worker_pool
        from .runtime.pool import PoolCodes, PoolError, UnknownWorker, WorkerDefinition

        def runtime(*_):
            with _PROXY_LOCK:
                if self._stopping:
                    raise UnknownWorker(self.provider_name)
                return ProviderRuntime(self._new_worker())

        with _PROXY_LOCK:
            if self._stopping:
                raise ProviderRetiredError(self.provider_name)
            if self._worker_slot is None:
                pool = provider_worker_pool()
                key = f"{self.provider_name}#{id(self)}"
                pool.register(
                    WorkerDefinition(
                        key,
                        kind="subtitle_provider",
                        runtime=runtime,
                        cap_key=self.provider_name,
                        writes_data=bool(
                            getattr(self.__class__, "worker_data_env", {})
                        ),
                    )
                )
                self._worker_slot = pool, key
            pool, key = self._worker_slot
        try:
            with pool.borrow(key) as worker:
                self._worker_call.client = worker.client
                self._worker_call.outcome_client = worker.client
                try:
                    yield
                finally:
                    self._worker_call.client = None
        except UnknownWorker as error:
            raise ProviderRetiredError(self.provider_name) from error
        except PoolError as error:
            if error.code == PoolCodes.POOL_FULL:
                raise ProviderBusyError(self.provider_name) from error
            raise WorkerError(str(error)) from error

    def _verify_bundle_before_start(self) -> None:
        """Every process the proxy starts runs code that still matches its manifest.

        Runs before the first start and before each respawn. A bundle that no
        longer matches flags the installation for repair and starts nothing.
        """
        manifest = getattr(self.__class__, "manifest", None)
        bundle_path = getattr(self.__class__, "bundle_path", None)
        if manifest is None or not bundle_path:
            return
        try:
            if getattr(self.__class__, "uses_seed", False):
                from .seed import resolve_paths

                if (
                    resolve_paths(
                        provider_hub_dir(),
                        manifest.raw,
                        bundle_path,
                        self.python_path,
                        require_signed=self.signed_seed,
                    )
                    is None
                ):
                    raise ValueError("the catalog runtime seed no longer verifies")
            else:
                verify_bundle_tree(manifest, bundle_path)
        except Exception as error:
            try:
                from .env_registry import mark_needs_repair

                mark_needs_repair(self.provider_name)
            except Exception:
                logger.exception(
                    "Provider Hub: could not flag %s for repair", self.provider_name
                )
            raise WorkerError(
                f"the bundle of {self.provider_name} does not match its manifest: {error}"
            ) from error

    def _request_timeout(self):
        # The host deadline must never fire before the worker's own per-operation
        # timeout, or a long transcription is killed regardless of the user's
        # settings (issue: WhisperAI and 30 second worker timeout). Derive the
        # deadline from every timeout the plugin config declares. A margin is
        # added on top so a single-operation worker reaches its own timeout and
        # returns a clean error before the host read-wall kills the subprocess.
        # (A multi-phase worker, e.g. whisper's extract-then-transcribe, can
        # still exceed the host wall; each phase is bounded by the worker's own
        # per-phase timeout, so this is an accepted limitation, not a hard-kill
        # regression of the 30s bug.) The plugin-declared value is clamped to the
        # maximum BEFORE the margin is added so the margin survives at the cap,
        # then floored by the global default backstop.
        declared = []
        explicit = _coerce_timeout(self.timeout)
        if explicit is not None:
            declared.append(explicit)
        for key in ("worker_timeout", "timeout_seconds", "timeout"):
            value = _coerce_timeout(self.config.get(key))
            if value is not None:
                declared.append(value)
        for key, raw in self.config.items():
            if key.endswith("_timeout_seconds"):
                value = _coerce_timeout(raw)
                if value is not None:
                    declared.append(value)

        global_default = _global_worker_timeout()
        if not declared:
            return global_default
        base = min(max(declared), _MAX_WORKER_REQUEST_TIMEOUT)
        return max(base + _HOST_TIMEOUT_MARGIN_SECONDS, global_default)

    @classmethod
    def _official_catalog_ids_allowed(cls):
        """Check the running release and its catalog at the point of an alias match."""
        from . import catalog_feed
        from .capabilities import live_row
        from .service import _has_confirmed_official_ancestry, _official_active_commit

        try:
            state = load_state()
            row = live_row(
                cls.provider_name, installations=state.get("installations") or {}
            )
            # An installation can retain the trust flags of an update that never ran.
            if (
                row is None
                or row.get("state") != "active"
                or row.get("enabled") is False
                or row.get("trusted") is not True
                or row.get("origin") != "catalog"
                or row.get("source_id") != OFFICIAL_CATALOG_SOURCE_ID
                or row.get("active_version") != cls.manifest.version
            ):
                return False
            manifest = row.get("manifest")
            if (
                not isinstance(manifest, dict)
                or str(manifest.get("bundle_sha256", "")).lower() != cls.release_key
            ):
                return False
            commit = _official_active_commit(state, cls.provider_name, row)
            if commit is None or commit != cls.manifest.source_commit.lower():
                return False
            source = (state.get("catalog_sources") or {}).get(
                OFFICIAL_CATALOG_SOURCE_ID
            )
            return (
                isinstance(source, dict)
                and source.get("official") is True
                and source.get("enabled") is True
                and source.get("trusted") is True
                and _has_confirmed_official_ancestry(state, commit)
                and catalog_feed.supply_refusal(state, source) is None
            )
        except Exception as error:
            logger.warning(
                "Could not read Provider Hub ID provenance (%s)", type(error).__name__
            )
            return False

    def _allows_alt_title_fallback(self) -> bool:
        if self.provider_name in _SKIP_ALT_TITLE_FALLBACK_PROVIDERS:
            return False
        manifest = getattr(self.__class__, "manifest", None)
        raw_manifest = getattr(manifest, "raw", None)
        traits = traits_from_manifest(self.provider_name, raw_manifest)
        return not (
            traits.generated_subtitle
            or traits.provider_tier == "fallback"
            or traits.local_only
            or traits.host_workflow
            or traits.native_alternative_titles
        )

    def _wrap_candidate(self, item, video, video_ownership, video_payload):
        subtitle: Any = candidate_from_worker(self.provider_name, item)
        if self._registered_from_official_catalog:
            subtitle._official_catalog_ids_allowed = self._official_catalog_ids_allowed
        subtitle.source_context = getattr(video, "source_context", None)
        subtitle._host_video_ownership = (
            dict(video_ownership) if video_ownership is not None else None
        )
        # Request context belongs to this candidate, separate from provider
        # display metadata and opaque payloads used for scoring and download.
        subtitle._requested_archive_context = {
            "season": video_payload["season"],
            "episode": video_payload["episode"],
            "absolute_episode": video_payload["absolute_episode"],
        }
        return subtitle

    def _wrap_candidates(
        self,
        raw_candidates: list[Any],
        video,
        video_ownership,
        video_payload,
        *,
        normalize=None,
    ) -> list[Any]:
        wrapped: list[Any] = []
        first_error: WorkerProtocolError | None = None
        skipped = 0
        for item in raw_candidates:
            try:
                normalized = normalize(item) if normalize is not None else item
                wrapped.append(
                    self._wrap_candidate(
                        normalized, video, video_ownership, video_payload
                    )
                )
            except WorkerProtocolError as error:
                if first_error is None:
                    first_error = error
                skipped += 1
        if not wrapped and first_error is not None:
            raise first_error
        if skipped:
            logger.warning(
                "provider_hub: skipped %d malformed candidate(s) from %s (%s); kept %d valid",
                skipped,
                self.provider_name,
                str(first_error)[:200],
                len(wrapped),
            )
        return _deduplicate_subtitles(wrapped)

    def _run_with_credential_pool(self, base_config, *, is_download: bool, invoke):
        """Overlay pooled credentials onto *base_config* with 1-retry failover when configured.

        Zero-overhead fast path when the provider has no enabled credential pool rows.
        """
        from subliminal.exceptions import AuthenticationError, DownloadLimitExceeded
        from subliminal_patch.exceptions import APIThrottled, TooManyRequests

        from . import credential_pool

        if not credential_pool.has_configured_pool(self.provider_name):
            return invoke(base_config)

        attempted_ids: list[int] = []
        last_exc: Exception | None = None
        for _attempt in range(2):
            selected = credential_pool.select_credential(
                self.provider_name, exclude_entry_ids=attempted_ids
            )
            if selected is None:
                if last_exc is not None:
                    raise last_exc
                raise TooManyRequests(
                    f"All pooled credentials for {self.provider_name} are currently unavailable"
                )
            attempted_ids.append(selected.entry_id)
            merged_config = (
                dict(base_config) if isinstance(base_config, Mapping) else {}
            )
            if selected.non_secret_overrides:
                merged_config.update(selected.non_secret_overrides)
            if selected.secrets:
                merged_config.update(selected.secrets)
            merged_config["credential_slot_id"] = selected.slot_id
            try:
                outcome = invoke(merged_config)
            except (
                TooManyRequests,
                APIThrottled,
                DownloadLimitExceeded,
                AuthenticationError,
            ) as exc:
                if isinstance(exc, AuthenticationError):
                    error_kind, error_code = "auth_failed", "auth_required"
                elif isinstance(exc, DownloadLimitExceeded):
                    error_kind, error_code = "exhausted", "download_limit"
                else:
                    error_kind, error_code = "throttled", "rate_limited"
                credential_pool.record_call_failure(
                    self.provider_name,
                    selected.entry_id,
                    error_kind=error_kind,
                    retry_after=getattr(exc, "retry_after", None),
                    error_code=error_code,
                )
                last_exc = exc
                if len(
                    attempted_ids
                ) < 2 and credential_pool.has_healthy_pooled_credential(
                    self.provider_name, exclude_entry_ids=attempted_ids
                ):
                    recorded = getattr(self._worker(), "outcome_recorded", None)
                    if recorded is not None:
                        recorded()
                    continue
                raise
            credential_pool.record_call_success(
                selected.entry_id, is_download=is_download
            )
            return outcome
        assert last_exc is not None
        raise last_exc

    def _search_once(
        self, config, video_payload, lang_payloads, timeout, source_context
    ):
        status_generation = runtime_status.generation(self.provider_name)
        status_configuration_generation = runtime_status.configuration_generation(
            self.provider_name
        )
        request = {
            "provider": self.provider_name,
            "config": config,
            "video": video_payload,
            "languages": lang_payloads,
        }
        result = self._gated_request(
            "search",
            request,
            timeout,
            source_context=source_context,
        )
        return result, status_generation, status_configuration_generation

    def list_subtitles(self, video, languages):
        from . import host_ops
        from .capabilities import extract_video_ownership, host_video_ownership

        timeout = self._request_timeout()
        video_ownership = extract_video_ownership(video)
        if (
            video_ownership is not None
            and getattr(video, "source_context", None) is not None
        ):
            video_ownership["arr_instance_id"] = None
        video_payload = video_to_payload(video)
        lang_payloads = [language_to_payload(item) for item in languages]
        source_context = getattr(video, "source_context", None)
        raw_candidates: list[Any] = []
        with (
            self._operation() as call,
            host_video_ownership(video_ownership),
            host_ops.provider_no_subtitle_write(),
        ):
            effective_config = call.config(self.config)

            def _do_search(run_config):
                result, gen, cfg_gen = self._search_once(
                    run_config,
                    video_payload,
                    lang_payloads,
                    timeout,
                    source_context,
                )
                _consume_runtime_events(
                    self.provider_name,
                    result,
                    gen,
                    cfg_gen,
                )
                candidates = list(result.payload.get("candidates", []))
                if not candidates and self._allows_alt_title_fallback():
                    for fallback_title in _fallback_titles_for_payload(video_payload):
                        # Release the completed empty request's admission latch on the
                        # worker before issuing the next gated fallback search.
                        recorded = getattr(self._worker(), "outcome_recorded", None)
                        if recorded is not None:
                            recorded()
                        fb_payload = _payload_with_fallback_title(
                            video_payload, fallback_title
                        )
                        fb_result, fb_gen, fb_cfg_gen = self._search_once(
                            run_config,
                            fb_payload,
                            lang_payloads,
                            timeout,
                            source_context,
                        )
                        _consume_runtime_events(
                            self.provider_name,
                            fb_result,
                            fb_gen,
                            fb_cfg_gen,
                        )
                        fb_candidates = list(fb_result.payload.get("candidates", []))
                        if fb_candidates:
                            candidates = fb_candidates
                            break
                return candidates

            raw_candidates = self._run_with_credential_pool(
                effective_config, is_download=False, invoke=_do_search
            )
        return self._wrap_candidates(
            raw_candidates, video, video_ownership, video_payload
        )

    def download_subtitle(self, subtitle):
        from . import host_ops

        # The archive member selection inside the download talks to the same
        # worker, so the whole download is one admitted operation.
        with self._operation() as call, host_ops.provider_no_subtitle_write():
            return self._download_subtitle(subtitle, call)

    def _download_subtitle(self, subtitle, call=None):
        timeout = self._request_timeout()
        status_generation = runtime_status.generation(self.provider_name)
        status_configuration_generation = runtime_status.configuration_generation(
            self.provider_name
        )
        base_config = call.config(self.config) if call is not None else self.config

        from . import host_ops
        from .capabilities import host_video_ownership

        raw_ownership = getattr(subtitle, "_host_video_ownership", None)
        video_ownership = (
            dict(raw_ownership) if isinstance(raw_ownership, dict) else None
        )
        source_context = getattr(subtitle, "source_context", None)
        if video_ownership is not None:
            if source_context is not None:
                video_ownership["arr_instance_id"] = None
            elif getattr(subtitle, "arr_instance_id", None) is not None:
                video_ownership["arr_instance_id"] = subtitle.arr_instance_id

        def _do_download(run_config):
            request = {
                "provider": self.provider_name,
                "provider_payload": subtitle.provider_payload,
                "language": language_to_payload(subtitle.language),
                "config": run_config,
            }

            def build_selector_payload(members):
                context = getattr(subtitle, "_requested_archive_context", {})
                selector_payload = {
                    "provider": self.provider_name,
                    "provider_payload": subtitle.provider_payload,
                    "language": language_to_payload(subtitle.language),
                    "members": members,
                    "season": context.get("season", getattr(subtitle, "season", None)),
                    "episode": context.get(
                        "episode", getattr(subtitle, "episode", None)
                    ),
                    "config": request["config"],
                }
                if "absolute_episode" in context:
                    selector_payload["absolute_episode"] = context["absolute_episode"]
                elif hasattr(subtitle, "absolute_episode"):
                    selector_payload["absolute_episode"] = subtitle.absolute_episode
                return selector_payload

            def consume(result, select_member):
                _consume_runtime_events(
                    self.provider_name,
                    result,
                    status_generation,
                    status_configuration_generation,
                )
                worker_download_to_content(
                    subtitle,
                    result.payload,
                    select_member_cb=lambda members: (
                        select_member(
                            build_selector_payload(members), timeout=timeout
                        ).payload
                    ),
                )

            if (
                source_context is not None
                and self._source_media_permission() is not None
            ):
                self._gated_request(
                    "download",
                    request,
                    timeout,
                    source_context=source_context,
                    consume_source_reply=consume,
                )
            else:
                result = self._gated_request("download", request, timeout)
                consume(
                    result,
                    lambda payload, timeout: self._worker().select_archive_member(
                        payload, timeout=timeout
                    ),
                )
            return True

        with (
            host_video_ownership(video_ownership),
            host_ops.provider_no_subtitle_write(),
        ):
            return self._run_with_credential_pool(
                base_config, is_download=True, invoke=_do_download
            )


def _normalize_sdk_candidate(item):
    """Accept both legacy dict languages and SDK string language tags plus optional provider_payload."""
    if not isinstance(item, Mapping):
        return item
    normalized = dict(item)
    raw_lang = normalized.get("language")
    if isinstance(raw_lang, str) and raw_lang.strip():
        from subzero.language import Language

        code = raw_lang.strip()
        try:
            lang_obj = Language.fromietf(code)
        except Exception:
            try:
                lang_obj = Language(code)
            except Exception as exc:
                raise WorkerProtocolError(
                    f"unsupported candidate language: {code!r}"
                ) from exc
        normalized["language"] = language_to_payload(lang_obj)
    elif isinstance(raw_lang, Mapping):
        normalized["language"] = dict(raw_lang)
    lang_payload = normalized.get("language")
    if isinstance(lang_payload, dict):
        top_forced = normalized.get("forced")
        if type(top_forced) is bool and (
            "forced" not in lang_payload
            or isinstance(raw_lang, str)
            or (top_forced and lang_payload.get("forced") is False)
        ):
            lang_payload["forced"] = top_forced
        top_hi = normalized.get("hearing_impaired")
        if type(top_hi) is not bool:
            top_hi = normalized.get("hi")
            if type(top_hi) is bool and "hearing_impaired" not in normalized:
                normalized["hearing_impaired"] = top_hi
        if type(top_hi) is bool and (
            "hi" not in lang_payload
            or isinstance(raw_lang, str)
            or (top_hi and lang_payload.get("hi") is False)
        ):
            lang_payload["hi"] = top_hi
    if normalized.get("provider_payload") is None:
        normalized["provider_payload"] = {}
    return normalized


def _normalize_sdk_download_payload(result):
    if result is None:
        return {"empty": True}
    if isinstance(result, (bytes, bytearray)):
        raw_bytes = bytes(result)
        return {
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "empty": False,
        }
    if isinstance(result, str):
        raw_bytes = result.encode("utf-8")
        return {
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "encoding": "utf-8",
            "empty": False,
        }
    if isinstance(result, Mapping):
        payload = dict(result)
        if (
            "content" in payload
            and "content_b64" not in payload
            and "archive_b64" not in payload
        ):
            raw = payload.pop("content")
            if isinstance(raw, str):
                raw_bytes = raw.encode("utf-8")
                payload.setdefault("encoding", "utf-8")
            elif isinstance(raw, (bytes, bytearray)):
                raw_bytes = bytes(raw)
            else:
                return payload
            payload["content_b64"] = base64.b64encode(raw_bytes).decode("ascii")
            payload["content_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
            payload.setdefault("empty", False)
        return payload
    return result


class SdkHubProxyProvider(HubProxyProvider):
    """Subliminal proxy backed by ``plugin_host.call_plugin`` for schema-2 SDK providers."""

    @staticmethod
    def _extract_sdk_candidates(result) -> list[Any]:
        if isinstance(result, Mapping):
            return list(result.get("candidates", []))
        if isinstance(result, list):
            return list(result)
        return []

    def _call_sdk(self, op: str, params: dict, call=None):
        from subliminal.exceptions import AuthenticationError, ServiceUnavailable
        from subliminal_patch.core import (
            ProviderCallInterruptedError,
            ProviderExcludedWhileQueuedError,
        )
        from subliminal.exceptions import DownloadLimitExceeded
        from subliminal_patch.exceptions import TooManyRequests

        from . import credential_pool, host_ops, plugin_host

        if self.admit is not None and not self.admit():
            raise ProviderExcludedWhileQueuedError(self.provider_name)
        manifest = getattr(self.__class__, "manifest", None)
        raw_manifest = getattr(manifest, "raw", None)
        perms = (
            raw_manifest.get("permissions") if isinstance(raw_manifest, Mapping) else ()
        )
        allow_network = isinstance(perms, list) and "network" in perms

        ctx, sdk_cfg, sdk_secrets = plugin_host.optional_context_config(
            self.provider_name
        )
        base_cfg = {**dict(self.config), **dict(sdk_cfg)}
        if call is not None:
            base_cfg = call.config(base_cfg)
        base_secrets: dict[str, str] = {}
        legacy_secrets: dict[str, str] = {}
        for key in getattr(manifest, "secret_fields", ()) or ():
            val = base_cfg.pop(key, None)
            if isinstance(val, str) and val:
                legacy_secrets[key] = val
        if ctx is not None:
            filtered = plugin_host._secrets_for(ctx, base_cfg, sdk_secrets)
            if filtered:
                base_secrets.update(filtered)
        else:
            base_secrets.update(legacy_secrets)

        from .capabilities import cancel_event_for, current_search_context

        search_ctx = current_search_context()
        job_id = search_ctx.get("job_id") if isinstance(search_ctx, Mapping) else None
        cancel_event = (
            search_ctx.get("cancel_event") if isinstance(search_ctx, Mapping) else None
        )
        if cancel_event is None and job_id is not None:
            cancel_event = cancel_event_for(job_id=job_id)

        def _is_cancelled() -> bool:
            if cancel_event is not None and cancel_event.is_set():
                return True
            return bool(self._stopping)

        def _invoke_once(merged_cfg: dict[str, Any], call_secrets: dict[str, str]):
            with host_ops.provider_no_subtitle_write():
                return plugin_host.call_plugin(
                    self.provider_name,
                    op,
                    {**params, "config": merged_cfg},
                    secrets=call_secrets or None,
                    timeout=self._request_timeout(),
                    cancel_check=_is_cancelled,
                    heavy=False,
                    network=allow_network,
                    allow_video_path_from_params=False,
                    job_id=job_id,
                    spillover_io=True,
                )

        def _map_host_error(exc: plugin_host.PluginHostError):
            if exc.code == "cancelled":
                return ProviderCallInterruptedError(self.provider_name)
            if exc.code == "auth_required":
                return AuthenticationError(exc.message)
            if exc.code == "download_limit":
                return DownloadLimitExceeded(exc.message)
            if exc.code == "rate_limited":
                return TooManyRequests(exc.message)
            if exc.code in ("dependency_unavailable", "unavailable", "not_configured"):
                return ServiceUnavailable(exc.message)
            return WorkerError(exc.message)

        use_pool = credential_pool.has_configured_pool(self.provider_name)
        if not use_pool:
            try:
                return _invoke_once(base_cfg, base_secrets)
            except plugin_host.PluginHostError as exc:
                raise _map_host_error(exc) from exc

        tried_ids: set[int] = set()
        last_exc: Exception | None = None
        for attempt in range(2):
            cred = credential_pool.select_credential(
                self.provider_name, exclude_entry_ids=tried_ids
            )
            if cred is None:
                if last_exc is not None:
                    raise last_exc
                raise TooManyRequests(
                    f"All pooled credentials for {self.provider_name} are currently cooling down"
                )
            tried_ids.add(cred.entry_id)
            call_cfg = dict(base_cfg)
            if cred.non_secret_overrides:
                call_cfg.update(cred.non_secret_overrides)
            call_cfg["credential_slot_id"] = cred.slot_id
            call_secrets = {**base_secrets, **cred.secrets}
            try:
                response = _invoke_once(call_cfg, call_secrets)
            except plugin_host.PluginHostError as exc:
                mapped = _map_host_error(exc)
                if exc.code in ("rate_limited", "download_limit", "auth_required"):
                    error_kind = (
                        "exhausted"
                        if exc.code == "download_limit"
                        else (
                            "auth_failed"
                            if exc.code == "auth_required"
                            else "throttled"
                        )
                    )
                    has_peer = credential_pool.record_call_failure(
                        self.provider_name,
                        cred.entry_id,
                        error_kind=error_kind,
                        retry_after=getattr(exc, "retry_after", None),
                        error_code=exc.code,
                    )
                    last_exc = mapped
                    if has_peer and attempt == 0:
                        logger.info(
                            "Provider %s credential '%s' hit %s; failing over to next healthy entry",
                            self.provider_name,
                            cred.label,
                            exc.code,
                        )
                        continue
                raise mapped from exc
            quota_meta = (
                response.get("quota")
                if isinstance(response, Mapping)
                and isinstance(response.get("quota"), Mapping)
                else None
            )
            credential_pool.record_call_success(
                cred.entry_id,
                is_download=(op == "download"),
                quota_headers=quota_meta,
            )
            return response
        assert last_exc is not None
        raise last_exc

    def list_subtitles(self, video, languages):
        from . import host_ops
        from .capabilities import extract_video_ownership, host_video_ownership

        video_ownership = extract_video_ownership(video)
        if (
            video_ownership is not None
            and getattr(video, "source_context", None) is not None
        ):
            video_ownership["arr_instance_id"] = None
        video_payload = video_to_payload(video)
        lang_payloads = [language_to_payload(item) for item in languages]
        with (
            self._operation() as call,
            host_video_ownership(video_ownership),
            host_ops.provider_no_subtitle_write(),
        ):
            result = self._call_sdk(
                "search",
                {"video": video_payload, "languages": lang_payloads},
                call=call,
            )
            raw_candidates = self._extract_sdk_candidates(result)
            if not raw_candidates and self._allows_alt_title_fallback():
                for fallback_title in _fallback_titles_for_payload(video_payload):
                    fb_payload = _payload_with_fallback_title(
                        video_payload, fallback_title
                    )
                    fb_result = self._call_sdk(
                        "search",
                        {"video": fb_payload, "languages": lang_payloads},
                        call=call,
                    )
                    fb_candidates = self._extract_sdk_candidates(fb_result)
                    if fb_candidates:
                        raw_candidates = fb_candidates
                        break
        return self._wrap_candidates(
            raw_candidates,
            video,
            video_ownership,
            video_payload,
            normalize=_normalize_sdk_candidate,
        )

    def _download_subtitle(self, subtitle, call=None):
        from . import host_ops
        from .capabilities import host_video_ownership

        raw_ownership = getattr(subtitle, "_host_video_ownership", None)
        video_ownership = (
            dict(raw_ownership) if isinstance(raw_ownership, dict) else None
        )
        source_context = getattr(subtitle, "source_context", None)
        if video_ownership is not None:
            if source_context is not None:
                video_ownership["arr_instance_id"] = None
            elif getattr(subtitle, "arr_instance_id", None) is not None:
                video_ownership["arr_instance_id"] = subtitle.arr_instance_id
        subtitle_payload = {
            "id": subtitle.worker_id,
            "provider": subtitle.source_provider,
            "provider_payload": subtitle.provider_payload,
            "language": language_to_payload(subtitle.language),
        }
        with (
            host_video_ownership(video_ownership),
            host_ops.provider_no_subtitle_write(),
        ):
            result = self._call_sdk(
                "download", {"subtitle": subtitle_payload}, call=call
            )
        worker_download_to_content(subtitle, _normalize_sdk_download_payload(result))
        return True


def _languages_from_manifest(manifest):
    import logging
    from subzero.language import Language

    languages = set()
    for code in manifest.languages:
        try:
            languages.add(Language.fromietf(code))
        except Exception:
            try:
                languages.add(Language(code))
            except Exception:
                # A single code babelfish doesn't know (e.g. "cnr") must not drop the
                # whole provider during registration: skip it, keep the valid ones.
                logging.getLogger(__name__).warning(
                    "Provider Hub: skipping unsupported language %r in manifest for %s",
                    code,
                    getattr(manifest, "provider_id", "?"),
                )
    return languages


def _make_provider_class(manifest, worker_client=None, installation=None):
    from .kinds.subtitle_provider import is_sdk_subtitle_provider

    is_sdk = is_sdk_subtitle_provider(getattr(manifest, "raw", None))
    attrs = {
        "provider_name": manifest.provider_id,
        "languages": _languages_from_manifest(manifest),
        "video_types": tuple(
            item
            for media in manifest.supported_media
            for item in ((Movie,) if media == "movie" else (Episode,))
        ),
        "manifest": manifest,
        "manifest_json": json.dumps(manifest.raw),
        # The release this class serves, as its workers are keyed.
        "release_key": getattr(manifest, "bundle_sha256", None),
    }
    if worker_client is not None:
        attrs["worker_client"] = worker_client
    if installation is not None:
        attrs["_registered_from_official_catalog"] = (
            getattr(installation, "trusted", False) is True
            and getattr(installation, "origin", None) == "catalog"
            and getattr(installation, "source_id", None) == OFFICIAL_CATALOG_SOURCE_ID
        )
        from . import datadir

        root = provider_hub_dir()
        data_key = getattr(installation, "active_data_key", None)
        data = (
            datadir.release_path(root, manifest.provider_id, data_key)
            if data_key
            else datadir.legacy_path(root, manifest.provider_id, manifest.raw)
        )
        if data is not None:
            attrs["worker_data_env"] = {"BAZARR_PLUGIN_DATA_DIR": str(data)}

        if installation.active_path and getattr(installation, "python_path", None):
            from .seed import resolve_paths

            signed_seed = getattr(installation, "active_signed_seed", False)
            resolved = resolve_paths(
                root,
                manifest.raw,
                installation.active_path,
                installation.python_path,
                require_signed=signed_seed,
            )
            if resolved is None:
                raise ValueError(
                    "the installed bundle and interpreter are not a valid runtime pair"
                )
            bundle, interpreter = resolved
            attrs.update(
                bundle_path=str(bundle),
                python_path=str(interpreter),
                uses_seed=validated_bundle_path(root, bundle) is None,
                signed_seed=signed_seed,
                pooled_worker=signed_seed and worker_client is None,
            )
        elif installation.active_path:
            bundle = validated_bundle_path(root, installation.active_path)
            if bundle is None:
                raise ValueError(
                    f"the bundle {installation.active_path} is not one of the hub's bundles"
                )
            attrs["bundle_path"] = str(bundle)
        elif getattr(installation, "python_path", None):
            interpreter = validated_interpreter(root, installation.python_path)
            if interpreter is None:
                # Never run a plugin from an interpreter the hub did not build.
                raise ValueError(
                    f"the interpreter {installation.python_path} is not one of the hub's environments"
                )
            # The validated path is the one that is run, not the stored string.
            attrs["python_path"] = str(interpreter)
    if is_sdk:
        attrs["pooled_worker"] = False
    base_cls = SdkHubProxyProvider if is_sdk else HubProxyProvider
    return type(
        f"{manifest.provider_id.title().replace('_', '')}HubProvider",
        (base_cls,),
        attrs,
    )


# Providers an installation exists for but whose class could not be registered the
# last time they were tried: a manifest or interpreter or bundle that was refused.
# Startup must not read "not registered" as "gone" for these: their ids stay in
# the provider lists and their settings stay where they are, until a repair or
# an operator settles it.
_REGISTRATION_INCOMPLETE: set[str] = set()
_REGISTRATION_INCOMPLETE_LOCK = threading.Lock()


def registration_incomplete() -> frozenset[str]:
    with _REGISTRATION_INCOMPLETE_LOCK:
        return frozenset(_REGISTRATION_INCOMPLETE)


def _note_registration(provider_id: str, complete: bool) -> None:
    with _REGISTRATION_INCOMPLETE_LOCK:
        if complete:
            _REGISTRATION_INCOMPLETE.discard(provider_id)
        else:
            _REGISTRATION_INCOMPLETE.add(provider_id)


def settings_cleanup_plan(
    existing_providers,
    enabled_providers,
    disabled_providers,
    retired_provider_ids,
    has_section,
    incomplete=None,
):
    """What startup may drop from the settings, given what registered.

    Returns ``(enabled, disabled, stale_sections)``. A provider whose
    registration was refused (``incomplete``) keeps its id in both lists and its
    settings section: a refusal can be temporary, and the section holds its
    credentials. ``incomplete=None`` means the set could not be determined, which
    drops nothing at all.
    """
    if incomplete is None:
        return list(enabled_providers), list(disabled_providers), []
    keep = set(existing_providers) | set(incomplete)
    stale = sorted(
        provider_id
        for provider_id in retired_provider_ids
        if provider_id not in existing_providers
        and provider_id not in incomplete
        and has_section(provider_id)
    )
    return (
        [item for item in enabled_providers if item in keep],
        [item for item in disabled_providers if item in keep],
        stale,
    )


def register_active_provider_classes(installations=None) -> list[str]:
    from .seed import signed_provider_ids, startup_disabled

    registered = []
    # Always treat migrated built-in ids as built-in for the shadow gate, even once a
    # hub provider has registered one: otherwise, after the trusted migration registers
    # (adding the id to _REGISTERED_PROVIDER_HUB_IDS and dropping it from the dynamic
    # set), a later UNTRUSTED install of the same id would no longer count as shadowing
    # a built-in and could silently replace the migrated provider.
    #
    # Retired built-in ids are included for the mirror-image reason: their module is
    # gone, so the dynamic set no longer carries them and the gate would otherwise let
    # any plugin claim the freed id.
    built_in_provider_ids = (
        (set(provider_registry.names()) - _REGISTERED_PROVIDER_HUB_IDS)
        | MIGRATED_BUILT_IN_PROVIDER_IDS
        | RETIRED_BUILT_IN_PROVIDER_IDS
    )
    if installations is None:
        installations = active_installations()
        # A provider held back at boot is installed, only not started: it counts as a registration that was
        # refused, so startup keeps its entries in the provider lists and its saved settings.
        for held_back in blocked_installations():
            _note_registration(held_back.provider_id, False)

    for installation in installations:
        provider_id = installation.provider_id
        trusted = bool(getattr(installation, "trusted", False))
        shadows_builtin = provider_id in built_in_provider_ids
        if shadows_builtin and not can_shadow_built_in_provider(provider_id, trusted):
            logger.warning(
                "Skipping Provider Hub provider %s because it shadows a built-in provider",
                provider_id,
            )
            continue
        signed_seed = getattr(installation, "active_signed_seed", False)
        if signed_seed and (startup_disabled() or signed_provider_ids() is None):
            _suspend_signed_seed(provider_id)
            continue
        from .kinds.subtitle_provider import (
            is_sdk_subtitle_provider,
            validate_sdk_subtitle_provider_manifest,
        )

        try:
            owner_built_ins = validation_built_in_provider_ids(
                provider_id,
                built_in_provider_ids,
                trusted,
            )
            allow_local = getattr(installation, "origin", None) == "local"
            if is_sdk_subtitle_provider(installation.manifest):
                manifest = validate_sdk_subtitle_provider_manifest(
                    installation.manifest,
                    built_in_provider_ids=owner_built_ins,
                    allow_local_source=allow_local,
                )
            else:
                manifest = validate_manifest(
                    installation.manifest,
                    built_in_provider_ids=owner_built_ins,
                    allow_local_source=allow_local,
                )
        except ManifestValidationError:
            logger.exception(
                "Skipping invalid Provider Hub manifest for %s", provider_id
            )
            _note_registration(provider_id, False)
            continue

        try:
            provider_cls = _make_provider_class(manifest, installation=installation)
        except Exception:
            # Build the proxy class before touching the registry. If this fails for a
            # provider that shadows a built-in, the built-in must stay in place rather
            # than be left deleted (provider_registry.register overwrites in place, so
            # no explicit delete is needed on the success path).
            logger.exception(
                "Skipping Provider Hub provider %s because its proxy class could not be built",
                provider_id,
            )
            _note_registration(provider_id, False)
            if signed_seed:
                _suspend_signed_seed(provider_id)
            try:
                # A path the hub did not build is something to repair, not to run.
                from .env_registry import mark_needs_repair

                mark_needs_repair(provider_id)
            except Exception:
                logger.exception(
                    "Provider Hub: could not flag %s for repair", provider_id
                )
            continue
        with _REGISTRY_GUARD:
            replaced = provider_registry[manifest.provider_id]
            if replaced is not None and not issubclass(replaced, HubProxyProvider):
                # A built-in provider this plugin takes the id of: kept, so detaching the plugin restores it.
                _SHADOWED_BUILT_INS[manifest.provider_id] = replaced
            preserve_backoff = signed_seed and (
                replaced is None
                or not issubclass(replaced, HubProxyProvider)
                or replaced.signed_seed
            )
            provider_registry.register(
                manifest.provider_id, provider_cls, preserve_backoff=preserve_backoff
            )
            _REGISTERED_PROVIDER_HUB_IDS.add(manifest.provider_id)
            _WITHDRAWN_PROVIDER_IDS.discard(manifest.provider_id)
        _note_registration(provider_id, True)
        if replaced is not None and not issubclass(replaced, HubProxyProvider):
            from subliminal_patch.core import live_provider_pools

            _retire_built_in_instances(provider_id, live_provider_pools)
        registered.append(manifest.provider_id)

    return registered


def register_provider_class(provider_id: str) -> bool:
    """Register (or replace) the active HubProxyProvider class for a single provider id."""
    matches = [
        item for item in active_installations() if item.provider_id == provider_id
    ]
    if not matches:
        return False
    registered = register_active_provider_classes(installations=matches[:1])
    return provider_id in registered


def _suspend_signed_seed(provider_id: str) -> None:
    _note_registration(provider_id, False)
    current = provider_registry[provider_id]
    if not getattr(current, "signed_seed", False):
        return
    if unregister_provider_class(provider_id, preserve_backoff=True).removed:
        retire_provider_instances(provider_id, grace=0)
        release_provider_id(provider_id, preserve_backoff=True)


@dataclass(frozen=True)
class Unregistered:
    """What taking a plugin's class out of the provider registry did."""

    # A plugin class was in the registry and is gone.
    removed: bool = False
    # A built-in provider the plugin had replaced is registered again.
    restored_built_in: bool = False


def unregister_provider_class(
    provider_id: str, *, preserve_backoff: bool = False
) -> Unregistered:
    """Take a plugin's class out of the provider registry. Searches that start afterwards do not see it.

    A plugin that took over a built-in provider's id gives it back: the class it replaced was saved when it
    registered, and goes back in the same step, under the lock registration takes, so there is no moment at
    which the id names neither. A registry that holds no plugin class under the id (a built-in, or nothing) is
    left as it is. A search that already holds the class it looked up goes on with it: the pools drop their
    instances separately (``retire_provider_instances``).
    """
    with _REGISTRY_GUARD, provider_registry.lock:
        current = provider_registry[provider_id]
        built_in = _SHADOWED_BUILT_INS.pop(provider_id, None)
        if current is None or not issubclass(current, HubProxyProvider):
            return Unregistered()

        _REGISTERED_PROVIDER_HUB_IDS.discard(provider_id)
        if built_in is not None:
            provider_registry.register(
                provider_id, built_in, preserve_backoff=preserve_backoff
            )
        else:
            provider_registry.unregister(
                provider_id, expected=current, preserve_backoff=preserve_backoff
            )
            _WITHDRAWN_PROVIDER_IDS.add(provider_id)
        return Unregistered(removed=True, restored_built_in=built_in is not None)


def is_withdrawn(provider_id: str) -> bool:
    """Whether a plugin was detached from this provider id while Bazarr+ ran, and nothing serves it now."""
    with _REGISTRY_GUARD:
        return (
            provider_id in _WITHDRAWN_PROVIDER_IDS
            and provider_registry[provider_id] is None
        )


def release_provider_id(provider_id: str, *, preserve_backoff: bool = False) -> int:
    """A plugin's class left the registry, and the id may name a built-in again: hand the id over clean.

    Every pool that is alive gets the settings the built-in is given in place of what it held under the id (read
    now, after the plugin's configuration stopped being handed out), so a call that reaches the id before the next
    settings read builds the built-in from its own settings. A throttle or discard the plugin earned is dropped:
    the built-in starts with a clean record. A catalog-default suspension keeps the old backoff because the
    provider id still represents the same upstream. Returns how many pools held something under the id.
    """
    own: dict = {}
    try:
        from app.get_providers import forget_provider_throttle, get_providers_auth

        own = dict(get_providers_auth().get(provider_id) or {})
        if not preserve_backoff:
            forget_provider_throttle(provider_id)
    except Exception:
        logger.exception(
            "Provider Hub: could not read the settings of %s for the pools", provider_id
        )
    if not preserve_backoff:
        try:
            from subliminal_patch.provider_health import get_tracker

            get_tracker().forget(provider_id)
        except Exception:
            logger.exception(
                "Provider Hub: could not clear the health record of %s", provider_id
            )
    try:
        from subliminal_patch.core import live_provider_pools
    except ImportError:
        return 0
    forgot = 0
    for pool in live_provider_pools():
        try:
            if provider_id in pool.provider_configs:
                forgot += 1
            if preserve_backoff:
                pool.forget_provider_config(provider_id, own, preserve_discard=True)
            else:
                pool.forget_provider_config(provider_id, own)
        except Exception:
            logger.exception(
                "Provider Hub: could not clear what a pool holds for %s", provider_id
            )
    _retire_built_in_instances(provider_id, live_provider_pools)
    return forgot


def _retire_built_in_instances(provider_id: str, live_provider_pools) -> None:
    """Drop every instance of a built-in that a pool made for ``provider_id`` before the pools were released.

    The registry gives the built-in back one step before the pools are told, and a pool that builds in between holds
    an instance made from the plugin's configuration. While the plugin held the id no built-in instance could exist, so
    whatever is there now was made in that window. In-progress builds are made to start over (the provider generation
    moves), and the next call builds the built-in from its own settings.
    """
    from subliminal_patch.core import bump_provider_generation

    bump_provider_generation(provider_id)
    for pool in live_provider_pools():
        try:
            pool.retire_built_in(provider_id)
        except Exception:
            logger.exception(
                "Provider Hub: could not retire a built-in %s of a pool", provider_id
            )


def is_plugin_class(provider_id: str) -> bool:
    """Whether the provider registry holds no class under the id, or holds a plugin's. A plugin's configuration is
    handed only to a plugin's class: when a built-in holds the id (the plugin was detached, or its registration was
    refused) it is built from its own settings."""
    current = provider_registry[provider_id]
    return (
        current is None
        or issubclass(current, HubProxyProvider)
        or bool(getattr(current, "hub_proxy", False))
    )


def revoke_host_calls_of(provider_id: str) -> int:
    """Take the host capabilities back from every running worker of one plugin, for the calls that follow.

    A worker that is finishing what it was given keeps what it has already sent, but cannot ask the host for
    anything more (a captcha solved with the user's key). Returns how many workers were told."""
    with _PROXY_LOCK:
        clients = list(_HOST_CALL_CLIENTS.get(provider_id, ()))
    for client in clients:
        client.revoke_host_calls()
    return len(clients)


def _instance_environment(instance) -> str | None:
    client = getattr(instance, "worker_client", None)
    command = getattr(client, "command", None)
    python_path = (
        command[0] if command else getattr(type(instance), "python_path", None)
    )
    return env_dir_of(python_path) if python_path else None


def _wait_for_operations(instance, grace: float | None = None) -> bool:
    """Block until every call admitted before the retirement has ended.

    Without ``grace`` there is no point at which it gives up: a call that outlives its expected time is logged
    once and still waited for, because stopping the worker under it, or releasing the environment it runs from,
    would cut a call that is still legitimately working (a download is a search-queue wait, a download and an
    archive selection in one operation). With ``grace`` (a release that must stop, a revoked one) it waits at
    most that many seconds and answers False when calls are still running. True when none is.
    """
    if grace is not None:
        deadline = time.monotonic() + max(0.0, grace)
        with _PROXY_OPERATIONS_ENDED:
            while getattr(instance, "_active_operations", 0) > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                _PROXY_OPERATIONS_ENDED.wait(left)
        return True
    try:
        limit = float(instance._request_timeout()) + _HOST_TIMEOUT_MARGIN_SECONDS
    except Exception:
        limit = _MAX_WORKER_REQUEST_TIMEOUT + _HOST_TIMEOUT_MARGIN_SECONDS
    deadline = time.monotonic() + limit
    warned = False
    with _PROXY_OPERATIONS_ENDED:
        while getattr(instance, "_active_operations", 0) > 0:
            left = deadline - time.monotonic()
            if left <= 0 and not warned:
                warned = True
                logger.warning(
                    "Provider Hub: a replaced %s still has a call running after %.0fs; "
                    "its worker and environment are kept until it ends",
                    getattr(instance, "provider_name", "?"),
                    limit,
                )
            _PROXY_OPERATIONS_ENDED.wait(None if warned else max(left, 0.0))
    return True


def _drain_instance(instance, release, grace: float | None = None) -> None:
    """Let the instance finish what it was admitted for, then end its worker through the one termination path.

    A call admitted before the retirement may still be on its way to the worker,
    or between the two requests of a download. Stopping first would fail it as
    busy or cut it between them, so the stop waits for those calls. ``release``
    is the hold taken at detach time; it is given up only once the worker and
    its process group are confirmed gone. With ``grace`` the wait is bounded: calls still
    running when it ends are cut by killing the worker, and fail as a worker that went away.
    """
    finished = True
    try:
        finished = _wait_for_operations(instance, grace)
    except Exception:
        logger.exception(
            "Provider Hub: could not wait for the calls of a replaced %s",
            getattr(instance, "provider_name", "?"),
        )
    if not finished:
        client = getattr(instance, "worker_client", None)
        cancel = getattr(client, "cancel", None)
        logger.warning(
            "Provider Hub: cutting the calls %s still had running after %.0fs",
            getattr(instance, "provider_name", "?"),
            grace,
        )
        if callable(cancel):
            try:
                cancel()
            except Exception:
                logger.exception(
                    "Provider Hub: could not cut the calls of %s",
                    getattr(instance, "provider_name", "?"),
                )
    instance._terminate_holding(release)


class RetirementIncomplete(RuntimeError):
    """A cached instance could not be retired, so its environment may still be in use."""


def _cached_release_key(cached) -> str | None:
    cls = type(cached)
    key = getattr(cached, "release_key", None) or getattr(cls, "release_key", None)
    if key:
        return key
    manifest = getattr(cached, "manifest", None) or getattr(cls, "manifest", None)
    if isinstance(manifest, dict):
        return manifest.get("bundle_sha256")
    return getattr(manifest, "bundle_sha256", None)


def retire_provider_instances(
    provider_id: str,
    grace: float | None = None,
    release_key: str | None = None,
) -> list[threading.Thread]:
    """Replace the instances every pool has cached for ``provider_id``.

    Used after the environment a provider runs from changed, and when a plugin is detached. Each pool drops its
    cached instance at once, so the next request builds one from the registered
    class (or finds none, for a plugin that left the registry) and runs in the new environment. When ``release_key``
    is set, only cached proxy instances carrying that release key are detached so a freshly registered replacement
    staying in the pool is untouched. The dropped instance is drained in the background: it finishes the request it
    is serving, then its worker stops. With ``grace`` the calls it still has after that many seconds are cut. Its
    environment is held against cleanup until that worker has exited. Returns the drain threads.
    """
    try:
        from subliminal_patch.core import bump_provider_generation, live_provider_pools
    except ImportError:
        # Without the pool module there are no pools and nothing cached.
        return []
    # First, so a pool that is building an instance of the old class right
    # now sees the change before it stores it, and builds again.
    bump_provider_generation(provider_id)
    failures: list[Exception] = []
    drains: list[threading.Thread] = []
    predicate = (
        (
            lambda cached: (
                isinstance(cached, HubProxyProvider)
                and _cached_release_key(cached) == release_key
            )
        )
        if release_key is not None
        else (lambda cached: isinstance(cached, HubProxyProvider))
    )
    for pool in live_provider_pools():
        try:
            # The look at the cache and the detach are one step under the pool's
            # store lock: a constructor that is storing an instance right now is
            # either finished (and found here) or sees the new generation.
            instance = pool.detach_provider(provider_id, predicate)
            if instance is None:
                continue
            env_dir = _instance_environment(instance)
            release = hold_environment(env_dir) if env_dir else (lambda: None)
            drain = threading.Thread(
                target=_drain_instance,
                args=(instance, release, grace),
                name=f"hub-drain-{provider_id}",
                daemon=True,
            )
            drain.start()
            drains.append(drain)
        except Exception as error:
            logger.exception(
                "Provider Hub: could not retire the cached %s of a pool", provider_id
            )
            failures.append(error)
    if failures:
        raise RetirementIncomplete(
            f"{len(failures)} cached instance(s) of {provider_id} could not be retired"
        ) from failures[0]
    return drains
