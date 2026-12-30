# coding=utf-8
from __future__ import annotations

import contextlib
import contextvars
import copy
import inspect
import io
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile

import requests

from collections import Counter
from concurrent.futures import Future
import threading
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlparse

from subliminal_patch.extensions import provider_registry

from secret_store.registry import SECRET_DESCRIPTOR_KEY as SECRET_DESCRIPTORS_KEY
from secret_store.scrub import mask_credential_refusal, scrub_job_secrets, scrub_text

from .manifest import ManifestValidationError, manifest_provider_id, validate_manifest
from .kinds import (
    ATTACH_LIVE,
    ATTACH_ON_RESTART,
    DETACH_LIVE,
    SERVICE,
    SUBTITLE_PROVIDER,
    TRANSLATOR,
    UnknownKindError,
    catalog_kind_of,
    get_kind,
    kind_for_api,
    kind_of,
    known_kinds,
)
from .kinds import subtitle_provider as provider_kind
from . import (
    catalog_feed,
    closure,
    consent,
    datadir,
    detach,
    dev_source,
    floor,
    release_settings,
    releases,
    revocation,
    secret_paths,
    seed,
)
from .bundle import BundleValidationError, bundle_sha256, verify_bundle_tree
from .compatibility import (
    CATALOG_LIST_PLUGINS,
    CATALOG_LIST_PROVIDERS,
    HostFacts,
    current_host,
    entry_compatibility,
    refusal_text,
    select_entry,
)
from .migration import (
    MIGRATED_BUILT_IN_PROVIDER_IDS,
    OFFICIAL_CATALOG_PLUGIN_IDS,
    OFFICIAL_CATALOG_PROVIDER_IDS,
    RESERVED_BUILT_IN_PLUGIN_IDS,
    RETIRED_BUILT_IN_PROVIDER_IDS,
    migrate_autotranslate_settings,
    validation_built_in_provider_ids,
)
from .plugin_manifest import parse_plugin_manifest
from .versions import version_key
from .state import (
    CATALOG_SCOPE_PROVIDERS,
    CATALOG_SCOPES,
    OFFICIAL_CATALOG_IS_FORK,  # noqa: F401 - patched in tests
    OFFICIAL_CATALOG_REPO,
    OFFICIAL_CATALOG_SOURCE_ID,
    OFFICIAL_CATALOG_SOURCE_IDS,
    OFFICIAL_PLUGIN_CATALOG_REPO,
    OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
    ORIGIN_BUNDLED,
    TRANSLATOR_MIGRATION_SUPPRESSED,
    catalog_source_for_entry,
    is_official_catalog_source,
    load_state,
    load_state_strict,
    mutate_state,
    official_catalog_is_fork_for,
    official_catalog_repo_for,
    official_catalog_source_id_for_kind,
    provider_hub_dir,
    running_installations,
    spoofs_official_catalog_source,
    upstream_official_catalog_name,
)
from . import env_registry, transport
from .bundled_wheels import declared_wheels
from .venv import (
    _ENV_LOCK,
    _pin,
    PluginEnvironment,
    environment_fingerprint,
    hold_environment,
    is_pinned,
    path_key,
    pin_scope,
    python_executable,
    release_pins,
    validated_bundle_path,
    validated_interpreter,
)
from .worker import (
    ProviderWorkerClient,
    WorkerBusy,
    WorkerError,
    release_when_gone,
    worker_command,
)


class CatalogSourceError(ValueError):
    """Raised when a Provider Hub catalog source is not allowed."""


class ProviderHubInstallError(RuntimeError):
    """Raised when a Provider Hub install could not be staged."""


class CatalogRegistrationChanged(ProviderHubInstallError):
    """An install or update was selected from a catalog that has since been replaced."""


class ProviderHubConsentError(ProviderHubInstallError):
    """An install or update asked for consent that was not given, or given for a set that has changed."""

    def __init__(self, message: str, *, changed: bool = False):
        super().__init__(message)
        self.changed = changed


class ProviderHubStopped(Exception):
    """Stop was pressed, and the action ended at a step boundary with nothing recorded."""


class ProviderHubSettingsError(RuntimeError):
    """Raised when Bazarr's enabled_providers could not be saved for a Provider Hub action."""


ENABLED_PROVIDERS_NOT_SAVED = (
    "the enabled providers list could not be saved to the configuration file"
)


SECRET_PLACEHOLDER = "********"
PROBE_TIMEOUT = 10.0
_PROBE_COPIES_LOCK = threading.Lock()
_PROBE_COPIES: set[str] = set()
_CONNECTION_PROBES: set[str] = set()
_PLUGIN_BUSY = "The plugin is busy. Try again."
_JOB_LOG_LIMIT = 200
# A job that has not reported for this long is taken as dead. An install or a repair has time limits far below it.
JOB_TIME_LIMIT_SECONDS = 2 * 60 * 60
# Which run of Bazarr+ wrote a job row, so a row left open by a process that is gone can be told from a live one.
_PROCESS_SESSION = uuid.uuid4().hex
_DEFER_LIVE_ACTIVATION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_DEFER_LIVE_ACTIVATION", default=False
)
JOB_STOPPED_MESSAGE = "Bazarr+ stopped before this finished."
JOB_TIMED_OUT_MESSAGE = "This did not finish in time and was given up on."
PLUGIN_MANIFEST_UNREADABLE_REASON = (
    "This plugin manifest could not be read, so it was not stored."
)
PLUGIN_KIND_CONFLICT_REASON = "Another plugin in this catalog claims this id with a different kind, so this claim was not stored."
PLUGIN_VERSION_REPEATED_REASON = "This version is listed more than once in this catalog, so none of its copies was stored."
PLUGIN_KIND_UNKNOWN_REASON = (
    "The kind of this plugin is not defined by Bazarr+, so it was not stored."
)
PLUGIN_KIND_REFUSED_REASON = (
    "The kind of this plugin refused its manifest, so it was not stored."
)
PLUGIN_KIND_MISMATCH_REASON = "The kind this plugin declares does not match the kind its kind_api belongs to, so it was not stored."
PLUGIN_IN_PROVIDERS_LIST_REASON = "A schema 2 manifest belongs in the plugins list, so it was not stored from the providers list."


def utcnow_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _persist_job(job: dict[str, Any], state: dict[str, Any] | None = None) -> None:
    # One row's message, error and details come from whatever raised, which
    # for a plugin failure is the plugin's own words. The row is read by the
    # API and, after a restart, by the boot that loads it, so it is scrubbed
    # once here: no writer of a row has to remember to. Every field takes an
    # exact credential value except the structural ones (the action, the ids,
    # the versions, the state and the timings): a password that happens to read
    # "install" must not rewrite those. The credential shapes are masked
    # everywhere.
    stored = copy.deepcopy(job)
    scrub_job_secrets(stored)

    def persist(state: dict[str, Any]) -> None:
        jobs = state.setdefault("jobs", [])
        if not isinstance(jobs, list):
            jobs = []
            state["jobs"] = jobs
        job_id = job.get("id")
        replaced = False
        for index, existing in enumerate(jobs):
            if isinstance(existing, dict) and existing.get("id") == job_id:
                jobs[index] = dict(stored)
                replaced = True
                break
        if not replaced:
            jobs.append(dict(stored))
        if len(jobs) > _JOB_LOG_LIMIT:
            del jobs[: len(jobs) - _JOB_LOG_LIMIT]

    if state is None:
        mutate_state(persist)
    else:
        persist(state)


class _JobHandle:
    """Mutable wrapper for the dict callers receive inside ``record_job``."""

    def __init__(self, data: dict[str, Any]):
        self.data = data
        self.started_perf = time.perf_counter()

    def update(self, **fields: Any) -> None:
        """Merge ``fields`` into the job payload and persist immediately.

        ``details`` is shallow-merged so callers can extend the metadata bag
        across multiple stages without clobbering earlier keys.
        """
        details = fields.pop("details", None)
        if details is not None:
            current = self.data.get("details") or {}
            if not isinstance(current, dict):
                current = {}
            current.update(details)
            self.data["details"] = current
        for key, value in fields.items():
            self.data[key] = value
        self.data["updated_at"] = utcnow_iso()
        _persist_job(self.data)


@contextlib.contextmanager
def record_job(
    action: str,
    *,
    target_kind: str = "system",
    target_id: str | None = None,
    target_name: str | None = None,
    source_id: str | None = None,
    source_name: str | None = None,
    from_version: str | None = None,
    to_version: str | None = None,
    message: str | None = None,
    details: dict[str, Any] | None = None,
):
    """Record the full lifecycle of a Provider Hub action.

    Writes one job row that transitions pending -> running -> completed/failed,
    capturing duration and any exception trace. The yielded handle exposes
    ``data`` (the live job dict) and ``update(**fields)`` so callers can fill
    in fields they only learn mid-flight (e.g. resolved ``to_version``).
    """
    job_id = str(uuid.uuid4())
    now = utcnow_iso()
    job = {
        "id": job_id,
        "action": action,
        "state": "pending",
        "target_kind": target_kind,
        "target_id": target_id,
        "target_name": target_name,
        "source_id": source_id,
        "source_name": source_name,
        "from_version": from_version,
        "to_version": to_version,
        "message": message,
        "error": None,
        "details": dict(details) if isinstance(details, dict) else {},
        "duration_ms": None,
        "created_at": now,
        "started_at": None,
        "completed_at": None,
        "updated_at": now,
        "session": _PROCESS_SESSION,
    }
    _persist_job(job)
    handle = _JobHandle(job)
    job["state"] = "running"
    job["started_at"] = utcnow_iso()
    job["updated_at"] = job["started_at"]
    _persist_job(job)
    try:
        yield handle
    except BaseException as error:
        job["state"] = "failed"
        job["error"] = str(error) or error.__class__.__name__
        job["completed_at"] = utcnow_iso()
        job["updated_at"] = job["completed_at"]
        job["duration_ms"] = int((time.perf_counter() - handle.started_perf) * 1000)
        _persist_job(job)
        raise
    else:
        if job["completed_at"] is not None:
            return
        if job.get("state") != "failed":
            job["state"] = "completed"
        job["completed_at"] = utcnow_iso()
        job["updated_at"] = job["completed_at"]
        job["duration_ms"] = int((time.perf_counter() - handle.started_perf) * 1000)
        _persist_job(job)


_DEV_REF_RE = re.compile(r"^[A-Za-z0-9._\-/]{1,200}$")


def _validate_dev_ref(dev_ref):
    if dev_ref is None:
        return None
    if not isinstance(dev_ref, str):
        raise CatalogSourceError("dev_ref must be a string or null")
    trimmed = dev_ref.strip()
    if not trimmed:
        return None
    if not _DEV_REF_RE.match(trimmed):
        raise CatalogSourceError("dev_ref contains characters not allowed in a git ref")
    return trimmed


def _validate_github_catalog_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise CatalogSourceError(
            "Provider Hub V1 only supports GitHub.com HTTPS catalog sources"
        )
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 5 or parts[2] not in ("blob", "raw"):
        raise CatalogSourceError("Catalog source must be a GitHub file URL")
    return url


def _parse_github_file_url(url: str) -> tuple[str, str, str, str]:
    parsed = urlparse(_validate_github_catalog_url(url))
    parts = [part for part in parsed.path.split("/") if part]
    owner, repo, _kind, ref, *path_parts = parts
    if not path_parts:
        raise CatalogSourceError("Catalog source must include a file path")
    return owner, repo, ref, "/".join(path_parts)


# The git smart-HTTP ref advertisement the catalog refresh resolves refs
# against: protocol v0, one GET, answered unauthenticated and outside the
# GitHub REST quota. The bounds are constants, not settings.
_GIT_ADVERTISEMENT_TIMEOUT = 20
_GIT_ADVERTISEMENT_MAX_BYTES = 10 * 1024 * 1024
_GIT_ADVERTISEMENT_CHUNK_BYTES = 64 * 1024
_PKT_LINE_MAX_PAYLOAD = 65516
_GIT_ADVERTISEMENT_CONTENT_TYPE = "application/x-git-upload-pack-advertisement"
_PKT_LINE_PREFIX_RE = re.compile(b"^[0-9a-f]{4}$")


_STREAMED_ERROR_BODY_LIMIT = 8193


def _retain_streamed_error_body(response) -> None:
    """Keep a bounded, decoded slice of a streamed error body, then close.

    The refresh's error mapper reads the body to tell a secondary rate limit
    from a plain access denial, but a streamed response that is closed unread
    has none, and the raw stream is content-encoded, so its undecoded bytes
    are not the body yet. Retain up to one byte over the mapper's 8,192-byte
    size boundary through iter_content, which decodes, so both the size
    distinction and the message survive the close. A chunked transfer yields
    one HTTP chunk at a time, so the decoded chunks are accumulated until the
    limit or end of stream, whichever comes first."""
    try:
        read = getattr(response, "iter_content", None)
        if callable(read):
            retained = bytearray()
            for chunk in read(_STREAMED_ERROR_BODY_LIMIT):
                retained += chunk
                if len(retained) >= _STREAMED_ERROR_BODY_LIMIT:
                    break
            response._content = bytes(retained[:_STREAMED_ERROR_BODY_LIMIT])
        else:
            response._content = b""
    except Exception:
        response._content = b""
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _fetch_git_ref_advertisement(owner: str, repo: str) -> bytes:
    """The v0 ref advertisement body of ``owner/repo``, fail-closed and
    size-capped while it is read, so an oversized body stops the download."""
    response = requests.get(
        f"https://github.com/{owner}/{repo}/info/refs?service=git-upload-pack",
        timeout=_GIT_ADVERTISEMENT_TIMEOUT,
        stream=True,
    )
    try:
        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError:
            _retain_streamed_error_body(response)
            raise
        headers = getattr(response, "headers", None) or {}
        media_type = (
            str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
        )
        if media_type != _GIT_ADVERTISEMENT_CONTENT_TYPE:
            raise CatalogSourceError("GitHub did not return a git ref advertisement")
        content_length = str(headers.get("Content-Length", "")).strip()
        if (
            content_length.isdigit()
            and int(content_length) > _GIT_ADVERTISEMENT_MAX_BYTES
        ):
            raise CatalogSourceError("GitHub's ref advertisement is too large to read")
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=_GIT_ADVERTISEMENT_CHUNK_BYTES):
            total += len(chunk)
            if total > _GIT_ADVERTISEMENT_MAX_BYTES:
                raise CatalogSourceError(
                    "GitHub's ref advertisement is too large to read"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _parse_git_ref_advertisement(body: bytes, peel_tags: bool = True) -> dict[str, str]:
    """The branch and tag refs a v0 ref advertisement lists, by full name.

    A pkt-line stream in this exact shape: the service banner line, a flush,
    zero or more ``<sha> <ref>`` lines (the first carrying the capability
    list after a NUL), and one closing flush with nothing after it. Each
    line's 4-hex length prefix is four literal hex digits. An annotated tag
    line is followed by the line of its peeled commit. Only ``refs/heads/``
    and ``refs/tags/`` are read; every other namespace a real repository
    advertises, such as ``refs/pull/``, is skipped. The one line an empty
    repository advertises, the all-zero sha with the capabilities peel, is
    skipped, so the resolver reports the missing branch. Anything else fails
    closed.

    An annotated tag maps to its peeled commit, which is what resolving a ref
    needs. With ``peel_tags=False`` it maps to the tag object's own sha, so a
    tag recreated on the same commit still reads as a change.
    """
    if len(body) > _GIT_ADVERTISEMENT_MAX_BYTES:
        raise CatalogSourceError("GitHub's ref advertisement is too large to read")
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    empty_repository = False
    # banner: before the service line; banner_flush: between the service line
    # and its flush; refs: ref lines; terminated: after the closing flush.
    stage = "banner"
    previous_name: str | None = None
    offset = 0
    while offset < len(body):
        if len(body) - offset < 4:
            raise CatalogSourceError("GitHub sent a truncated ref advertisement")
        prefix = body[offset : offset + 4]
        if not _PKT_LINE_PREFIX_RE.match(prefix):
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        length = int(prefix, 16)
        offset += 4
        if length == 0:  # A flush packet.
            if stage == "banner" or stage == "terminated":
                raise CatalogSourceError("GitHub sent a malformed ref advertisement")
            stage = "refs" if stage == "banner_flush" else "terminated"
            continue
        if stage == "terminated":
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        if length < 4 or length - 4 > _PKT_LINE_MAX_PAYLOAD:
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        if offset + length - 4 > len(body):
            raise CatalogSourceError("GitHub sent a truncated ref advertisement")
        line = body[offset : offset + length - 4].rstrip(b"\n")
        offset += length - 4
        if empty_repository:
            # The empty-repository marker must be the only ref line.
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        if line.startswith(b"# service="):
            if stage != "banner" or line != b"# service=git-upload-pack":
                raise CatalogSourceError("GitHub sent a malformed ref advertisement")
            stage = "banner_flush"
            continue
        if stage != "refs":
            # An ordinary ref line belongs after the service banner and its
            # flush; the protocol's first pkt-line is the service banner.
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        ref_part, _separator, _capabilities = line.partition(b"\0")
        sha, _space, name = ref_part.partition(b" ")
        try:
            sha_text = sha.decode("ascii")
            name_text = name.decode("utf-8")
        except UnicodeDecodeError:
            raise CatalogSourceError(
                "GitHub sent a malformed ref advertisement"
            ) from None
        if not _is_commit_sha(sha_text) or not name_text:
            raise CatalogSourceError("GitHub sent a malformed ref advertisement")
        if name_text.endswith("^{}"):
            if (
                sha_text == "0" * 40
                and name_text == "capabilities^{}"
                and previous_name is None
                and not refs
                and not peeled
            ):
                # git's documented advertisement of a repository with no
                # refs: one line, the all-zero sha and the capabilities
                # peel. No branch is advertised, so the resolver reports the
                # missing ref instead of blaming GitHub's framing.
                empty_repository = True
                continue
            # The peeled commit of the annotated tag on the line before it.
            target = name_text[:-3]
            if (
                previous_name != target
                or not target.startswith("refs/tags/")
                or target not in refs
            ):
                raise CatalogSourceError("GitHub sent a malformed ref advertisement")
            if target in peeled and peeled[target] != sha_text.lower():
                raise CatalogSourceError(
                    f"GitHub advertised '{target}' peeled at two different commits"
                )
            peeled[target] = sha_text.lower()
            continue
        previous_name = name_text
        if not (
            name_text.startswith("refs/heads/") or name_text.startswith("refs/tags/")
        ):
            continue
        if name_text in refs and refs[name_text] != sha_text.lower():
            raise CatalogSourceError(
                f"GitHub advertised '{name_text}' at two different commits"
            )
        refs[name_text] = sha_text.lower()
    if stage != "terminated":
        raise CatalogSourceError("GitHub sent a truncated ref advertisement")
    if not peel_tags:
        return refs
    return {name: peeled.get(name, sha) for name, sha in refs.items()}


def _resolve_github_ref(
    owner: str, repo: str, ref: str, advertisement_sink=None
) -> str:
    if len(ref) == 40 and all(char in "0123456789abcdefABCDEF" for char in ref):
        return ref.lower()
    refs = _parse_git_ref_advertisement(_fetch_git_ref_advertisement(owner, repo))
    if advertisement_sink is not None:
        advertisement_sink(owner, repo, refs)
    for name in (f"refs/heads/{ref}", f"refs/tags/{ref}"):
        if name in refs:
            return refs[name]
    raise CatalogSourceError(
        f"GitHub did not advertise '{ref}' as a branch or tag of {owner}/{repo}. "
        "Use a full commit SHA, a branch name or a tag name."
    )


def _fetch_github_catalog(
    url: str,
    override_ref: str | None = None,
    unchanged_commit: str | None = None,
    advertisement_sink=None,
) -> tuple[dict[str, Any] | None, str]:
    """The catalog ``url`` serves and the commit it was resolved to. The
    catalog is None when the resolved commit equals ``unchanged_commit``:
    raw at a pinned commit is immutable, so there is nothing to fetch.
    ``advertisement_sink`` is told the parsed advertisement when one was
    read, so a caller that needs the same advertisement does not fetch it
    again."""
    owner, repo, ref, path = _parse_github_file_url(url)
    if override_ref:
        ref = override_ref
    commit = _resolve_github_ref(
        owner, repo, ref, advertisement_sink=advertisement_sink
    )
    if (
        unchanged_commit is not None
        and commit == unchanged_commit.lower()
        and not _is_commit_sha(ref)
    ):
        # The skip is the ADVERTISED sha equaling the stored commit. A 40-hex
        # ref resolves through the short-circuit without an advertisement, so
        # a source pinned to a commit still fetches raw, and a deleted,
        # renamed or private repository keeps showing at refresh.
        return None, commit
    raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{commit}/{path}"
    response = requests.get(raw_url, timeout=30)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise CatalogSourceError("Catalog payload must be a JSON object")
    return payload, commit


def _fetch_raw_file(owner: str, repo: str, commit: str, path: str) -> bytes | None:
    """One file of the catalog repository at ``commit``, or None when the commit has no such file."""
    response = requests.get(
        f"https://raw.githubusercontent.com/{owner}/{repo}/{commit}/{path}", timeout=30
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.content


def _fallback_setting_on() -> bool:
    """Whether the user lets the official catalog be read from its mirror when GitHub refuses."""
    from app.config import settings

    return bool(getattr(settings.general, "provider_hub_allow_fallback", True))


def _iso_from_epoch(moment: float | None) -> str | None:
    if moment is None:
        return None
    try:
        return datetime.fromtimestamp(moment, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class _Served:
    """Which origin served one fetch, why it was not the first, and the mirror pointer it relied on.

    ``failure`` is the first trigger failure the fetch met: ``surface``, ``origin``, ``kind``, ``status``,
    ``at`` and, when GitHub gave a reset time, ``retry_at``.
    """

    def __init__(self) -> None:
        self.origin: str | None = None
        self.failure: dict[str, Any] | None = None
        self.pointer: dict[str, str] | None = None
        self.unchanged = False
        # The signed file could not be read and the legacy catalog stood in for it: the next refresh asks again.
        self.signed_unreadable = False

    def observe(self, origin: str, surface: str, failure: "transport.Failure") -> None:
        if self.failure is not None:
            return
        self.failure = {
            "surface": surface,
            "origin": origin,
            "kind": failure.kind.value,
            "status": failure.status,
            "at": utcnow_iso(),
            "retry_at": _iso_from_epoch(failure.retry_at),
        }

    def note_origin(self, origin: str) -> None:
        # One mirror file in a fetch makes the fetch a mirror one.
        if self.origin != transport.PAGES_ORIGIN:
            self.origin = origin


def _note_served(source: dict[str, Any], served: "_Served | None") -> None:
    """Record on the official source where its catalog came from and what made it move."""
    if served is not None and served.unchanged:
        if served.pointer is not None:
            source["mirror_pointer"] = served.pointer
        return
    if served is None or served.origin is None and served.failure is None:
        source.pop("last_origin", None)
        source.pop("last_failure", None)
        return
    source["last_origin"] = served.origin
    source["last_failure"] = served.failure
    if served.pointer is not None:
        source["mirror_pointer"] = served.pointer


def _mirror_allowed_for(
    source: dict[str, Any], owner: str, repo: str, ref: str
) -> bool:
    """Whether an official source may read the catalog from its mirror.

    Only an official source on the default branch qualifies, with the user's setting on. A source on a
    ``dev_ref`` reads the repository itself, so testing is never served from a copy. The signed feed has to
    be readable too: the unsigned legacy catalog is never taken from the mirror.
    """
    source_id = source.get("id")
    return (
        not source.get("dev_ref")
        and ref == "main"
        and f"{owner}/{repo}".lower() in transport.OFFICIAL_MIRRORS
        and catalog_feed.signed_feed_enabled(source_id)
        and _fallback_setting_on()
    )


def _primary_has_no_file(error: BaseException, route: "transport.JobRoute") -> bool:
    """Whether ``error`` is the primary origin saying the commit has no such file.

    A 404 from the mirror, or from a primary that was skipped, says nothing about the repository:
    the route is on the mirror by then, and the file is not known to be missing.
    """
    return (
        route.sticky is None
        and transport.classify_failure(error).kind is transport.FailureKind.NOT_FOUND
    )


def _fetch_catalog_file(
    owner: str,
    repo: str,
    commit: str,
    channel: str,
    path: str,
    route: "transport.JobRoute | None",
    served: "_Served | None",
) -> bytes | None:
    """One file of the signed feed at ``commit``, or None when the primary origin says it does not exist."""
    if route is None:
        return _fetch_raw_file(owner, repo, commit, path)
    full_repo = f"{owner}/{repo}"
    key = transport.FetchKey(full_repo, channel, commit, path)
    try:
        result = transport.fetch_with_fallback(
            transport.origins_for(full_repo),
            key,
            surface=transport.SURFACE_CATALOG,
            official=True,
            allow_fallback=True,
            route=route,
            observer=served.observe if served is not None else None,
        )
    except Exception as error:
        if _primary_has_no_file(error, route):
            return None
        if (
            served is not None
            and isinstance(error, transport.NoOriginAvailable)
            and error.failure is not None
        ):
            served.observe(
                transport.RAW_ORIGIN, transport.SURFACE_CATALOG, error.failure
            )
        raise
    if served is not None:
        served.note_origin(result.origin)
    return result.content


def _fetch_signed_feed(
    owner: str,
    repo: str,
    commit: str,
    channel: str,
    route: "transport.JobRoute | None" = None,
    served: "_Served | None" = None,
):
    """The signed files of ``channel`` at ``commit``, or None when the commit has no signed catalog.

    With a ``route`` the files are read through the origins, raw first and the mirror when raw fails. The
    absence of a signed catalog is only ever the primary's 404.
    """
    body = _fetch_catalog_file(
        owner,
        repo,
        commit,
        channel,
        catalog_feed.SIGNED_CATALOG_PATH.format(channel=channel),
        route,
        served,
    )
    if body is None:
        return None
    try:
        return catalog_feed.FetchedFeed(
            catalog=body,
            envelope=_fetch_catalog_file(
                owner,
                repo,
                commit,
                channel,
                catalog_feed.SIGNED_ENVELOPE_PATH.format(channel=channel),
                route,
                served,
            ),
            key_file=_fetch_catalog_file(
                owner, repo, commit, channel, catalog_feed.KEY_FILE_PATH, route, served
            ),
        )
    except Exception as error:
        # The signed catalog itself was served, so this commit is signed: whatever else it needs and
        # cannot be read is a failed refresh, never a reason to read the legacy catalog.
        error.signed_body_read = True
        raise


def _head_from_mirror(
    source: dict[str, Any],
    repo: str,
    channel: str,
    advertisement_error: BaseException,
    served: "_Served | None",
) -> "transport.MirrorPointer":
    """The channel head the mirror names, for a refresh whose ref advertisement failed.

    Only called after a failure that is a trigger. The pointer is taken only when it is the stored commit or
    strictly ahead of it, so a stale mirror cannot roll the catalog back. When the mirror cannot help, the
    failure of GitHub is the one raised, so it is the one shown.
    """
    if served is not None:
        served.observe(
            "github",
            transport.SURFACE_POINTER,
            transport.classify_failure(advertisement_error),
        )
    try:
        pointer = transport.fetch_pointer(
            channel,
            origin=transport.pages_origin_for(repo),
            observer=served.observe if served is not None else None,
        )
        stored = source.get("resolved_commit")
        accepted = source.get("mirror_pointer")
        accepted_at = (
            accepted.get("published_at") if isinstance(accepted, dict) else None
        )
        transport.check_pointer_advance(
            pointer,
            stored if isinstance(stored, str) and stored else None,
            accepted_at if isinstance(accepted_at, str) else None,
        )
    except transport.TransportError as refusal:
        if refusal.kind is transport.FailureKind.INTEGRITY:
            raise CatalogSourceError(
                f"GitHub did not answer, and the mirror was not used: {refusal}. "
                "Your cached catalog is unchanged."
            ) from refusal
        raise advertisement_error from refusal
    except Exception as mirror_error:
        raise advertisement_error from mirror_error
    return pointer


def _fetch_official_catalog(
    source: dict[str, Any],
    state: dict[str, Any],
    ancestry,
    unchanged_commit: str | None = None,
    advertisement_sink=None,
    served: "_Served | None" = None,
):
    """The official catalog, read through the signature check.

    Returns ``(catalog, head, feed)``: the catalog dictionary (None when the head is unchanged), the
    commit the source's ref resolved to, and the ``VerifiedFeed`` when the catalog came from the signed
    feed (None for the legacy catalog). The head is the commit trust is judged on; the manifests of a
    verified catalog are pinned to the signed body's ``source_commit`` instead. The legacy catalog never
    carries a plugins list. Raises ``catalog_feed.FeedRefused`` when a signed catalog fails its check.

    When GitHub refuses the ref lookup or the files, and the setting allows it, the mirror stands in:
    it names the head, and the signed files are read from it when raw fails. What it serves is judged
    exactly as raw's bytes are, against the counters this host stored for the channel. ``served`` is told
    where the catalog came from.
    """
    source_id = source.get("id") or OFFICIAL_CATALOG_SOURCE_ID
    if official_catalog_is_fork_for(source_id):
        # A fork cannot sign with the upstream key, and the signed files it inherited would hide its own
        # catalog, so the fork's catalog.json is read as it is. Pointing the official source at it is the
        # operator's choice, made in the host's environment, so it vouches for the plugins list too.
        payload, head = _fetch_github_catalog(
            source["url"],
            override_ref=source.get("dev_ref"),
            unchanged_commit=unchanged_commit,
            advertisement_sink=advertisement_sink,
        )
        return payload, head, None
    channel = catalog_feed.feed_channel(source.get("dev_ref"))
    host_latched = any(
        catalog_feed.stored_record(state, name, source_id).latched
        for name in (catalog_feed.CHANNEL_MAIN, catalog_feed.CHANNEL_BETA)
    )
    if (
        channel is not None
        and not catalog_feed.signed_feed_enabled(source_id)
        and host_latched
    ):
        # A downgrade: this host accepted a signed catalog, and this release cannot verify one. The
        # legacy catalog is not a substitute, so say why and what to do instead of reading it.
        raise catalog_feed.FeedRefused(
            catalog_feed.Status.UNSIGNED,
            catalog_feed.NO_ROOT_REASON.format(channel=channel),
        )
    if channel is None or not catalog_feed.signed_feed_enabled(source_id):
        payload, head = _fetch_github_catalog(
            source["url"],
            override_ref=source.get("dev_ref"),
            unchanged_commit=unchanged_commit,
            advertisement_sink=advertisement_sink,
        )
        if payload is not None:
            payload.pop("plugins", None)
        return payload, head, None
    owner, repo, ref, _path = _parse_github_file_url(source["url"])
    full_repo = f"{owner}/{repo}"
    ref = source.get("dev_ref") or ref
    mirror = _mirror_allowed_for(source, owner, repo, ref)
    route = transport.JobRoute() if mirror else None
    pointer = None
    try:
        head = _resolve_github_ref(
            owner, repo, ref, advertisement_sink=advertisement_sink
        )
    except Exception as error:
        if not mirror or not transport.classify_failure(error).trigger:
            raise
        pointer = _head_from_mirror(source, full_repo, channel, error, served)
        head = pointer.commit
    if (
        unchanged_commit is not None
        and head == unchanged_commit.lower()
        and not _is_commit_sha(ref)
    ):
        if served is not None and mirror:
            # Nothing was read, so where the held catalog came from is unchanged.
            served.unchanged = True
            served.pointer = _pointer_record(pointer, source)
        return None, head, None
    stored = catalog_feed.stored_record(state, channel, source_id)
    try:
        fetched = _fetch_signed_feed(owner, repo, head, channel, route, served)
    except (requests.exceptions.RequestException, transport.TransportError) as error:
        if (
            stored.latched
            or host_latched
            or pointer is not None
            or getattr(error, "signed_body_read", False)
        ):
            raise
        # Nothing has ever been accepted as signed here, so a signed file that cannot be read is
        # the same as one that is not there: the legacy catalog, as before a root was embedded.
        logging.getLogger(__name__).info(
            "The signed catalog could not be read (%s); reading the legacy catalog instead.",
            error,
        )
        if served is not None:
            served.signed_unreadable = True
        fetched = None
    feed = catalog_feed.verify_fetched(
        fetched,
        channel=channel,
        stored=stored,
        now=catalog_feed.current_time(),
        source_id=source_id,
        host_build_time=catalog_feed.build_time(),
        host_latched=host_latched,
    )
    if feed is None:
        if pointer is not None:
            # The commit was named by the mirror, so nothing anchors an unsigned catalog at it.
            raise CatalogSourceError(
                "GitHub did not answer, and the mirror's catalog has no signed file, so it was not used. "
                "Your cached catalog is unchanged."
            )
        # No signed file at this commit and the channel has never latched: the legacy catalog.
        payload, _same = _fetch_github_catalog(source["url"], override_ref=head)
        payload.pop("plugins", None)
        if served is not None and mirror:
            served.note_origin(transport.RAW_ORIGIN)
        return payload, head, None
    if feed.source_commit != head:
        verdict, _reason = ancestry.check(feed.source_commit)
        if verdict is False:
            raise catalog_feed.FeedRefused(
                catalog_feed.Status.MALFORMED,
                "The signed catalog names a commit that is not on the official catalog's main or beta.",
                key_file_version=feed.result.key_file_version,
            )
    try:
        revocation.parse(feed.catalog.get(revocation.FIELD_NAME))
    except revocation.RevocationFormatError as error:
        # The list is signed with the rest, but a host that cannot read an entry cannot tell what it revokes:
        # the catalog is refused whole and the last good one, list included, stays in force.
        raise catalog_feed.FeedRefused(
            catalog_feed.Status.MALFORMED,
            f"The signed catalog's revocation list could not be read ({error}).",
            key_file_version=feed.result.key_file_version,
        ) from error
    if served is not None:
        served.pointer = _pointer_record(pointer, source)
    return feed.catalog, head, feed


def _pointer_record(
    pointer: "transport.MirrorPointer | None", source: dict[str, Any]
) -> dict[str, str] | None:
    """What to remember of the mirror pointer a refresh relied on: the commit and when it was published.

    The stamp is a high-water mark: a pointer for the stored commit with an older stamp never lowers it,
    so a later pointer cannot slip in under it. A refresh that did not use the pointer keeps the last one.
    """
    held = source.get("mirror_pointer")
    held = held if isinstance(held, dict) else None
    if pointer is None:
        return held
    held_at = held.get("published_at") if held else None
    stamp = (
        max(pointer.published_at, held_at)
        if isinstance(held_at, str)
        else pointer.published_at
    )
    return {"commit": pointer.commit, "published_at": stamp}


# The official source is trusted only on these branches of the official catalog
# repository, or on a commit that is an ancestor of one of them.
_TRUSTED_BRANCHES = ("main", "beta")
# The reasons a refresh records when it trusts the official source.
_TRUST_REASONS = (
    "default branch",
    "beta",
    *(f"ancestor of {branch}" for branch in _TRUSTED_BRANCHES),
)


class _NoAnswer(Exception):
    """GitHub could not be asked (rate limit, network, an error status).

    Not an answer either way: no trust is granted or taken on it."""


def _github_verification_failure_reason(status: Any) -> str:
    """The reason a trust-verification question went unanswered, for the HTTP
    ``status`` GitHub answered with (None when there was no answer to read,
    or the body could not be parsed). One mapping serves the REST compare
    calls and the advertisement read, so the two cannot drift apart."""
    if status in (403, 429):
        return "could not verify: rate limited"
    if status:
        return f"could not verify: GitHub returned HTTP {status}"
    return "could not verify: GitHub could not be reached"


def _github_api(path: str) -> Any:
    """GET ``api.github.com/repos/<path>``. None is GitHub's 404: it does not know
    the commit, which is an answer, unlike any other failure."""
    try:
        response = requests.get(f"https://api.github.com/repos/{path}", timeout=20)
        response.raise_for_status()
        return response.json()
    except requests.exceptions.HTTPError as error:
        status = getattr(getattr(error, "response", None), "status_code", None)
        if status == 404:
            return None
        raise _NoAnswer(_github_verification_failure_reason(status)) from error
    except (requests.exceptions.RequestException, ValueError) as error:
        raise _NoAnswer(_github_verification_failure_reason(None)) from error


def _is_commit_sha(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 40
        and all(char in "0123456789abcdefABCDEF" for char in value)
    )


def _compare_status(repo: str, base: str, head: str) -> str | None:
    """GitHub's compare status of ``head`` against ``base``, or None for a 404."""
    comparison = _github_api(f"{repo}/compare/{base}...{head}")
    if comparison is None:
        return None
    status = comparison.get("status") if isinstance(comparison, dict) else None
    if not isinstance(status, str):
        raise _NoAnswer("could not verify: GitHub returned no comparison")
    return status


class _OfficialAncestry:
    """Whether a commit is on ``main`` or ``beta`` of one official catalog repository."""

    def __init__(self, state: dict[str, Any], repo: str = OFFICIAL_CATALOG_REPO):
        self._repo = repo
        root_cache = state.get("trust_cache")
        if not isinstance(root_cache, dict):
            root_cache = {}
            state["trust_cache"] = root_cache
        if repo == OFFICIAL_CATALOG_REPO:
            cache = root_cache
        else:
            repos = root_cache.setdefault("repos", {})
            cache = repos.setdefault(repo, {})
        self._cache = cache
        self._heads_read = False
        self._heads_failure: str | None = None
        self._noted_refs: dict[str, str] | None = None
        self._checked_commits: set[str] = set()

    def note_advertisement(self, owner: str, repo: str, refs: dict[str, str]) -> None:
        """Keep a successfully parsed advertisement of this official catalog
        repository for this refresh."""
        if (
            f"{owner}/{repo}".casefold() == self._repo.casefold()
            and not self._heads_read
        ):
            self._noted_refs = refs

    def _read_heads(self) -> None:
        if self._heads_read:
            return
        self._heads_read = True
        refs = self._noted_refs
        if refs is None:
            try:
                owner, repo = self._repo.split("/", 1)
                refs = _parse_git_ref_advertisement(
                    _fetch_git_ref_advertisement(owner, repo)
                )
            except requests.exceptions.HTTPError as error:
                status = getattr(getattr(error, "response", None), "status_code", None)
                if status in (401, 404):
                    pass
                else:
                    self._heads_failure = _github_verification_failure_reason(status)
                    return
            except (requests.exceptions.RequestException, CatalogSourceError):
                self._heads_failure = _github_verification_failure_reason(None)
                return
            if refs is None:
                refs = {}
        heads: dict[str, str] = {}
        for branch in _TRUSTED_BRANCHES:
            sha = refs.get(f"refs/heads/{branch}")
            if _is_commit_sha(sha):
                heads[branch] = sha.lower()
        if set(heads) != set(_TRUSTED_BRANCHES):
            self._heads_failure = "could not verify: GitHub did not list main and beta"
            return
        previous = (
            self._cache.get("heads")
            if isinstance(self._cache.get("heads"), dict)
            else {}
        )
        answers = (
            self._cache.get("answers")
            if isinstance(self._cache.get("answers"), dict)
            else {}
        )
        for branch in _TRUSTED_BRANCHES:
            old, new = previous.get(branch), heads.get(branch)
            if old == new:
                continue
            fast_forward = False
            if old and new:
                try:
                    fast_forward = _compare_status(self._repo, old, new) == "ahead"
                except _NoAnswer:
                    fast_forward = False
            for commit_answers in answers.values():
                if not (fast_forward and commit_answers.get(branch) is True):
                    commit_answers.pop(branch, None)
        self._cache["heads"] = heads
        self._cache["answers"] = {
            commit: value for commit, value in answers.items() if value
        }

    def check(self, commit: Any) -> tuple[bool | None, str]:
        """(True, reason), (False, reason), or (None, why it could not be asked)."""
        if not _is_commit_sha(commit):
            return False, "unknown commit"
        commit = commit.lower()
        self._checked_commits.add(commit)
        self._read_heads()
        if self._heads_failure:
            return None, self._heads_failure
        heads = self._cache["heads"]
        answers = self._cache["answers"].setdefault(commit, {})
        failure = None
        for branch in _TRUSTED_BRANCHES:
            if branch not in answers:
                try:
                    status = _compare_status(self._repo, heads[branch], commit)
                except _NoAnswer as error:
                    failure = str(error)
                    continue
                answers[branch] = status in ("identical", "behind") or (
                    "unknown" if status is None else False
                )
            if answers[branch] is True:
                return True, f"ancestor of {branch}"
        if failure:
            if not answers:
                del self._cache["answers"][commit]
            return None, failure
        if "unknown" in answers.values():
            return False, "unknown commit"
        return False, "outside main and beta"

    def check_if_unchecked(self, commit: str) -> None:
        """Look up ancestry evidence only if this refresh has not tried this commit."""
        if commit.lower() not in self._checked_commits:
            self.check(commit)


def _official_active_commit(
    state: dict[str, Any], provider_id: str, row: dict[str, Any]
) -> str | None:
    """The catalog commit of the active release in this state snapshot."""
    release = getattr(state, "active_releases", {}).get(provider_id)
    if (
        release is None
        or release.get("origin") != "catalog"
        or release.get("source_id") != OFFICIAL_CATALOG_SOURCE_ID
        or release.get("version") != row.get("active_version")
    ):
        return None
    manifest = row.get("manifest")
    origin = manifest.get("source") if isinstance(manifest, dict) else None
    if not isinstance(origin, dict) or origin.get("repo") != OFFICIAL_CATALOG_REPO:
        return None
    commit = origin.get("commit")
    return commit.lower() if _is_commit_sha(commit) else None


def _has_confirmed_official_ancestry(state: dict[str, Any], commit: str) -> bool:
    """Require a positive answer for the running commit before matching legacy IDs."""
    # Accepting a signed or bundled catalog can leave ancestry unanswered. Its
    # source commit cannot restore an alias lost when a running release was demoted.
    cache = state.get("trust_cache") or {}
    heads = cache.get("heads") or {}
    answers = (cache.get("answers") or {}).get(commit) or {}
    return any(
        _is_commit_sha(heads.get(branch)) and answers.get(branch) is True
        for branch in _TRUSTED_BRANCHES
    )


def _catalog_source_error_message(error: Exception) -> str:
    failure = transport.classify_failure(error)
    if failure.kind in transport.UNREACHABLE_KINDS:
        return (
            "Could not reach GitHub while refreshing this catalog source. "
            "Check network or DNS and try again."
        )
    if failure.http:
        if failure.kind is transport.FailureKind.RATE_LIMITED:
            reset = None
            if failure.retry_at is not None:
                try:
                    reset = datetime.fromtimestamp(failure.retry_at, timezone.utc)
                except (ValueError, TypeError, OverflowError, OSError):
                    reset = None
            recovery = (
                f"Retry after {reset:%Y-%m-%d %H:%M:%S} UTC."
                if reset is not None
                else "GitHub did not provide a reset time. Retry later."
            )
            return f"GitHub temporarily limited catalog requests. {recovery} Your cached catalog is unchanged."
        if failure.kind is transport.FailureKind.FORBIDDEN:
            return "GitHub denied access to this catalog source. Check the repository URL and access permissions."
        if failure.kind in (
            transport.FailureKind.UNAUTHORIZED,
            transport.FailureKind.NOT_FOUND,
        ):
            # github.com answers an anonymous request for a missing or private
            # repository with 401, so it means the same as a 404 here.
            return "GitHub does not have this catalog source. Check the repository URL and that its catalog file exists."
        if failure.status:
            return f"GitHub returned HTTP {failure.status} while refreshing this catalog source."
        return "GitHub returned an error while refreshing this catalog source."
    return str(error)


def _discard_source_entries(
    state: dict[str, Any], source_id: str, source_name: str
) -> None:
    entries = state.setdefault("catalog_entries", {})
    for key, entry in list(entries.items()):
        if isinstance(entry, dict) and (
            entry.get("source") == source_id or entry.get("source_name") == source_name
        ):
            del entries[key]


def _detach_catalog_installations(state: dict[str, Any], source_id: str) -> None:
    """Leave installed releases in place when their catalog registration is gone."""
    for plugin_id, installation in (state.get("installations") or {}).items():
        if not isinstance(installation, dict):
            continue
        active = _release_slots(state, plugin_id).get(releases.ACTIVE)
        if active is not None and (active.source_id, active.origin) == (
            source_id,
            "catalog",
        ):
            installation["trust_note"] = _SOURCE_REMOVED_NOTE
        if (
            installation.get("source_bound")
            and installation.get("source_id") == source_id
        ):
            installation["source_id"] = None
            if not _active_release_owned(state, installation, active):
                installation["trust_note"] = _SOURCE_REMOVED_NOTE
    for kept in (state.get("kept_data") or {}).values():
        if isinstance(kept, dict) and kept.get("source_id") == source_id:
            kept.update(source_id=None, origin="catalog")


@datadir.serialized
def add_catalog_source(
    name: str,
    url: str,
    trusted: bool = False,
    dev_ref: str | None = None,
    scope: str = CATALOG_SCOPE_PROVIDERS,
) -> dict[str, Any]:
    with record_job(
        "add_source",
        target_kind="source",
        target_id=name,
        target_name=name,
    ) as job:
        if not name or not isinstance(name, str):
            raise CatalogSourceError("Catalog source name is required")
        name = name.strip()
        if not name:
            raise CatalogSourceError("Catalog source name is required")
        if scope not in CATALOG_SCOPES:
            raise CatalogSourceError(
                "Catalog source scope must be 'providers' or 'plugins'"
            )
        url = _validate_github_catalog_url(url)
        if spoofs_official_catalog_source(name):
            raise CatalogSourceError("The official catalog source name is reserved")
        is_official = False
        dev_ref_value = _validate_dev_ref(dev_ref)

        source = {
            "id": name,
            "name": name,
            "type": "github",
            "scope": scope,
            "url": url,
            "enabled": True,
            "official": is_official,
            "trusted": is_official,
            "dev_ref": dev_ref_value,
            "last_checked_at": None,
            "last_error": None,
            **({"registration": job.data["id"]} if not is_official else {}),
        }

        def store_source(state: dict[str, Any]) -> dict[str, Any]:
            sources = state.setdefault("catalog_sources", {})
            existing = sources.get(name)
            if isinstance(existing, dict) and (
                existing.get("url"),
                existing.get("dev_ref"),
                existing.get("scope", CATALOG_SCOPE_PROVIDERS),
            ) == (url, dev_ref_value, scope):
                return dict(existing)
            # Entries belong to the previous registration until the replacement is refreshed.
            if isinstance(existing, dict):
                _discard_source_entries(state, name, existing.get("name") or name)
            sources[name] = source
            if isinstance(existing, dict):
                _detach_catalog_installations(state, name)
            return dict(source)

        source = mutate_state(store_source)
        job.update(
            source_id=name,
            source_name=name,
            message=f"Added catalog source '{name}'",
            details={
                "url": url,
                "trusted": is_official,
                "dev_ref": dev_ref_value,
                "scope": scope,
            },
        )
        return source


@datadir.serialized
def remove_catalog_source(name: str) -> bool:
    with record_job(
        "remove_source",
        target_kind="source",
        target_id=name,
        target_name=name,
    ) as job:
        if is_official_catalog_source(name):
            job.update(message="Refused to remove the official catalog source")
            return False

        def remove_source(state: dict[str, Any]) -> tuple[bool, str]:
            sources = state.setdefault("catalog_sources", {})
            if name not in sources:
                return False, name
            removed_name = (
                sources[name].get("name", name)
                if isinstance(sources[name], dict)
                else name
            )
            del sources[name]
            # Drop catalog_entries that came from this source. Without this purge
            # the marketplace keeps offering stale entries and update checks may
            # match them as available upgrades, which surprises the user.
            _discard_source_entries(state, name, removed_name)
            _detach_catalog_installations(state, name)
            return True, removed_name

        removed, _removed_name = mutate_state(remove_source)
        if not removed:
            job.update(message=f"Catalog source '{name}' not found")
            return False
        job.update(message=f"Removed catalog source '{name}'")
        return True


_UNSET = object()


def _find_catalog_source(state: dict[str, Any], identifier: str):
    """Return ``(key, source_dict)`` matching ``identifier`` by id or name.

    Catalog sources are stored under their ``id`` (or the explicit name the
    caller passed to add_catalog_source). The official source keys on
    ``"official"`` but exposes the long display name to the UI, so callers
    can hit either; we look up by exact key first and fall back to matching
    the ``name`` field.
    """
    sources = state.get("catalog_sources") or {}
    source = sources.get(identifier)
    if isinstance(source, dict):
        return identifier, source
    for key, candidate in sources.items():
        if isinstance(candidate, dict) and candidate.get("name") == identifier:
            return key, candidate
    return None, None


def update_catalog_source(name: str, dev_ref=_UNSET) -> dict[str, Any] | None:
    """Update a catalog source in place.

    Currently only ``dev_ref`` is mutable. Leave it unset to no-op; pass
    ``None`` to clear it; pass a string to set it. The validated ref is
    stored on the source dict. Returns the updated source, or ``None`` if no
    source matches the identifier (by id or by display name).
    """
    with record_job(
        "update_source",
        target_kind="source",
        target_id=name,
        target_name=name,
    ) as job:
        validated_dev_ref = (
            _validate_dev_ref(dev_ref) if dev_ref is not _UNSET else _UNSET
        )
        binding_revision = uuid.uuid4().hex

        def update_source(state: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
            _key, source = _find_catalog_source(state, name)
            if source is None:
                return None, None
            previous_dev_ref = source.get("dev_ref")
            if dev_ref is not _UNSET:
                # The stored commit stays: update_catalog_source only takes a
                # dev_ref, so the URL cannot change, and raw content at a
                # fixed commit never changes, so an unchanged-commit skip
                # stays correct for a new ref that resolves to the same one.
                # The official trust input (previous_commit) keeps its value.
                source["dev_ref"] = validated_dev_ref
                if previous_dev_ref != validated_dev_ref:
                    source["binding_revision"] = binding_revision
            return dict(source), previous_dev_ref

        source, previous_dev_ref = mutate_state(update_source)
        if source is None:
            job.update(message=f"Catalog source '{name}' not found")
            return None
        job.update(
            source_id=source.get("id"),
            source_name=source.get("name"),
            from_version=previous_dev_ref,
            to_version=source.get("dev_ref"),
            message=f"Updated catalog source '{source.get('name') or name}'",
            details={"dev_ref": source.get("dev_ref")},
        )
        return source


def get_catalog_source(name: str) -> dict[str, Any] | None:
    state = load_state()
    _key, source = _find_catalog_source(state, name)
    return source


def _catalog_needs_auto_refresh(
    state: dict[str, Any], scope: str | None = None
) -> bool:
    for source in (state.get("catalog_sources") or {}).values():
        if not isinstance(source, dict):
            continue
        if (
            scope in CATALOG_SCOPES
            and source.get("scope", CATALOG_SCOPE_PROVIDERS) != scope
        ):
            continue
        if (
            source.get("enabled", True)
            and source.get("last_checked_at") is None
            and source.get("last_attempted_at") is None
        ):
            return True
    return False


def list_catalog(
    auto_refresh: bool = False, scope: str | None = None
) -> dict[str, Any]:
    state = load_state()
    if auto_refresh and _catalog_needs_auto_refresh(state, scope=scope):
        scoped_ids = (
            {
                sid
                for sid, src in (state.get("catalog_sources") or {}).items()
                if isinstance(src, dict)
                and src.get("scope", CATALOG_SCOPE_PROVIDERS) == scope
            }
            if scope in CATALOG_SCOPES
            else None
        )
        refresh_catalog(source_ids=scoped_ids)
        state = load_state()
    sources = state.get("catalog_sources") or {}
    unsigned_official_floors = {
        sid
        for sid in OFFICIAL_CATALOG_SOURCE_IDS
        if isinstance(sources.get(sid), dict)
        and sources[sid].get("catalog_status") == floor.CATALOG_STATUS_BUNDLED
        and floor.signed_context(sources[sid]) is None
    }
    host = current_host()
    allowed_source_ids = (
        {
            sid
            for sid, src in sources.items()
            if isinstance(src, dict)
            and src.get("scope", CATALOG_SCOPE_PROVIDERS) == scope
        }
        if scope in CATALOG_SCOPES
        else None
    )
    entries = []
    for entry in (state.get("catalog_entries") or {}).values():
        if isinstance(entry, dict):
            entry_source_id = entry.get("source")
            if (
                entry_source_id in unsigned_official_floors
                and entry.get("catalog_list") == CATALOG_LIST_PLUGINS
            ):
                continue
            if (
                allowed_source_ids is not None
                and entry_source_id not in allowed_source_ids
            ):
                continue
            # Named from the source record as it is now. Marked when its source
            # may not install it, or when this Bazarr+ cannot run it.
            source = catalog_source_for_entry(sources, entry)
            entry = {
                **entry,
                "source_name": source.get("name") or entry_source_id,
                "development_source": dev_source.is_dev_source(entry_source_id, source),
            }
            refusal = (
                _install_refusal(
                    state,
                    entry_source_id,
                    entry.get("provider_id"),
                    catalog_kind_of(entry),
                    entry.get("version"),
                    entry.get("name"),
                )
                or _host_refusal(entry, host)
                or _closure_refusal(state, entry, host)
            )
            if refusal:
                entry["blocked_reason"] = refusal
        entries.append(entry)
    return {
        "sources": [
            {
                **source,
                "development_source": dev_source.is_dev_source(
                    source.get("id"), source
                ),
            }
            if isinstance(source, dict)
            else source
            for sid, source in (state.get("catalog_sources") or {}).items()
            if allowed_source_ids is None or sid in allowed_source_ids
        ],
        "entries": entries,
    }


def _stored_manifest_entries(state: dict[str, Any]) -> list[dict[str, Any]]:
    """The stored catalog entries whose manifest is an object."""
    return [
        entry
        for entry in (state.get("catalog_entries") or {}).values()
        if isinstance(entry, dict) and isinstance(entry.get("manifest"), dict)
    ]


def _latest_official_catalog_manifest(
    state: dict[str, Any], provider_id: str
) -> dict[str, Any] | None:
    """Latest manifest for ``provider_id`` from the OFFICIAL (trusted) catalog source."""
    host = current_host()

    def usable(entry: dict[str, Any]) -> bool:
        # Entries stored before the plugins list existed carry no catalog_list and came from providers.
        if entry.get("catalog_list", CATALOG_LIST_PROVIDERS) != CATALOG_LIST_PROVIDERS:
            return False
        if _revocation_refusal(state, entry.get("provider_id"), entry.get("version")):
            return False
        return bool(entry.get("trusted", False)) and _host_refusal(entry, host) is None

    entry = select_entry(
        _stored_manifest_entries(state),
        provider_id,
        usable=usable,
        source_id=OFFICIAL_CATALOG_SOURCE_ID,
    )
    return entry["manifest"] if entry else None


def _startup_enabled_providers() -> list[str]:
    from app.config import settings

    disabled = set(getattr(settings.general, "disabled_providers", None) or [])
    return list(
        dict.fromkeys(
            item
            for item in provider_kind.bazarr_enabled_providers()
            if item not in disabled
        )
    )


def stage_enabled_providers_from_seed() -> list[str]:
    """Stage enabled subtitle providers directly from the verified image runtime."""
    if seed.startup_disabled():
        return []
    candidates = _startup_enabled_providers()
    if not candidates:
        return []
    signed_ids = seed.signed_provider_ids()
    if not signed_ids:
        return []

    state = load_state_strict()
    source_id = OFFICIAL_CATALOG_SOURCE_ID
    official = (state.get("catalog_sources") or {}).get(source_id) or {}
    if not official or official.get("dev_ref") or official.get("enabled") is False:
        return []
    registration = releases.catalog_registration(state, source_id)
    kind = get_kind(SUBTITLE_PROVIDER)
    staged = []
    for provider_id in candidates:
        if provider_id not in signed_ids:
            continue
        existing = (state.get("installations") or {}).get(provider_id)
        if existing is not None and (
            not isinstance(existing, dict)
            or kind_of(existing) != SUBTITLE_PROVIDER
            or existing.get("state") not in ("active", "failed")
            or existing.get("pending_restart")
            or not existing.get("trusted")
            or existing.get("source_id") != source_id
            or existing.get("origin") != "catalog"
        ):
            continue
        active = _release_slots(state, provider_id).get(releases.ACTIVE)
        if (
            isinstance(state, releases.StateDocument)
            and existing
            and existing.get("active_version")
        ):
            if not _active_release_owned(state, existing, active):
                continue
        kept = (state.get("kept_data") or {}).get(provider_id)
        if kept is not None and not _owned_kept_data(
            state, kept, source_id, SUBTITLE_PROVIDER, "catalog"
        ):
            continue

        config = _running_release_candidate(existing, kind)
        if (
            config is not None
            and _seed_rollback_held(existing, active, _PROVIDER_SEED_ROLLBACK)
            and _saved_runtime_verifies(existing, config)
        ):
            continue
        chosen = seed.select_release(
            provider_hub_dir(),
            provider_id,
            config_candidate=config,
            require_signed=True,
        )
        if chosen is None or not chosen.seeded:
            continue
        paths = str(chosen.bundle), str(chosen.interpreter)
        if (
            config is not None
            and config[1:] == paths
            and config[0].bundle_sha256 == chosen.manifest.bundle_sha256
        ):
            continue
        try:
            validated = kind.validate_manifest(chosen.manifest.raw, trusted=True)
            _stage_validated(
                validated,
                True,
                "catalog",
                source_id,
                None,
                catalog_list=CATALOG_LIST_PROVIDERS,
                ready_release=chosen,
                expected_registration=registration,
                expected_installation=existing,
                defer_active_data_copy=True,
                enable_on_install=False,
                signed_seed=True,
            )
        except (ProviderHubInstallError, ManifestValidationError) as error:
            logging.getLogger(__name__).warning(
                "Could not stage the seeded provider %s: %s",
                provider_id,
                refusal_text(error),
            )
        else:
            staged.append(provider_id)
    return staged


def autoinstall_enabled_builtins() -> list[str]:
    """Stage-install official-catalog versions of enabled providers not yet installed.

    For each provider in Bazarr's ``enabled_providers`` that (a) has no Provider Hub
    installation row yet and (b) has a matching entry in the OFFICIAL catalog, stage
    the latest official manifest. The caller's ``activate_staged_installations()`` +
    ``register_active_provider_classes()`` then activate and shadow the built-in in the
    same boot (catalog plugins reuse the built-in id). Idempotent and best-effort:
    never raises, never enables/disables/uninstalls anything.
    """
    import logging

    logger = logging.getLogger(__name__)
    if seed.startup_disabled():
        return []

    # Opt-in (default off): replacing built-in providers with their catalog versions at
    # startup is automatic only when the user enables it. Manual Marketplace install/replace
    # is unaffected, and turning this off never uninstalls already-active plugins.
    from app.config import settings

    if not getattr(settings.general, "provider_hub_auto_install", False):
        logger.debug(
            "Provider Hub startup auto-install disabled (opt-in off); skipping"
        )
        return []

    logger.info(
        "Provider Hub startup auto-install: reconciling enabled providers against the official catalog"
    )

    try:
        state = load_state()
        # Skip rows that are live or mid-lifecycle, but NOT "failed": a transient
        # bundle/venv error should be retried on a later boot rather than blocking
        # the migration forever.
        existing = {
            provider_id
            for provider_id, row in (state.get("installations") or {}).items()
            if isinstance(row, dict) and row.get("state") != "failed"
        }
        enabled = _startup_enabled_providers()
    except Exception:
        logger.exception(
            "Provider Hub startup auto-install: could not load state; skipping"
        )
        return []

    candidates = [provider_id for provider_id in enabled if provider_id not in existing]
    if not candidates:
        # Everything enabled is already installed: no migration work, so don't touch
        # the network at all. Keeps the common boot fast and independent of catalog
        # source health.
        return []

    # There is potential work, so force a fresh OFFICIAL catalog (only) to pick up a
    # newly-merged provider id. The refresh runs during startup, before the web
    # server starts. Its network calls time out after 20 seconds (git ref
    # advertisement and each GitHub comparison) or 30 seconds (raw catalog fetch). A
    # failure falls back to the cached catalog. The 180 second budget below bounds
    # only the staging loop. Third-party sources are not fetched on the boot path.
    try:
        refresh_catalog(source_ids={OFFICIAL_CATALOG_SOURCE_ID})
        state = load_state()
    except Exception:
        logger.exception(
            "Provider Hub startup auto-install: catalog refresh failed; using cached catalog"
        )

    budget_seconds = 180.0
    started = time.monotonic()
    staged: list[str] = []
    defer_token = _DEFER_LIVE_ACTIVATION.set(True)
    try:
        for provider_id in candidates:
            manifest = _latest_official_catalog_manifest(state, provider_id)
            if manifest is None:
                continue
            remaining = budget_seconds - (time.monotonic() - started)
            if remaining <= 0:
                logger.warning(
                    "Provider Hub startup auto-install: time budget exceeded at %s; deferring remaining to next start",
                    provider_id,
                )
                break
            try:
                # Bound the install itself by the remaining budget so one stuck pip/venv
                # step can't block boot indefinitely; failures are swallowed and the
                # built-in keeps serving until the next start.
                stage_install(manifest, install_timeout=remaining)
                staged.append(provider_id)
                logger.info(
                    "Provider Hub startup auto-install: staged %s from the official catalog",
                    provider_id,
                )
            except Exception:
                logger.exception(
                    "Provider Hub startup auto-install: failed to stage %s; keeping built-in",
                    provider_id,
                )
    finally:
        _DEFER_LIVE_ACTIVATION.reset(defer_token)
    return staged


def _set_official_trust(
    source: dict[str, Any],
    commit: str,
    previous_commit: Any,
    ancestry: _OfficialAncestry,
) -> None:
    """Trust the official source only on main or beta, or a commit on either."""
    ref = source.get("dev_ref") or "main"
    if ref in _TRUSTED_BRANCHES:
        # Resolved by name in the official repository.
        trusted, reason = True, ("default branch" if ref == "main" else "beta")
    else:
        trusted, reason = ancestry.check(commit)
        if trusted is None:
            # No answer keeps the verdict a refresh already gave this same
            # commit, so a commit without an earlier yes stays untrusted.
            earlier = source.get("trust_reason")
            trusted = (
                bool(source.get("trusted"))
                and previous_commit == commit
                and earlier in _TRUST_REASONS
            )
            if trusted:
                reason = earlier
    source["trusted"] = trusted
    source["trust_reason"] = reason


_SOURCE_REMOVED_NOTE = (
    "Its catalog source was removed, so it gets no updates. Reinstall it from a "
    "catalog source to get updates again."
)
_FOREIGN_REPO_NOTE = (
    "No longer trusted: its code does not come from the official catalog repository. "
    "Reinstall it from the official catalog to trust it again."
)
_SHADOWS_BUILT_IN_NOTE = " It replaces a built-in provider, so it leaves provider searches at the next restart."


def _commit_demotion_note(reason: str) -> str:
    where = (
        "unknown to GitHub" if reason == "unknown commit" else "outside main and beta"
    )
    return (
        f"No longer trusted: the official catalog commit it was installed from is {where}. "
        "It is trusted again once that commit is on main or beta, or when it is "
        "reinstalled from the official catalog."
    )


def _demote_installation(
    row: dict[str, Any], note: str, shadows: bool, for_commit: bool
) -> None:
    row["trusted"] = False
    row["source_id"] = None
    row["source_bound"] = True
    row["demoted_commit"] = for_commit
    row["trust_note"] = note + (_SHADOWS_BUILT_IN_NOTE if shadows else "")


def _bind_by_evidence(
    row: dict[str, Any], manifest: Any, origin: dict[str, Any], state: dict[str, Any]
) -> None:
    """Bind an untrusted install to the community source its code came from.

    The evidence is its manifest equalling an entry that source holds, or its
    catalog URL naming that source at the source's commit or an ancestor of it.
    A matching id alone is none: an unrelated catalog can publish the same id. An
    unanswered comparison leaves the install unbound, to be asked again.
    """
    sources = state.get("catalog_sources") or {}
    manifest = manifest if isinstance(manifest, dict) else {}
    bound = None
    for entry in (state.get("catalog_entries") or {}).values():
        if not isinstance(entry, dict) or is_official_catalog_source(
            entry.get("source")
        ):
            continue
        if entry.get("source") not in sources or not isinstance(
            entry.get("manifest"), dict
        ):
            continue
        if (
            entry.get("provider_id") == manifest_provider_id(manifest)
            and entry.get("version") == manifest.get("version")
            and _trust_manifest(entry["manifest"]) == _trust_manifest(manifest)
        ):
            bound = entry["source"]
            break
    unanswered = False
    commit = origin.get("commit")
    for key, source in sources.items():
        if bound or is_official_catalog_source(key) or not isinstance(source, dict):
            continue
        resolved = source.get("resolved_commit")
        if origin.get("catalog_url") != source.get("url") or not (
            _is_commit_sha(resolved) and _is_commit_sha(commit)
        ):
            continue
        if resolved.lower() == commit.lower():
            bound = key
            continue
        try:
            owner, repo, _ref, _path = _parse_github_file_url(source["url"])
            status = _compare_status(f"{owner}/{repo}", resolved, commit)
        except CatalogSourceError:
            continue
        except _NoAnswer:
            unanswered = True
            continue
        if status in ("identical", "behind"):
            bound = key
    if bound:
        row.update(source_bound=True, source_id=bound, trust_note=None)
    elif not unanswered:
        row.update(
            source_bound=True,
            source_id=None,
            trust_note=releases.UNKNOWN_CATALOG_SOURCE_NOTE,
        )


def _ancestry_for(ancestry: Any, source_id: str) -> "_OfficialAncestry":
    if isinstance(ancestry, dict):
        return ancestry.get(source_id) or ancestry[OFFICIAL_CATALOG_SOURCE_ID]
    return ancestry


def _recheck_installed_trust(state: dict[str, Any], ancestry: Any) -> None:
    """Bind, demote or restore installations by where their code came from.

    Runs with every refresh of an official source, and its first run binds the
    installs made before an install recorded its source. A trusted install stays
    trusted only while its official commit is on main or beta, and one demoted for
    its commit is trusted again once a later check says yes. Only a definite
    answer changes an install; a check that fails is repeated next time.
    """
    built_in_ids = None

    def target_source_and_repo(
        row: dict[str, Any], origin: dict[str, Any]
    ) -> tuple[str, str]:
        row_source = row.get("source_id")
        if is_official_catalog_source(row_source):
            return row_source, official_catalog_repo_for(row_source)
        origin_repo = origin.get("repo")
        if origin_repo == OFFICIAL_PLUGIN_CATALOG_REPO:
            return OFFICIAL_PLUGIN_CATALOG_SOURCE_ID, OFFICIAL_PLUGIN_CATALOG_REPO
        sid = official_catalog_source_id_for_kind(kind_of(row))
        return sid, official_catalog_repo_for(sid)

    def recheck(provider_id, row, manifest):
        nonlocal built_in_ids
        if row.get("origin") == "local":
            row["source_bound"] = True
            return
        origin = manifest.get("source") if isinstance(manifest, dict) else None
        origin = origin if isinstance(origin, dict) else {}
        target_sid, expected_repo = target_source_and_repo(row, origin)
        if not row.get("source_bound"):
            if not row.get("trusted"):
                _bind_by_evidence(row, manifest, origin, state)
                return
            # Only an official source ever made an install trusted.
            row["source_bound"] = True
            row["source_id"] = target_sid
        if not (row.get("trusted") or row.get("demoted_commit")):
            return
        if built_in_ids is None:
            built_in_ids = _built_in_provider_ids()
        shadows = str(provider_id) in built_in_ids
        origin_repo = origin.get("repo")
        # Legacy RC plugin installs carry repo == OFFICIAL_CATALOG_REPO until updated from official_plugins.
        if (
            origin_repo == OFFICIAL_CATALOG_REPO
            and target_sid == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
        ):
            check_ancestry = _ancestry_for(ancestry, OFFICIAL_CATALOG_SOURCE_ID)
        elif origin_repo == expected_repo:
            check_ancestry = _ancestry_for(ancestry, target_sid)
        else:
            if row.get("trusted"):
                _demote_installation(row, _FOREIGN_REPO_NOTE, shadows, for_commit=False)
            return
        verdict, reason = check_ancestry.check(origin.get("commit"))
        if verdict is None:
            return
        if verdict and row.get("demoted_commit"):
            row.update(
                trusted=True,
                source_id=target_sid,
                demoted_commit=False,
                trust_note=None,
            )
        elif not verdict and row.get("trusted"):
            _demote_installation(
                row, _commit_demotion_note(reason), shadows, for_commit=True
            )

    for provider_id, row in (state.get("installations") or {}).items():
        if not isinstance(row, dict):
            continue
        staged = row.get("staged_manifest")
        active = row.get("manifest")
        recheck(provider_id, row, staged if isinstance(staged, dict) else active)
        previous = row.get("previous_source")
        if (
            isinstance(staged, dict)
            and isinstance(previous, dict)
            and (previous.get("trusted") or previous.get("demoted_commit"))
        ):
            recheck(provider_id, previous, active)
        elif isinstance(staged, dict) and not isinstance(previous, dict):
            release = _release_slots(state, provider_id).get(releases.ACTIVE)
            origin = active.get("source") if isinstance(active, dict) else None
            rel_sid = release.source_id if release is not None else None
            origin_repo = origin.get("repo") if isinstance(origin, dict) else None
            if (
                _active_release_owned(state, row, release)
                and release is not None
                and is_official_catalog_source(rel_sid)
                and release.origin == "catalog"
                and isinstance(origin, dict)
                and origin.get("trusted") is True
                and origin_repo
                in (
                    official_catalog_repo_for(rel_sid),
                    OFFICIAL_CATALOG_REPO
                    if rel_sid == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
                    else official_catalog_repo_for(rel_sid),
                )
            ):
                check_sid = (
                    OFFICIAL_CATALOG_SOURCE_ID
                    if origin_repo == OFFICIAL_CATALOG_REPO
                    else rel_sid
                )
                verdict, reason = _ancestry_for(ancestry, check_sid).check(
                    origin.get("commit")
                )
                if verdict is not None:
                    previous = {
                        "source_id": rel_sid,
                        "origin": "catalog",
                        "source_bound": True,
                        "trusted": verdict,
                    }
                    if not verdict:
                        if built_in_ids is None:
                            built_in_ids = _built_in_provider_ids()
                        _demote_installation(
                            previous,
                            _commit_demotion_note(reason),
                            str(provider_id) in built_in_ids,
                            for_commit=True,
                        )
                    row["previous_source"] = previous


def _normalize_catalog_manifest(
    manifest: dict[str, Any], source: dict[str, Any], commit: str
) -> dict[str, Any]:
    normalized = dict(manifest)
    manifest_source = dict(normalized.get("source") or {})
    manifest_source.setdefault("type", "github")
    manifest_source.setdefault("catalog_url", source.get("url"))
    manifest_source["commit"] = commit
    manifest_source["trusted"] = bool(source.get("trusted", False))
    source_id = source.get("id")
    if is_official_catalog_source(source_id):
        manifest_source["repo"] = official_catalog_repo_for(source_id)
    normalized["source"] = manifest_source
    return normalized


def _rejected_plugin(
    source: dict[str, Any], manifest: dict[str, Any], reason: str
) -> dict[str, Any]:
    """The job-details record of a plugin manifest the refresh did not store."""
    provider_id = manifest.get("id")
    version = manifest.get("version")
    return {
        "source": source["name"],
        "provider_id": provider_id if isinstance(provider_id, str) else None,
        "version": version if isinstance(version, str) else None,
        "reason": reason,
    }


def _hold_unsigned_ref_to_the_latch(
    state: dict[str, Any], source: dict[str, Any]
) -> None:
    """Once a signed channel has latched, a ref that reads no signed channel is not trusted."""
    source_id = source.get("id") or OFFICIAL_CATALOG_SOURCE_ID
    if official_catalog_is_fork_for(source_id):
        return
    if catalog_feed.feed_channel(source.get("dev_ref")) is not None:
        return
    if any(
        catalog_feed.stored_record(state, channel, source_id).latched
        for channel in (catalog_feed.CHANNEL_MAIN, catalog_feed.CHANNEL_BETA)
    ):
        source["trusted"] = False
        source["trust_reason"] = "unsigned ref on a host that requires signed catalogs"


def _note_catalog_signature(
    state: dict[str, Any],
    source: dict[str, Any],
    feed,
    accepted: dict[str, catalog_feed.ChannelRecord],
    revocation_lists: dict[str, revocation.ChannelList] | None = None,
) -> None:
    """Record on the official source and in the state document what its signature check came to."""
    source_id = source.get("id") or OFFICIAL_CATALOG_SOURCE_ID
    if feed is None:
        source["catalog_signature"] = catalog_feed.SIGNATURE_LEGACY
        source["signature_verified"] = False
        source["catalog_channel"] = catalog_feed.feed_channel(source.get("dev_ref"))
        source["catalog_expires_at"] = None
        source.pop("catalog_signed_version", None)
        source.pop("catalog_key_file_version", None)
        source.pop("catalog_signed_commit", None)
        return
    source["catalog_signature"] = catalog_feed.SIGNATURE_VERIFIED
    source["signature_verified"] = True
    source["catalog_channel"] = feed.channel
    source["catalog_signed_version"] = feed.result.signed_version
    source["catalog_key_file_version"] = feed.result.key_file_version
    source["catalog_expires_at"] = catalog_feed._iso(feed.result.expires)
    source["catalog_signed_commit"] = feed.source_commit
    entries = revocation.parse(feed.catalog.get(revocation.FIELD_NAME))
    source[revocation.RECORD_KEY] = revocation.to_record(
        source.get(revocation.RECORD_KEY),
        feed.channel,
        feed.result.signed_version,
        entries,
    )
    if revocation_lists is not None:
        revocation_lists[feed.channel] = revocation.ChannelList(
            feed.result.signed_version, entries
        )
    if feed.may_advance_state:
        accepted[feed.channel] = catalog_feed.record_accepted(
            state, feed, catalog_feed.current_time(), source_id=source_id
        )
        catalog_feed.clear_refusal(state, feed.channel, source_id=source_id)


def _store_transport(state: dict[str, Any]) -> None:
    """Put what the transport has learnt about each origin into ``state``, inside the write that holds it.

    The process record is authoritative once it has been restored, so it is stored as it is: a restriction
    lifted by a success stays lifted after a restart. Nothing is written while the transport has learnt
    nothing and the state holds nothing.
    """
    record = transport.export_state()
    if any(record.values()) or "transport" in state:
        state["transport"] = record


def _persist_transport() -> None:
    """The same, for a caller that is not inside a state write (an install): one write, only when the
    stored section differs. A failure is logged and goes no further."""
    try:
        if not _fallback_setting_on():
            return
        record = transport.export_state()
        held = load_state().get("transport")
        if (not any(record.values()) and held is None) or record == held:
            return
        mutate_state(lambda state: _store_transport(state))
    except Exception:
        # What the transport learnt is kept in memory too, so a failed write costs a restart's memory only.
        logging.getLogger(__name__).warning(
            "The Provider Hub could not store what it learnt about its catalog origins",
            exc_info=True,
        )


def _entry_matches_official_repo(
    entry: dict[str, Any], expected_repo: str = OFFICIAL_CATALOG_REPO
) -> bool:
    """True unless a stored entry already names a different source repository than ``expected_repo``."""
    manifest = entry.get("manifest")
    if not isinstance(manifest, dict):
        return True
    manifest_source = manifest.get("source")
    if not isinstance(manifest_source, dict):
        return True
    repo = manifest_source.get("repo")
    return not isinstance(repo, str) or repo == expected_repo


def catalog_parser_capability_stamp() -> str:
    """Fingerprint of host version, registered plugin kinds/APIs, and manifest parser capabilities."""
    from . import plugin_manifest as _plugin_manifest

    kinds_payload = {name: sorted(get_kind(name).kind_apis) for name in known_kinds()}
    payload = {
        "bazarr_version": os.environ.get("BAZARR_VERSION") or "",
        "kinds": kinds_payload,
        "permissions": sorted(_plugin_manifest.PERMISSIONS),
        "setting_types": sorted(_plugin_manifest.SETTING_TYPES),
        "runtime_combinations": sorted(
            f"{a}:{b}" for a, b in _plugin_manifest.RUNTIME_COMBINATIONS
        ),
        "media_panel_types": sorted(_plugin_manifest.MEDIA_PANEL_TYPES),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def refresh_catalog(
    source_ids: set[str] | None = None, checkpoint=None, force: bool = False
) -> dict[str, Any]:
    """Refresh catalog sources. When ``source_ids`` is given, only those source ids
    are fetched (e.g. the startup migration refreshes only the official sources so an
    unrelated slow/broken third-party source can't delay boot); otherwise all are.

    ``checkpoint(message)`` runs before each source is fetched and raises
    ProviderHubStopped when the job was stopped. The whole refresh is one state
    write, so a stop leaves the catalog exactly as it was. When ``force`` is
    True, every matching source is re-fetched and re-parsed even when its
    advertised commit matches ``resolved_commit``.
    """
    with record_job("refresh_catalog", target_kind="system") as job:

        def refresh(state: dict[str, Any]) -> dict[str, Any]:
            now = utcnow_iso()
            parser_stamp = catalog_parser_capability_stamp()
            entries = state.setdefault("catalog_entries", {})
            refreshed_sources = set()
            refreshed_entry_keys = set()
            entries_count = 0
            sources_count = 0
            failed_sources: list[str] = []
            rejected_plugins: list[dict[str, Any]] = []
            accepted_feeds_by_source: dict[
                str, dict[str, catalog_feed.ChannelRecord]
            ] = {}
            revocation_lists_by_source: dict[
                str, dict[str, revocation.ChannelList]
            ] = {}
            ancestries = {
                sid: _OfficialAncestry(state, official_catalog_repo_for(sid))
                for sid in OFFICIAL_CATALOG_SOURCE_IDS
            }

            def note_advertisement(owner: str, repo: str, refs: dict[str, str]) -> None:
                for anc in ancestries.values():
                    anc.note_advertisement(owner, repo, refs)

            if _fallback_setting_on():
                transport.restore_state(state.get("transport"))
            for source_key, source in (state.get("catalog_sources") or {}).items():
                if not isinstance(source, dict):
                    continue
                if source_ids is not None and source.get("id") not in source_ids:
                    continue
                if checkpoint is not None:
                    checkpoint(
                        f"Fetching {source.get('name') or source.get('id') or 'a catalog source'}"
                    )
                sources_count += 1
                source["last_attempted_at"] = now
                previous_commit = source.get("resolved_commit")
                source_id = source.get("id") or source["name"]
                is_official = is_official_catalog_source(source_key)
                skip_commit = None
                stored_entries = [
                    entry
                    for entry in entries.values()
                    if isinstance(entry, dict) and entry.get("source") == source_id
                ]
                parser_matches = (
                    source.get("parser_capability_stamp") == parser_stamp
                    and int(source.get("rejected_plugins_count") or 0) == 0
                )
                if (
                    not force
                    and parser_matches
                    and isinstance(previous_commit, str)
                    and stored_entries
                    and all("catalog_list" in entry for entry in stored_entries)
                ):
                    if not is_official:
                        if not dev_source.is_dev_source(source_key, source):
                            skip_commit = previous_commit
                    elif (
                        not source.get("dev_ref")
                        and source.get("trusted") is True
                        and all(
                            _entry_matches_official_repo(
                                entry, official_catalog_repo_for(source_key)
                            )
                            for entry in stored_entries
                        )
                        and (
                            official_catalog_is_fork_for(source_key)
                            or not catalog_feed.signed_feed_enabled(source_key)
                            or (
                                source.get("catalog_signature")
                                and not source.get("signed_feed_retry")
                                and not _revocations_stale(
                                    state,
                                    (catalog_feed.CHANNEL_MAIN,),
                                    source_id=source_key,
                                )
                                and source.get("catalog_channel")
                                == catalog_feed.CHANNEL_MAIN
                                and catalog_feed.supply_refusal(state, source) is None
                            )
                        )
                    ):
                        try:
                            url_ref = _parse_github_file_url(source["url"])[2]
                        except CatalogSourceError:
                            url_ref = None
                        if url_ref in _TRUSTED_BRANCHES:
                            skip_commit = previous_commit
                from_floor = False
                feed = None
                served = _Served() if is_official else None
                source_ancestry = ancestries[source_key] if is_official else None
                try:
                    if is_official:
                        catalog, commit, feed = _fetch_official_catalog(
                            source,
                            state,
                            source_ancestry,
                            unchanged_commit=skip_commit,
                            advertisement_sink=note_advertisement,
                            served=served,
                        )
                    else:
                        catalog, commit = _fetch_github_catalog(
                            source["url"],
                            override_ref=source.get("dev_ref"),
                            unchanged_commit=skip_commit,
                            advertisement_sink=note_advertisement,
                        )
                    source["resolved_commit"] = commit
                    source["last_checked_at"] = now
                    source["last_error"] = None
                    floor.clear_seed(source)
                    if is_official:
                        _note_served(source, served)
                except Exception as error:
                    if served is not None and served.failure is not None:
                        source["last_failure"] = served.failure
                    if is_official and isinstance(error, catalog_feed.FeedRefused):
                        refused_channel = catalog_feed.feed_channel(
                            source.get("dev_ref")
                        )
                        if refused_channel is not None:
                            mirrored = catalog_feed.record_refusal(
                                state,
                                refused_channel,
                                error,
                                catalog_feed.current_time(),
                                source_id=source_key,
                            )
                            if mirrored is not None:
                                source_feeds = accepted_feeds_by_source.setdefault(
                                    source_key, {}
                                )
                                source_feeds[refused_channel] = catalog_feed._larger(
                                    source_feeds.get(refused_channel), mirrored
                                )
                    source["last_error"] = refusal_text(
                        _catalog_source_error_message(error)
                    )
                    failed_sources.append(source.get("name") or source.get("id") or "?")
                    seeded = (
                        floor.seed_candidate(source, entries)
                        if (
                            is_official and not official_catalog_is_fork_for(source_key)
                        )
                        else None
                    )
                    if seeded is None:
                        continue
                    catalog, commit = seeded
                    from_floor = True
                if catalog is None:
                    if is_official:
                        _set_official_trust(
                            source, commit, previous_commit, source_ancestry
                        )
                    entries_count += sum(
                        1
                        for entry in entries.values()
                        if isinstance(entry, dict) and entry.get("source") == source_id
                    )
                    continue
                refreshed_sources.add(source_id)
                entry_commit = feed.source_commit if feed is not None else commit

                if is_official:
                    if from_floor:
                        floor.trust_source(source)
                    else:
                        _set_official_trust(
                            source, commit, previous_commit, source_ancestry
                        )
                        _hold_unsigned_ref_to_the_latch(state, source)
                        _note_catalog_signature(
                            state,
                            source,
                            feed,
                            accepted_feeds_by_source.setdefault(source_key, {}),
                            revocation_lists_by_source.setdefault(source_key, {}),
                        )
                        if served is not None and served.signed_unreadable:
                            source["signed_feed_retry"] = True
                        else:
                            source.pop("signed_feed_retry", None)
                    published_ids = set()
                source_rejected_start = len(rejected_plugins)
                claimed_kinds: dict[str, set[str]] = {}
                for item in catalog.get("providers", []):
                    if not isinstance(item, dict):
                        continue
                    manifest = (
                        item.get("manifest")
                        if isinstance(item.get("manifest"), dict)
                        else item
                    )
                    if not isinstance(manifest, dict):
                        continue
                    manifest = _normalize_catalog_manifest(
                        manifest, source, entry_commit
                    )
                    provider_id = manifest_provider_id(manifest)
                    version = manifest.get("version") or item.get("version")
                    if not provider_id or not version:
                        continue
                    # A schema 2 manifest is a plugin, so it is listed in the plugins list only.
                    if manifest.get("schema_version") == 2:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, PLUGIN_IN_PROVIDERS_LIST_REASON
                            )
                        )
                        continue
                    key = f"{source['name']}:{CATALOG_LIST_PROVIDERS}:{provider_id}:{version}"
                    source_id = source.get("id") or source["name"]
                    entries[key] = {
                        "source": source_id,
                        "source_name": source["name"],
                        "provider_id": provider_id,
                        "name": manifest.get("name") or item.get("name") or provider_id,
                        "version": version,
                        "trusted": bool(source.get("trusted", False)),
                        "manifest": manifest,
                        "resolved_commit": entry_commit,
                        "catalog_list": CATALOG_LIST_PROVIDERS,
                    }
                    refreshed_entry_keys.add(key)
                    entries_count += 1
                    claimed_kinds.setdefault(provider_id, set()).add(
                        catalog_kind_of(entries[key])
                    )
                    if is_official:
                        published_ids.add(str(provider_id))
                plugins = catalog.get("plugins")
                plugin_claims: list[dict[str, Any]] = []
                for item in plugins if isinstance(plugins, list) else []:
                    if not isinstance(item, dict):
                        continue
                    manifest = (
                        item.get("manifest")
                        if isinstance(item.get("manifest"), dict)
                        else item
                    )
                    if not isinstance(manifest, dict):
                        continue
                    try:
                        manifest = _normalize_catalog_manifest(
                            manifest, source, entry_commit
                        )
                        parsed = parse_plugin_manifest(manifest)
                    except ManifestValidationError as error:
                        rejected_plugins.append(
                            _rejected_plugin(source, manifest, refusal_text(error))
                        )
                        continue
                    except Exception:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, PLUGIN_MANIFEST_UNREADABLE_REASON
                            )
                        )
                        continue
                    if parsed.schema_version != 2:
                        continue
                    provider_id = manifest_provider_id(manifest)
                    if is_official:
                        published_ids.add(provider_id)
                    claimed_kinds.setdefault(provider_id, set()).add(parsed.kind)
                    # The kind checks run after the id and kind are recorded, so a refused
                    # plugin still reserves its id and counts toward the kind conflict rule.
                    kind = kind_for_api(parsed.kind_api)
                    if kind is None:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, PLUGIN_KIND_UNKNOWN_REASON
                            )
                        )
                        continue
                    if kind.name != parsed.kind:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, PLUGIN_KIND_MISMATCH_REASON
                            )
                        )
                        continue
                    if (
                        kind.name != SUBTITLE_PROVIDER
                        and is_official
                        and source.get("trusted") is not True
                    ):
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, NEW_KIND_OFFICIAL_ONLY_REASON
                            )
                        )
                        continue
                    try:
                        kind.validate_manifest(
                            manifest, trusted=bool(source.get("trusted", False))
                        )
                    except ManifestValidationError:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, manifest, PLUGIN_KIND_REFUSED_REASON
                            )
                        )
                        continue
                    plugin_claims.append(
                        {
                            "manifest": manifest,
                            "provider_id": provider_id,
                            "version": manifest.get("version"),
                        }
                    )
                # One id names one plugin of one kind. When the two lists claim an id with
                # different kinds, every plugin claim for that id is rejected.
                accepted = []
                for claim in plugin_claims:
                    if len(claimed_kinds[claim["provider_id"]]) > 1:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source, claim["manifest"], PLUGIN_KIND_CONFLICT_REASON
                            )
                        )
                    else:
                        accepted.append(claim)
                listed = Counter(
                    (claim["provider_id"], claim["version"]) for claim in accepted
                )
                for claim in accepted:
                    provider_id, version = claim["provider_id"], claim["version"]
                    if listed[(provider_id, version)] > 1:
                        rejected_plugins.append(
                            _rejected_plugin(
                                source,
                                claim["manifest"],
                                PLUGIN_VERSION_REPEATED_REASON,
                            )
                        )
                        continue
                    key = f"{source['name']}:{CATALOG_LIST_PLUGINS}:{provider_id}:{version}"
                    entries[key] = {
                        "source": source_id,
                        "source_name": source["name"],
                        "provider_id": provider_id,
                        "name": claim["manifest"].get("name") or provider_id,
                        "version": version,
                        "trusted": bool(source.get("trusted", False)),
                        "manifest": claim["manifest"],
                        "resolved_commit": entry_commit,
                        "catalog_list": CATALOG_LIST_PLUGINS,
                    }
                    refreshed_entry_keys.add(key)
                    entries_count += 1
                if from_floor:
                    floor.mark_seeded(
                        source, entries, refreshed_entry_keys, commit, now
                    )
                source["parser_capability_stamp"] = parser_stamp
                source["rejected_plugins_count"] = (
                    len(rejected_plugins) - source_rejected_start
                )
                if is_official and source["trusted"]:
                    source["provider_ids"] = sorted(published_ids)
            for key, entry in list(entries.items()):
                if not isinstance(entry, dict):
                    continue
                if entry.get("source") in refreshed_sources:
                    if key not in refreshed_entry_keys:
                        del entries[key]
            if source_ids is None or bool(
                OFFICIAL_CATALOG_SOURCE_IDS & set(source_ids)
            ):
                _recheck_installed_trust(state, ancestries)
                _hold_revoked_installations(
                    state, ancestries.get(OFFICIAL_CATALOG_SOURCE_ID)
                )
            if _fallback_setting_on():
                _store_transport(state)
            ok_sources = sources_count - len(failed_sources)
            return {
                "refreshed_at": now,
                "sources": sources_count,
                "entries": entries_count,
                "sources_ok": ok_sources,
                "failed_sources": failed_sources,
                "rejected_plugins": rejected_plugins,
                "accepted_feeds": {
                    sid: feeds
                    for sid, feeds in accepted_feeds_by_source.items()
                    if feeds
                },
                "revocation_lists": {
                    sid: rlists
                    for sid, rlists in revocation_lists_by_source.items()
                    if rlists
                },
            }

        # The fetches above run inside this mutation, so a lost race must not
        # run it again: it fails with a conflict and the refresh is retried.
        result = mutate_state(refresh, retry_on_conflict=False)
        try:
            from .registry import revoke_inactive_host_calls

            revoke_inactive_host_calls()
        except Exception:
            logging.getLogger(__name__).exception(
                "Provider Hub: could not revoke host capabilities after the refresh"
            )
        try:
            enforce_revocations_live()
        except Exception:
            logging.getLogger(__name__).exception(
                "Provider Hub: could not stop the releases the refresh revoked"
            )
            try:
                ask_restart_for_unstopped()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Provider Hub: could not ask for the restart that stops them"
                )
        for sid, feeds in result["accepted_feeds"].items():
            catalog_feed.write_counter_file(feeds, source_id=sid)
        for sid, rlists in result["revocation_lists"].items():
            revocation.write_mirror(rlists, source_id=sid)
        sources_count = result["sources"]
        entries_count = result["entries"]
        ok_sources = result["sources_ok"]
        failed_sources = result["failed_sources"]
        if failed_sources:
            summary = (
                f"Refreshed {ok_sources}/{sources_count} sources, "
                f"{entries_count} entries. Failed: {', '.join(failed_sources)}"
            )
        else:
            summary = f"Refreshed {sources_count} source(s), {entries_count} entries"
        job.update(
            message=summary,
            details={
                "sources_total": sources_count,
                "sources_ok": ok_sources,
                "sources_failed": failed_sources,
                "entries": entries_count,
                "rejected_plugins": result["rejected_plugins"],
            },
        )
        return {
            "refreshed_at": result["refreshed_at"],
            "sources": sources_count,
            "entries": entries_count,
        }


def _manifest_secret_fields(installation: dict[str, Any]) -> set[str]:
    """The secret fields of an installation's current manifest. The field
    list itself comes from the one shared helper the settings registry uses
    (`secret_fields` and `secret: true` by the same rule the frontend
    renders a password input by), so the three copies cannot drift."""
    manifest = installation.get("manifest")
    if not isinstance(manifest, dict):
        manifest = installation.get("staged_manifest")
    if not isinstance(manifest, dict):
        return set()
    from secret_store.registry import manifest_secret_fields

    return manifest_secret_fields(manifest)


def _retained_secret_fields(
    provider_id: Any, state: dict[str, Any] | None = None
) -> set[str]:
    """Fields the persisted registry still calls secrets for this provider,
    on top of the current manifest's own.

    A newer version can drop a field from its schema while the stored
    value survives in state.json; the persisted registration keeps that
    value covered (redacted in the API, kept out of the worker config)
    rather than letting a schema change expose it.

    `state`, when the caller already holds the loaded state.json, is used
    instead of reading the file again: the admission gate walks every
    provider on every call, and re-reading the file per installation was
    most of its cost."""
    fields = set()
    provider_id = str(provider_id or "").lower()
    if not provider_id:
        return fields
    prefix = f"{provider_id}."
    try:
        from secret_store.registry import plugin_secret_paths

        for path in plugin_secret_paths():
            if path.startswith(prefix) and "." not in path[len(prefix) :]:
                fields.add(path[len(prefix) :])
    except Exception:
        logging.getLogger(__name__).exception(
            "Unable to read the registered plugin secret paths for %s", provider_id
        )
    try:
        if state is None:
            from .state import load_state

            state = load_state()
        # The persisted set is read through the shared persisted-path
        # validator, the same one the boot loader uses: a malformed value
        # is skipped until the state is repaired rather than costing the
        # retained coverage of the valid entries, and an entry that never
        # matched the persisted path shapes never reaches a field name.
        from secret_store.registry import _valid_persisted_paths

        for path in _valid_persisted_paths(state.get("plugin_secret_paths")):
            if path.startswith(prefix) and "." not in path[len(prefix) :]:
                fields.add(path[len(prefix) :])
    except Exception:
        logging.getLogger(__name__).exception(
            "Unable to read the persisted plugin secret paths for %s", provider_id
        )
    return fields


def _encrypt_secret_value(value: Any) -> Any:
    """Encrypt a secret for storage, or raise: a credential that cannot be
    encrypted is not stored. Failing open here would put plaintext into
    state.json whenever the master key is broken."""
    if not isinstance(value, str) or not value:
        return value
    from secret_store import encrypt_secret
    from secret_store.crypto import persist_master_key

    # The master key is durable before any ciphertext is committed. Without
    # this the runtime update path could store ciphertext under a key that
    # exists only in memory, and a failing settings write would leave a
    # credential no restart can ever decrypt. A persistence failure raises
    # and becomes the caller's could-not-be-encrypted refusal.
    persist_master_key()
    return encrypt_secret(value)


def _decrypt_secret_value(value: Any) -> Any:
    """Decrypt a stored secret, or raise: a value that will not decrypt is
    never handed out as the credential. Failing open here sent the stored
    ciphertext to the provider as if it were the key. An empty collection
    reads as an empty string: a leftover [] or {} is an absent credential,
    not a value the plugin's setup logic can treat as present."""
    if isinstance(value, (list, dict)) and not value:
        return ""
    if not isinstance(value, str) or not value:
        return value
    from secret_store import decrypt_secret

    return decrypt_secret(value)


# The installation last_error for a stored credential that will not decrypt.
# The provider is left out of searches until the credential is re-entered.
DECRYPT_FAILED_MESSAGE = "Stored credential could not be decrypted; re-enter it"


def _plugin_secret_paths(provider_id, *manifests) -> set[str]:
    """The `provider_id.field` registry paths for a plugin's manifests."""
    paths = set()
    for manifest in manifests:
        if not isinstance(manifest, dict):
            continue
        for field in _manifest_secret_fields({"manifest": manifest}):
            paths.add(f"{str(provider_id).lower()}.{field.lower()}")
    return paths


def _persist_plugin_secret_paths(
    state: dict[str, Any], provider: dict[str, Any]
) -> set[str]:
    """Add the plugin's secret paths to the persisted set in `state` and
    register them in the live secret store.

    Called inside the state mutation on install, update and configuration
    change, so the paths survive the removal of the plugin that owns them,
    and in the live registry so the running process covers the plugin's
    secrets without a restart."""
    provider_id = provider.get("provider_id") if isinstance(provider, dict) else None
    if not provider_id:
        return set()
    paths = _plugin_secret_paths(
        provider_id, provider.get("manifest"), provider.get("staged_manifest")
    )
    if not paths:
        return set()
    # The persisted set is read through the shared persisted-path
    # validator, the same one the boot loader uses: a value that is not a
    # list (a number a broken state left behind, which a boot that
    # discovers nothing never repairs) must neither break the
    # registration nor ride along, and the write repairs the set to the
    # valid union.
    from secret_store.registry import _valid_persisted_paths

    known = _valid_persisted_paths(state.get("plugin_secret_paths"))
    state["plugin_secret_paths"] = sorted(known | paths)
    try:
        from secret_store.registry import register_plugin_secret_paths

        register_plugin_secret_paths(paths)
    except Exception:
        logging.getLogger(__name__).exception(
            "Unable to register the plugin secret paths for %s", provider_id
        )
    return paths


def _secret_descriptor(stored_value: Any) -> dict[str, Any]:
    """The write-only descriptor for one stored secret value."""
    descriptor: dict[str, Any] = {"configured": False}
    if not isinstance(stored_value, str) or not stored_value:
        return descriptor
    descriptor["configured"] = True
    try:
        plaintext = _decrypt_secret_value(stored_value)
    except Exception:
        descriptor["decrypt_failed"] = True
        return descriptor
    from secret_store.migration import LAST_FOUR_MIN_LENGTH

    if isinstance(plaintext, str) and len(plaintext) >= LAST_FOUR_MIN_LENGTH:
        descriptor["last_four"] = plaintext[-4:]
    return descriptor


def _capability_report(installation: dict[str, Any]) -> list[dict[str, Any]]:
    """Which host capabilities the plugin declares and whether each is ready, for its card. Never raises."""
    try:
        from .capabilities import binding_report

        return binding_report(installation)
    except Exception:
        logging.getLogger(__name__).exception(
            "Unable to report the capabilities of %s", installation.get("provider_id")
        )
        return []


def needs_restart(installation: dict[str, Any]) -> bool:
    """Whether the change waiting on this installation takes effect only once Bazarr+ restarts.

    A change is waiting while ``pending_restart`` is set; it needs a restart when a restart-fallback condition
    is recorded on the row (waiting removal, failed live detach/revoke, waiting worker data cleanup, or a
    migration install) or when its kind attaches on restart.
    """
    if not installation.get("pending_restart"):
        return False
    if (
        installation.get("state") == "removed"
        or installation.get("revoked_restart")
        or installation.get("detach_failed")
        or installation.get("data_worker_cleanup_pending")
        or installation.get("data_activation_waiting")
        or installation.get("migration_install") is not None
    ):
        return True
    try:
        return get_kind(kind_of(installation)).attach_policy == ATTACH_ON_RESTART
    except UnknownKindError:
        return True


def _redact_installation(installation: dict[str, Any]) -> dict[str, Any]:
    redacted = dict(installation)
    if redacted.pop(releases.STAGED_ROLLBACK, None) and redacted.get("staged_version"):
        redacted["staged_action"] = "rollback"
    redacted.pop(_PENDING_ROLLBACK_HOOK, None)
    redacted.pop(release_settings.RETAINED, None)
    redacted.pop("active_data_key", None)
    _clear_staged_data(redacted)
    redacted.pop("delete_release_data", None)
    redacted.pop("data_worker_cleanup_pending", None)
    redacted.pop("translator_cleanup_pending", None)
    redacted.pop("translator_removal_rollback", None)
    redacted.pop("previous_source", None)
    provider_id = redacted.get("provider_id")
    if provider_id:
        # enabled_providers in config.yaml is the source of truth; the stored
        # field on the hub row is a stale shadow we don't trust on read.
        redacted["enabled"] = get_kind(kind_of(redacted)).is_enabled(redacted)
        redacted["needs_restart"] = needs_restart(redacted)
    needs = _capability_report(redacted)
    if needs:
        redacted["capabilities"] = needs
    config = redacted.get("config")
    if not isinstance(config, dict):
        return redacted
    # The current manifest's secret fields plus every field the persisted
    # registry still calls a secret: a value retained after a schema change
    # stays redacted instead of becoming visible again.
    secret_fields = _manifest_secret_fields(redacted) | _retained_secret_fields(
        provider_id
    )
    redacted_config = dict(config)
    descriptors = {}
    for field in sorted(secret_fields):
        # Write-only: an empty value plus the descriptor, never the stored
        # value and never a placeholder a caller might echo back as real.
        redacted_config[field] = ""
        descriptors[field] = _secret_descriptor(config.get(field))
    for stored_key in sorted(key for key in config if isinstance(key, str)):
        if stored_key != stored_key.lower() and stored_key.lower() in secret_fields:
            # A mixed-case alias of a secret field never comes back either:
            # the value is the credential's, whatever spelling an earlier
            # write left it under, until the next boot or update
            # canonicalizes it away.
            redacted_config[stored_key] = ""
    if descriptors:
        redacted_config[SECRET_DESCRIPTORS_KEY] = descriptors
    redacted["config"] = redacted_config
    return redacted


def _effective_installation_config(
    installation: dict[str, Any], state: dict[str, Any] | None = None
) -> tuple[dict[str, Any], set[str]]:
    """The decrypted config for the worker, plus the set of secret fields
    whose stored value would not decrypt.

    Fail closed: an undecryptable field is omitted from the config (never
    handed out as the credential), and its name is returned so the caller
    can leave the provider out of searches and say why. A registered
    secret the ACTIVE schema no longer declares is left out entirely: the
    plugin stopped reading it, a retained credential does not travel to
    the worker as ordinary config, and a staged schema that still
    declares it cannot put it there ahead of the activation. A retained
    field counts as undecryptable only when the active schema declares
    it: ciphertext of a field the plugin no longer reads withholds
    nothing the plugin needs, so it must not block the provider either.

    `state` spares the caller's own load_state pass-through; see
    _retained_secret_fields."""
    config = installation.get("config")
    if not isinstance(config, dict):
        return {}, set()
    retained = _retained_secret_fields(installation.get("provider_id"), state)
    active_manifest = installation.get("manifest")
    if not isinstance(active_manifest, dict):
        active_manifest = {}
    from secret_store.registry import manifest_secret_fields

    secret_fields = manifest_secret_fields(active_manifest) | retained
    effective = provider_kind.visible_hub_config(config, active_manifest, retained)
    undecryptable = set()
    for field in secret_fields:
        if field in effective:
            try:
                effective[field] = _decrypt_secret_value(effective[field])
            except Exception:
                del effective[field]
                undecryptable.add(field)
    return effective, undecryptable


_ABSENT = object()


def _restore_after_refused_update(provider_id: str, changes, restore) -> None:
    try:
        left = restore(changes)
    except Exception:
        logging.getLogger(__name__).exception(
            "Provider Hub: could not put %s back after a refused update", provider_id
        )
        return
    if left:
        logging.getLogger(__name__).warning(
            "Provider Hub: %s changed again after a refused update, so %s was left as the newer write set it",
            provider_id,
            ", ".join(sorted(left)),
        )


def note_switched_providers(switched_on: set[str], switched_off: set[str]) -> None:
    """Update what held-back providers show, once a settings save has switched some on or off.

    Called after the save has released its settings locks, because it takes the state lock, which the Hub's
    own switch takes first. A held-back provider that is now on shows its reason; one that is now off loses
    it. Any other error is left alone."""
    if not switched_on and not switched_off:
        return

    def apply(state: dict[str, Any]) -> None:
        for provider_id, row in (state.get("installations") or {}).items():
            if (
                not isinstance(row, dict)
                or not row.get("blocked")
                or not row.get("blocked_reason")
            ):
                continue
            if provider_id in switched_on:
                row["last_error"] = _held_error(state, str(provider_id), row)
            elif (
                provider_id in switched_off
                and row.get("last_error") == row["blocked_reason"]
                and not row.get("revoked")
            ):
                # A revoked release keeps saying why, switched on or off.
                row["last_error"] = None

    mutate_state(apply)


def switch_on_refusal(name: str, needs: list[str]) -> str:
    """Why a plugin cannot be switched on: what it needs is not running."""
    return f"{name} needs {', '.join(needs)}, which is not running, so it cannot be switched on."


def _held_error(state: dict[str, Any], provider_id: str, row: dict[str, Any]) -> Any:
    """The error a held-back plugin shows once it is switched on: why it is held, or, for a revoked release
    whose safe update is staged, that the update takes over at the next restart."""
    found = None
    if row.get("revoked") and row.get("staged_version"):
        found = revocation.lookup(
            _revocations(state), provider_id, row.get("active_version")
        )
    if found is None:
        return row.get("blocked_reason")
    return _revocation_text(
        revocation.held_back,
        found,
        row.get("name") or provider_id,
        row.get("active_version"),
        revocation.STAGED,
    )


def revoked_switch_on_refusal(
    provider_id: str, state: dict[str, Any] | None = None
) -> str | None:
    """Why a plugin cannot be switched on: the official catalog revoked the release it would run, or None.

    A revoked plugin whose staged update is not revoked may be switched on only once the boot has held the
    revoked release back, because from then on it cannot run and the staged update takes over at the next
    restart. Until then the revoked release is still registered and unblocked, and switching it on would let
    it run, so the person is told to restart first.
    """
    state = state if state is not None else load_state()
    row = (state.get("installations") or {}).get(provider_id)
    if (
        not isinstance(row, dict)
        or not row.get("active_version")
        or row.get("state") == "removed"
    ):
        return None
    revocations = _revocations(state)
    found = revocation.lookup(revocations, provider_id, row.get("active_version"))
    if found is None:
        return None
    name = row.get("name") or provider_id
    staged = row.get("staged_version")
    if staged and revocation.lookup(revocations, provider_id, staged) is None:
        if _held_for_revocation(row):
            return None
        return _revocation_text(
            revocation.held_back,
            found,
            name,
            row.get("active_version"),
            revocation.STAGED,
        )
    return _revocation_text(
        revocation.refusal, found, name, row.get("active_version"), "switched on"
    )


def update_provider(
    provider_id: str, enabled: bool | None = None, config: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    if config is not None:
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
    if enabled is not None and not isinstance(enabled, bool):
        # A value that is not a boolean is neither on nor off, and the checks below look for exactly True.
        raise ValueError("enabled must be true or false")
    if enabled is False:
        refusal = dependent_refusal(provider_id, "switched off", enabled_only=True)
        if refusal:
            raise ValueError(refusal)
    if enabled is True:
        revoked = revoked_switch_on_refusal(provider_id)
        if revoked:
            raise ValueError(revoked)
        # What a plugin relies on has to be running before it is switched on, as at the next boot.
        rows = load_state().get("installations") or {}
        needs = closure.unmet_needs(rows).get(provider_id)
        if needs:
            name = (rows.get(provider_id) or {}).get("name") or provider_id
            raise ValueError(switch_on_refusal(name, needs))

    def _encrypt_provider_config(
        provider: dict[str, Any], config: dict[str, Any]
    ) -> dict[str, Any]:
        """The submitted config with its secrets encrypted, computed before
        anything persists. A credential that cannot be encrypted raises, and
        no part of the request survives it: not the configuration, and not
        the enabled toggle, which writes Bazarr's own settings store and
        must not stay behind on a refused update.

        The covered set is the current manifest's secret fields plus every
        field the persisted registry still calls a secret: a PATCH to a
        retained field (one a newer schema dropped) is stored encrypted
        exactly like a declared one, not written verbatim in the clear. A
        new value that is not text is refused outright: a number or a
        boolean in a secret slot is the shape an older save coerced typed
        tokens into, and accepting it would store a credential that
        neither encrypts at rest nor masks in the API.

        A key no manifest declares is refused too. The boot rule covers
        undeclared credentials by discovering and registering them, so
        accepting one here would leave it sitting in plaintext in state,
        the API response and the worker config until the next boot
        disagrees with what this write did. The route is API-only and the
        UI edits declared fields, so refusing costs no interface.

        Every submitted key is canonicalized first, to the one lowercase
        spelling manifest validation admits and the reader walks: a
        mixed-case name (API_KEY for api_key) is classified, encrypted
        and stored under the canonical name, never parked beside the
        declared field in the clear under the mixed-case spelling, where
        the redaction answering for the declared name would hand it back
        as it stood. The stored copy is canonicalized the same way, so a
        mixed-case alias an earlier version persisted never outlives the
        next update either, and a non-string scalar the alias holds moves
        as the typed text it stands for, never verbatim."""
        from secret_store.migration import _coerced_secret_text
        from secret_store.registry import (
            _manifest_field_names,
            manifest_boolean_secret_paths,
        )

        secret_fields = _manifest_secret_fields(provider) | _retained_secret_fields(
            provider_id
        )
        declared_fields = set()
        for manifest in (provider.get("manifest"), provider.get("staged_manifest")):
            if isinstance(manifest, dict):
                declared_fields |= {
                    str(field).lower() for field in _manifest_field_names(manifest)
                }
        next_config = dict(
            provider.get("config") if isinstance(provider.get("config"), dict) else {}
        )
        # The stored case variants of a credential key resolve the same
        # way the submitted ones do: the value at the canonical name is
        # the one the canonical writer exposes, so an alias beside it
        # drops as a stale duplicate, while an alias with no canonical
        # name beside it moves under the canonical name, encrypted the
        # way a submitted credential is, so the name the reader walks
        # never holds plaintext. Whatever order the config holds them
        # in, the alias never survives the update it rode in on.
        for stored_key in sorted(key for key in next_config if isinstance(key, str)):
            canonical = stored_key.lower()
            if canonical == stored_key or canonical not in secret_fields:
                continue
            if canonical in next_config:
                del next_config[stored_key]
                continue
            try:
                stored_value = next_config.pop(stored_key)
                if (
                    isinstance(stored_value, bool)
                    and f"{provider_id}.{canonical}" in manifest_boolean_secret_paths()
                ):
                    # A stored toggle under a mixed-case alias keeps its
                    # value: the manifest declares the field boolean, and
                    # stringifying its False would hand the plugin the
                    # truthy text.
                    next_config[canonical] = stored_value
                elif not isinstance(stored_value, str):
                    # A non-string scalar at the alias (a typed token an
                    # older save coerced into a number or a boolean) moves
                    # as the typed text it stands for, encrypted like a
                    # submitted credential, so the canonical secret name
                    # never holds plaintext after a write.
                    next_config[canonical] = _encrypt_secret_value(
                        _coerced_secret_text(stored_value)
                    )
                else:
                    next_config[canonical] = _encrypt_secret_value(stored_value)
            except Exception as error:
                raise ValueError(
                    "The credential could not be encrypted, so the configuration "
                    "was not saved. Check the encryption key and try again."
                ) from error
        for submitted_key, value in config.items():
            key = str(submitted_key).lower()
            if key == SECRET_DESCRIPTORS_KEY:
                # The write-only descriptor the API echoes back, never a
                # config field. Manifest validation rejects a field name
                # with a leading underscore, so this can only be an echo.
                continue
            if key in secret_fields:
                if value == SECRET_PLACEHOLDER:
                    # Kept for callers that still echo the placeholder:
                    # absent means unchanged, so this does too.
                    continue
                if value is not None and not isinstance(value, str):
                    raise ValueError(
                        f"The credential {key} must be text; the configuration "
                        "was not saved."
                    )
                # The mask text is refused, so it never replaces a stored
                # credential, the same rule the settings save applies. A
                # value equal to the stored one is not new. A short value is
                # allowed, and the scrub layer masks it as a whole token.
                try:
                    stored_value = _decrypt_secret_value(next_config.get(key))
                except Exception:
                    stored_value = None
                refusal = mask_credential_refusal(
                    f"{provider_id}.{key}", value, stored_value or None
                )
                if refusal:
                    raise ValueError(f"{refusal}; the configuration was not saved.")
                try:
                    next_config[key] = _encrypt_secret_value(value)
                except Exception as error:
                    raise ValueError(
                        "The credential could not be encrypted, so the configuration "
                        "was not saved. Check the encryption key and try again."
                    ) from error
            elif key not in declared_fields:
                raise ValueError(
                    f"The configuration field {key} is not declared by the "
                    "provider's manifest, so the configuration was not saved."
                )
            else:
                next_config[key] = value
        return next_config

    def update_installation(
        state: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        # A pure change to the document: a lost race reruns it, so it must not
        # touch Bazarr's own settings or anything else outside the state. The
        # enabled toggle's settings write happens after the commit, below.
        provider = (state.get("installations") or {}).get(provider_id)
        if not isinstance(provider, dict):
            return None

        # Encrypt and validate before anything is written, so a refused
        # configuration refuses the whole update.
        next_config = (
            _encrypt_provider_config(provider, config) if config is not None else None
        )

        previous: dict[str, Any] = {}

        def remember(key: str) -> None:
            previous[key] = copy.deepcopy(provider[key]) if key in provider else _ABSENT

        if enabled is not None:
            remember("enabled")
            provider["enabled"] = bool(enabled)
            # A plugin held back at boot says why once it is switched on, and stops saying it once it is off.
            if enabled and provider.get("blocked") and provider.get("blocked_reason"):
                remember("last_error")
                provider["last_error"] = _held_error(state, provider_id, provider)
            elif (
                not enabled
                and provider.get("blocked")
                and not provider.get("revoked")
                and provider.get("last_error") == provider.get("blocked_reason")
            ):
                remember("last_error")
                provider["last_error"] = None

        if next_config is not None:
            remember("config")
            provider["config"] = next_config
            # A re-entered credential ends the decrypt-failure note: the
            # installation stops asking for the key once its stored config
            # decrypts again.
            if provider.get("last_error") == DECRYPT_FAILED_MESSAGE:
                _effective, undecryptable = _effective_installation_config(provider)
                if not undecryptable:
                    remember("last_error")
                    provider["last_error"] = None

        state.setdefault("installations", {})[provider_id] = provider
        _persist_plugin_secret_paths(state, provider)
        written = {key: copy.deepcopy(provider.get(key, _ABSENT)) for key in previous}
        return dict(provider), (previous, written)

    def restore_previous(changes: tuple[dict[str, Any], dict[str, Any]]) -> list[str]:
        """Put back each field, and each config key, this update changed that still holds what it wrote.

        A value another writer changed since is theirs and stays. Returns what
        was left.
        """
        previous, written = changes
        left: list[str] = []

        def put_back(
            container: dict[str, Any], key: str, before: Any, after: Any, name: str
        ) -> None:
            if before is after or before == after:
                return  # this update did not change it
            if container.get(key, _ABSENT) != after:
                left.append(name)
            elif before is _ABSENT:
                container.pop(key, None)
            else:
                container[key] = copy.deepcopy(before)

        def restore(state: dict[str, Any]) -> None:
            left.clear()
            row = (state.get("installations") or {}).get(provider_id)
            if not isinstance(row, dict):
                return
            for key in previous:
                if key != "config":
                    put_back(row, key, previous[key], written[key], key)
            if "config" in previous:
                before = (
                    previous["config"] if isinstance(previous["config"], dict) else {}
                )
                after = written["config"] if isinstance(written["config"], dict) else {}
                current = row.get("config")
                if not isinstance(current, dict):
                    left.append("config")
                    return
                for name in sorted(set(before) | set(after)):
                    put_back(
                        current,
                        name,
                        before.get(name, _ABSENT),
                        after.get(name, _ABSENT),
                        f"config.{name}",
                    )

        mutate_state(restore)
        return left

    # The state lock is taken first, because a settings write reaches the
    # enabled-providers sync, which takes the config lock itself: the other
    # order would let a config save and an enable toggle wait on each other's
    # locks.
    from .state import state_write_lock

    was_enabled: bool | None = None
    now_enabled: bool | None = None
    with state_write_lock():
        if config is None:
            outcome = mutate_state(update_installation)
        else:
            # A config save follows the same destination rule the settings save
            # follows, and its check and its write share the boundary the
            # settings save commits under, the config lock: the check re-reads
            # the two stores inside it, so a settings save cannot land a token
            # between this check and this write, and this save cannot land a move
            # between the settings save's check and its write either.
            from app.config import refuse_unverified_provider_hub_config_move
            from discover.metadata import CONFIG_LOCK

            with CONFIG_LOCK:
                refuse_unverified_provider_hub_config_move(provider_id, config)
                outcome = mutate_state(update_installation)
        if outcome is None:
            return None
        provider, changes = outcome
        if enabled is not None:
            # The toggle writes Bazarr's own settings store. It runs once, after
            # the state commit is known, and a refusal puts the row back so the
            # whole update is refused, configuration included.
            kind = get_kind(kind_of(provider))
            previous, _written = changes
            before_row = {**provider, "provider_id": provider_id}
            prev_enabled_raw = previous.get("enabled", _ABSENT)
            if prev_enabled_raw is _ABSENT:
                before_row.pop("enabled", None)
            else:
                before_row["enabled"] = prev_enabled_raw
            was_enabled = bool(kind.is_enabled(before_row))
            try:
                saved = kind.set_enabled(provider, bool(enabled))
            except Exception:
                _restore_after_refused_update(provider_id, changes, restore_previous)
                raise
            if not saved:
                _restore_after_refused_update(provider_id, changes, restore_previous)
                raise ProviderHubSettingsError(
                    f"Could not {'enable' if enabled else 'disable'} {provider_id}: "
                    f"{ENABLED_PROVIDERS_NOT_SAVED}"
                )
            now_enabled = bool(
                kind.is_enabled({**provider, "provider_id": provider_id})
            )
    if enabled is not None and was_enabled is not None and now_enabled != was_enabled:
        notify = getattr(get_kind(kind_of(provider)), "on_enabled_changed", None)
        if callable(notify):
            notify(provider_id, bool(now_enabled), row=provider)
    if enabled is False:
        _stop_serving(provider_id, provider)
    if config is not None:
        get_kind(kind_of(provider)).on_config_saved(provider_id)
    if config is not None or enabled is not None:
        from . import runtime_status

        runtime_status.clear(provider_id)
    if config is not None:
        # The save just stored a credential (encrypted) and registered its
        # path, so the scrub set is rebuilt now: whatever prints the value
        # next, in this process, prints the mask.
        from secret_store.scrub import refresh_secret_values

        refresh_secret_values()
    return _redact_installation(provider)


def _stop_serving(provider_id: str, row: dict[str, Any]) -> None:
    """A plugin was just switched off: for a kind that stops while Bazarr+ runs, its pools let go of it now and its
    worker ends once the calls it holds are done. The release stays the active one, so switching it on again
    needs no restart. A failure is logged and changes nothing: the switch has taken effect in the settings, and
    the next search finds the provider excluded."""
    if not _detaches_live(row):
        return
    try:
        workers = detach.snapshot_workers(provider_id)
        drains = detach.detach(provider_id, kind_of(row), withdraw=False)
        detach.when_drained(
            drains, lambda: detach.stop_stragglers(workers), name=provider_id
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Provider Hub: could not release the pools of %s after it was switched off",
            provider_id,
        )


def runtime_provider_configs() -> dict[str, dict[str, Any]]:
    state = load_state()
    configs = {}
    for provider_id, installation in (state.get("installations") or {}).items():
        if (
            not isinstance(installation, dict)
            or kind_of(installation) != SUBTITLE_PROVIDER
        ):
            continue
        # The active provider class is keyed off ``active_version`` and stays
        # registered until restart, even while an update or removal is staged.
        # Filtering on ``state == active`` would strip the config from a
        # pending-restart row and the live search would run without
        # credentials. Use ``active_version`` as the gate instead.
        if not installation.get("active_version"):
            continue
        # A release that was held back or detached live runs nothing, so what it was configured with is not handed
        # to the class that took its id back (a built-in a plugin had replaced). The registry is what says whose
        # class holds the id: a row that still names a release (a revocation lifted without a restart, an install
        # over a removal) is not enough.
        if (
            installation.get("blocked")
            or release_settings.provider_restore_pending(installation)
            or (
                installation.get("state") == "removed"
                and not installation.get("pending_restart")
            )
        ):
            continue
        from .registry import is_plugin_class

        if not is_plugin_class(provider_id):
            continue
        # Fail closed: a stored credential that will not decrypt is left
        # out of the worker's config (never sent as the credential), and
        # the provider is left out of searches until it is fixed. A value
        # in the plugin's own settings section satisfies the credential
        # (the worker config is laid over it), so only a field neither
        # source supplies keeps the provider out. Say why on the
        # installation once, not on every pool build.
        if _unsatisfied_secret_fields(provider_id, installation, state):
            if installation.get("last_error") != DECRYPT_FAILED_MESSAGE:
                _record_provider_last_error(provider_id, DECRYPT_FAILED_MESSAGE)
            continue
        if installation.get("last_error") == DECRYPT_FAILED_MESSAGE:
            # The block lifted on its own: a settings-section value now
            # covers the field, or the stored credential decrypts again.
            # The note was only ever the echo of the block, so leaving it
            # would keep asking for a re-entry that already happened.
            _record_provider_last_error(provider_id, None)
        configs[provider_id] = _effective_installation_config(installation, state)[0]
    return configs


def _settings_section_supplies(provider_id: str, field: str) -> bool:
    """Whether the plugin's own settings section holds a non-empty live
    value for `field` - the same overlay get_providers_auth applies, so
    the block agrees with what the worker would actually receive."""
    try:
        from app.config import settings

        section = settings.get(str(provider_id), {}) if hasattr(settings, "get") else {}
        if not hasattr(section, "get"):
            return False
        return section.get(field) not in (None, "", [], {})
    except Exception:
        return False


def _unsatisfied_secret_fields(
    provider_id: str, installation: dict[str, Any], state: dict[str, Any] | None = None
) -> set[str]:
    """The installation's secret fields whose stored value will not
    decrypt and whose settings section supplies no live value either:
    exactly the ones that leave the provider without a credential."""
    _effective, undecryptable = _effective_installation_config(installation, state)
    return {
        field
        for field in undecryptable
        if not _settings_section_supplies(provider_id, field)
    }


def missing_required_fields(installation: dict[str, Any]) -> list[str]:
    """The `config_schema.required` fields of the installation's manifest that
    hold no usable value yet.

    A field counts as set when the stored provider config holds a non-empty
    value (a secret is stored encrypted, so it is only checked for presence,
    never decrypted), when the plugin's own settings section supplies one, or
    when the schema declares a default for it. The staged manifest stands in
    for the active one on a first install, which has no active manifest yet.
    """
    manifest = installation.get("manifest")
    if not isinstance(manifest, dict):
        manifest = installation.get("staged_manifest")
    if not isinstance(manifest, dict):
        return []
    schema = manifest.get("config_schema")
    if not isinstance(schema, dict):
        return []
    required = schema.get("required")
    if not isinstance(required, list):
        return []
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    config = installation.get("config")
    config = config if isinstance(config, dict) else {}
    provider_id = str(installation.get("provider_id") or "")
    missing = []
    for field in required:
        if not isinstance(field, str):
            continue
        if config.get(field) not in (None, "", [], {}):
            continue
        # The runtime applies a schema default only when the key is absent, so
        # a field the user saved empty does not fall back to its default.
        declared = properties.get(field)
        if (
            field not in config
            and isinstance(declared, dict)
            and declared.get("default") not in (None, "", [], {})
        ):
            continue
        if _settings_section_supplies(provider_id, field):
            continue
        missing.append(field)
    return missing


# The state-derived inputs of the decrypt block, cached per state.json
# version: the admission gate runs before every provider call, and loading
# and re-walking state.json each time was most of its cost. The cache key is
# the state file's mtime and size plus the write version (mutate_state bumps
# it, so a rewritten file never reads as unchanged), so anything that changes
# state.json invalidates it; the live failure paths and settings-section
# values are applied per call, outside the cache.
_BLOCK_CACHE: dict[str, Any] = {"key": None, "state": None}


def _block_cache_key() -> tuple:
    """The identity of state.json as this process sees it right now."""
    from .state import state_file, state_version

    try:
        path = state_file()
        stat = path.stat()
        disk_key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        path = None
        disk_key = None
    return (str(path), disk_key, state_version())


def _decrypt_block_state(cache_key: tuple) -> dict[str, Any]:
    """The blocked-set inputs that come from state.json alone: per provider,
    the active manifest's declared fields, the ones whose stored value will
    not decrypt, and the ones with a working stored value.

    The key is read by the caller, BEFORE the state is loaded, so a cache
    hit pays neither the file read nor the parse. On a miss the state is
    loaded and the block computed under that same key, and the answer is
    stored only when the state did not change while it was computed: a
    save landing in that window would otherwise pin the pre-save answer
    under the post-save key, and a provider whose credential was just
    re-entered would stay out of searches until some other write."""
    if _BLOCK_CACHE["key"] == cache_key:
        return _BLOCK_CACHE["state"]
    state = load_state()
    block: dict[str, Any] = {
        "declared": {},  # provider_id -> fields the active manifest declares
        "starved": {},  # provider_id -> declared fields with no working stored value
        "working": {},  # provider_id -> secret fields with a working stored value
        "restoring": set(),  # provider ids whose previous settings have not been applied
    }
    for provider_id, installation in (state.get("installations") or {}).items():
        if not isinstance(installation, dict) or not installation.get("active_version"):
            continue
        # Keyed by the lowercased id: decrypt_failure_paths() carries the
        # registry's lowercase form, whatever case state.json was written in.
        key = str(provider_id).lower()
        if release_settings.provider_restore_pending(installation):
            block["restoring"].add(key)
        active_manifest = installation.get("manifest")
        if not isinstance(active_manifest, dict):
            active_manifest = {}
        from secret_store.registry import _manifest_field_names, manifest_secret_fields

        block["declared"][key] = _manifest_field_names(active_manifest)
        effective, undecryptable = _effective_installation_config(installation, state)
        block["starved"][key] = set(undecryptable)
        working = set()
        for field in manifest_secret_fields(active_manifest) | _retained_secret_fields(
            key, state
        ):
            value = effective.get(field)
            if value not in (None, "") and field not in undecryptable:
                working.add(field)
        block["working"][key] = working
    if _block_cache_key() == cache_key:
        _BLOCK_CACHE["key"] = cache_key
        _BLOCK_CACHE["state"] = block
    return block


def decrypt_blocked_provider_ids() -> set[str]:
    """Provider ids with no usable credential, from either place one lives.

    Two sources block a provider. A stored installation credential that
    will not decrypt blocks it unless the plugin's settings section
    supplies a live value for that field (the worker config is laid over
    that section, so the plugin runs on the section's value). And a
    settings-section credential that failed to decrypt at boot blocks it
    unless the stored config supplies a working value: the withheld empty
    string is what the overlay would apply. In both cases only fields the
    active manifest declares count - a retained field the plugin no longer
    reads withholds nothing it needs.

    The ids are published so the search path keeps these providers out of
    selection and admission too, not just out of the worker's
    configuration. A blocked provider is not searched until its
    credential is re-entered."""
    from secret_store.migration import decrypt_failure_paths

    block = _decrypt_block_state(_block_cache_key())
    blocked: set[str] = set()
    for provider_id, starved in block["starved"].items():
        if any(not _settings_section_supplies(provider_id, field) for field in starved):
            blocked.add(str(provider_id))
    # A settings-section credential that failed to decrypt is withheld from
    # the overlay, and the stored config is the only other source for the
    # field.
    for path in decrypt_failure_paths():
        provider_id, _, field = path.partition(".")
        declared = block["declared"].get(provider_id)
        if not declared or field not in declared:
            continue
        if field in block["working"].get(provider_id, ()):
            continue
        blocked.add(str(provider_id))
    return blocked


def runtime_blocked_provider_ids() -> set[str]:
    """Exclude providers missing credentials or waiting for their retained settings to be written."""
    block = _decrypt_block_state(_block_cache_key())
    return decrypt_blocked_provider_ids() | block["restoring"]


def list_installations(
    redact: bool = True, *, kind: str | None = None
) -> list[dict[str, Any]]:
    """Installations of one kind, or of every kind when ``kind`` is None."""
    from . import runtime_status

    state = load_state()
    enabled_provider_ids = set(provider_kind.bazarr_enabled_providers())
    installations = []
    for provider in (state.get("installations") or {}).values():
        if not isinstance(provider, dict):
            installations.append(provider)
            continue
        if kind is not None and kind_of(provider) != kind:
            continue
        if kind_of(provider) not in known_kinds():
            logging.getLogger(__name__).warning(
                "Skipping installation %s: kind %s is not defined by this build",
                provider.get("provider_id"),
                kind_of(provider),
            )
            continue
        item = dict(_with_origin(provider, state))
        status = runtime_status.get(item.get("provider_id"))
        status_is_current = (
            item.get("provider_id") in enabled_provider_ids
            and item.get("state") != "removed"
        )
        if status is not None and status_is_current:
            item["runtime_status"] = status
        installations.append(_redact_installation(item) if redact else item)
    return installations


def dismiss_review_notice(provider_id: str) -> bool:
    """Record on the installation that the person has read its review notice.

    An installation made for the person, rather than by them, carries ``review_pending`` until they have seen
    what it may do. Dismissing it clears the flag on the record itself, so it stays dismissed from any browser.
    False when there is no such installation.
    """

    def clear(state: dict[str, Any]) -> bool:
        provider = (state.get("installations") or {}).get(provider_id)
        if not isinstance(provider, dict):
            return False
        provider["review_pending"] = False
        return True

    return bool(mutate_state(clear))


def list_providers(redact: bool = True) -> list[dict[str, Any]]:
    """The Subtitle Hub's listing: subtitle providers only."""
    return list_installations(redact, kind=SUBTITLE_PROVIDER)


def get_provider(provider_id: str, redact: bool = True) -> dict[str, Any] | None:
    state = load_state()
    provider = (state.get("installations") or {}).get(provider_id)
    if not isinstance(provider, dict):
        return None
    provider = _with_origin(provider, state)
    return _redact_installation(provider) if redact else provider


def _record_provider_last_error(
    provider_id: str, message: str | None, python_path: str | None = None
) -> None:
    # The message is an exception's text, which for a worker failure is the
    # plugin's own words: it is stored in state, shown by the API and read
    # by the next boot, so it is masked and cut at this one write.
    if message is not None:
        message = refusal_text(message)

    def update_error(state: dict[str, Any]) -> None:
        provider = state.setdefault("installations", {}).get(provider_id)
        if not isinstance(provider, dict):
            return
        if python_path is not None and provider.get("python_path") != python_path:
            # The result belongs to an interpreter the installation no longer runs from.
            return
        provider["last_error"] = message

    mutate_state(update_error)


def _remove_bundle_runtime_artifacts(bundle_path: Path) -> None:
    # Only inside the hub's own bundles, reached without a ``..`` or a symlink:
    # the path often comes out of the state, and a stored value must not point
    # this at someone else's directory tree.
    bundle = validated_bundle_path(provider_hub_dir(), bundle_path)
    if bundle is None:
        return
    for cache_dir in list(bundle.rglob("__pycache__")):
        shutil.rmtree(cache_dir, ignore_errors=True)


def _blocked_connection_result(
    provider_id: str, provider: dict[str, Any], job
) -> dict[str, Any]:
    """The answer for a plugin that was not started because what it relies on is not running."""
    message = (
        provider.get("blocked_reason")
        or provider.get("last_error")
        or ("This plugin was not started because what it relies on is not running.")
    )
    job.data["state"] = "failed"
    job.update(error=message, message=message, details={"status": "blocked"})
    return {
        "provider_id": provider_id,
        "ok": False,
        "status": "blocked",
        "message": message,
    }


def _request_connection_health(
    client,
    provider_id: str,
    bundle_path: Path,
    deadline: float,
    probe_files: contextlib.ExitStack,
):
    """Bound the caller's wait while the temporary client owns its cleanup."""
    _snapshot_time_left(deadline)
    with _PROBE_COPIES_LOCK:
        if provider_id in _CONNECTION_PROBES:
            raise datadir.SnapshotBusy(_PLUGIN_BUSY)
        _CONNECTION_PROBES.add(provider_id)
    resources = probe_files.pop_all()
    completed = Future()

    def forget_probe():
        with _PROBE_COPIES_LOCK:
            _CONNECTION_PROBES.remove(provider_id)

    def run():
        try:
            with contextlib.ExitStack() as cleanup:
                cleanup.callback(forget_probe)
                cleanup.callback(
                    release_when_gone,
                    client,
                    resources.close,
                    f"the connection test of {provider_id}",
                    budget=0,
                )
                cleanup.callback(_remove_bundle_runtime_artifacts, bundle_path)
                cleanup.callback(client.stop)
                client.request_deadline = deadline
                result = client.request(
                    "health", {}, timeout=_snapshot_time_left(deadline)
                )
        except BaseException as error:
            completed.set_exception(error)
        else:
            completed.set_result(result)

    # Process creation can be uninterruptible. A timed-out caller leaves the
    # request thread in charge of stopping the worker and releasing its files.
    try:
        threading.Thread(
            target=run, name="plugin-connection-probe", daemon=True
        ).start()
    except RuntimeError as error:
        try:
            resources.close()
        finally:
            forget_probe()
        raise datadir.SnapshotBusy(_PLUGIN_BUSY) from error
    return completed.result(timeout=_snapshot_time_left(deadline))


def test_provider_connection(provider_id: str) -> dict[str, Any] | None:
    deadline = time.monotonic() + PROBE_TIMEOUT
    provider = get_provider(provider_id, redact=False)
    if not provider:
        return None

    target_name = provider.get("name") or provider_id

    with (
        record_job(
            "test_connection",
            target_kind="provider",
            target_id=provider_id,
            target_name=target_name,
        ) as job,
        contextlib.ExitStack() as probe_files,
    ):
        if provider.get("pending_restart") or provider.get("state") != "active":
            job.update(
                message="Restart Bazarr+ before testing this staged plugin",
                details={"status": "pending_restart"},
            )
            return {
                "provider_id": provider_id,
                "ok": False,
                "status": "pending_restart",
                "message": "Restart Bazarr+ before testing this staged plugin",
            }
        if release_settings.provider_restore_pending(provider):
            return _blocked_connection_result(
                provider_id,
                {
                    "blocked_reason": "The previous provider settings have not finished restoring",
                },
                job,
            )
        if provider.get("blocked"):
            return _blocked_connection_result(provider_id, provider, job)

        python_path = None
        try:
            # Pin the interpreter under the cleanup lock. Drop this lock before
            # acquiring the release lock, as staging records in the opposite order.
            with _snapshot_lock(deadline, _ENV_LOCK):
                provider = get_provider(provider_id, redact=False) or provider
                if provider.get("blocked"):
                    return _blocked_connection_result(provider_id, provider, job)
                manifest_data = provider.get("manifest")
                active_path = provider.get("active_path")
                python_path = provider.get("python_path")
                if python_path:
                    probe_files.callback(
                        hold_environment(env_registry.env_dir_of(python_path))
                    )

            if not isinstance(manifest_data, dict):
                raise ProviderHubInstallError("active manifest is missing")
            if not active_path:
                raise ProviderHubInstallError("active bundle path is missing")
            if not python_path:
                raise ProviderHubInstallError("provider Python path is missing")
            trusted = bool(provider.get("trusted", False))
            manifest = validate_manifest(
                manifest_data,
                built_in_provider_ids=_validation_built_in_provider_ids(
                    manifest_data,
                    trusted,
                ),
                allow_local_source=(provider.get("origin") == "local"),
            )
            refusal = seed.runtime_refusal(manifest.raw)
            if refusal:
                raise ProviderHubInstallError(refusal)
            root = provider_hub_dir()
            runtime = seed.resolve_paths(
                root,
                manifest.raw,
                active_path,
                python_path,
                require_signed=provider.get(releases.ACTIVE_SIGNED_SEED) is True,
            )
            if runtime is None:
                if seed.is_runtime_path(active_path) or seed.is_runtime_path(
                    python_path
                ):
                    env_registry.mark_needs_repair(provider_id, python_path)
                    raise ProviderHubInstallError(
                        "the active bundle and Python environment could not be verified"
                    )
                if validated_interpreter(root, python_path) is None:
                    raise ProviderHubInstallError(
                        "provider Python path is not one of the hub's environments"
                    )
                env_registry.mark_needs_repair(provider_id, python_path)
                raise ProviderHubInstallError(
                    "active bundle path is not one of the hub's bundles"
                )
            bundle_path, interpreter = runtime
            _verify_bundle_for_run(manifest, bundle_path)

            data = _probe_release_data(
                provider_id, provider, probe_files, deadline=deadline
            )
            timeout = _snapshot_time_left(deadline)
            # A late data snapshot leaves too little time to judge worker health.
            if data is not None and timeout < PROBE_TIMEOUT / 2:
                raise datadir.SnapshotBusy(_PLUGIN_BUSY)
            runner = Path(__file__).with_name("worker_runner.py")
            client = ProviderWorkerClient(
                worker_command(interpreter, runner),
                cwd=bundle_path,
                env={
                    "BAZARR_PROVIDER_HUB_BUNDLE": str(bundle_path),
                    "BAZARR_PROVIDER_HUB_MANIFEST": json.dumps(manifest.raw),
                    **(
                        {"BAZARR_PLUGIN_DATA_DIR": str(data)}
                        if data is not None
                        else {}
                    ),
                },
            )
            try:
                result = _request_connection_health(
                    client, provider_id, bundle_path, deadline, probe_files
                )
                _snapshot_time_left(deadline)
            except Exception as error:
                if (
                    time.monotonic() >= deadline
                    or isinstance(
                        error, (datadir.SnapshotBusy, WorkerBusy, TimeoutError)
                    )
                    or isinstance(error, WorkerError)
                    and error.code == "timeout"
                ):
                    raise datadir.SnapshotBusy(_PLUGIN_BUSY) from error
                # The worker could not start or answer here, which is what a
                # missing, stale or foreign environment looks like.
                env_registry.mark_needs_repair(provider_id, python_path)
                raise

            _record_provider_last_error(provider_id, None, python_path)
            env_registry.clear_needs_repair(provider_id, python_path)
            job.update(
                message="Worker health check passed",
                details={"status": "ready"},
            )
            return {
                "provider_id": provider_id,
                "ok": True,
                "status": "ready",
                "message": "Worker health check passed",
                "details": result.payload,
            }
        except Exception as error:
            message = scrub_text(str(error) or error.__class__.__name__)
            status = "busy" if isinstance(error, datadir.SnapshotBusy) else "failed"
            if not isinstance(error, datadir.SnapshotRefused):
                _record_provider_last_error(provider_id, message, python_path)
            job.data["state"] = "failed"
            job.update(
                error=message,
                message=message,
                details={"status": status},
            )
            return {
                "provider_id": provider_id,
                "ok": False,
                "status": status,
                "message": message,
            }


def _built_in_provider_ids() -> set[str]:
    provider_ids = set(provider_registry.names())
    try:
        from .registry import _REGISTERED_PROVIDER_HUB_IDS

        provider_ids = provider_ids - _REGISTERED_PROVIDER_HUB_IDS
    except Exception:
        pass
    # Keep migrated built-in ids in the denylist even after a hub provider has
    # registered one, so an untrusted install of the same id can never shadow it.
    # Retired built-in ids stay on the denylist forever: their module is gone, so
    # nothing else keeps the id claimed.
    return provider_ids | MIGRATED_BUILT_IN_PROVIDER_IDS | RETIRED_BUILT_IN_PROVIDER_IDS


def _manifest_provider_id(manifest: dict[str, Any]) -> str:
    return manifest_provider_id(manifest)


PLUGIN_KIND_NOT_INSTALLED_REASON = "This Bazarr+ does not install this kind of plugin."
NEW_KIND_OFFICIAL_ONLY_REASON = (
    "Only the official catalog can install this kind of plugin."
)
LOCAL_PACKAGE_KIND_REASON = (
    "A local subtitle provider package can only contain a subtitle provider."
)
RESERVED_BUILT_IN_PLUGIN_ID_REASON = (
    "This plugin id is reserved for a built-in Bazarr+ integration."
)


def _kind_for_manifest(manifest: Any):
    """The registered kind that stages ``manifest``, or ManifestValidationError.

    A schema 1 manifest, and anything that is not an object, belongs to the subtitle provider kind,
    which gives the refusal it always has for a manifest it cannot read. A schema 2 manifest names
    its kind and the contract it follows, and both must be defined by this Bazarr+.
    """
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 2:
        return get_kind(SUBTITLE_PROVIDER)
    plugin = parse_plugin_manifest(manifest)
    kind = kind_for_api(plugin.kind_api)
    if kind is None:
        raise ManifestValidationError(PLUGIN_KIND_NOT_INSTALLED_REASON)
    if kind.name != plugin.kind:
        raise ManifestValidationError(PLUGIN_KIND_MISMATCH_REASON)
    return kind


def _validation_built_in_provider_ids(
    manifest: dict[str, Any], trusted: bool
) -> set[str]:
    return validation_built_in_provider_ids(
        _manifest_provider_id(manifest),
        _built_in_provider_ids(),
        trusted,
    )


def _bundle_path_for(manifest, *, origin: str | None = None) -> Path:
    leaf = manifest.source_commit
    if origin == "local" and getattr(manifest, "bundle_sha256", None):
        leaf = f"{manifest.source_commit}-{str(manifest.bundle_sha256).lower()[:12]}"
    return (
        provider_hub_dir() / "bundles" / manifest.provider_id / manifest.version / leaf
    )


def _github_raw_url(manifest, relative_path: str) -> str:
    raw_path = "/".join(part for part in (manifest.source_path, relative_path) if part)
    return f"https://raw.githubusercontent.com/{manifest.source_repo}/{manifest.source_commit}/{raw_path}"


def _deadline_request_timeout(deadline: float | None, default: float = 30.0) -> float:
    """Per-request timeout bounded by an optional wall-clock deadline (monotonic).

    Raises ``ProviderHubInstallError`` when the deadline has already passed so a
    slow bundle fetch can't run the startup auto-install past its time budget.
    """
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProviderHubInstallError("bundle fetch exceeded the install time budget")
    return max(1.0, min(default, remaining))


# The channel an install may read its bundle from the mirror for, set while the install of an official
# source's entry runs. None for every other install, which reads GitHub only.
_BUNDLE_MIRROR_CHANNEL: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "provider_hub_bundle_mirror_channel", default=None
)


# The largest single bundle file read through the origins. The old fetch had no limit, and no file of the
# catalog comes near this.
_BUNDLE_FILE_MAX_BYTES = 64 * 1024 * 1024


def _bundle_mirror_channel(state: dict[str, Any], source_id: str | None) -> str | None:
    """The mirror channel the bundle of an entry of ``source_id`` may be read from, or None.

    Only an official source with no ``dev_ref`` qualifies, with the user's setting on. A community source
    or a source on a development ref reads GitHub only.
    """
    if not is_official_catalog_source(source_id) or not _fallback_setting_on():
        return None
    source = (state.get("catalog_sources") or {}).get(source_id)
    if (
        not isinstance(source, dict)
        or source.get("dev_ref")
        or source.get("official") is False
    ):
        return None
    return catalog_feed.CHANNEL_MAIN


def _fetch_github_bundle_file(
    manifest,
    relative_path: str,
    deadline: float | None = None,
    route: "transport.JobRoute | None" = None,
) -> bytes:
    bundled = floor.bundle_file(manifest, relative_path)
    if bundled is not None:
        return bundled
    channel = _BUNDLE_MIRROR_CHANNEL.get()
    raw_path = "/".join(part for part in (manifest.source_path, relative_path) if part)
    repo_name = str(manifest.source_repo)
    key = transport.FetchKey(repo_name, channel or "", manifest.source_commit, raw_path)
    # A file whose path the origins cannot address is read from GitHub the old way, mirror or not.
    if (
        channel is not None
        and repo_name.lower() in transport.OFFICIAL_MIRRORS
        and transport.key_is_addressable(key)
    ):
        content = transport.fetch_with_fallback(
            transport.origins_for(repo_name),
            key,
            surface=transport.SURFACE_BUNDLE,
            official=True,
            allow_fallback=True,
            route=route if route is not None else transport.JobRoute(),
            timeout=_deadline_request_timeout(deadline),
            max_bytes=_BUNDLE_FILE_MAX_BYTES,
        ).content
    else:
        response = requests.get(
            _github_raw_url(manifest, relative_path),
            timeout=_deadline_request_timeout(deadline),
        )
        response.raise_for_status()
        content = response.content
    if not isinstance(content, bytes):
        raise ProviderHubInstallError(
            f"GitHub returned invalid content for {relative_path}"
        )
    return content


def _write_manifest_file(manifest, root: Path) -> None:
    (root / "provider.json").write_text(
        json.dumps(manifest.raw, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _fetch_bundle(manifest, deadline: float | None = None) -> Path:
    target = _bundle_path_for(manifest)
    if target.exists():
        _remove_bundle_runtime_artifacts(target)
        verify_bundle_tree(manifest, target)
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".stage-", dir=str(target.parent)
    ) as tmp_dir:
        tmp_path = Path(tmp_dir)
        # One install is one job: it moves to the mirror at most once, whichever file meets the failure.
        route = (
            transport.JobRoute() if _BUNDLE_MIRROR_CHANNEL.get() is not None else None
        )
        for relative_path in manifest.files:
            destination = tmp_path / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            fetched = (
                _fetch_github_bundle_file(manifest, relative_path, deadline=deadline)
                if route is None
                else _fetch_github_bundle_file(
                    manifest, relative_path, deadline=deadline, route=route
                )
            )
            destination.write_bytes(fetched)

        _write_manifest_file(manifest, tmp_path)
        verify_bundle_tree(manifest, tmp_path)
        with _ENV_LOCK:
            if not target.exists():
                tmp_path.rename(target)

    verify_bundle_tree(manifest, target)
    return target


def _cached_bundle(manifest, _deadline: float | None = None) -> Path:
    target = validated_bundle_path(provider_hub_dir(), _bundle_path_for(manifest))
    if target is None or not target.is_dir():
        raise ProviderHubInstallError(
            "The verified release bundle is not cached locally."
        )
    _remove_bundle_runtime_artifacts(target)
    verify_bundle_tree(manifest, target)
    return target


_LOCAL_PACKAGE_MAX_MEMBERS = 5000
_LOCAL_PACKAGE_MAX_TOTAL_BYTES = 100 * 1024 * 1024  # 100 MB uncompressed

# The uploaded .zip itself, bounded by the upload route before it is spooled.
MAX_LOCAL_PACKAGE_SIZE = 100 * 1024 * 1024  # 100 MiB


def local_package_uploads_dir() -> Path:
    """Where an uploaded package waits on disk for its install job."""
    return provider_hub_dir() / "uploads"


def discard_local_package(path: str | Path) -> None:
    with contextlib.suppress(OSError):
        Path(path).unlink()


def discard_local_package_uploads() -> None:
    """Remove every spooled package. Run at startup: pending jobs do not survive
    a restart, so nothing is waiting for these files any more."""
    uploads = local_package_uploads_dir()
    if not uploads.is_dir():
        return
    for leftover in uploads.iterdir():
        if leftover.is_file():
            discard_local_package(leftover)


def _safe_extract_zip(package: bytes | str | Path, dest: Path) -> None:
    """Extract a zip into ``dest`` with zip-slip, size and read-error guards.

    ``package`` is the path of the spooled upload, or the package's bytes.
    """
    dest_root = dest.resolve()
    source = io.BytesIO(package) if isinstance(package, (bytes, bytearray)) else package
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as error:
        raise ProviderHubInstallError(
            "uploaded package is not a valid .zip archive"
        ) from error
    except OSError as error:
        raise ProviderHubInstallError("uploaded package could not be read") from error
    with archive:
        infos = archive.infolist()
        # Bound the work before extracting so an oversized or zip-bomb upload
        # cannot fill the disk or stall the install.
        if len(infos) > _LOCAL_PACKAGE_MAX_MEMBERS:
            raise ProviderHubInstallError("package contains too many files")
        if (
            sum(max(0, info.file_size) for info in infos)
            > _LOCAL_PACKAGE_MAX_TOTAL_BYTES
        ):
            raise ProviderHubInstallError("package is too large")
        for member in infos:
            name = member.filename
            if not name or name.endswith("/"):
                continue
            # Reject absolute paths and any traversal before joining, then confirm
            # the resolved target stays under dest_root (zip-slip containment that
            # CodeQL recognizes as a barrier on the member name).
            member_path = PurePosixPath(name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ProviderHubInstallError(f"unsafe path in package: {name}")
            target = dest_root.joinpath(*member_path.parts).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError:
                raise ProviderHubInstallError(f"unsafe path in package: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(member) as source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out)
            except (RuntimeError, zipfile.BadZipFile, OSError) as error:
                # Encrypted/corrupt members raise here, outside the open() guard
                # above; surface them as a 400 invalid-package, not a 500.
                raise ProviderHubInstallError(
                    f"could not read package entry {name}: {error}"
                ) from error


def _find_local_manifest(extracted: Path) -> tuple[dict[str, Any], Path]:
    """Locate the manifest inside an extracted local package and its bundle root."""
    manifest_names = ("plugin.json", "provider.json", "manifest.json")
    candidates = sorted(
        (
            path
            for name in manifest_names
            for path in extracted.rglob(name)
            if path.is_file()
        ),
        key=lambda path: (len(path.parts), manifest_names.index(path.name)),
    )
    if not candidates:
        raise ProviderHubInstallError(
            "package must contain a plugin.json or provider.json manifest"
        )
    manifest_file = candidates[0]
    same_dir = [path for path in candidates if path.parent == manifest_file.parent]
    if len(same_dir) > 1:
        raise ProviderHubInstallError("package contains conflicting manifest files")
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ProviderHubInstallError(
            f"invalid manifest in package: {error}"
        ) from error
    if not isinstance(manifest, dict):
        raise ProviderHubInstallError("package manifest must be a JSON object")
    return manifest, manifest_file.parent


def _local_bundle_in_use(target: Path) -> bool:
    """Return True if ``target`` is referenced by any installation or retained release."""
    target_key = path_key(target)
    try:
        state = load_state_strict()
    except Exception:
        return True
    for row in (state.get("installations") or {}).values():
        if not isinstance(row, dict):
            continue
        for key in ("active_path", "staged_path"):
            value = row.get(key)
            if isinstance(value, str) and value and path_key(value) == target_key:
                return True
    for release in getattr(state, "retained_releases", ()):
        value = release.get("bundle_path")
        if isinstance(value, str) and value and path_key(value) == target_key:
            return True
    return False


def _stage_local_bundle(validated, source_dir: Path) -> Path:
    """Stage a bundle from already-extracted local files (no network fetch)."""
    hub = provider_hub_dir()
    target = _bundle_path_for(validated, origin="local")
    if validated_bundle_path(hub, target) is None:
        raise ProviderHubInstallError(
            "bundle path is not inside the hub bundles directory"
        )
    if target.exists():
        _remove_bundle_runtime_artifacts(target)
        try:
            verify_bundle_tree(validated, target)
            return target
        except BundleValidationError:
            with datadir.release_lock, _ENV_LOCK:
                if _local_bundle_in_use(target):
                    raise
                env_registry.remove_inside_hub(hub, target)

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".stage-", dir=str(target.parent)
    ) as tmp_dir:
        tmp_path = Path(tmp_dir)
        for relative_path in validated.files:
            source_file = source_dir / relative_path
            if source_file.is_symlink():
                raise ProviderHubInstallError(
                    f"symlink not allowed in package: {relative_path}"
                )
            if not source_file.is_file():
                raise ProviderHubInstallError(
                    f"package is missing declared file: {relative_path}"
                )
            destination = tmp_path / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(source_file.read_bytes())

        _write_manifest_file(validated, tmp_path)
        verify_bundle_tree(validated, tmp_path)
        with _ENV_LOCK:
            if not target.exists():
                tmp_path.rename(target)

    verify_bundle_tree(validated, target)
    return target


def _trust_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(manifest)
    if isinstance(normalized.get("source"), dict):
        source = dict(normalized["source"])
        source.pop("trusted", None)
        normalized["source"] = source
    return normalized


def _catalog_binding(
    manifest: dict[str, Any], state: dict[str, Any], source_id: str | None = None
) -> tuple[str | None, bool]:
    """The catalog source an install of ``manifest`` binds to, and its trust.

    Only an entry Bazarr+ holds binds an install: one whose manifest equals this
    one apart from ``source.trusted``, from ``source_id`` when it is given, else a
    trusted source first. A forged manifest matches no trusted entry and installs
    untrusted. The manifest's own source fields are data, never its identity.
    """
    provider_id = manifest_provider_id(manifest)
    version = manifest.get("version")
    sources = state.get("catalog_sources") or {}
    binding: tuple[str | None, bool] | None = None
    for entry in (state.get("catalog_entries") or {}).values():
        if not isinstance(entry, dict):
            continue
        if entry.get("provider_id") != provider_id or entry.get("version") != version:
            continue
        if source_id is not None and entry.get("source") != source_id:
            continue
        entry_manifest = (
            entry.get("manifest") if isinstance(entry.get("manifest"), dict) else {}
        )
        if _trust_manifest(entry_manifest) != _trust_manifest(manifest):
            continue
        trusted = bool(
            catalog_source_for_entry(sources, entry).get("trusted", False)
        ) and bool(entry.get("trusted", False))
        if binding is None or (trusted and not binding[1]):
            binding = (entry.get("source"), trusted)
    return binding or (None, False)


def _manifest_catalog_list(
    manifest: dict[str, Any], state: dict[str, Any], source_id: str | None
) -> str:
    """The catalog list the entry ``manifest`` equals is stored under.

    A manifest no entry holds installs untrusted with no source and gets no updates,
    so the list only needs a value: a schema 2 manifest is a plugin, anything else a provider.
    """
    provider_id = manifest_provider_id(manifest)
    for entry in (state.get("catalog_entries") or {}).values():
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("manifest"), dict)
            and entry.get("provider_id") == provider_id
            and entry.get("version") == manifest.get("version")
            and (source_id is None or entry.get("source") == source_id)
            and _trust_manifest(entry["manifest"]) == _trust_manifest(manifest)
        ):
            return entry.get("catalog_list") or CATALOG_LIST_PROVIDERS
    return (
        CATALOG_LIST_PLUGINS
        if manifest.get("schema_version") == 2
        else CATALOG_LIST_PROVIDERS
    )


RESERVED_ID_REASON = (
    "The official catalog publishes this provider, so only the official catalog can "
    "install or update it."
)


def _reserved_provider_ids(state: dict[str, Any]) -> set[str]:
    """Ids only an official catalog may install: last trusted refreshes, shipped snapshots,
    and built-in ids plugins take over."""
    sources = state.get("catalog_sources") or {}
    published: set[str] = set()
    for sid in OFFICIAL_CATALOG_SOURCE_IDS:
        official = sources.get(sid)
        items = official.get("provider_ids") if isinstance(official, dict) else None
        published.update(str(item) for item in items or [] if isinstance(item, str))
    return (
        published
        | OFFICIAL_CATALOG_PROVIDER_IDS
        | OFFICIAL_CATALOG_PLUGIN_IDS
        | MIGRATED_BUILT_IN_PROVIDER_IDS
        | RETIRED_BUILT_IN_PROVIDER_IDS
        | RESERVED_BUILT_IN_PLUGIN_IDS
    )


def _supply_refusal(
    state: dict[str, Any], source_id: str = OFFICIAL_CATALOG_SOURCE_ID
) -> str | None:
    """Why nothing installs from ``source_id``'s cached catalog right now, or None."""
    official = (state.get("catalog_sources") or {}).get(source_id)
    return (
        catalog_feed.supply_refusal(state, official)
        if isinstance(official, dict)
        else None
    )


def _source_may_carry_new_kinds(state: dict[str, Any], source_id: str | None) -> bool:
    """Whether ``source_id`` may supply plugins of a kind other than the subtitle provider.

    An official source must verify as trusted; enabled community catalog sources may also list
    schema-2 plugins (kept untrusted behind user consent).
    """
    source = (state.get("catalog_sources") or {}).get(source_id) if source_id else None
    if is_official_catalog_source(source_id):
        return isinstance(source, dict) and source.get("trusted") is True
    return isinstance(source, dict) and source.get("enabled") is not False


def _revocation_lists(
    state: dict[str, Any],
    source_id: str = OFFICIAL_CATALOG_SOURCE_ID,
) -> dict[str, revocation.ChannelList]:
    """The lists this host holds for ``source_id``, by channel."""
    return revocation.stored_lists(state, source_id)


def _revocations(state: dict[str, Any]) -> tuple[revocation.Revocation, ...]:
    """What either official catalog has revoked, as this host last verified it."""
    return revocation.runtime_entries(state)


def _revocations_stale(
    state: dict[str, Any],
    channels: Iterable[str] = revocation.CHANNELS,
    source_id: str = OFFICIAL_CATALOG_SOURCE_ID,
) -> list[str]:
    """The given channels whose revocation list is older than the catalog accepted for ``source_id``."""
    lists = _revocation_lists(state, source_id)
    stale = []
    for channel in channels:
        accepted = catalog_feed.stored_record(state, channel, source_id).signed_version
        held = lists.get(channel)
        if accepted is not None and (
            held is None or (held.signed_version or 0) < accepted
        ):
            stale.append(channel)
    return stale


def _revocation_text(
    build, found: revocation.Revocation, name: Any, version: Any, *extra: Any
) -> str:
    """A revocation text with the reason masked of anything that looks like a credential, within the message limit."""
    if found.reason:
        found = revocation.with_reason(found, scrub_text(found.reason))
    return build(found, str(name), version, *extra)


def _revocation_refusal(
    state: dict[str, Any],
    provider_id: Any,
    version: Any = None,
    name: Any = None,
    action: str = "installed",
) -> str | None:
    """Why the official catalog's revocation list keeps ``version`` of ``provider_id`` from being ``action``, or None.

    Without a version only a revocation of every release of the plugin counts. The list is the one a
    verified catalog carried, whichever source the plugin comes from: an id the official catalog revokes
    is revoked here.
    """
    found = revocation.lookup(_revocations(state), provider_id, version)
    if found is None:
        return None
    return _revocation_text(
        revocation.refusal, found, name or provider_id, version, action
    )


def _install_refusal(
    state: dict[str, Any],
    source_id: str | None,
    provider_id: Any,
    kind: str = SUBTITLE_PROVIDER,
    version: Any = None,
    name: Any = None,
) -> str | None:
    revoked = _revocation_refusal(state, provider_id, version, name)
    if revoked:
        return revoked
    if str(provider_id) in RESERVED_BUILT_IN_PLUGIN_IDS:
        return RESERVED_BUILT_IN_PLUGIN_ID_REASON
    if kind != SUBTITLE_PROVIDER and not _source_may_carry_new_kinds(state, source_id):
        return NEW_KIND_OFFICIAL_ONLY_REASON
    if not is_official_catalog_source(source_id) and str(
        provider_id
    ) in _reserved_provider_ids(state):
        return RESERVED_ID_REASON
    if is_official_catalog_source(source_id):
        source = (state.get("catalog_sources") or {}).get(source_id) or {}
        if source.get("catalog_status") == floor.CATALOG_STATUS_BUNDLED:
            document = floor.signed_context(source)
            if document is None and kind != SUBTITLE_PROVIDER:
                return "the bundled plugin catalog no longer verifies"
        return _supply_refusal(state, source_id)
    return None


def _installed_sdk_version() -> str | None:
    try:
        from .sdk_dist import bazarr_plugin_sdk

        version = getattr(bazarr_plugin_sdk, "__version__", None)
        return (
            str(version).strip()
            if isinstance(version, str) and version.strip()
            else None
        )
    except Exception:
        return None


def _host_refusal(entry: dict[str, Any], host: HostFacts) -> str | None:
    """Why this Bazarr+ cannot run a catalog entry, or None when it can."""
    compatible, reason = entry_compatibility(entry, host)
    if not compatible:
        return reason
    raw_manifest = entry.get("manifest") if isinstance(entry, Mapping) else None
    if isinstance(raw_manifest, dict):
        try:
            plugin = parse_plugin_manifest(raw_manifest)
        except ManifestValidationError:
            plugin = None
        if plugin is not None and plugin.min_sdk_version:
            sdk_version = _installed_sdk_version()
            sdk_key = version_key(sdk_version) if sdk_version else None
            min_key = version_key(plugin.min_sdk_version)
            if sdk_key is not None and min_key is not None and sdk_key < min_key:
                return refusal_text(
                    f"needs bazarr-plugin-sdk {plugin.min_sdk_version} or later "
                    f"(this Bazarr+ ships {sdk_version})"
                )
    return None


def _entry_usable(state: dict[str, Any], host: HostFacts):
    """Whether a stored catalog entry may be installed here: its source may supply its kind, this host
    can run it and its kind accepts its manifest. The rule a dependency is chosen by, as the plugin is."""

    def usable(entry: dict[str, Any]) -> bool:
        if _install_refusal(
            state,
            entry.get("source"),
            entry.get("provider_id"),
            catalog_kind_of(entry),
            entry.get("version"),
        ):
            return False
        if _host_refusal(entry, host) is not None:
            return False
        try:
            get_kind(catalog_kind_of(entry)).validate_manifest(
                entry["manifest"], bool(entry.get("trusted", False))
            )
        except Exception:
            return False
        return True

    return usable


def _closure_of(
    state: dict[str, Any], entry: dict[str, Any], host: HostFacts | None = None
):
    host = host or current_host()
    return closure.resolve_closure(state, entry, _entry_usable(state, host))


def _closure_refusal(
    state: dict[str, Any], entry: dict[str, Any], host: HostFacts | None = None
) -> str | None:
    """Why the dependencies of ``entry`` do not resolve here, or None when they do or it has none."""
    if not closure.has_needs(entry.get("manifest")):
        return None
    return _closure_of(state, entry, host).refusal


def _with_origin(provider: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """A serialized installation with its origin and the source Bazarr+ bound it to.

    The stored ``source_id`` is authoritative once the install is bound; the name
    comes from Bazarr+'s own source record, never from the manifest. An install
    that is not bound, or whose source is gone, has no source name, with one
    exception: an install the official source trusted, demoted only because the
    official source now reads a fork, is named after the upstream catalog it came
    from.
    """
    result = dict(provider)
    if result.get("origin") != "local":
        result["origin"] = "catalog"
    source_id = result.get("source_id") if result.get("source_bound") else None
    source = (state.get("catalog_sources") or {}).get(source_id) if source_id else None
    result["source_id"] = source_id
    result["source_name"] = source.get("name") if isinstance(source, dict) else None
    if source_id is None and str(result.get("trust_note") or "").startswith(
        _FOREIGN_REPO_NOTE
    ):
        # Only the trust recheck writes this note, and only on an install the
        # official source had trusted, so the manifest it names was verified then.
        manifest = result.get("manifest")
        origin = manifest.get("source") if isinstance(manifest, dict) else None
        result["source_name"] = upstream_official_catalog_name(
            origin.get("repo") if isinstance(origin, dict) else None
        )
    # An install from the development source says so, and is never shown as official.
    result["development_source"] = dev_source.is_dev_source(source_id, source)
    return result


def _verify_bundle_for_run(manifest, bundle_path: Path) -> None:
    """The check every run of a plugin's code starts with: the caches go, then the tree must match its manifest."""
    _remove_bundle_runtime_artifacts(bundle_path)
    verify_bundle_tree(manifest, bundle_path)


def _smoke_validate_worker(
    manifest,
    bundle_path: Path,
    python_path: Path,
    timeout: float = 10.0,
    *,
    data_dir: Path | None = None,
) -> None:
    _verify_bundle_for_run(manifest, bundle_path)
    runner = Path(__file__).with_name("worker_runner.py")
    # The environment is held for as long as the worker may run, which can be
    # past this call when the stop leaves something running.
    release = hold_environment(env_registry.env_dir_of(python_path))
    client = None
    try:
        client = ProviderWorkerClient(
            worker_command(python_path, runner),
            cwd=bundle_path,
            env={
                "BAZARR_PROVIDER_HUB_BUNDLE": str(bundle_path),
                "BAZARR_PROVIDER_HUB_MANIFEST": json.dumps(manifest.raw),
                **(
                    {"BAZARR_PLUGIN_DATA_DIR": str(data_dir)}
                    if data_dir is not None
                    else {}
                ),
            },
        )
        client.request("health", {}, timeout=timeout)
    finally:
        try:
            try:
                if client is not None:
                    client.stop()
            finally:
                _remove_bundle_runtime_artifacts(bundle_path)
        finally:
            if client is None:
                release()
            else:
                stopped = False
                try:
                    stopped = release_when_gone(client, release, "a health check")
                finally:
                    if data_dir is not None and not stopped:
                        raise datadir.ProbeWorkerUnconfirmed(
                            "The health check could not stop every process using plugin data"
                        )


def _catalog_list_field(catalog_list: str | None) -> dict[str, str]:
    """The ``catalog_list`` key an installation row records, or nothing for a local package."""
    return {"catalog_list": catalog_list} if catalog_list else {}


def _installed_catalog_list(installation: dict[str, Any]) -> str:
    """The catalog list an installation came from, which its updates are taken from.

    New installations record it. A row stored before it was recorded has none, so it
    is inferred from the manifest: a schema 2 manifest is listed in the plugins list
    only and every other manifest in the providers list only, which makes the
    inference exact. A row with no readable manifest defaults to providers, the list
    every installation came from before the plugins list existed.
    """
    recorded = installation.get("catalog_list")
    if recorded in (CATALOG_LIST_PROVIDERS, CATALOG_LIST_PLUGINS):
        return recorded
    for key in ("manifest", "staged_manifest"):
        manifest = installation.get(key)
        if isinstance(manifest, dict):
            return (
                CATALOG_LIST_PLUGINS
                if manifest.get("schema_version") == 2
                else CATALOG_LIST_PROVIDERS
            )
    return CATALOG_LIST_PROVIDERS


def _abandon_staged_catalog_list(installation: dict[str, Any]) -> None:
    """Put back the catalog list of the active version when its staged update is dropped.

    A staged update records the new version's list and remembers the one the active
    version came from. Dropping the staged update puts that list back, or removes the
    field when none was remembered so it is worked out from the active manifest. A row
    with no active version has nothing to go back to and keeps what it records.
    """
    previous_list = installation.pop("previous_catalog_list", None)
    if not installation.get("active_version"):
        return
    if previous_list:
        installation["catalog_list"] = previous_list
    else:
        installation.pop("catalog_list", None)


def _abandon_staged_release(
    state: dict[str, Any], plugin_id: str, installation: dict[str, Any], message: str
) -> None:
    """Drop a staged release that will not activate and record why. The active release, if any, stays."""
    installation["last_error"] = message
    installation.pop(releases.STAGED_ROLLBACK, None)
    _abandon_staged_catalog_list(installation)
    _restore_active_source(state, plugin_id, installation)
    installation["staged_version"] = None
    installation["staged_path"] = None
    installation["staged_python_path"] = None
    installation["staged_manifest"] = None
    if installation.pop("migration_install", None) is not None and not installation.get(
        "active_version"
    ):
        installation.pop("review_pending", None)
    installation.pop("staged_supplied_by", None)
    installation.pop(releases.STAGED_SIGNED_SEED, None)
    _clear_staged_data(installation)
    # The restart a refresh asked for, to stop a revoked release, is still to come.
    installation["pending_restart"] = bool(installation.get("revoked_restart"))
    installation["state"] = "active" if installation.get("active_version") else "failed"
    # The release tables keep the release that did not activate, with this reason.
    installation[releases.FAIL_STAGED] = message


def _drop_revoked_staged(
    state: dict[str, Any], revocations: tuple[revocation.Revocation, ...]
) -> bool:
    """Drop each staged release the revocation list names, so it never activates."""
    changed = False
    for plugin_id, row in state["installations"].items():
        if (
            not isinstance(row, dict)
            or row.get("state") != "staged"
            or not row.get("staged_version")
        ):
            continue
        found = revocation.lookup(revocations, plugin_id, row.get("staged_version"))
        if found is not None:
            _abandon_staged_release(
                state,
                plugin_id,
                row,
                _revocation_text(
                    revocation.refusal,
                    found,
                    row.get("name") or plugin_id,
                    row["staged_version"],
                    "installed",
                ),
            )
            changed = True
    return changed


def _hold_revoked_installations(
    state: dict[str, Any], ancestry: _OfficialAncestry | None = None
) -> None:
    """After a refresh: mark each installed release the list now revokes, release one it no longer does, and
    drop a staged release it names. Nothing else about the installations is judged here, and nothing is stopped
    here: a release of a kind that cannot stop live keeps running, with its settings and its place in the
    registry, until the next restart holds it back, and the restart cue it raises is the Hub's ordinary one, so
    while it is up a connection test asks for the restart first and Discover leaves the plugin out: both are the
    safe direction. A release of a kind that stops live is stopped right after this commits
    (``enforce_revocations_live``)."""
    installations = state.setdefault("installations", {})
    revocations = _revocations(state)
    # A revoked staged release goes first, so the text and the restart cue are decided on what is left.
    if _drop_revoked_staged(state, revocations) and ancestry is not None:
        for provider_id, row in installations.items():
            if isinstance(row, dict) and row.get(releases.FAIL_STAGED):
                # The trust recheck may only have seen the stage. Check the survivor's evidence for aliases.
                commit = _official_active_commit(state, provider_id, row)
                if commit:
                    ancestry.check_if_unchecked(commit)
    _mark_revoked_installations(installations, revocations)


def _clear_staged_data(installation) -> None:
    for key in (
        "staged_data_key",
        "staged_data_fingerprint",
        "staged_data_from_active",
        "staged_data_rollback",
        "data_activation_waiting",
    ):
        installation.pop(key, None)


def _owned_kept_data(state, entry, source_id, kind, origin) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("source_id") == source_id
        and entry.get("kind") == kind
        and releases.matches_catalog_registration(
            state, source_id, entry.get("catalog_registration")
        )
        and (
            entry.get("origin") == origin == "local"
            if source_id is None
            else (entry.get("origin") or origin) == origin
        )
    )


def _release_slots(state, plugin_id) -> dict[str, releases.SlotIdentity]:
    return getattr(state, "release_slots", {}).get(plugin_id, {})


def _effective_release_source_id(
    row: Mapping[str, Any],
    release: releases.SlotIdentity | releases.Release | None,
) -> str | None:
    if release is None:
        return None
    if (
        kind_of(row) != SUBTITLE_PROVIDER
        and row.get("origin") != "local"
        and row.get("source_id") == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
        and release.origin != "local"
        and release.source_id == OFFICIAL_CATALOG_SOURCE_ID
    ):
        return OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
    return release.source_id


def _same_release_owner(
    state,
    release: releases.SlotIdentity | releases.Release | None,
    source_id,
    origin,
    *,
    effective_source_id: Any = _UNSET,
) -> bool:
    if release is None:
        return False
    release_source_id = (
        release.source_id if effective_source_id is _UNSET else effective_source_id
    )
    if (release_source_id, release.origin) != (source_id, origin):
        return False
    if origin == "local":
        return True
    return (
        origin == "catalog"
        and isinstance((state.get("catalog_sources") or {}).get(source_id), dict)
        and release.catalog_registration
        == releases.catalog_registration(state, release_source_id)
    )


def _rollback_owner_recorded(
    release: releases.SlotIdentity | releases.Release | None,
) -> bool:
    # An old community release with only a source name may belong to a deleted registration.
    return release is not None and (
        release.origin == "local"
        or is_official_catalog_source(release.source_id)
        or release.catalog_registration is not None
    )


def _active_release_owned(state, row, release: releases.SlotIdentity | None) -> bool:
    return (
        release is not None
        and _same_release_owner(state, release, release.source_id, release.origin)
        and (
            release.origin == "local"
            or release.catalog_registration is not None
            or row.get("trust_note") != _SOURCE_REMOVED_NOTE
        )
    )


_INSTALLATION_SOURCE_FIELDS = (
    "source_id",
    "origin",
    "source_bound",
    "trusted",
    "trust_note",
    "demoted_commit",
)


def _installation_source(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in _INSTALLATION_SOURCE_FIELDS if key in row}


def _restore_active_source(state, plugin_id, row) -> None:
    """Restore the active release's recorded binding when a stage is discarded."""
    previous = row.pop("previous_source", None)
    if not row.get("active_version"):
        return
    active = _release_slots(state, plugin_id).get(releases.ACTIVE)
    if active is None and not isinstance(state, releases.StateDocument):
        return
    if not _active_release_owned(state, row, active):
        removed = row.get("trust_note") == _SOURCE_REMOVED_NOTE or (
            active is not None and active.catalog_registration is not None
        )
        note = _SOURCE_REMOVED_NOTE if removed else releases.UNKNOWN_CATALOG_SOURCE_NOTE
        row.update(
            source_id=None,
            origin="catalog",
            source_bound=True,
            trusted=False,
            trust_note=note,
        )
        row.pop("demoted_commit", None)
        return
    owner = active.source_id, active.origin
    row.pop("demoted_commit", None)
    row.pop("trust_note", None)
    if isinstance(previous, dict) and (
        (previous.get("source_id"), previous.get("origin")) == owner
        or (
            is_official_catalog_source(active.source_id)
            and previous.get("source_id") is None
            and previous.get("trust_note")
            and previous.get("source_bound")
        )
    ):
        row.update(_installation_source(previous))
        row["trusted"] = bool(previous.get("trusted"))
    else:
        # With no saved decision, only the active release's recorded ownership can be restored.
        row.update(source_id=active.source_id, origin=active.origin, trusted=False)
    row["source_bound"] = True
    if not is_official_catalog_source(active.source_id):
        row["trusted"] = False


def _active_data_path(plugin_id: str, row) -> Path | None:
    key = row.get("active_data_key")
    root = provider_hub_dir()
    if key:
        return datadir.release_path(root, plugin_id, key)
    return (
        datadir.legacy_path(root, plugin_id, row.get("manifest"))
        if row.get("active_version")
        else None
    )


def _stage_data_source(
    state, plugin_id, row, source_id, kind, origin, manifest
) -> tuple[Path | None, bool]:
    active_release = _release_slots(state, plugin_id).get(releases.ACTIVE)
    if (
        _active_release_owned(state, row, active_release)
        and not row.get("delete_release_data")
        and (active_release.source_id, active_release.origin) == (source_id, origin)
    ):
        active = _active_data_path(plugin_id, row)
        if active is not None:
            return active, True
    kept = (state.get("kept_data") or {}).get(plugin_id)
    if _owned_kept_data(state, kept, source_id, kind, origin):
        path = datadir.plugin_root(provider_hub_dir(), plugin_id) / "kept"
        if path.exists():
            return path, False
        return datadir.legacy_path(provider_hub_dir(), plugin_id, manifest), False
    return None, False


def _staged_installation(
    validated,
    existing,
    bundle_path: Path,
    staged_python_path: Path,
    source_trusted: bool,
    origin: str = "catalog",
    source_id: str | None = None,
    catalog_list: str | None = None,
):
    existing = existing if isinstance(existing, dict) else {}
    previous = {}
    if existing.get("active_version"):
        # A staged update replaces the recorded list with the new version's. The
        # list the active version came from is kept so a failed activation can
        # put it back. Staging over a staged update keeps the first one.
        restaged = existing.get("pending_restart") and existing.get("state") == "staged"
        previous_list = (
            existing.get("previous_catalog_list")
            if restaged
            else existing.get("catalog_list")
        )
        if previous_list:
            previous = {"previous_catalog_list": previous_list}
        previous_source = (
            existing.get("previous_source")
            if restaged
            else _installation_source(existing)
        )
        if previous_source:
            previous["previous_source"] = previous_source
    return {
        **_catalog_list_field(catalog_list),
        **previous,
        "provider_id": validated.provider_id,
        "kind": validated.kind,
        "name": validated.name,
        "active_version": existing.get("active_version"),
        "staged_version": validated.version,
        "active_path": existing.get("active_path"),
        **(
            {"active_data_key": existing["active_data_key"]}
            if existing.get("active_data_key")
            else {}
        ),
        **{
            field: existing[field]
            for field in _TRANSLATOR_SEED_ROLLBACK_FIELDS.values()
            if existing.get(field)
        },
        **(
            {_PROVIDER_SEED_ROLLBACK: existing[_PROVIDER_SEED_ROLLBACK]}
            if existing.get(_PROVIDER_SEED_ROLLBACK)
            else {}
        ),
        **(
            {_PENDING_ROLLBACK_HOOK: existing[_PENDING_ROLLBACK_HOOK]}
            if _PENDING_ROLLBACK_HOOK in existing
            else {}
        ),
        **(
            {release_settings.RETAINED: existing[release_settings.RETAINED]}
            if release_settings.RETAINED in existing
            else {}
        ),
        **(
            {releases.ACTIVE_SIGNED_SEED: True}
            if existing.get(releases.ACTIVE_SIGNED_SEED) is True
            else {}
        ),
        **(
            {"delete_release_data": True} if existing.get("delete_release_data") else {}
        ),
        **(
            {"data_worker_cleanup_pending": True}
            if existing.get("data_worker_cleanup_pending")
            else {}
        ),
        "python_path": existing.get("python_path"),
        "staged_path": str(bundle_path),
        "staged_python_path": str(staged_python_path),
        "staged_manifest": validated.raw,
        "state": "staged",
        "pending_restart": True,
        "installed_at": utcnow_iso(),
        "activated_at": existing.get("activated_at"),
        "last_error": None,
        "trusted": bool(source_trusted),
        "origin": origin,
        "source_id": source_id,
        "source_bound": True,
        **(
            {"trust_note": _SOURCE_REMOVED_NOTE}
            if existing.get("trust_note") == _SOURCE_REMOVED_NOTE
            else {}
        ),
        "manifest": existing.get("manifest")
        if existing.get("active_version")
        else validated.raw,
        "enabled": existing.get("enabled", True),
        "config": existing.get("config", {}),
        **(
            {"review_pending": True}
            if existing.get("active_version") and existing.get("review_pending")
            else {}
        ),
        # What the running release was met by, and whether it was held back, stay with it until the update
        # takes over.
        **(
            {"supplied_by": existing["supplied_by"]}
            if existing.get("supplied_by")
            else {}
        ),
        **(
            {
                "blocked": True,
                "blocked_reason": existing.get("blocked_reason"),
                **(
                    {"blocked_cause": existing["blocked_cause"]}
                    if existing.get("blocked_cause")
                    else {}
                ),
            }
            if existing.get("blocked")
            else {}
        ),
        # A release the catalog revoked stays revoked, and is no supplier, until the update takes over.
        **(
            {"revoked": True, "revoked_reason": existing.get("revoked_reason")}
            if existing.get("revoked")
            else {}
        ),
    }


def _failed_installation(
    validated,
    existing,
    error: Exception,
    source_trusted: bool,
    origin: str = "catalog",
    source_id: str | None = None,
    catalog_list: str | None = None,
    state: dict[str, Any] | None = None,
):
    existing = existing if isinstance(existing, dict) else {}
    message = refusal_text(error)
    if (
        state is not None
        and existing.get("state") == "staged"
        and isinstance(existing.get("staged_manifest"), dict)
        and closure.broken_by(state, validated.provider_id, None)
    ):
        # The staged release, whether it updates an active one or is a first install still waiting for the
        # restart, is what another plugin will rely on after it, so a restage that failed does not take it
        # away.
        installation = dict(existing)
        installation["last_error"] = message
        return installation
    if existing.get("active_version"):
        installation = dict(existing)
        if installation.get("state") == "staged":
            # A restage that fails drops the staged update the row still holds.
            installation.pop(releases.STAGED_ROLLBACK, None)
            _abandon_staged_catalog_list(installation)
            if state is not None:
                _restore_active_source(state, validated.provider_id, installation)
            installation["state"] = "active"
        installation["last_error"] = message
        installation["staged_version"] = None
        installation["staged_path"] = None
        installation["staged_python_path"] = None
        installation["staged_manifest"] = None
        installation.pop("staged_supplied_by", None)
        installation.pop(releases.STAGED_SIGNED_SEED, None)
        _clear_staged_data(installation)
        # The restart a refresh asked for, to stop a revoked release, is still to come after a failed update.
        installation["pending_restart"] = bool(installation.get("revoked_restart"))
        return installation

    return {
        **_catalog_list_field(catalog_list),
        "provider_id": validated.provider_id,
        "kind": validated.kind,
        "name": validated.name,
        "active_version": None,
        "staged_version": None,
        "active_path": None,
        "python_path": None,
        "staged_path": None,
        "staged_python_path": None,
        "staged_manifest": None,
        "state": "failed",
        "pending_restart": False,
        "installed_at": utcnow_iso(),
        "activated_at": None,
        "last_error": message,
        "trusted": bool(source_trusted),
        "origin": origin,
        "source_id": source_id,
        "source_bound": True,
        "manifest": validated.raw,
        "enabled": existing.get("enabled", True),
        "config": existing.get("config", {}),
    }


def _refuse_a_release_that_breaks_dependents(
    state: dict[str, Any],
    provider_id: str,
    version: str | None,
    manifest: dict[str, Any],
) -> None:
    """Refuse a release of an installed plugin that drops a capability something installed or staged relies on."""
    row = (state.get("installations") or {}).get(provider_id)
    if isinstance(row, dict) and (
        row.get("active_version") or row.get("staged_version")
    ):
        broken = closure.broken_by(state, provider_id, manifest)
        if broken:
            raise ProviderHubInstallError(
                closure.breaks_text(provider_id, version, broken)
            )


def _bundled_wheels_argument(validated, bundle_path: Path) -> dict[str, Path]:
    """The staged bundle, for an environment build that installs from the wheels the bundle carries.

    A bundle without wheels builds from the index and needs nothing from its files.
    """
    return {"bundle_path": bundle_path} if declared_wheels(validated) else {}


_ANY_INSTALLATION = object()


def _check_catalog_registration(state, source_id, expected):
    if (
        expected is not _UNSET
        and source_id is not None
        and (
            source_id not in (state.get("catalog_sources") or {})
            or releases.catalog_registration(state, source_id) != expected
        )
    ):
        raise CatalogRegistrationChanged(
            "the catalog registration changed while the release was being prepared"
        )


def _running_release_candidate(installation, kind):
    if not isinstance(installation, dict) or not installation.get("active_version"):
        return None
    raw = installation.get("manifest")
    paths = installation.get("active_path"), installation.get("python_path")
    if not isinstance(raw, dict) or not all(
        isinstance(path, str) and path for path in paths
    ):
        return None
    try:
        manifest = _validate_kind_manifest(
            kind,
            raw,
            bool(installation.get("trusted", False)),
            allow_local_source=(installation.get("origin") == "local"),
        )
    except ManifestValidationError:
        return None
    return manifest, *paths


def _saved_runtime_verifies(row, candidate) -> bool:
    if candidate is None:
        return False
    manifest, bundle, interpreter = candidate
    try:
        paths = seed.resolve_paths(
            provider_hub_dir(),
            manifest.raw,
            bundle,
            interpreter,
            require_signed=row.get(releases.ACTIVE_SIGNED_SEED) is True,
        )
        if (
            paths is None
            or not paths[0].is_dir()
            or not paths[1].is_file()
            or not os.access(paths[1], os.X_OK)
        ):
            return False
        verify_bundle_tree(manifest, paths[0])
    except (OSError, ValueError):
        return False
    return True


def _stage_validated(
    validated,
    source_trusted: bool,
    origin: str,
    source_id: str | None,
    bundle_stager,
    catalog_url: str | None = None,
    install_timeout: float | None = None,
    checkpoint=None,
    catalog_list: str | None = None,
    ready_release: seed.Release | None = None,
    expected_installation: Any = _ANY_INSTALLATION,
    defer_active_data_copy: bool = False,
    enable_on_install: bool = True,
    signed_seed: bool = False,
    expected_registration: Any = _UNSET,
    stage_guard=None,
    migration_install: dict | None = None,
    activate_live: bool = False,
) -> dict[str, Any]:
    """Shared install core: prepare the release, smoke-test, record.

    A verified runtime pair can be staged directly. A seeded release stays
    outside the writable environment registry and the list of files to clean up.
    When boot supplies an expected installation, a concurrent change wins.
    Boot can defer the active data copy and its smoke test until activation has
    confirmed that previous workers have stopped.

    ``bundle_stager(validated, deadline) -> Path`` decides where the bundle comes
    from (catalog fetch vs already-extracted local files). ``install_timeout``, when
    set, is a single wall-clock budget for the whole stage (bundle fetch + venv
    build) shared via ``deadline``, so the startup auto-install can't run past it;
    ``None`` (manual installs) leaves it unbounded.

    ``checkpoint(message)`` runs before each step and raises ProviderHubStopped
    when the job was stopped. A stop records nothing, so a fresh install leaves no
    row and an update leaves the active version as it was, and it removes the
    bundle and venv this run staged. Recording is the last step it can stop.
    """
    step = checkpoint or (lambda message: None)
    staged = []
    env_path = None
    data_path = None
    data_key = None
    data_fingerprint = None
    data_from_active = False
    data_deferred = False
    with (
        datadir.release_lock
        if validated.kind == TRANSLATOR
        else contextlib.nullcontext()
    ):
        state = load_state()
        current = (state.get("installations") or {}).get(validated.provider_id)
        if _translator_removed(current) and validated.kind == TRANSLATOR:
            _check_catalog_registration(state, source_id, expected_registration)
            if (
                expected_installation is not _ANY_INSTALLATION
                and current != expected_installation
            ):
                raise ProviderHubInstallError(
                    f"{validated.provider_id} changed while the seed was being chosen"
                )
            ready, previous_stopped = _boot_data_workers_ready(
                validated.provider_id, current
            )
            # Finish the old owner's removal before preparing the new release's worker data.
            if not ready or not _drop_removed_row(
                validated.provider_id, previous_stopped=previous_stopped
            ):
                raise ProviderHubInstallError(
                    "The translator removal is still being cleaned up. Retry the install."
                )
            state = load_state()
            if expected_installation is not _ANY_INSTALLATION:
                expected_installation = None

    def check_catalog(state):
        _check_catalog_registration(state, source_id, expected_registration)
        if stage_guard is not None:
            stage_guard(state)
        current = (state.get("installations") or {}).get(validated.provider_id)
        if _translator_removed(current):
            raise ProviderHubInstallError(
                "The translator removal is still being cleaned up. Retry the install."
            )

    check_catalog(state)
    # Every route that installs or updates ends here, a local package included, so a revoked release is
    # refused whichever way it was asked for.
    revoked = _revocation_refusal(
        state,
        validated.provider_id,
        validated.version,
        validated.raw.get("name"),
        "installed",
    )
    if revoked:
        raise ProviderHubInstallError(revoked)
    existing = (state.get("installations") or {}).get(validated.provider_id)
    if (
        expected_installation is not _ANY_INSTALLATION
        and existing != expected_installation
    ):
        raise ProviderHubInstallError(
            f"{validated.provider_id} changed while the seed was being chosen"
        )
    if isinstance(existing, dict) and kind_of(existing) != validated.kind:
        # An installation's kind never changes: the id already belongs to a
        # plugin of another kind, and replacing it would hand that plugin's
        # settings, bindings and dependents to something else.
        raise ProviderHubInstallError(
            f"{validated.provider_id} is installed as a {kind_of(existing)} plugin and cannot "
            f"become a {validated.kind} plugin"
        )
    existing_version = (
        existing.get("active_version") if isinstance(existing, dict) else None
    )
    is_update = bool(existing_version)
    # A plugin removed in this run keeps its active release until the restart, so installing it again before then
    # reads as an update. It is a fresh install for everything that follows a removal: whose data it may take, and
    # what the kind makes ready.
    is_fresh = not is_update or (
        isinstance(existing, dict) and existing.get("state") == "removed"
    )
    action = "stage_update" if is_update else "install"

    with (
        record_job(
            action,
            target_kind="provider",
            target_id=validated.provider_id,
            target_name=validated.raw.get("name") or validated.provider_id,
            from_version=existing_version,
            to_version=validated.version,
            details={
                "catalog_url": catalog_url,
                "trusted": source_trusted,
                "origin": origin,
            },
        ) as job,
        pin_scope(),
    ):
        try:
            deadline = (
                None
                if install_timeout is None
                else time.monotonic() + max(0.0, install_timeout)
            )

            def time_left() -> float:
                if deadline is None:
                    return float("inf")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ProviderHubInstallError(
                        f"install for {validated.provider_id} exceeded its time budget"
                    )
                return left

            root = provider_hub_dir()
            if ready_release is not None:
                step("Checking the prepared release")
                paths = seed.resolve_paths(
                    root,
                    validated.raw,
                    ready_release.bundle,
                    ready_release.interpreter,
                    require_signed=signed_seed,
                )
                if paths is None:
                    raise ProviderHubInstallError(
                        "the prepared release could not be verified"
                    )
                bundle_path, staged_python_path = paths
                if not ready_release.seeded:
                    env_path = staged_python_path.parent.parent
            else:
                step(
                    "Checking the cached bundle"
                    if migration_install is not None
                    else "Downloading the provider"
                )
                _pin(_bundle_path_for(validated, origin=origin))
                bundle_path = bundle_stager(validated, deadline)
                if migration_install is None:
                    staged.append(bundle_path)

            if expected_registration is not _UNSET:
                check_catalog(load_state())
            has_data = datadir.declared(validated.raw)
            if has_data:
                step("Preparing the plugin's data")
                if defer_active_data_copy:
                    _, data_from_active = _stage_data_source(
                        state,
                        validated.provider_id,
                        existing or {},
                        source_id,
                        validated.kind,
                        origin,
                        validated.raw,
                    )
                    data_deferred = data_from_active
                # The stage keeps its identity even when the data copy must wait until activation.
                data_key = uuid.uuid4().hex
            workspace = (
                datadir.smoke_workspace(root)
                if has_data and not data_deferred
                else contextlib.nullcontext()
            )
            with workspace as probe_data:
                if probe_data is not None:
                    snapshot_deadline = time.monotonic() + min(
                        datadir.QUIESCE_TIMEOUT, time_left()
                    )
                    data_fingerprint, data_from_active = _copy_staged_release_data(
                        validated,
                        state,
                        source_id,
                        origin,
                        probe_data,
                        snapshot_deadline,
                        check_catalog,
                    )
                if ready_release is None:
                    step("Installing the provider's dependencies")
                    install_remaining = None if deadline is None else time_left()
                    offline = (
                        {"cache_only": True} if migration_install is not None else {}
                    )
                    env_path = PluginEnvironment(root).install(
                        validated,
                        timeout=install_remaining,
                        **offline,
                        **_bundled_wheels_argument(validated, bundle_path),
                    )
                    staged.append(env_path)
                    staged_python_path = python_executable(env_path)
                if not data_deferred:
                    step("Checking that the provider starts")
                    smoke_timeout = None if deadline is None else min(10.0, time_left())
                    scratch = (
                        datadir.smoke_workspace(root)
                        if migration_install is not None and probe_data is None
                        else contextlib.nullcontext(probe_data)
                    )
                    with scratch as smoke_data:
                        get_kind(validated.kind).smoke_test(
                            validated,
                            bundle_path,
                            staged_python_path,
                            timeout=smoke_timeout,
                            **(
                                {"data_dir": smoke_data}
                                if smoke_data is not None
                                else {}
                            ),
                        )
                step("Recording the installation")
                if probe_data is not None:
                    target = datadir.release_path(root, validated.provider_id, data_key)
                    datadir.publish_probe_data(probe_data, target)
                    data_path = target
        except (ProviderHubStopped, CatalogRegistrationChanged):
            if data_path is not None:
                datadir.remove(data_path)
            _discard_stopped_install(staged)
            raise
        except Exception as error:
            if data_path is not None:
                datadir.remove(data_path)
            install_error = error
            if env_path is not None:
                # An environment this install built and nothing records or uses
                # would otherwise stay on disk for good.
                release_pins()
                env_registry.discard_if_unused(provider_hub_dir(), env_path)
            if isinstance(error, datadir.SnapshotRefused):
                raise ProviderHubInstallError(str(error)) from error

            def record_failed_install(
                state: dict[str, Any],
            ) -> tuple[Any, dict[str, Any]]:
                check_catalog(state)
                installations = state.setdefault("installations", {})
                current = installations.get(validated.provider_id)
                if (
                    expected_installation is not _ANY_INSTALLATION
                    and current != expected_installation
                ):
                    return None, dict(current or {})
                installation = _failed_installation(
                    validated,
                    current,
                    install_error,
                    source_trusted,
                    origin,
                    source_id,
                    catalog_list,
                    state,
                )
                installations[validated.provider_id] = installation
                return current, dict(installation)

            with datadir.release_lock:
                _require_release_available(validated.provider_id)
                previous, failed = mutate_state(record_failed_install)
                _discard_superseded_data(
                    validated.provider_id, previous, failed.get("staged_data_key")
                )
            raise ProviderHubInstallError(str(install_error)) from install_error

        before_staging: dict[str, Any] = {}

        def record_staged_install(state: dict[str, Any]) -> dict[str, Any]:
            check_catalog(state)
            installations = state.setdefault("installations", {})
            # What the row was before this write, to put back if the install is refused after it.
            before_staging.clear()
            before_staging["row"] = copy.deepcopy(
                installations.get(validated.provider_id)
            )
            current = installations.get(validated.provider_id)
            if (
                expected_installation is not _ANY_INSTALLATION
                and current != expected_installation
            ):
                raise ProviderHubInstallError(
                    f"{validated.provider_id} changed while the seed was being checked"
                )
            if (
                is_fresh
                and isinstance(current, dict)
                and current.get("state") == "removed"
            ):
                # The row of a plugin removed in this run still carries its saved settings and keys. They go to the
                # same plugin from the same source and to nobody else, so a package from another source, or an
                # upload over a catalog install, starts with none, before anything is copied from the row.
                active = _release_slots(state, validated.provider_id).get(
                    releases.ACTIVE
                )
                same_owner = _active_release_owned(state, current, active) and (
                    active.source_id,
                    active.origin,
                ) == (source_id, origin)
                if active is None and not isinstance(state, releases.StateDocument):
                    same_owner = (
                        current.get("source_id") == source_id
                        and (current.get("origin") or origin) == origin
                        and current.get("trust_note") != _SOURCE_REMOVED_NOTE
                    )
                if not same_owner:
                    current = {**current, "config": {}, "delete_release_data": True}
            _refuse_a_release_that_breaks_dependents(
                state, validated.provider_id, validated.version, validated.raw
            )
            installation = _staged_installation(
                validated,
                current,
                bundle_path,
                staged_python_path,
                source_trusted,
                origin,
                source_id,
                catalog_list,
            )
            if signed_seed:
                installation[releases.STAGED_SIGNED_SEED] = True
            if migration_install is not None:
                installation["migration_install"] = migration_install
            if data_key:
                installation["staged_data_key"] = data_key
                installation["staged_data_from_active"] = data_from_active
                if not data_deferred:
                    installation["staged_data_fingerprint"] = data_fingerprint
            plugin = (
                parse_plugin_manifest(validated.raw)
                if validated.raw.get("schema_version") == 2
                else None
            )
            if plugin is not None:
                # Which installed plugin supplies each capability it needs, kept with the release.
                installation["staged_supplied_by"] = closure.supplier_map(
                    state, plugin, validated.provider_id
                )
            installations[validated.provider_id] = installation
            if validated.provider_id == "autotranslate":
                migrate_autotranslate_settings(state)
            if isinstance(state, releases.StateDocument):
                state.staging_install = validated.provider_id
            # The environment passed the worker check, so it is now the one
            # recorded for this dependency set (a no-op when it already is).
            if env_path is not None:
                env_registry.register_environment(
                    state, environment_fingerprint(validated), env_path
                )
            # The plugin's secret paths join the persisted set now, so a
            # credential configured through the settings card is encrypted
            # at rest from the first save and stays covered after removal.
            _persist_plugin_secret_paths(state, installation)
            return dict(installation)

        try:
            with datadir.release_lock:
                _require_release_available(validated.provider_id)
                if env_path is None:
                    installation = mutate_state(record_staged_install)
                else:
                    with env_registry.recording_environment(env_path):
                        installation = mutate_state(record_staged_install)
                if is_fresh:
                    try:
                        claim_kept_data(
                            validated.provider_id, source_id, validated.kind, origin
                        )
                    except ProviderHubInstallError:
                        _undo_staging(validated.provider_id, before_staging.get("row"))
                        raise
        except env_registry.EnvironmentGone as error:
            if data_path is not None:
                datadir.remove(data_path)
            raise ProviderHubInstallError(str(error)) from error
        except ProviderHubInstallError:
            if data_path is not None:
                datadir.remove(data_path)
            _discard_stopped_install(staged)
            raise
        if is_fresh:
            # The saved settings may have come back with the kept data, so the row is read again before the
            # required fields are judged.
            installation = dict(
                (load_state().get("installations") or {}).get(validated.provider_id)
                or installation
            )
        with datadir.release_lock:
            _discard_superseded_data(
                validated.provider_id, before_staging.get("row"), data_key
            )
        missing_required = (
            missing_required_fields(installation)
            if is_fresh and enable_on_install
            else []
        )
        if (
            is_fresh
            and enable_on_install
            and not get_kind(validated.kind).on_installed(
                validated.provider_id, missing_required=missing_required
            )
        ):
            # First install: opt the provider into Bazarr's enabled_providers so
            # the new plugin is search-eligible without a separate UI toggle.
            # When that cannot be saved the install is staged but disabled,
            # and saying so beats reporting a provider that will not search.
            raise ProviderHubSettingsError(
                f"it was staged but could not be enabled: {ENABLED_PROVIDERS_NOT_SAVED}. "
                "Enable it once the configuration can be written"
            )
        required_suffix = ""
        if (
            validated.kind == SUBTITLE_PROVIDER
            and missing_required
            and not get_kind(validated.kind).is_enabled(installation)
        ):
            required_suffix = (
                ". It is not enabled yet because it still needs its required settings: "
                "add it under Enabled search providers and fill them in"
            )
        if (
            activate_live
            and not _DEFER_LIVE_ACTIVATION.get()
            and not signed_seed
            and migration_install is None
            and get_kind(validated.kind).attach_policy == ATTACH_LIVE
        ):
            activation = activate_release(
                validated.provider_id,
                _expected_staged={
                    "staged_version": validated.version,
                    "staged_path": str(bundle_path),
                    "staged_python_path": str(staged_python_path),
                },
                _already_smoke_tested=not data_deferred,
                _record_job=False,
            )
            if activation.outcome == ACTIVATION_FAILED:
                raise ProviderHubInstallError(activation.error or "Activation failed")
            latest = (load_state().get("installations") or {}).get(
                validated.provider_id
            )
            if isinstance(latest, dict):
                installation = dict(latest)
            if activation.outcome == ACTIVATED:
                if is_update:
                    message = f"Updated {existing_version} -> {validated.version} and activated"
                else:
                    message = (
                        f"Installed and activated v{validated.version}{required_suffix}"
                    )
            elif activation.outcome == ACTIVATION_WAITING:
                fallback = activation.error or "restart Bazarr+ to activate"
                if is_update:
                    message = f"Staged update {existing_version} -> {validated.version} ({fallback})"
                else:
                    message = f"Staged install of v{validated.version} ({fallback}){required_suffix}"
            else:
                message = (
                    f"Staged update {existing_version} -> {validated.version}"
                    if is_update
                    else f"Staged install of v{validated.version}{required_suffix}"
                )
            job.update(message=message)
            return _redact_installation(installation)
        if is_update:
            message = (
                f"Staged update {existing_version} -> {validated.version} "
                f"(restart Bazarr+ to activate)"
            )
        else:
            message = f"Staged install of v{validated.version} (restart Bazarr+ to activate){required_suffix}"
        job.update(message=message)
        return _redact_installation(installation)


def _discard_superseded_data(plugin_id: str, previous, keep_key: str | None) -> None:
    if not isinstance(previous, dict):
        return
    old_key = previous.get("staged_data_key")
    if (
        old_key
        and old_key not in (keep_key, previous.get("active_data_key"))
        and not previous.get("staged_data_rollback")
    ):
        try:
            datadir.remove(datadir.release_path(provider_hub_dir(), plugin_id, old_key))
        except (OSError, datadir.DataFolderError):
            logging.getLogger(__name__).warning(
                "Could not clear superseded staged data for %s",
                plugin_id,
                exc_info=True,
            )


def _undo_staging(provider_id: str, previous: Any) -> None:
    """Put the installation row back as it was before an install staged over it, or take the new row out when
    there was none."""

    def restore(state: dict[str, Any]) -> None:
        installations = state.setdefault("installations", {})
        if isinstance(previous, dict):
            installations[provider_id] = previous
        else:
            installations.pop(provider_id, None)

    mutate_state(restore)


def _discard_stopped_install(paths) -> None:
    """Remove files the refused install prepared if no current release or other install needs them."""
    if not paths:
        return
    hub = provider_hub_dir()
    # A replacement can publish a slot for the same bundle while this job is running.
    # Hold staging and pin changes until the current references have been checked.
    with datadir.release_lock, _ENV_LOCK:
        release_pins()
        try:
            state = load_state_strict()
            env_registry.validate_inventory(state)
        except Exception:
            logging.getLogger(__name__).warning(
                "Could not read the current plugin releases for cleanup", exc_info=True
            )
            return
        in_use = env_registry.referenced_env_paths(state)
        in_use.update(
            path_key(row[key])
            for row in (state.get("installations") or {}).values()
            if isinstance(row, dict)
            for key in ("active_path", "staged_path")
            if isinstance(row.get(key), str) and row[key]
        )
        in_use.update(
            path_key(release["bundle_path"])
            for release in getattr(state, "retained_releases", ())
            if release.get("bundle_path")
        )
        for path in paths:
            if path_key(path) in in_use or is_pinned(path):
                continue
            if env_registry.is_environment_path(hub, path):
                env_registry.discard_if_unused(hub, path)
            else:
                env_registry.remove_inside_hub(hub, path)


def stage_install(
    manifest: dict[str, Any],
    install_timeout: float | None = None,
    checkpoint=None,
    source_id: str | None = None,
    catalog_list: str | None = None,
    *,
    expected_registration: Any = _UNSET,
    stage_guard=None,
    migration_install: dict | None = None,
    activate_live: bool = True,
) -> dict[str, Any]:
    """Install ``manifest``, bound to the catalog entry Bazarr+ holds for it.

    ``source_id`` names the source whose entry it is; without it, the entry whose
    manifest equals this one binds it. A manifest no entry holds installs
    untrusted with no source, so it gets no updates. ``catalog_list`` is the list
    the caller already resolved the entry from; without it the list is found by
    matching the manifest against the stored entries.
    """
    state = load_state()
    _check_catalog_registration(state, source_id, expected_registration)
    if isinstance(manifest, dict):
        source_id, source_trusted = _catalog_binding(manifest, state, source_id)
        if catalog_list not in (CATALOG_LIST_PROVIDERS, CATALOG_LIST_PLUGINS):
            catalog_list = _manifest_catalog_list(manifest, state, source_id)
    else:
        source_id, source_trusted = None, False
        catalog_list = CATALOG_LIST_PROVIDERS
    # The entry's own kind validates it: a translator is not a subtitle provider.
    kind = _kind_for_manifest(manifest)
    validated = kind.validate_manifest(manifest, source_trusted)
    refusal = _install_refusal(
        state,
        source_id,
        validated.provider_id,
        kind.name,
        validated.version,
        validated.raw.get("name"),
    ) or _host_refusal({"manifest": manifest}, current_host())
    if refusal:
        raise ProviderHubInstallError(refusal)
    _refuse_a_release_that_breaks_dependents(
        state, validated.provider_id, validated.version, validated.raw
    )
    origin = "catalog"
    manifest_source = (
        validated.raw.get("source") if isinstance(validated.raw, dict) else None
    )
    catalog_url = (
        manifest_source.get("catalog_url")
        if isinstance(manifest_source, dict)
        else None
    )
    ready_release = None
    source = (state.get("catalog_sources") or {}).get(source_id)
    official = (
        source_trusted
        and is_official_catalog_source(source_id)
        and isinstance(source, dict)
    )
    if (
        official
        and catalog_list == CATALOG_LIST_PLUGINS
        and source.get("catalog_status") == floor.CATALOG_STATUS_BUNDLED
        and floor.signed_context(source) is None
    ):
        raise ProviderHubInstallError("the bundled plugin catalog no longer verifies")
    if official and not source.get("dev_ref"):
        existing = (state.get("installations") or {}).get(validated.provider_id)
        config_candidate = None
        if (
            isinstance(existing, dict)
            and existing.get("source_id") == source_id
            and kind_of(existing) == kind.name
        ):
            config_candidate = _running_release_candidate(existing, kind)
        ready_release = seed.select_release(
            provider_hub_dir(),
            validated.provider_id,
            config_candidate=config_candidate,
            requested=validated.raw,
        )
    mirror_channel = (
        _bundle_mirror_channel(state, source_id) if migration_install is None else None
    )
    token = _BUNDLE_MIRROR_CHANNEL.set(mirror_channel)
    try:
        if mirror_channel is not None:
            transport.restore_state(state.get("transport"))
        return _stage_validated(
            validated,
            source_trusted,
            origin,
            source_id,
            _fetch_bundle if migration_install is None else _cached_bundle,
            catalog_url=catalog_url,
            install_timeout=install_timeout,
            checkpoint=checkpoint,
            catalog_list=catalog_list,
            ready_release=ready_release,
            expected_registration=releases.catalog_registration(state, source_id),
            stage_guard=stage_guard,
            migration_install=migration_install,
            activate_live=activate_live and migration_install is None,
        )
    finally:
        _BUNDLE_MIRROR_CHANNEL.reset(token)
        if mirror_channel is not None:
            _persist_transport()


def _activate_seeded_translator(plugin_id: str) -> bool:
    """Start a verified image translator release at boot, or keep a valid config release."""
    rollback_field = _TRANSLATOR_SEED_ROLLBACK_FIELDS[plugin_id]
    kind = get_kind(TRANSLATOR)
    state = load_state_strict()
    official = (state.get("catalog_sources") or {}).get(
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
    ) or {}
    if official.get("dev_ref") or official.get("enabled") is False:
        return False
    existing = (state.get("installations") or {}).get(plugin_id)
    if isinstance(existing, dict) and (
        existing.get("state") in ("staged", "removed")
        or not kind.is_enabled(existing)
        or kind_of(existing) != TRANSLATOR
        or existing.get("source_id") != OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
        or not existing.get("trusted")
        or (existing.get("origin") or "catalog") != "catalog"
    ):
        return False

    config = _running_release_candidate(existing, kind)
    if config is not None and _seed_rollback_held(
        existing, _release_slots(state, plugin_id).get(releases.ACTIVE), rollback_field
    ):
        # Reverify the exact restored release, whether it lives in config or in the image.
        restored = seed.select_release(
            provider_hub_dir(),
            plugin_id,
            config_candidate=config,
            requested=config[0].raw,
            usable=lambda release: (
                not _revocation_refusal(
                    state, plugin_id, release.manifest.version, release.manifest.name
                )
            ),
        )
        if (
            restored is not None
            and (str(restored.bundle), str(restored.interpreter)) == config[1:]
        ):
            return True

    def usable(release: seed.Release) -> bool:
        manifest = release.manifest
        if _revocation_refusal(state, plugin_id, manifest.version, manifest.name):
            return False
        if not release.seeded:
            return True
        entry = {"source": OFFICIAL_PLUGIN_CATALOG_SOURCE_ID, "manifest": manifest.raw}
        needs = (
            _closure_of(state, entry)
            if closure.has_needs(manifest.raw)
            else closure.Closure()
        )
        if not needs.resolved or any(
            member.plugin_id != plugin_id for member in needs.members
        ):
            return False
        if config is None:
            return True
        delta = consent.update_delta(state, config[0].raw, entry, needs)
        return not delta["needs_consent"]

    chosen = seed.select_release(
        provider_hub_dir(), plugin_id, config_candidate=config, usable=usable
    )
    if chosen is None:
        return False
    if not chosen.seeded or (
        config is not None
        and (str(chosen.bundle), str(chosen.interpreter)) == config[1:]
    ):
        return True
    _stage_validated(
        chosen.manifest,
        True,
        "catalog",
        OFFICIAL_PLUGIN_CATALOG_SOURCE_ID,
        None,
        catalog_list=CATALOG_LIST_PLUGINS,
        ready_release=chosen,
        expected_installation=existing,
        defer_active_data_copy=True,
    )
    with datadir.release_lock:
        staged = (load_state().get("installations") or {}).get(plugin_id)
        if not isinstance(staged, dict) or staged.get("state") != "staged":
            return False
        ready, _ = _boot_data_workers_ready(plugin_id, staged)
        return ready and activate_release(plugin_id, at_boot=True).activated


def activate_google_seed() -> bool:
    """Start Google's verified image release at boot, or keep a valid config release.

    The translator startup code decides whether the engine is wanted. This
    function stages only the designated Google release and uses normal
    activation. An explicit rollback keeps its verified release until another
    release activates. Baked trust is read-only and no fetched catalog is needed.
    """
    return _activate_seeded_translator(seed.GOOGLE_PLUGIN_ID)


def activate_ai_translator_seed() -> bool:
    """Start AI Subtitle Translator's verified image release at boot when present."""
    return _activate_seeded_translator(seed.AI_TRANSLATOR_PLUGIN_ID)


def _find_catalog_entry(
    state: dict[str, Any],
    source_id: Any,
    provider_id: Any,
    version: Any,
    *,
    entry_key: Any = None,
    catalog_list: Any = None,
    manifest: Any = None,
) -> tuple[str, dict[str, Any]] | None:
    """The stored key and entry a request names, or None when the source lists none.

    One source can list the same id and version in both the providers and the
    plugins list, with different manifests, so the triple alone is not an identity.
    A stored key names one entry exactly. Otherwise a manifest picks the entry it
    equals, and failing that the list the caller prefers wins (providers when none
    is given), so a request never lands on a copy it did not ask for.
    """
    wanted = _trust_manifest(manifest) if isinstance(manifest, dict) else None
    preferred = catalog_list or CATALOG_LIST_PROVIDERS
    best: tuple[int, str, dict[str, Any]] | None = None
    for key, entry in (state.get("catalog_entries") or {}).items():
        if not (
            isinstance(entry, dict)
            and entry.get("source") == source_id
            and entry.get("provider_id") == provider_id
            and entry.get("version") == version
            and isinstance(entry.get("manifest"), dict)
        ):
            continue
        if entry_key is not None and key != entry_key:
            continue
        if wanted is not None and _trust_manifest(entry["manifest"]) != wanted:
            continue
        # Entries stored before the plugins list existed carry no catalog_list and came from providers.
        rank = (
            0 if entry.get("catalog_list", CATALOG_LIST_PROVIDERS) == preferred else 1
        )
        if best is None or rank < best[0]:
            best = (rank, key, entry)
    return (best[1], best[2]) if best else None


def _held_catalog_entry(
    state: dict[str, Any],
    source_id: Any,
    provider_id: Any,
    version: Any,
    entry_key: Any = None,
) -> dict[str, Any] | None:
    found = _find_catalog_entry(
        state, source_id, provider_id, version, entry_key=entry_key
    )
    return found[1] if found else None


def _requested_entry(
    state: dict[str, Any],
    source_id: Any,
    provider_id: Any,
    version: Any,
    manifest: Any = None,
    *,
    entry_key: Any = None,
    catalog_list: Any = None,
) -> tuple[str, dict[str, Any]]:
    """The key and entry an install request names, or ProviderHubInstallError."""
    if manifest is not None:
        if not isinstance(manifest, dict):
            raise ProviderHubInstallError("manifest must be an object")
        source_id, _trusted = _catalog_binding(manifest, state)
        if source_id is None:
            raise ProviderHubInstallError(
                "the manifest matches no catalog entry; install it by source, provider_id and version"
            )
        provider_id, version = manifest_provider_id(manifest), manifest.get("version")
    elif not all(
        isinstance(value, str) and value for value in (source_id, provider_id, version)
    ):
        raise ProviderHubInstallError("source, provider_id and version are required")
    found = _find_catalog_entry(
        state,
        source_id,
        provider_id,
        version,
        entry_key=entry_key,
        catalog_list=catalog_list,
        manifest=manifest,
    )
    if found is None:
        raise ProviderHubInstallError(
            f"{source_id} does not list {provider_id} {version}; refresh the catalog and try again"
        )
    key, entry = found
    refusal = (
        _install_refusal(
            state,
            source_id,
            provider_id,
            catalog_kind_of(entry),
            version,
            entry.get("name"),
        )
        or _host_refusal(entry, current_host())
        or _closure_refusal(state, entry)
    )
    if refusal:
        raise ProviderHubInstallError(refusal)
    return key, entry


def resolve_catalog_install(
    source_id: Any = None,
    provider_id: Any = None,
    version: Any = None,
    manifest: Any = None,
    catalog_list: Any = None,
) -> dict[str, Any]:
    """The catalog entry an install request names, as ``{source, provider_id,
    version, name, entry_key, kind}``, or ProviderHubInstallError with the reason it is refused.

    A request names an entry by source, provider id and version. A raw manifest
    is taken only when it equals an entry Bazarr+ holds, and then names that one.
    ``catalog_list`` says which list to prefer when the source lists the same id
    and version in both. The ``entry_key`` returned pins the one entry, so the
    install that follows reads the entry that was checked here.
    """
    state = load_state()
    key, entry = _requested_entry(
        state, source_id, provider_id, version, manifest, catalog_list=catalog_list
    )
    return {
        "source": entry["source"],
        "catalog_registration": releases.catalog_registration(state, entry["source"]),
        "provider_id": entry["provider_id"],
        "version": entry["version"],
        "name": entry.get("name") or entry["provider_id"],
        "entry_key": key,
        "kind": catalog_kind_of(entry),
    }


def _source_description(state: dict[str, Any]):
    """How a consent summary names the source of a plugin: from Bazarr+'s own record, never the manifest."""
    sources = state.get("catalog_sources") or {}

    def describe(source_id: Any) -> dict[str, Any]:
        source = sources.get(source_id) if isinstance(sources, dict) else None
        source = source if isinstance(source, dict) else {}
        official = is_official_catalog_source(source_id)
        return {
            "id": source_id,
            "name": source.get("name") or source_id,
            "official": official,
            "trusted": bool(source.get("trusted")),
            "development": dev_source.is_dev_source(source_id, source),
            "signature": source.get("catalog_signature") if official else None,
        }

    return describe


CONSENT_MISSING_REASON = (
    "This kind of plugin needs your consent before it is installed."
)
CONSENT_CHANGED_REASON = "What this install would add has changed since it was shown to you. Review it again before you agree."


class _StagedMembers(list):
    """The ids of the plugins a call staged, and the kind of each one that was switched on before it started.

    Removing a plugin switches it off, so a discard puts back the ones the person already had on."""

    def __init__(self, ids=(), was_enabled=None):
        super().__init__(ids)
        self.was_enabled: dict[str, str] = dict(was_enabled or {})

    @staticmethod
    def snapshot_enabled(resolved) -> dict[str, str]:
        found: dict[str, str] = {}
        for member in resolved.members:
            if member.reason == "root":
                continue
            try:
                if get_kind(member.plugin.kind).is_enabled(
                    {"provider_id": member.plugin_id}
                ):
                    found[member.plugin_id] = member.plugin.kind
            except Exception:
                continue
        return found


def _stage_closure_members(
    resolved, source_id: str, checkpoint=None, *, expected_registration: Any = _UNSET
) -> list[str]:
    """Stage the plugins a closure adds, dependencies first, before the plugin that needs them.

    Returns the ids of the rows this call wrote, which is what to discard if the plugin they were staged
    for then fails. A row counts as soon as ``stage_install`` wrote it, including a failed one, so a member
    that raises after recording its row is not left behind. When a member fails, the rows written before it
    in this call are discarded and the failure goes on.
    """

    def installed_ids() -> set[str]:
        # A row that only records an earlier failure is not an installation: a plugin this call installs over
        # one is new, and is discarded with the rest when the plugin being installed fails.
        return {
            str(pid)
            for pid, row in (load_state().get("installations") or {}).items()
            if isinstance(row, dict)
            and (row.get("active_version") or row.get("staged_version"))
        }

    before = installed_ids()
    # Only members this call has started to stage can have a row it wrote: a later member it never reached keeps
    # whatever row it had, a record of an earlier failure included.
    attempted: set[str] = set()
    was_enabled = _StagedMembers.snapshot_enabled(resolved)

    def written() -> "_StagedMembers":
        rows = load_state().get("installations") or {}
        return _StagedMembers(
            [
                member.plugin_id
                for member in resolved.members
                if member.reason != "root"
                and member.plugin_id in attempted
                and member.plugin_id not in before
                and member.plugin_id in rows
            ],
            was_enabled,
        )

    current = None
    try:
        for member in resolved.members:
            if member.reason == "root":
                continue
            current = member
            attempted.add(member.plugin_id)
            stage_install(
                member.entry["manifest"],
                checkpoint=checkpoint,
                source_id=source_id,
                catalog_list=member.entry.get("catalog_list", CATALOG_LIST_PROVIDERS),
                activate_live=False,
                **(
                    {"expected_registration": expected_registration}
                    if expected_registration is not _UNSET
                    else {}
                ),
            )
    except Exception as error:
        _discard_staged_members(
            written(), resolved.members[-1].plugin_id if resolved.members else None
        )
        if isinstance(error, ProviderHubSettingsError) and current is not None:
            # The member was staged and could not be enabled. It is discarded with the rest, and the
            # failure names it, because the plugin being installed was never staged.
            raise ProviderHubInstallError(
                f"{current.plugin.name}, which this install needs, could not be enabled, so nothing was "
                f"installed: {ENABLED_PROVIDERS_NOT_SAVED}"
            ) from error
        raise
    return written()


def _activate_closure_live(member_ids: list[str], root_id: str) -> dict[str, Any]:
    """Activate freshly staged closure dependencies and then their root plugin after all staging succeeds."""
    if not _DEFER_LIVE_ACTIVATION.get():
        for member_id in member_ids:
            row = (load_state().get("installations") or {}).get(member_id)
            if not isinstance(row, dict) or row.get("state") != "staged":
                continue
            if get_kind(kind_of(row)).attach_policy != ATTACH_LIVE:
                continue
            activation = activate_release(
                member_id, _already_smoke_tested=True, _record_job=False
            )
            if activation.outcome == ACTIVATION_FAILED:
                raise ProviderHubInstallError(
                    activation.error or f"Activation failed for {member_id}"
                )
        root_row = (load_state().get("installations") or {}).get(root_id)
        if isinstance(root_row, dict) and root_row.get("state") == "staged":
            if get_kind(kind_of(root_row)).attach_policy == ATTACH_LIVE:
                activation = activate_release(
                    root_id, _already_smoke_tested=True, _record_job=False
                )
                if activation.outcome == ACTIVATION_FAILED:
                    raise ProviderHubInstallError(
                        activation.error or f"Activation failed for {root_id}"
                    )
    latest = (load_state().get("installations") or {}).get(root_id)
    return _redact_installation(latest) if isinstance(latest, dict) else {}


def _discard_staged_members(plugin_ids: list[str], root_id: str | None = None) -> None:
    """Remove the plugins a call staged for a plugin that then failed to stage, last staged first.

    A plugin leaves only when nothing outside that failed closure depends on it, active or staged: the
    members themselves and the failed root do not count (the root's active release, when an update is the
    one that failed, needed the capability before the member existed), but a plugin another install adopted
    them for does, and keeps them. A removal that is refused or fails is logged.
    """
    own = set(plugin_ids) | ({root_id} if root_id else set())
    was_enabled = getattr(plugin_ids, "was_enabled", {})
    for plugin_id in reversed(plugin_ids):
        try:
            # A rollback: whatever an earlier removal kept of this plugin stays exactly as it was, whether or not this
            # install got as far as taking it over.
            removed = remove_installation(
                plugin_id,
                ignoring_dependents=frozenset(own),
                keep_data=False,
                rollback=True,
            )
            if removed and plugin_id in was_enabled:
                # The person had it on before this install, and removing it switched it off.
                get_kind(was_enabled[plugin_id]).set_enabled(
                    {"provider_id": plugin_id}, True
                )
        except Exception:
            # It stays, so it is no longer part of the failed closure: whatever it depends on is still
            # needed, and the next member is judged with it counted as a dependent.
            own.discard(plugin_id)
            logging.getLogger(__name__).exception(
                "Could not discard %s, which was staged for a plugin that failed to install",
                plugin_id,
            )


def _install_closure(state: dict[str, Any], entry: dict[str, Any]):
    """The closure an install of ``entry`` acts on, or ProviderHubInstallError when it has no plugin to install."""
    resolved = _closure_of(state, entry)
    if not resolved.resolved or not resolved.members:
        raise ProviderHubInstallError(
            resolved.refusal or "The plugins this one needs could not be resolved."
        )
    return resolved


def _closure_needs_consent(resolved) -> bool:
    """Whether installing this closure asks for the person's consent: any plugin in it that is not a subtitle provider."""
    return any(member.plugin.kind != SUBTITLE_PROVIDER for member in resolved.members)


def _provider_replacement_delta(
    state: dict[str, Any], entry: dict[str, Any], resolved: closure.Closure
):
    """An explicit catalog install can also replace a provider release that is already installed."""
    if catalog_kind_of(entry) != SUBTITLE_PROVIDER:
        return None
    provider = (state.get("installations") or {}).get(entry["provider_id"])
    if (
        not isinstance(provider, dict)
        or kind_of(provider) != SUBTITLE_PROVIDER
        or provider.get("state") == "removed"
        or not (provider.get("active_version") or provider.get("staged_version"))
    ):
        return None
    delta = _update_delta(state, provider, entry, resolved)
    return delta if delta and delta["needs_consent"] else None


def _catalog_install_summary(
    state: dict[str, Any],
    entry: dict[str, Any],
    resolved: closure.Closure,
    *,
    marks: bool = False,
) -> dict[str, Any]:
    summary = consent.install_summary(
        resolved,
        _source_description(state),
        consent.sandbox_status() if marks else None,
    )
    delta = _provider_replacement_delta(state, entry, resolved)
    if delta:
        summary["needs_consent"] = True
        summary["digest"] = consent.digest_of(
            {"install": summary["digest"], "update": delta["digest"]}
        )
    return summary


def install_consent(
    source_id: Any,
    provider_id: Any,
    version: Any,
    entry_key: Any = None,
    catalog_list: Any = None,
) -> dict[str, Any]:
    """The consent summary of installing the entry a request names, or ProviderHubInstallError with the
    reason it cannot be installed. It describes the plugin and its whole dependency closure and carries
    the digest an install request sends back."""
    state = load_state()
    _key, entry = _requested_entry(
        state,
        source_id,
        provider_id,
        version,
        entry_key=entry_key,
        catalog_list=catalog_list,
    )
    return _catalog_install_summary(
        state, entry, _install_closure(state, entry), marks=True
    )


def install_needs_consent(
    source_id: Any,
    provider_id: Any,
    version: Any,
    entry_key: Any = None,
    catalog_list: Any = None,
) -> bool:
    """Whether installing the entry a request names, with its closure, asks for consent."""
    state = load_state()
    _key, entry = _requested_entry(
        state,
        source_id,
        provider_id,
        version,
        entry_key=entry_key,
        catalog_list=catalog_list,
    )
    resolved = (
        closure.Closure()
        if catalog_kind_of(entry) == SUBTITLE_PROVIDER
        and not closure.has_needs(entry.get("manifest"))
        else _install_closure(state, entry)
    )
    return (
        _closure_needs_consent(resolved)
        or _provider_replacement_delta(state, entry, resolved) is not None
    )


def check_install_consent(
    digest: Any,
    source_id: Any,
    provider_id: Any,
    version: Any,
    entry_key: Any = None,
    catalog_list: Any = None,
) -> dict[str, Any]:
    """Check the summary digest before installing a different kind or expanding a provider's access.

    A digest sent for any other install must match too. Returns the summary it checked.
    """
    summary = install_consent(
        source_id, provider_id, version, entry_key=entry_key, catalog_list=catalog_list
    )
    if digest is None or digest == "":
        if summary.get("needs_consent") or any(
            member["kind"] != SUBTITLE_PROVIDER for member in summary["members"]
        ):
            raise ProviderHubConsentError(CONSENT_MISSING_REASON)
        return summary
    if digest != summary["digest"]:
        raise ProviderHubConsentError(CONSENT_CHANGED_REASON, changed=True)
    return summary


def install_catalog_entry(
    source_id: str,
    provider_id: str,
    version: str,
    checkpoint=None,
    entry_key: str | None = None,
    consent_digest: str | None = None,
    *,
    expected_registration: Any = _UNSET,
    install_timeout: float | None = None,
    stage_guard=None,
    migration_install: dict | None = None,
) -> dict[str, Any]:
    """Install the entry ``source_id`` lists for ``provider_id`` at ``version``.

    ``entry_key`` pins the stored entry a request resolved to, which matters when
    the source lists the same id and version in both catalog lists. An install of another kind or a provider
    replacement that adds access requires ``consent_digest`` to match the current summary, however it was queued.
    """
    state = load_state()
    _check_catalog_registration(state, source_id, expected_registration)
    if stage_guard is not None:
        stage_guard(state)
    registration = releases.catalog_registration(state, source_id)
    registration_kwargs = (
        {"expected_registration": registration} if registration is not None else {}
    )
    _key, entry = _requested_entry(
        state, source_id, provider_id, version, entry_key=entry_key
    )
    resolved = None
    if (
        closure.has_needs(entry.get("manifest"))
        or catalog_kind_of(entry) != SUBTITLE_PROVIDER
    ):
        resolved = _install_closure(state, entry)
    if consent_digest is not None:
        # The set may have changed since the request was accepted, so the job checks it again.
        shown = _catalog_install_summary(
            state, entry, resolved or _install_closure(state, entry)
        )
        if shown["digest"] != consent_digest:
            raise ProviderHubConsentError(CONSENT_CHANGED_REASON, changed=True)
    else:
        candidate = resolved or closure.Closure()
        if _closure_needs_consent(candidate) or _provider_replacement_delta(
            state, entry, candidate
        ):
            raise ProviderHubConsentError(CONSENT_MISSING_REASON)
    if stage_guard is not None:
        # A guarded first-boot install is for one release, without staging a dependency first.
        if resolved is None or len(resolved.members) != 1:
            raise ProviderHubInstallError(
                "This migration needs a standalone plugin release"
            )
        registration_kwargs.update(
            stage_guard=stage_guard,
            install_timeout=install_timeout,
            migration_install=migration_install,
        )
    # The plugins it extends or needs are installed first, from the same source, by the same rules.
    members = (
        _stage_closure_members(
            resolved,
            source_id,
            checkpoint,
            **(
                {"expected_registration": registration}
                if registration is not None
                else {}
            ),
        )
        if resolved is not None and stage_guard is None
        else []
    )
    try:
        # An entry stored before the plugins list existed carries no list and came from providers.
        staged_row = stage_install(
            entry["manifest"],
            checkpoint=checkpoint,
            source_id=source_id,
            catalog_list=entry.get("catalog_list", CATALOG_LIST_PROVIDERS),
            activate_live=not members,
            **registration_kwargs,
        )
        if members and migration_install is None:
            return _activate_closure_live(members, provider_id)
        return staged_row
    except ProviderHubSettingsError:
        # The plugin is staged and only could not be enabled: it keeps what it needs.
        raise
    except Exception:
        _discard_staged_members(members, provider_id)
        raise


def _local_source_description(state: dict[str, Any]):
    base = _source_description(state)

    def describe(source_id: Any) -> dict[str, Any]:
        if source_id is None:
            return {
                "id": None,
                "name": "Local package",
                "official": False,
                "trusted": False,
                "local": True,
                "development": False,
                "signature": None,
            }
        return base(source_id)

    return describe


def _normalize_local_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(manifest)
    if normalized.get("source") is None:
        normalized["source"] = {"type": "local"}
    return normalized


def _validate_kind_manifest(
    kind, manifest: dict[str, Any], trusted: bool, *, allow_local_source: bool = False
):
    sig = inspect.signature(kind.validate_manifest)
    if "allow_local_source" in sig.parameters:
        return kind.validate_manifest(
            manifest, trusted, allow_local_source=allow_local_source
        )
    return kind.validate_manifest(manifest, trusted)


def _verify_local_payload_files(validated, bundle_root: Path) -> None:
    resolved_root = bundle_root.resolve()
    for relative_path, expected_sha256 in validated.files.items():
        file_path = bundle_root / relative_path
        if file_path.is_symlink():
            raise ProviderHubInstallError(
                f"symlink not allowed in package: {relative_path}"
            )
        try:
            resolved_file = file_path.resolve(strict=True)
        except OSError as error:
            raise ProviderHubInstallError(
                f"package is missing declared file: {relative_path}"
            ) from error
        if resolved_root not in resolved_file.parents or not resolved_file.is_file():
            raise ProviderHubInstallError(
                f"package is missing declared file: {relative_path}"
            )
        actual = sha256(resolved_file.read_bytes()).hexdigest()
        if actual != expected_sha256:
            raise ProviderHubInstallError(f"SHA256 mismatch for {relative_path}")
    if bundle_sha256(validated, resolved_root) != validated.bundle_sha256:
        raise ProviderHubInstallError("bundle SHA256 mismatch")


def _local_entry(validated) -> dict[str, Any]:
    catalog_list = (
        CATALOG_LIST_PLUGINS
        if validated.schema_version == 2
        else CATALOG_LIST_PROVIDERS
    )
    return {
        "source": None,
        "provider_id": validated.provider_id,
        "version": validated.version,
        "name": validated.name,
        "trusted": False,
        "manifest": validated.raw,
        "catalog_list": catalog_list,
    }


def _inspect_local_package_dir(
    work_dir: Path,
    state: dict[str, Any],
    *,
    allow_non_provider: bool = True,
):
    raw_manifest, bundle_root = _find_local_manifest(work_dir)
    manifest = _normalize_local_manifest(raw_manifest)
    kind = _kind_for_manifest(manifest)
    if not allow_non_provider and kind.name != SUBTITLE_PROVIDER:
        raise ProviderHubInstallError(LOCAL_PACKAGE_KIND_REASON)
    try:
        validated = _validate_kind_manifest(
            kind, manifest, False, allow_local_source=True
        )
    except ManifestValidationError:
        if kind.name != SUBTITLE_PROVIDER and manifest.get("schema_version") != 2:
            raise
        raise
    if validated.provider_id in RESERVED_BUILT_IN_PLUGIN_IDS:
        raise ProviderHubInstallError(RESERVED_BUILT_IN_PLUGIN_ID_REASON)
    if validated.provider_id in _reserved_provider_ids(state):
        raise ProviderHubInstallError(RESERVED_ID_REASON)
    revoked = _revocation_refusal(
        state,
        validated.provider_id,
        validated.version,
        validated.raw.get("name"),
        "installed",
    )
    if revoked:
        raise ProviderHubInstallError(revoked)
    refusal = _host_refusal({"manifest": validated.raw}, current_host())
    if refusal:
        raise ProviderHubInstallError(refusal)
    _verify_local_payload_files(validated, bundle_root)
    entry = _local_entry(validated)
    resolved = _closure_of(state, entry)
    if not resolved.resolved or not resolved.members:
        raise ProviderHubInstallError(
            resolved.refusal or "The plugins this one needs could not be resolved."
        )
    return validated, bundle_root, kind, entry, resolved


@contextlib.contextmanager
def _open_local_package(package: bytes | str | Path):
    if isinstance(package, (bytes, bytearray)):
        if not package:
            raise ProviderHubInstallError("uploaded package is empty")
        package = bytes(package)
    elif not isinstance(package, (str, Path)):
        raise ProviderHubInstallError("uploaded package is empty")

    hub_dir = provider_hub_dir()
    hub_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="phub-local-", dir=str(hub_dir)))
    try:
        _safe_extract_zip(package, work_dir)
        yield work_dir
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _local_install_summary(
    state: dict[str, Any],
    entry: dict[str, Any],
    resolved: closure.Closure,
    *,
    marks: bool = False,
) -> dict[str, Any]:
    summary = consent.install_summary(
        resolved,
        _local_source_description(state),
        consent.sandbox_status() if marks else None,
    )
    delta = _provider_replacement_delta(state, entry, resolved)
    if delta or _closure_needs_consent(resolved):
        summary["needs_consent"] = True
    if delta:
        summary["digest"] = consent.digest_of(
            {"install": summary["digest"], "update": delta["digest"]}
        )
    return summary


def local_install_consent(package: bytes | str | Path) -> dict[str, Any]:
    """Compute the consent summary and digest for an uploaded local .zip package."""
    state = load_state()
    with _open_local_package(package) as work_dir:
        _validated, _bundle_root, _kind, entry, resolved = _inspect_local_package_dir(
            work_dir, state, allow_non_provider=True
        )
        return _local_install_summary(state, entry, resolved, marks=True)


def check_local_install_consent(
    digest: Any, package: bytes | str | Path
) -> dict[str, Any]:
    """Validate consent for an uploaded local .zip package before queuing installation."""
    summary = local_install_consent(package)
    if digest is None or digest == "":
        if summary.get("needs_consent") or any(
            member["kind"] != SUBTITLE_PROVIDER for member in summary["members"]
        ):
            raise ProviderHubConsentError(CONSENT_MISSING_REASON)
        return summary
    if digest != summary["digest"]:
        raise ProviderHubConsentError(CONSENT_CHANGED_REASON, changed=True)
    return summary


def stage_install_local(
    package: bytes | str | Path,
    checkpoint=None,
    *,
    activate_live: bool = True,
    consent_digest: str | None = None,
    allow_non_provider: bool = True,
    replace: bool = False,
) -> dict[str, Any]:
    """Install a Provider Hub plugin or subtitle provider from an uploaded .zip package.

    ``package`` is the path of the spooled upload, or the package's bytes.

    A local package has no catalog vouching for it, so it is always recorded as
    origin="local" and forced untrusted: it can never shadow a built-in provider
    or an official catalog id. Its files are still hash-verified against the
    manifest and smoke-tested before activation, exactly like a catalog install.
    When ``replace`` is True and the plugin is already installed, it is replaced
    in place while preserving same-owner settings and keeping enabled subtitle
    providers in ``settings.general.enabled_providers``.
    """
    state = load_state()
    with _open_local_package(package) as work_dir:
        validated, bundle_root, kind, entry, resolved = _inspect_local_package_dir(
            work_dir, state, allow_non_provider=allow_non_provider
        )
        summary = _local_install_summary(state, entry, resolved)
        if consent_digest is not None:
            if summary["digest"] != consent_digest:
                raise ProviderHubConsentError(CONSENT_CHANGED_REASON, changed=True)
        elif summary.get("needs_consent") or _closure_needs_consent(resolved):
            raise ProviderHubConsentError(CONSENT_MISSING_REASON)
        existing = (state.get("installations") or {}).get(validated.provider_id)
        preserve_enabled = (
            replace
            and isinstance(existing, dict)
            and existing.get("state") != "removed"
            and kind_of(existing) == SUBTITLE_PROVIDER
            and kind.name == SUBTITLE_PROVIDER
            and kind.is_enabled({**existing, "provider_id": validated.provider_id})
        )
        installed = _stage_validated(
            validated,
            source_trusted=False,
            origin="local",
            source_id=None,
            catalog_list=entry["catalog_list"],
            bundle_stager=lambda candidate, deadline=None: _stage_local_bundle(
                candidate, bundle_root
            ),
            checkpoint=checkpoint,
            activate_live=activate_live,
        )
        if preserve_enabled and not kind.is_enabled(
            {**installed, "provider_id": validated.provider_id}
        ):
            if not kind.set_enabled(
                {**installed, "provider_id": validated.provider_id}, True
            ):
                raise ProviderHubSettingsError(
                    f"Could not keep {validated.provider_id} enabled after replace: "
                    f"{ENABLED_PROVIDERS_NOT_SAVED}"
                )
        return installed


BLOCKED_BY_REVOCATION = "revoked"
BLOCKED_BY_NEEDS = "needs"


def _held_for_revocation(row: dict[str, Any]) -> bool:
    """Whether the boot has held this row back because its release is revoked. Judged on the hold's own cause,
    never on the text it shows."""
    return (
        bool(row.get("blocked")) and row.get("blocked_cause") == BLOCKED_BY_REVOCATION
    )


def _detaches_live(row: Any) -> bool:
    """Whether the kind of this installation can stop a running release while Bazarr+ runs."""
    try:
        return get_kind(kind_of(row)).detach_policy == DETACH_LIVE
    except UnknownKindError:
        return False


def _revoked_reasons(
    installations: dict[str, Any],
    revocations: tuple[revocation.Revocation, ...],
    boot: bool,
    stopped: bool = False,
) -> dict[str, str]:
    """For each installation whose active release the revocation list names, what it shows.

    At boot the release is held back and does not start. After a refresh a release of a kind that stops while
    Bazarr+ runs is stopped at once, and says so; one of any other kind is still running, so the person has to
    restart, unless the boot has already held it back. A release with an update staged over it says that
    instead. A release that was stopped live keeps saying so (``revoked_stopped``) until a boot holds it back
    instead, and one whose stop failed (``detach_failed``) says it still runs. ``stopped`` is the live hold itself
    judging the release it is about to stop. A plugin being removed is left out: its removal is pending and nothing
    else is judged about it.
    """
    reasons = {}
    for plugin_id, row in installations.items():
        if (
            not isinstance(row, dict)
            or not row.get("active_version")
            or row.get("state") == "removed"
        ):
            continue
        found = revocation.lookup(revocations, plugin_id, row.get("active_version"))
        if found is None:
            continue
        if row.get("staged_version"):
            state = revocation.STAGED
        elif boot:
            state = revocation.HELD
        elif row.get("detach_failed"):
            # It could not be stopped live: it still runs, whatever else the row says.
            state = revocation.RUNNING
        elif _detaches_live(row) and (
            stopped or row.get("revoked_stopped") or not row.get("blocked")
        ):
            state = revocation.STOPPED
        elif row.get("blocked"):
            # A row the boot held back for anything is not running, so it gets the held text.
            state = revocation.HELD
        else:
            state = revocation.RUNNING
        reasons[str(plugin_id)] = _revocation_text(
            revocation.held_back,
            found,
            row.get("name") or plugin_id,
            row.get("active_version"),
            state,
        )
    return reasons


def _mark_revoked_installations(
    installations: dict[str, Any], revocations: tuple[revocation.Revocation, ...]
) -> bool:
    """The refresh's part of the revocation: mark the revoked, release the lifted, hold nothing back.

    A revoked release is still running when this runs, so it is neither held back nor taken from the registry and
    the settings overlay here: that is the boot's to do, or, for a kind that stops while Bazarr+ runs,
    ``enforce_revocations_live``'s right after the refresh commits. It is marked ``revoked`` with its reason as
    its error, and for a kind that cannot be stopped live the restart cue the Hub already reads is raised so the
    person restarts to stop it. A row the boot already held back is left as the boot wrote it and gets no cue.
    A release the list no longer names loses the marks; if the boot had held it back it is released and the
    restart cue is raised, because it starts again only after a restart, and a cue this raised is dropped when
    nothing is left to restart for.
    A plugin being removed is not touched. Returns whether any row changed.
    """
    changed = False
    reasons = _revoked_reasons(installations, revocations, boot=False)
    for plugin_id, row in installations.items():
        if not isinstance(row, dict) or row.get("state") == "removed":
            continue
        if str(plugin_id) in reasons:
            reason = reasons[str(plugin_id)]
            if not row.get("revoked"):
                row["revoked"] = True
                changed = True
                logging.getLogger(__name__).warning("Provider Hub: %s", reason)
            if row.get("revoked_reason") != reason or not row.get("last_error"):
                row["revoked_reason"] = reason
                row["last_error"] = reason
                changed = True
            if (
                row.get("state") == "active"
                and not row.get("pending_restart")
                and not row.get("staged_version")
                and not row.get("blocked")
                and not _detaches_live(row)
            ):
                # A kind that stops a release while Bazarr+ runs needs no restart for this: the release is
                # stopped right after the refresh commits (``enforce_revocations_live``), and the cue is raised
                # only if that fails.
                row.update(pending_restart=True, revoked_restart=True)
                changed = True
        elif row.get("revoked"):
            previous = row.pop("revoked_reason", None)
            row.pop("revoked", None)
            if previous and row.get("last_error") == previous:
                row["last_error"] = None
            if _held_for_revocation(row):
                # It was held back at boot for this and does not run: it starts again after a restart.
                for field in ("blocked", "blocked_reason", "blocked_cause"):
                    row.pop(field, None)
                if row.get("state") == "active":
                    row.update(pending_restart=True, revoked_restart=True)
            elif row.pop("revoked_restart", None):
                # Limitation: the marker only says a refresh raised the cue. A lift and a new revocation within
                # one run, with no restart between, drop and raise it again, and a restart another change
                # asked for on this row in the meantime is dropped with it.
                row["pending_restart"] = False
            changed = True
    return changed


def _apply_unmet_needs(
    installations: dict[str, Any],
    revocations: tuple[revocation.Revocation, ...] = (),
    *,
    live: bool = False,
    again: frozenset[str] = frozenset(),
) -> bool:
    """Hold back each plugin that must not run, and release the others. This is the boot check.

    With ``live`` it is the same check made while Bazarr+ runs, for the kinds that stop a release live (see
    ``enforce_revocations_live``): it only adds holds, and only to rows of those kinds. It never releases one,
    since a held release comes back only after a restart, and it leaves every other kind as the refresh marked it.
    A row that is already held back (by the boot, or by an earlier live stop) is left as it is, with the words it
    has, unless it is one whose stop failed and is tried again (``again``).

    A plugin is held back when the official catalog revoked its active release, or when that release relies on
    a plugin that is not running. A held-back plugin carries the reason. A revoked one always shows it as its
    error, switched on or off, because it cannot be switched on again; one held back for what it relies on shows
    it only while it is switched on, and loses it once it is off. An error that is not the reason is never
    touched. A revoked plugin supplies nothing, so what relies on it is held back too. The restart cue a refresh
    raised for a revocation is dropped, because this boot is that restart. Returns whether any row changed.
    """
    changed = False
    if live:
        # The text of a release that is being stopped, not of one that will not start.
        revoked = {
            plugin_id: reason
            for plugin_id, reason in _revoked_reasons(
                installations, revocations, boot=False, stopped=True
            ).items()
            if _detaches_live(installations.get(plugin_id))
            and (plugin_id in again or not installations[plugin_id].get("blocked"))
        }
    else:
        revoked = _revoked_reasons(installations, revocations, boot=True)
    for plugin_id, row in installations.items():
        if not isinstance(row, dict):
            continue
        if (
            live
            and str(plugin_id) not in revoked
            and not (str(plugin_id) in again and row.get("blocked"))
        ):
            # (A row whose stop is tried again is judged only while it is still held back: one whose revocation was
            # lifted meanwhile is unblocked and keeps the restart cue the lift raised.)
            continue
        if not live and row.pop("detach_pending", None):
            # Nothing runs at boot, so no stop is waiting.
            changed = True
        if str(plugin_id) in revoked:
            if not row.get("revoked"):
                row["revoked"] = True
                changed = True
                logging.getLogger(__name__).warning(
                    "Provider Hub: %s", revoked[str(plugin_id)]
                )
            if row.get("revoked_reason") != revoked[str(plugin_id)]:
                row["revoked_reason"] = revoked[str(plugin_id)]
                changed = True
            if live:
                row["revoked_stopped"] = True
            elif row.pop("revoked_stopped", None):
                changed = True
            if row.pop("detach_failed", None):
                changed = True
        elif row.get("revoked"):
            row.pop("revoked", None)
            row.pop("revoked_reason", None)
            changed = True
        if row.pop("revoked_restart", None):
            # The restart a refresh asked for is this one. (Limitation: see _mark_revoked_installations; a
            # restart another change asked for on this row is cleared with it.)
            if row.get("state") == "active":
                row["pending_restart"] = False
            changed = True
    unmet = closure.unmet_needs(installations)
    if live:
        # Only what relies on a revoked plugin is held here: judged against the same rows with the revocation
        # taken off, so a plugin that already lacked what it needs (a supplier flagged for repair) is the boot's
        # to hold, and is not stopped by a refresh.
        lifted = {
            plugin_id: (
                {key: value for key, value in row.items() if key != "revoked"}
                if plugin_id in revoked and isinstance(row, dict)
                else row
            )
            for plugin_id, row in installations.items()
        }
        already = closure.unmet_needs(lifted)
        unmet = {
            plugin_id: needs
            for plugin_id, needs in unmet.items()
            if plugin_id not in already
        }
    for plugin_id, row in installations.items():
        if not isinstance(row, dict):
            continue
        if plugin_id in revoked:
            reason, always, cause = revoked[plugin_id], True, BLOCKED_BY_REVOCATION
        elif live and (
            not _detaches_live(row)
            or row.get("blocked")
            or not row.get("active_version")
            or row.get("state") == "removed"
        ):
            continue
        elif plugin_id in unmet:
            reason = (
                f"It needs {', '.join(unmet[plugin_id])}, which is not running, so it was not started. "
                "Once that is running again, restart Bazarr+."
            )
            always, cause = False, BLOCKED_BY_NEEDS
        else:
            reason, always, cause = None, False, None
        if reason is not None:
            on = always or closure.is_on(row)
            previous = row.get("blocked_reason")
            if row.get("blocked_cause") != cause:
                row["blocked_cause"] = cause
                changed = True
            if not row.get("blocked") or previous != reason:
                row.update(blocked=True, blocked_reason=reason)
                if on:
                    row["last_error"] = reason
                elif row.get("last_error") == previous:
                    row["last_error"] = None
                changed = True
            elif on and not row.get("last_error"):
                # Something cleared the reason (an activation, a repair): a held-back plugin always says why.
                row["last_error"] = reason
                changed = True
            elif not on and row.get("last_error") == reason:
                row["last_error"] = None
                changed = True
        elif row.get("blocked") and not live:
            if row.get("last_error") == row.get("blocked_reason"):
                row["last_error"] = None
            row.pop("blocked", None)
            row.pop("blocked_reason", None)
            row.pop("blocked_cause", None)
            changed = True
    return changed


def enforce_revocations_live() -> list[str]:
    """After a refresh has committed: stop each running release the list revokes, without a restart.

    For the kinds that stop a release while Bazarr+ runs this is the boot's hold made now: the row is held back
    and says so, so everything that reads what runs (the registry rebuild, the settings overlay, the translator
    binding, the host's trust record) stops seeing it, and the kind detaches its consumers, which cuts the calls
    the release still has after ``detach.REVOKE_GRACE_SECONDS``. What relies on a revoked plugin is held back
    and stopped with it. The hold marks the row (``detach_pending``) in the same write, and the mark is cleared
    once the stop has been started, so a stop that did not get that far (a failure, a process that ended) is tried
    again by the next refresh. A release whose stop failed is tried again the same way. The restart cue is raised
    only for a release that could not be stopped. Returns the ids that were stopped.
    """

    def apply(state: dict[str, Any]) -> list[tuple[str, str, Any]]:
        installations = state.setdefault("installations", {})
        before = {
            str(pid)
            for pid, row in installations.items()
            if isinstance(row, dict) and row.get("blocked")
        }
        # A stop that failed, or never got started, is tried again: the row is judged as one still to be stopped.
        retry = {
            str(pid)
            for pid, row in installations.items()
            if isinstance(row, dict)
            and (row.pop("detach_failed", None) or row.get("detach_pending"))
        }
        _apply_unmet_needs(
            installations, _revocations(state), live=True, again=frozenset(retry)
        )
        found = [
            (str(pid), kind_of(row), (row.get("manifest") or {}).get("bundle_sha256"))
            for pid, row in installations.items()
            if isinstance(row, dict)
            and row.get("blocked")
            and (str(pid) not in before or str(pid) in retry)
            and row.get("active_version")
            and row.get("state") != "removed"
        ]
        for pid, _kind, _key in found:
            installations[pid]["detach_pending"] = True
        return found

    newly = mutate_state(apply) or []
    stopped: list[str] = []
    failed: list[str] = []
    for plugin_id, kind_name, release_key in newly:
        try:
            workers = detach.snapshot_workers(plugin_id, release_key)
            drains = detach.detach(
                plugin_id, kind_name, withdraw=True, grace=detach.REVOKE_GRACE_SECONDS
            )
            detach.when_drained(
                drains,
                lambda workers=workers: detach.stop_stragglers(workers, cut=True),
                name=plugin_id,
            )
            stopped.append(plugin_id)
        except Exception:
            logging.getLogger(__name__).exception(
                "Provider Hub: could not stop %s live; it stops at the next restart",
                plugin_id,
            )
            failed.append(plugin_id)
    if stopped:
        _clear_detach_pending(stopped)
    if failed:
        _ask_restart_to_stop(failed)
    return stopped


def _clear_detach_pending(plugin_ids: list[str]) -> None:
    """The stop of these releases has been started: they no longer wait for one."""

    def apply(state: dict[str, Any]) -> None:
        for plugin_id in plugin_ids:
            row = (state.get("installations") or {}).get(plugin_id)
            if isinstance(row, dict):
                row.pop("detach_pending", None)

    try:
        mutate_state(apply)
    except Exception:
        # Left marked, the next refresh stops it again, which an instance that is already gone makes harmless.
        logging.getLogger(__name__).warning(
            "Provider Hub: could not clear the stop mark of %s",
            ", ".join(plugin_ids),
            exc_info=True,
        )


def ask_restart_for_unstopped() -> list[str]:
    """The live stop could not run at all (the write that holds the releases back failed): each running release the
    list revokes that is of a kind that stops live was worded as stopped and given no restart cue, so it is given the
    cue and the words of a release that still runs. Returns their ids."""
    state = load_state()
    revocations = _revocations(state)
    ids = [
        str(plugin_id)
        for plugin_id, row in (state.get("installations") or {}).items()
        if isinstance(row, dict)
        and row.get("state") == "active"
        and row.get("active_version")
        and (row.get("detach_pending") or not row.get("blocked"))
        and _detaches_live(row)
        and revocation.lookup(revocations, plugin_id, row.get("active_version"))
        is not None
    ]
    if ids:
        _ask_restart_to_stop(ids)
    return ids


def _ask_restart_to_stop(plugin_ids: list[str]) -> None:
    """A release could not be stopped while Bazarr+ runs: it says so, and asks for the restart that holds it back.
    The row is marked (``detach_failed``) so the next refresh tries to stop it again and does not clear the cue."""

    def apply(state: dict[str, Any]) -> None:
        revocations = _revocations(state)
        for plugin_id in plugin_ids:
            row = (state.get("installations") or {}).get(plugin_id)
            if not isinstance(row, dict) or row.get("state") != "active":
                continue
            row["detach_failed"] = True
            row.pop("detach_pending", None)
            row.pop("revoked_stopped", None)
            found = revocation.lookup(revocations, plugin_id, row.get("active_version"))
            if found is not None and not row.get("staged_version"):
                running = _revocation_text(
                    revocation.held_back,
                    found,
                    row.get("name") or plugin_id,
                    row.get("active_version"),
                    revocation.RUNNING,
                )
                stopped_text = row.get("revoked_reason")
                row["revoked_reason"] = running
                for field in ("blocked_reason", "last_error"):
                    if row.get(field) == stopped_text:
                        row[field] = running
            if not row.get("pending_restart") and not row.get("staged_version"):
                row.update(pending_restart=True, revoked_restart=True)

    mutate_state(apply)


def enforce_activation_needs() -> bool:
    """Run the boot dependency check again, over what the environment reconciliation has since found.

    A supplier whose environment is missing or damaged does not run, and that is only known once the
    environments have been reconciled, which is after activation. Returns whether any row changed."""

    def apply(state: dict[str, Any]) -> bool:
        sources = state.get("catalog_sources") or {}
        for sid in OFFICIAL_CATALOG_SOURCE_IDS:
            official = sources.get(sid)
            read = (
                catalog_feed.feed_channel(official.get("dev_ref"))
                if isinstance(official, dict)
                else None
            )
            stale = _revocations_stale(state, (read,) if read else (), source_id=sid)
            if stale and isinstance(official, dict):
                logging.getLogger(__name__).warning(
                    "Provider Hub: the revocation list this host holds for %s (%s) is older than the catalog it last "
                    "accepted, so it is kept and the catalog is read again at the next refresh",
                    sid,
                    ", ".join(stale),
                )
                official["signed_feed_retry"] = True
        return _apply_unmet_needs(
            state.setdefault("installations", {}), _revocations(state)
        )

    return bool(mutate_state(apply))


def _enforce_kept_data_ownership() -> None:
    """Before anything activates: a staged plugin whose id has data kept for another owner does not start until
    that data is cleared. Staging refuses such an install, so this only catches what got past it. A plugin that
    cannot be cleared is marked failed and stays inactive."""
    state = load_state()
    kept = state.get("kept_data") or {}
    for provider_id, row in list((state.get("installations") or {}).items()):
        entry = kept.get(provider_id)
        # Only a first install: an update of a plugin that is running has no kept data to take over.
        if (
            not isinstance(row, dict)
            or not isinstance(entry, dict)
            or row.get("state") != "staged"
            or not row.get("pending_restart")
            or row.get("active_version")
        ):
            continue
        origin = row.get("origin") or "catalog"
        if _owned_kept_data(state, entry, row.get("source_id"), kind_of(row), origin):
            continue
        try:
            claim_kept_data(provider_id, row.get("source_id"), kind_of(row), origin)
        except Exception as error:
            logging.getLogger(__name__).warning(
                "Not activating %s: %s", provider_id, error
            )
            reason = refusal_text(error)

            def refuse(
                state: dict[str, Any], provider_id=provider_id, reason=reason
            ) -> None:
                current = (state.get("installations") or {}).get(provider_id)
                if isinstance(current, dict):
                    current.update(
                        state="failed", pending_restart=False, last_error=reason
                    )

            mutate_state(refuse)


ACTIVATED = "activated"
ACTIVATION_FAILED = "failed"
# A kind that attaches on restart is not activated while Bazarr+ runs: the release stays staged for the boot.
ACTIVATION_WAITING = "waiting"
# There is nothing staged, or what was staged changed while the release was being checked.
ACTIVATION_SKIPPED = "skipped"


@dataclass(frozen=True)
class Activation:
    """What ``activate_release`` did for one plugin."""

    plugin_id: str
    outcome: str
    version: str | None = None
    previous_version: str | None = None
    error: str | None = None
    # The release this one replaced may still be serving calls. It is draining, and whoever asked for the
    # activation retires it once its calls are done (``retire_release``).
    draining: bool = False
    # The thread that retires the replaced release once its calls are done, when the kind can stop a release live
    # (the caller needs nothing more). None otherwise: the replaced release stays draining, and the caller of a
    # kind that cannot stop one live retires it (``retire_release``), or the next start does.
    drained: "threading.Thread | None" = dataclass_field(default=None, compare=False)

    @property
    def activated(self) -> bool:
        return self.outcome == ACTIVATED


def _verified_staged_release(
    provider_id: str,
    installation: dict[str, Any],
    revocations,
    *,
    data_path=None,
    skip_smoke_test: bool = False,
):
    """The manifest of the staged release once it has been checked, or the reason it cannot activate (raised).

    The checks, in order: the release is not revoked, its kind accepts its manifest, the bundle and interpreter
    are the hub's own, the bundle matches the manifest, and the kind's smoke test starts it.
    """
    target_version = installation.get("staged_version")
    target_name = installation.get("name") or provider_id
    found = revocation.lookup(revocations, provider_id, target_version)
    if found is not None:
        # Revoked since it was staged: it does not become the active release.
        raise ProviderHubInstallError(
            _revocation_text(
                revocation.refusal, found, target_name, target_version, "installed"
            )
        )
    trusted = bool(installation.get("trusted", False))
    allow_local = installation.get("origin") == "local"
    # The kind validates its own manifests: a translator is not a subtitle provider.
    kind = get_kind(kind_of(installation))
    manifest = _validate_kind_manifest(
        kind,
        installation.get("manifest") or {},
        trusted,
        allow_local_source=allow_local,
    )
    if isinstance(installation.get("staged_manifest"), dict):
        manifest = _validate_kind_manifest(
            kind,
            installation.get("staged_manifest"),
            trusted,
            allow_local_source=allow_local,
        )
    staged_path = installation.get("staged_path")
    staged_python_path = installation.get("staged_python_path")
    if not staged_path or not staged_python_path:
        raise ProviderHubInstallError("staged bundle or python path is missing")
    refusal = seed.runtime_refusal(manifest.raw, revocations)
    if refusal:
        raise ProviderHubInstallError(refusal)
    root = provider_hub_dir()
    runtime = seed.resolve_paths(
        root,
        manifest.raw,
        staged_path,
        staged_python_path,
        require_signed=installation.get(releases.STAGED_SIGNED_SEED) is True,
    )
    if runtime is None:
        if seed.is_runtime_path(staged_path) or seed.is_runtime_path(
            staged_python_path
        ):
            raise ProviderHubInstallError(
                "the staged bundle and Python environment could not be verified"
            )
        if validated_interpreter(root, staged_python_path) is None:
            raise ProviderHubInstallError(
                "staged python path is not one of the hub's environments"
            )
        raise ProviderHubInstallError(
            "staged bundle path is not one of the hub's bundles"
        )
    staged_bundle_path, staged_interpreter = runtime
    _verify_bundle_for_run(manifest, staged_bundle_path)
    if not skip_smoke_test:
        kind.smoke_test(
            manifest,
            staged_bundle_path,
            staged_interpreter,
            **({"data_dir": data_path} if data_path is not None else {}),
        )
    return manifest


def _archive_active_manifest(provider_id: str, manifest: dict) -> None:
    try:
        secret_paths.archive_manifest(provider_hub_dir(), provider_id, manifest)
    except OSError:
        logging.getLogger(__name__).warning(
            "Could not retain the active manifest of %s", provider_id, exc_info=True
        )


def _same_staged_release(row: Any, expected: dict[str, Any]) -> bool:
    return (
        isinstance(row, dict)
        and row.get("state") == "staged"
        and row.get("pending_restart")
        and all(
            row.get(key) == expected.get(key)
            for key in (
                "staged_version",
                "staged_path",
                "staged_python_path",
                "staged_manifest",
                "staged_data_key",
                "staged_supplied_by",
                "staged_data_rollback",
                releases.STAGED_ROLLBACK,
                releases.STAGED_SIGNED_SEED,
                "kind",
                "source_id",
                "origin",
                "catalog_list",
                "trusted",
                "migration_install",
            )
        )
    )


def _staged_catalog_changed(state, row, stage) -> bool:
    source_id = row.get("source_id")
    return (
        stage is not None
        and (stage.source_id is not None or source_id is not None)
        and not _same_release_owner(state, stage, source_id, row.get("origin"))
    )


class _NoopJob:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.started_perf = time.perf_counter()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def update(self, **_kwargs) -> None:
        return None


def _fail_staged_activation(
    provider_id, installation, stage, job, message, error
) -> bool:
    """Record the failure and drop the stage in the same state write."""
    persist_job = not isinstance(job, _NoopJob)
    now = utcnow_iso()
    failed = dict(
        job.data,
        state="failed",
        error=error,
        message=f"Activation failed: {error}",
        completed_at=now,
        updated_at=now,
        duration_ms=int((time.perf_counter() - job.started_perf) * 1000),
    )

    def drop(state: dict[str, Any]) -> bool:
        row = (state.get("installations") or {}).get(provider_id)
        slots = _release_slots(state, provider_id)
        if (
            not _same_staged_release(row, installation)
            or slots.get(releases.STAGED) != stage
        ):
            return False
        _abandon_staged_release(state, provider_id, row, message)
        if persist_job:
            _persist_job(failed, state)
        return True

    if not mutate_state(drop):
        return False
    job.data.update(failed)
    return True


def _keyless_stage_owner(
    state: dict[str, Any],
    row: dict[str, Any],
    stage: releases.SlotIdentity | None,
) -> tuple[str | None, str | None]:
    """Return a catalog rebind or a refusal if a keyless stage has ambiguous ownership."""
    source_id = row.get("source_id")
    origin = row.get("origin")
    source = (state.get("catalog_sources") or {}).get(source_id)
    unknown = None, "the staged release's catalog binding cannot be verified"
    if origin == "catalog" and (
        not row.get("source_bound") or not isinstance(source, dict)
    ):
        return unknown
    if stage is None or _same_release_owner(state, stage, source_id, origin):
        return None, None
    if origin != stage.origin or origin != "catalog":
        return None, "the staged release has conflicting origins"
    recorded_owner = _same_release_owner(state, stage, stage.source_id, stage.origin)
    legacy_restage = (
        stage.catalog_registration == releases.LEGACY_RESTAGED_REGISTRATION
        and releases.legacy_restage_sources_current(state, stage.source_id, source_id)
    )
    if stage.source_id == source_id or not (recorded_owner or legacy_restage):
        return unknown

    manifest = row["staged_manifest"]
    if stage.bundle_digest != manifest.get("bundle_sha256"):
        return unknown
    found = _find_catalog_entry(
        state,
        source_id,
        manifest_provider_id(manifest),
        row["staged_version"],
        catalog_list=_installed_catalog_list(row),
    )
    if found is None:
        return unknown
    _, entry = found
    trusted = bool(source.get("trusted") and entry.get("trusted"))
    if trusted != bool(row.get("trusted")):
        return unknown
    try:
        kind = get_kind(kind_of(row))
        published = kind.validate_manifest(entry["manifest"], trusted)
        staged = kind.validate_manifest(manifest, trusted)
    except ValueError:
        return unknown
    return (
        (source_id, None)
        if _trust_manifest(published.raw) == _trust_manifest(staged.raw)
        else unknown
    )


def _verify_restaged_bundle(installation: dict[str, Any]) -> None:
    kind = get_kind(kind_of(installation))
    origin = installation.get("origin")
    manifest = _validate_kind_manifest(
        kind,
        installation["staged_manifest"],
        bool(installation.get("trusted")),
        allow_local_source=(origin == "local"),
    )
    path = validated_bundle_path(provider_hub_dir(), installation.get("staged_path"))
    expected = {_bundle_path_for(manifest, origin=origin).resolve()}
    if origin == "local":
        expected.add(_bundle_path_for(manifest).resolve())
    if path is None or path not in expected:
        raise ProviderHubInstallError(
            "the staged bundle path does not match its manifest"
        )
    _verify_bundle_for_run(manifest, path)


def _reserve_staged_data_key(
    provider_id: str,
    installation: dict[str, Any],
    snapshot: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Give a stage from before per-release data a stable key before activation can copy or run it."""
    key = uuid.uuid4().hex
    slots = _release_slots(snapshot, provider_id)
    stage = slots.get(releases.STAGED)
    owner = _keyless_stage_owner(snapshot, installation, stage)
    rebound_source, refusal = owner
    if rebound_source is not None:
        # The old writer reused a staged row by version/path but kept its previous catalog ID.
        # Check the bytes at that historical path against the new catalog's exact entry.
        try:
            _verify_restaged_bundle(installation)
        except (ValueError, OSError, ProviderHubInstallError) as error:
            refusal = refusal_text(error)

    def reserve(state):
        row = (state.get("installations") or {}).get(provider_id)
        if (
            not _same_staged_release(row, installation)
            or _release_slots(state, provider_id) != slots
            or any(
                row.get(field) != installation.get(field)
                for field in (
                    "installed_at",
                    "source_bound",
                    "active_version",
                    "active_path",
                    "active_data_key",
                    "manifest",
                )
            )
            or _keyless_stage_owner(state, row, stage) != owner
        ):
            return None, None
        if refusal is not None:
            return None, refusal
        row["staged_data_key"] = key
        if isinstance(state, releases.StateDocument):
            state.adopting_staged_data = provider_id, rebound_source
        return dict(row), None

    return mutate_state(reserve)


def _wait_for_data_activation(
    provider_id: str, installation, *, previous_run: bool = False
) -> str:
    message = "The plugin is still busy; the update will be tried again later."

    def note_retry(state):
        row = (state.get("installations") or {}).get(provider_id)
        if (
            isinstance(row, dict)
            and row.get("staged_version") == installation.get("staged_version")
            and row.get("staged_data_key") == installation.get("staged_data_key")
        ):
            row["data_activation_waiting"] = True
            if previous_run:
                row["data_worker_cleanup_pending"] = True
            row["last_error"] = message

    mutate_state(note_retry)
    return message


def _prepare_activation_data(
    plugin_id, row, active_data, same_owner, testing: Path
) -> tuple[str | None, Path | None]:
    manifest = row.get("staged_manifest")
    root = provider_hub_dir()
    recorded_key = row.get("staged_data_key")
    if row.get("staged_data_rollback"):
        if not same_owner:
            raise datadir.DataFolderError(
                "The previous release data owner could not be verified"
            )
        previous = (
            datadir.release_path(root, plugin_id, recorded_key)
            if recorded_key
            else datadir.legacy_path(root, plugin_id, manifest)
        )
        if previous is None:
            raise datadir.DataFolderError(
                "The previous release data folder was never recorded"
            )
        # A failed smoke test must leave the previous release usable on a later attempt.
        if datadir.copy_folder(previous, testing) is None:
            raise datadir.DataFolderError("The previous release data folder is missing")
        return recorded_key, None

    path = datadir.release_path(root, plugin_id, recorded_key)
    if path.is_symlink() or path.is_junction():
        raise datadir.DataFolderError("The staged release data folder is unsafe")
    carry_active = same_owner and not row.get("delete_release_data")
    if (
        not path.exists()
        or "staged_data_fingerprint" not in row
        or (row.get("staged_data_from_active") and not carry_active)
    ):
        # A deferred seed or an older stage has no fingerprint. Its registered owner still controls the copy.
        source = (
            active_data
            if carry_active and row.get("staged_data_from_active", True)
            else None
        )
    elif (
        row.get("staged_data_from_active")
        and datadir.fingerprint(active_data) != row["staged_data_fingerprint"]
    ):
        source = active_data
    else:
        source = path
    datadir.copy_folder(source, testing)
    key = uuid.uuid4().hex
    return key, datadir.release_path(root, plugin_id, key)


@datadir.serialized
def activate_release(
    provider_id: str,
    *,
    at_boot: bool = False,
    _expected_staged=None,
    _already_smoke_tested: bool = False,
    _record_job: bool = True,
) -> Activation:
    """The one way a staged release becomes the active one, at boot and while Bazarr+ runs.

    The staged release is checked (not revoked, accepted by its kind, bundle matches its manifest, starts).
    The saved copy and the new release identity commit together before the translator settings are reconciled.
    When the release becomes active, the release it replaces is retired, or draining when a running process may still be
    serving its calls, and the plugin's restart flag clears. A release that fails any step is dropped and the
    active one, if any, stays as it was, so a failed update never takes a working plugin away.

    The boot passes ``at_boot=True``: nothing is running, so every kind activates. Otherwise the kind's attach
    policy decides: a kind that attaches on restart answers ``ACTIVATION_WAITING`` and the release stays staged
    for the next boot; a kind that attaches live activates now and the replaced release drains.
    """
    state = load_state()
    installation = (state.get("installations") or {}).get(provider_id)
    if (
        not isinstance(installation, dict)
        or installation.get("state") != "staged"
        or not installation.get("pending_restart")
        or (
            _expected_staged is not None
            and any(
                installation.get(key) != value
                for key, value in _expected_staged.items()
            )
        )
    ):
        return Activation(provider_id, ACTIVATION_SKIPPED)
    previous_version = installation.get("active_version")
    previous_manifest = installation.get("manifest") if previous_version else None
    target_version = installation.get("staged_version")
    if _probe_copy_in_progress(provider_id):
        return Activation(
            provider_id,
            ACTIVATION_WAITING,
            target_version,
            previous_version,
            _PLUGIN_BUSY,
        )
    target_name = installation.get("name") or provider_id
    try:
        live = get_kind(kind_of(installation)).attach_policy == ATTACH_LIVE
    except UnknownKindError:
        live = False
    rollback = installation.get(releases.STAGED_ROLLBACK) is not None
    refusal = _staged_rollback_refusal(state, provider_id, installation)
    if not at_boot and not live and refusal is None:
        return Activation(
            provider_id, ACTIVATION_WAITING, target_version, previous_version
        )
    if installation.get(releases.STAGED_SIGNED_SEED) is True:
        if not rollback and provider_id not in _startup_enabled_providers():
            return Activation(
                provider_id,
                ACTIVATION_WAITING,
                target_version,
                previous_version,
                "Catalog-default activation is waiting for the provider to be enabled",
            )
        if seed.startup_disabled() or seed.signed_provider_ids() is None:
            return Activation(
                provider_id,
                ACTIVATION_WAITING,
                target_version,
                previous_version,
                "Catalog-default activation is waiting for the verified image catalog",
            )
    if (
        not at_boot
        and installation.get("data_worker_cleanup_pending")
        and _has_removable_data(provider_id, installation)
        and not _previous_workers_stopped()
    ):
        message = _wait_for_data_activation(provider_id, installation)
        return Activation(
            provider_id, ACTIVATION_WAITING, target_version, previous_version, message
        )
    slots = _release_slots(state, provider_id)
    staged_release = slots.get(releases.STAGED)
    active_release = slots.get(releases.ACTIVE)
    staged_owner = (
        (staged_release.source_id, staged_release.origin)
        if staged_release is not None
        else (None, None)
    )
    if (
        refusal is None
        and datadir.declared(installation.get("staged_manifest"))
        and not installation.get("staged_data_key")
        and not installation.get("staged_data_rollback")
    ):
        reserved, refusal = _reserve_staged_data_key(provider_id, installation, state)
        if reserved is None and refusal is None:
            return Activation(
                provider_id, ACTIVATION_SKIPPED, target_version, previous_version
            )
        if reserved is not None:
            installation = reserved
            state = load_state()
            if not _same_staged_release(
                (state.get("installations") or {}).get(provider_id), installation
            ):
                return Activation(
                    provider_id, ACTIVATION_SKIPPED, target_version, previous_version
                )
            slots = _release_slots(state, provider_id)
            staged_release = slots.get(releases.STAGED)
            active_release = slots.get(releases.ACTIVE)
            staged_owner = (reserved.get("source_id"), reserved.get("origin"))
    elif refusal is None and (
        _staged_catalog_changed(state, installation, staged_release)
        or (
            installation.get("staged_data_rollback")
            and not _rollback_owner_recorded(staged_release)
        )
    ):
        refusal = "the staged release's catalog binding cannot be verified"

    migration_install = installation.get("migration_install")
    if migration_install is not None:
        from subtitles.tools.translate.runtime.cached_install import (
            apply_activation,
            authorized_stage,
            promote_with_settings,
        )

        if not authorized_stage(state, installation):
            refusal = (
                "the cached translator release or its migration authorization changed"
            )

    job_ctx = (
        record_job(
            "activate",
            target_kind="provider",
            target_id=provider_id,
            target_name=target_name,
            from_version=previous_version,
            to_version=target_version,
        )
        if _record_job
        else _NoopJob()
    )
    with job_ctx as job, contextlib.ExitStack() as activation_files:

        def refused_rollback(message):
            job.data["state"] = "failed"
            job.update(error=message, message=message)
            outcome = ACTIVATION_FAILED if at_boot else ACTIVATION_SKIPPED
            return Activation(
                provider_id, outcome, target_version, previous_version, message
            )

        if refusal is not None:
            if rollback:
                if not at_boot:
                    return refused_rollback(refusal)
                refusal += "; the staged rollback was discarded"
            if _fail_staged_activation(
                provider_id, installation, staged_release, job, refusal, refusal
            ):
                return Activation(
                    provider_id,
                    ACTIVATION_FAILED,
                    target_version,
                    previous_version,
                    refusal,
                )
            return Activation(
                provider_id, ACTIVATION_SKIPPED, target_version, previous_version
            )

        def activation_attention(manifest):
            try:
                return get_kind(kind_of(installation)).on_activated(
                    provider_id, previous_manifest, manifest.raw
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "The kind's activation step failed for %s", provider_id
                )
                return _ACTIVATION_HOOK_ERROR

        try:
            active_data = _active_data_path(provider_id, installation)
            if active_data is not None and not at_boot:
                kind = get_kind(kind_of(installation))
                ready = activation_files.enter_context(
                    datadir.quiesced(
                        provider_id, kind.settle_data, datadir.QUIESCE_TIMEOUT
                    )
                )
                if not ready:
                    message = _wait_for_data_activation(provider_id, installation)
                    job.update(message=message)
                    return Activation(
                        provider_id,
                        ACTIVATION_WAITING,
                        target_version,
                        previous_version,
                        message,
                    )
            same_owner = (
                _active_release_owned(state, installation, active_release)
                and (active_release.source_id, active_release.origin) == staged_owner
            )
            root = provider_hub_dir()
            has_data = datadir.declared(installation.get("staged_manifest"))
            workspace = (
                datadir.smoke_workspace(root)
                if has_data or migration_install is not None
                else contextlib.nullcontext()
            )
            with workspace as probe_data:
                data_key, target = (
                    (None, None)
                    if not has_data
                    else _prepare_activation_data(
                        provider_id, installation, active_data, same_owner, probe_data
                    )
                )
                verify_kwargs: dict[str, Any] = {}
                if probe_data is not None:
                    verify_kwargs["data_path"] = probe_data
                if _already_smoke_tested and not has_data and active_data is None:
                    verify_kwargs["skip_smoke_test"] = True
                manifest = _verified_staged_release(
                    provider_id, installation, _revocations(state), **verify_kwargs
                )
                if target is not None:
                    # The saved stage stays available if this process exits before the promotion commits.
                    datadir.publish_activation_data(root, probe_data, target)
            prior_settings = (
                release_settings.record_for(installation, staged_release)
                if rollback
                else None
            )
            restored = release_settings.read(prior_settings)
            provider_section = None
            provider_settings_copy = None
            if same_owner and kind_of(installation) == SUBTITLE_PROVIDER:
                provider_section = release_settings.provider_section(provider_id)
                if rollback:
                    plan = release_settings.provider_restore_plan(
                        state,
                        provider_id,
                        installation,
                        manifest.raw,
                        restored,
                        section=provider_section,
                    )
                    approved = installation[releases.STAGED_ROLLBACK].get(
                        "provider_destination_digest"
                    )
                    if approved != _rollback_hash(plan["changed"]) and (
                        approved is not None or plan["changed"]
                    ):
                        raise ProviderHubInstallError(
                            "The provider address changed after the rollback was approved"
                        )
                    if plan["fields"]:
                        provider_settings_copy = release_settings.seal(plan)
            translator_owners = {}
            retained_owner_settings = None
            translator_update = kind_of(installation) == TRANSLATOR and isinstance(
                previous_manifest, dict
            )
            if translator_update and same_owner:
                from .kinds.translator import _store
                from subtitles.tools.translate.runtime.plugin_update import (
                    capture_release_settings,
                )

                translator_owners = capture_release_settings(
                    _store(), provider_id, previous_manifest, manifest.raw
                )
                if rollback and translator_owners:
                    retained_owner_settings = release_settings.seal(
                        {
                            "owners": restored.get("owners", {}),
                            "revisions": {
                                key: owner["revision"]
                                for key, owner in translator_owners.items()
                            },
                        }
                    )
            outgoing_settings = (
                release_settings.capture(
                    state,
                    provider_id,
                    installation,
                    active_release,
                    translator_owners,
                    section=provider_section,
                )
                if same_owner
                else None
            )
            reconcile_after_commit = migration_install is None and (
                rollback or translator_update
            )
            post_commit_service_hook = (
                migration_install is None
                and not reconcile_after_commit
                and kind_of(installation) == SERVICE
            )
            post_commit_live_hook = (
                migration_install is None
                and not reconcile_after_commit
                and bool(
                    getattr(
                        get_kind(kind_of(installation)), "defer_on_activated", False
                    )
                )
            )
            attention = (
                None
                if reconcile_after_commit
                or post_commit_service_hook
                or post_commit_live_hook
                or migration_install is not None
                else activation_attention(manifest)
            )
        except Exception as error:
            message = refusal_text(error)
            if _fail_staged_activation(
                provider_id,
                installation,
                staged_release,
                job,
                message,
                str(error) or error.__class__.__name__,
            ):
                return Activation(
                    provider_id,
                    ACTIVATION_FAILED,
                    target_version,
                    previous_version,
                    message,
                )
            if rollback:
                job.data["state"] = "failed"
                job.update(error=message, message=message)
                return Activation(
                    provider_id,
                    ACTIVATION_FAILED,
                    target_version,
                    previous_version,
                    message,
                )
            return Activation(
                provider_id, ACTIVATION_SKIPPED, target_version, previous_version
            )

        cross_owner_promotion = False

        def promote(state: dict[str, Any], store=None) -> tuple[bool, str | None]:
            row = (state.get("installations") or {}).get(provider_id)
            if (
                rollback
                and isinstance(row, dict)
                and row.get("state") == "staged"
                and all(
                    row.get(key) == installation.get(key)
                    for key in _ROLLBACK_STAGED_FIELDS
                )
                and _release_slots(state, provider_id).get(releases.STAGED)
                == staged_release
                and (reason := _staged_rollback_refusal(state, provider_id, row))
            ):
                if at_boot:
                    reason += "; the staged rollback was discarded"
                    _abandon_staged_release(state, provider_id, row, reason)
                return False, reason
            if (
                not _same_staged_release(row, installation)
                or _release_slots(state, provider_id) != slots
                or _staged_catalog_changed(state, row, staged_release)
                or revocation.lookup(_revocations(state), provider_id, target_version)
                is not None
            ):
                # Replaced, removed, revoked or finished by someone else while it was being checked: theirs
                # stands, and a revoked release is dropped by the next refresh.
                return False, None
            if outgoing_settings is not None and row.get("config") != installation.get(
                "config"
            ):
                # A refused rollback must not remain queued for the next boot.
                if rollback:
                    _abandon_staged_release(state, provider_id, row, _ROLLBACK_CHANGED)
                    return False, _ROLLBACK_CHANGED
                return False, None
            if restored:
                release_settings.restore_config(state, provider_id, row, restored)
            if outgoing_settings is not None:
                row[release_settings.RETAINED] = outgoing_settings
            else:
                row.pop(release_settings.RETAINED, None)
            settings_attention = attention
            if store is not None:
                settings_attention = apply_activation(state, row, store, manifest.raw)
                if migration_install["explicit"] is False:
                    row["review_pending"] = True
            row["active_version"] = row.get("staged_version")
            if row.get("staged_path"):
                row["active_path"] = row.get("staged_path")
            if row.get("staged_python_path"):
                row["python_path"] = row.get("staged_python_path")
            row["staged_version"] = None
            row["staged_path"] = None
            row["staged_python_path"] = None
            row["staged_manifest"] = None
            if rollback:
                row[releases.PROMOTE_ROLLBACK] = row.pop(releases.STAGED_ROLLBACK)[
                    "release_id"
                ]
            row.pop(releases.ACTIVE_SIGNED_SEED, None)
            if row.pop(releases.STAGED_SIGNED_SEED, None) is True:
                row[releases.ACTIVE_SIGNED_SEED] = True
            row.pop("migration_install", None)
            if data_key:
                row["active_data_key"] = data_key
            else:
                row.pop("active_data_key", None)
            if target is not None:
                row[releases.PROMOTE_STAGED_DATA] = row.get("staged_data_key")
            prev_src = row.get("previous_source")
            cross_owner = (
                not rollback
                and isinstance(prev_src, dict)
                and bool(prev_src.get("source_bound"))
                and (prev_src.get("source_id"), prev_src.get("origin") or "catalog")
                != (row.get("source_id"), row.get("origin") or "catalog")
            )
            if cross_owner and not restored:
                row["config"] = {}
                nonlocal cross_owner_promotion
                cross_owner_promotion = True
            _clear_staged_data(row)
            row.pop("delete_release_data", None)
            row.pop("data_worker_cleanup_pending", None)
            row.pop("previous_catalog_list", None)
            row.pop("previous_source", None)
            row["manifest"] = manifest.raw
            row["supplied_by"] = row.pop("staged_supplied_by", None) or {}
            row["state"] = "active"
            if provider_id == "autotranslate":
                migrate_autotranslate_settings(state)
            if (
                row.get("trust_note") == _SOURCE_REMOVED_NOTE
                and row.get("source_id") is not None
            ):
                row.pop("trust_note")
            row["pending_restart"] = False
            row["last_error"] = None
            row.pop("needs_repair", None)
            row["activated_at"] = utcnow_iso()
            if reconcile_after_commit:
                hook_identity = _activation_identity(
                    row,
                    staged_release,
                    file_backed=not isinstance(state, releases.StateDocument),
                )
                row[_PENDING_ROLLBACK_HOOK] = {
                    "identity": hook_identity,
                    "previous_manifest": previous_manifest,
                }
                if retained_owner_settings is not None:
                    row[_PENDING_ROLLBACK_HOOK]["settings_copy"] = (
                        retained_owner_settings
                    )
                if provider_settings_copy is not None:
                    row[_PENDING_ROLLBACK_HOOK]["provider_settings_copy"] = (
                        provider_settings_copy
                    )
            else:
                row.pop(_PENDING_ROLLBACK_HOOK, None)
            rollback_field = _TRANSLATOR_SEED_ROLLBACK_FIELDS.get(provider_id)
            if rollback_field:
                if rollback:
                    row[rollback_field] = _rollback_artifact_identity(
                        row, staged_release
                    )
                else:
                    row.pop(rollback_field, None)
            if kind_of(row) == SUBTITLE_PROVIDER:
                if rollback:
                    row[_PROVIDER_SEED_ROLLBACK] = _rollback_artifact_identity(
                        row, staged_release
                    )
                else:
                    row.pop(_PROVIDER_SEED_ROLLBACK, None)
            if (
                isinstance(state, releases.StateDocument)
                and staged_release is not None
                and (
                    not same_owner
                    or staged_release.catalog_registration
                    != active_release.catalog_registration
                )
            ):
                # Matching files can belong to another registration or predate registration records.
                state.promoting_stage = provider_id
            if settings_attention:
                row["last_error"] = settings_attention
            if previous_version and not at_boot and active_data is None:
                # Calls the replaced release took are still running: it drains instead of retiring at once.
                row[releases.DRAIN_PREVIOUS] = True
            # Activation swaps the installation's manifest for the staged one; the staged schema's secret
            # paths (a new version can add them) join the persisted set with it.
            _persist_plugin_secret_paths(state, row)
            return True, None

        if migration_install is None:
            promoted, refusal = mutate_state(promote)
            if refusal:
                return refused_rollback(refusal)
        else:
            try:
                promoted = promote_with_settings(
                    lambda state, store: promote(state, store)[0]
                )
            except ProviderHubInstallError as error:
                message = refusal_text(error)
                if _fail_staged_activation(
                    provider_id, installation, staged_release, job, message, message
                ):
                    return Activation(
                        provider_id,
                        ACTIVATION_FAILED,
                        target_version,
                        previous_version,
                        message,
                    )
                promoted = False
        if not promoted:
            job.update(
                message=f"Activation of '{target_name}' v{target_version} skipped: it changed meanwhile"
            )
            return Activation(
                provider_id, ACTIVATION_SKIPPED, target_version, previous_version
            )
        if installation.get("delete_release_data"):
            try:
                if active_data is not None:
                    datadir.remove(active_data)
                if kind_of(installation) in {SUBTITLE_PROVIDER, TRANSLATOR}:
                    datadir.remove(
                        datadir.legacy_data_path(provider_hub_dir(), provider_id)
                    )
            except (OSError, datadir.DataFolderError):
                logging.getLogger(__name__).warning(
                    "Could not delete the removed data of %s",
                    provider_id,
                    exc_info=True,
                )
        if (
            installation.get("delete_release_data") or cross_owner_promotion
        ) and kind_of(installation) == TRANSLATOR:
            translator_kind = get_kind(TRANSLATOR)
            translator_kind.after_removed(provider_id, keep_data=False)
            translator_kind.on_installed(provider_id)
        if isinstance(previous_manifest, dict):
            _archive_active_manifest(provider_id, previous_manifest)
        _archive_active_manifest(provider_id, manifest.raw)
        if reconcile_after_commit:
            _finish_rollback_activation(
                load_state_strict(), provider_id, just_promoted=True
            )
        if (
            post_commit_service_hook and installation.get("enabled", True)
        ) or post_commit_live_hook:
            service_attention = activation_attention(manifest)
            if service_attention:
                attention_text = refusal_text(service_attention)

                def note_service_attention(state: dict[str, Any]) -> None:
                    row = (state.get("installations") or {}).get(provider_id)
                    if (
                        isinstance(row, dict)
                        and row.get("active_version") == target_version
                        and not row.get("last_error")
                    ):
                        row["last_error"] = attention_text

                mutate_state(note_service_attention)
        if rollback:
            job.update(
                message=f"Activated rollback {previous_version} -> {target_version}"
            )
        elif previous_version:
            job.update(
                message=f"Activated update {previous_version} -> {target_version}"
            )
        else:
            job.update(message=f"Activated plugin '{target_name}' v{target_version}")
        draining = bool(previous_version and not at_boot and active_data is None)
        if not at_boot:
            try:
                get_kind(kind_of(installation)).on_attached_live(
                    provider_id,
                    previous_manifest,
                    manifest.raw,
                    draining=draining,
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "The kind's live attachment step failed for %s", provider_id
                )
        drained = (
            _drain_replaced_release(
                provider_id, kind_of(installation), previous_manifest, previous_version
            )
            if draining
            else None
        )
        return Activation(
            provider_id,
            ACTIVATED,
            target_version,
            previous_version,
            draining=draining,
            drained=drained,
        )


def _drain_replaced_release(
    provider_id: str, kind_name: str, previous_manifest: Any, previous_version: Any
):
    """A live activation replaced a release that may still be serving calls: for a kind that stops a release while
    Bazarr+ runs, its pools let go of it, its workers end once their calls are done, and it retires. Returns the
    thread that does the last of that, or None when the kind cannot (the release stays draining) or the detach
    failed (the next start retires it)."""
    if not detach.detaches_live(kind_name):
        return None
    release_key = (
        previous_manifest.get("bundle_sha256")
        if isinstance(previous_manifest, dict)
        else None
    )
    try:
        workers = detach.snapshot_workers(provider_id, release_key)
        drains = detach.detach(
            provider_id, kind_name, withdraw=False, release_key=release_key
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Provider Hub: could not release the pools of the replaced %s; it retires at the next start",
            provider_id,
        )
        return None

    def retire() -> None:
        detach.stop_stragglers(workers)
        # Only the release that was replaced: a second live activation may have another one still draining.
        retire_release(provider_id, previous_version)

    return detach.when_drained(drains, retire, name=provider_id)


@datadir.serialized
def retire_release(plugin_id: str, version: str | None = None) -> int:
    """A draining release has finished its calls: it becomes the previous release. Returns how many moved.

    Without ``version`` every draining release of the plugin retires. Does nothing without the release
    tables (the file backend a few tools use).
    """
    from .state import _uses_file

    if _uses_file(None):
        return 0
    from . import state_store

    moved = 0
    for release in state_store.list_releases(plugin_id, states=(releases.DRAINING,)):
        if version is None or release.version == version:
            moved += bool(state_store.transition_release(release.id, releases.RETIRED))
    return moved


def _rollback_needs_refusal(
    state: dict[str, Any], plugin: Any, provider_id: str, name: str, target
) -> str | None:
    """Why the previous release cannot come back for want of what it relies on, or None.

    The capabilities it once had a supplier for must be supplied by a plugin that runs after the next restart and
    must be recorded as its bindings, which the boot guard holds it to.
    """
    if plugin is None:
        return None
    row = (state.get("installations") or {}).get(provider_id) or {}
    missing = closure.unsupplied_needs(
        state, plugin, provider_id, target.supplied_by, row.get("source_id")
    )
    if not missing:
        bindings = closure.supplier_map(state, plugin, provider_id)
        missing = sorted(
            capability
            for capability in (target.supplied_by or {})
            if capability in plugin.requires and capability not in bindings
        )
    if missing:
        return f"{name} v{target.version} needs {', '.join(missing)}, which is not running, so it is not restored"
    return None


def _previous_release(provider_id: str):
    from .state import _uses_file

    if _uses_file(None):
        return None
    from . import state_store

    previous = state_store.list_releases(provider_id, states=(releases.RETIRED,))
    return (
        max(previous, key=lambda release: (release.ended_seq or 0, release.id))
        if previous
        else None
    )


_ROLLBACK_ACTIVE_FIELDS = (
    "active_version",
    "active_path",
    "python_path",
    "manifest",
    "kind",
    "active_data_key",
)
_ROLLBACK_STAGED_FIELDS = (
    releases.STAGED_ROLLBACK,
    "staged_version",
    "staged_path",
    "staged_python_path",
    "staged_manifest",
    "staged_data_key",
    "staged_data_rollback",
    releases.STAGED_SIGNED_SEED,
)
_ROLLBACK_CHANGED = "The previous release changed; review the rollback again"
_PENDING_ROLLBACK_HOOK = release_settings.PENDING_HOOK
_PROVIDER_SEED_ROLLBACK = "provider_seed_rollback"
_TRANSLATOR_SEED_ROLLBACK_FIELDS = {
    seed.GOOGLE_PLUGIN_ID: "google_seed_rollback",
    seed.AI_TRANSLATOR_PLUGIN_ID: "ai_translator_seed_rollback",
}
_ACTIVATION_HOOK_ERROR = (
    "Its saved settings could not be brought up to date with this version."
)


def _rollback_hash(value: Any) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _rollback_release_identity(
    release: releases.Release,
    *,
    legacy_env=_UNSET,
    effective_source_id: Any = _UNSET,
) -> str:
    # Registration can fill in env_key when the retained row becomes staged.
    identity = (
        release.plugin_id,
        release.id,
        release.created_at,
        release.ended_seq,
        release.version,
        release.bundle_path,
        release.bundle_digest,
        release.python_path,
    )
    if legacy_env is not _UNSET:
        identity += (legacy_env,)
    if release.signed_seed:
        identity += (releases.STAGED_SIGNED_SEED,)
    source_id = (
        release.source_id if effective_source_id is _UNSET else effective_source_id
    )
    return _rollback_hash(
        (
            *identity,
            source_id,
            release.origin,
            release.catalog_registration,
            release.data_key,
        )
    )


def _rollback_artifact_identity(
    row, slot: releases.SlotIdentity | None, *, file_backed=False
) -> str | None:
    active = [row.get(key) for key in _ROLLBACK_ACTIVE_FIELDS if key != "python_path"]
    if slot is None:
        return (
            _rollback_hash(("file", row.get("activated_at"), active))
            if file_backed
            else None
        )
    # Repair can repoint the interpreter without replacing the release or its data.
    return _rollback_hash(
        (
            slot.id,
            slot.created_at,
            slot.source_id,
            slot.origin,
            slot.catalog_registration,
            slot.bundle_digest,
            row.get("activated_at"),
            active,
        )
    )


def _activation_identity(
    row, slot: releases.SlotIdentity | None, *, file_backed=False
) -> str | None:
    if slot is None:
        return _rollback_artifact_identity(row, slot, file_backed=file_backed)
    # A reinstall can reuse an equivalent active release row. Bind to the activated artifact and registration.
    active = [row.get(key) for key in _ROLLBACK_ACTIVE_FIELDS if key != "python_path"]
    return _rollback_hash(
        (
            "activation",
            slot.source_id,
            slot.origin,
            slot.catalog_registration,
            slot.bundle_digest,
            row.get("activated_at"),
            row.get(releases.ACTIVE_SIGNED_SEED) is True,
            active,
        )
    )


def _seed_rollback_held(row, slot: releases.SlotIdentity | None, field: str) -> bool:
    marker = row.get(field)
    return bool(
        slot is not None
        and marker
        and (
            marker == _rollback_artifact_identity(row, slot)
            or (
                field == "google_seed_rollback"
                and marker
                == _rollback_hash(
                    tuple(row.get(key) for key in _ROLLBACK_ACTIVE_FIELDS)
                )
            )
        )
    )


def _finish_rollback_activation(
    state, provider_id: str, *, just_promoted=False
) -> None:
    def pending_row(document):
        row = (document.get("installations") or {}).get(provider_id)
        if not isinstance(row, dict) or row.get("state") == "removed":
            return None
        marker = row.get(_PENDING_ROLLBACK_HOOK)
        if not isinstance(marker, dict):
            return None
        slot = _release_slots(document, provider_id).get(releases.ACTIVE)
        file_backed = not isinstance(document, releases.StateDocument)
        identity = _activation_identity(row, slot, file_backed=file_backed)
        if identity and (
            marker.get("identity") == identity
            or (
                slot is not None
                and marker.get("identity") == _rollback_artifact_identity(row, slot)
            )
            or (file_backed and marker.get("identity") is None)
        ):
            return row
        return None

    row = pending_row(state)
    if row is None:
        return
    marker = row[_PENDING_ROLLBACK_HOOK]
    legacy_identity = None
    if marker.get("identity") is None:
        kind = get_kind(kind_of(row))
        if not _saved_runtime_verifies(row, _running_release_candidate(row, kind)):
            return
        legacy_identity = _activation_identity(row, None, file_backed=True)
    try:
        if marker.get("provider_settings_copy") is not None:
            plan = release_settings.unseal(
                marker["provider_settings_copy"], field="provider_settings_copy"
            )
            release_settings.restore_provider_section(
                provider_id,
                plan,
                row.get("config") or {},
                row["manifest"],
                just_promoted=just_promoted,
            )
        if marker.get("settings_copy") is not None:
            from .kinds.translator import _store
            from subtitles.tools.translate.runtime.plugin_update import (
                restore_release_settings,
            )

            settings_copy = release_settings.unseal(
                marker["settings_copy"], field="settings_copy"
            )
            restore_release_settings(
                _store(),
                provider_id,
                marker.get("previous_manifest"),
                row["manifest"],
                settings_copy["owners"],
                settings_copy["revisions"],
            )
        attention = (
            None
            if kind_of(row) == SERVICE and not row.get("enabled", True)
            else get_kind(kind_of(row)).on_activated(
                provider_id, marker.get("previous_manifest"), row["manifest"]
            )
        )
    except Exception:
        safe_provider_id = str(provider_id).replace("\r", "").replace("\n", "")
        logging.getLogger(__name__).exception(
            "The kind's rollback activation step failed for %s", safe_provider_id
        )
        attention = _ACTIVATION_HOOK_ERROR
        completed = False
    else:
        completed = True

    def acknowledge(document):
        current = pending_row(document)
        if current is None or current[_PENDING_ROLLBACK_HOOK] != marker:
            return
        if (
            legacy_identity is not None
            and _activation_identity(current, None, file_backed=True) != legacy_identity
        ):
            return
        if completed:
            current.pop(_PENDING_ROLLBACK_HOOK)
        if attention:
            current["last_error"] = refusal_text(attention)
        elif current.get("last_error") == _ACTIVATION_HOOK_ERROR:
            current["last_error"] = None

    mutate_state(acknowledge)


@datadir.serialized
def resume_rollback_activations() -> None:
    """Finish settings reconciliation for releases committed by an earlier run."""
    state = load_state_strict()
    for provider_id in state.get("installations", {}):
        try:
            _finish_rollback_activation(state, provider_id)
        except Exception:
            safe_provider_id = str(provider_id).replace("\r", "").replace("\n", "")
            logging.getLogger(__name__).exception(
                "Could not resume rollback activation for %s", safe_provider_id
            )


def _rollback_active_identity(
    state, provider_id, row, *, source_id_override: Any = _UNSET
) -> str:
    slot = _release_slots(state, provider_id).get(releases.ACTIVE)
    if slot is not None:
        slot_source = (
            slot.source_id if source_id_override is _UNSET else source_id_override
        )
        slot_identity = (
            slot.id,
            slot.created_at,
            slot_source,
            slot.origin,
            slot.catalog_registration,
        )
    else:
        slot_identity = None
    return _rollback_hash(
        (
            [row.get(key) for key in _ROLLBACK_ACTIVE_FIELDS],
            slot_identity,
        )
    )


def _rollback_source_binding(state: dict[str, Any], row: dict[str, Any]) -> str:
    source_id = row.get("source_id")
    source = (
        (state.get("catalog_sources") or {}).get(source_id)
        if isinstance(source_id, str)
        else None
    )
    registration = (
        [
            source.get(key)
            for key in (
                "type",
                "url",
                "dev_ref",
                "binding_revision",
                "enabled",
                "trusted",
            )
        ]
        if isinstance(source, dict)
        else None
    )
    return _rollback_hash(
        (
            source_id,
            row.get("origin"),
            row.get("source_bound"),
            row.get("trusted"),
            _installed_catalog_list(row),
            releases.catalog_registration(state, source_id),
            registration,
        )
    )


def _rollback_owned(state, provider_id, row, target) -> bool:
    active = _release_slots(state, provider_id).get(releases.ACTIVE)
    target_source_id = _effective_release_source_id(row, target)
    return (
        _active_release_owned(state, row, active)
        and _rollback_owner_recorded(target)
        and _same_release_owner(
            state,
            target,
            active.source_id,
            active.origin,
            effective_source_id=target_source_id,
        )
        and (target_source_id, target.origin)
        == (row.get("source_id"), row.get("origin"))
    )


def retained_settings_manifest(provider_id: str) -> dict[str, Any] | None:
    """The same-registration previous manifest whose saved settings may return."""
    state = load_state()
    row = (state.get("installations") or {}).get(provider_id)
    if not isinstance(row, dict) or row.get("state") == "removed":
        return None
    if (
        row.get(releases.STAGED_ROLLBACK)
        and _staged_rollback_refusal(state, provider_id, row) is None
    ):
        return row.get("staged_manifest")
    target = _previous_release(provider_id)
    if target is not None and _rollback_owned(state, provider_id, row, target):
        return target.manifest
    return None


def _rollback_confirmation(
    state: dict[str, Any],
    row: dict[str, Any],
    target: releases.Release,
    *,
    legacy_env=_UNSET,
    legacy_source=_UNSET,
) -> str:
    effective_source = (
        _effective_release_source_id(row, target)
        if legacy_source is _UNSET
        else legacy_source
    )
    facts = (
        _rollback_release_identity(
            target, legacy_env=legacy_env, effective_source_id=effective_source
        ),
        target.manifest,
        _rollback_source_binding(state, row),
    )
    settings_copy = release_settings.record_for(row, target)
    if settings_copy is not None:
        facts += (settings_copy["content"],)
    return _rollback_hash(facts)


def _staged_rollback_refusal(
    state: dict[str, Any], provider_id: str, row: dict[str, Any]
) -> str | None:
    binding = row.get(releases.STAGED_ROLLBACK)
    if binding is None:
        return None
    if not isinstance(binding, dict):
        return "The catalog source binding changed"
    staged = getattr(state, "staged_releases", {}).get(provider_id)
    if staged is None or staged.get("id") != binding.get("release_id"):
        return "The previous release changed"
    target = releases.release_of(staged)
    confirmed = binding.get("confirmation_identity")
    check_row = row
    check_source_override: Any = _UNSET
    check_legacy_source: Any = _UNSET
    if binding.get("source_binding") != _rollback_source_binding(state, row):
        # Accept a coherent pre-split official binding queued before official -> official_plugins split.
        pre_split_eligible = (
            kind_of(row) != SUBTITLE_PROVIDER
            and row.get("origin") != "local"
            and row.get("source_id") == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
            and isinstance(
                (state.get("catalog_sources") or {}).get(OFFICIAL_CATALOG_SOURCE_ID),
                dict,
            )
        )
        legacy_row = {**row, "source_id": OFFICIAL_CATALOG_SOURCE_ID}
        if not pre_split_eligible or binding.get(
            "source_binding"
        ) != _rollback_source_binding(state, legacy_row):
            return "The catalog source binding changed"
        check_row = legacy_row
        check_source_override = OFFICIAL_CATALOG_SOURCE_ID
        check_legacy_source = OFFICIAL_CATALOG_SOURCE_ID
    if _rollback_active_identity(
        state, provider_id, row, source_id_override=check_source_override
    ) != binding.get("active_identity"):
        return "The previous release changed"
    # A rollback queued by an older build can have been confirmed before env_key or source split.
    valid_confirmations = {
        _rollback_confirmation(
            state, check_row, target, legacy_source=check_legacy_source
        ),
        _rollback_confirmation(
            state,
            check_row,
            target,
            legacy_env=target.env_key,
            legacy_source=check_legacy_source,
        ),
        _rollback_confirmation(
            state, check_row, target, legacy_env=None, legacy_source=check_legacy_source
        ),
    }
    if (
        check_legacy_source is _UNSET
        and kind_of(row) != SUBTITLE_PROVIDER
        and target.source_id == OFFICIAL_PLUGIN_CATALOG_SOURCE_ID
    ):
        valid_confirmations.add(
            _rollback_confirmation(
                state, row, target, legacy_source=OFFICIAL_CATALOG_SOURCE_ID
            )
        )
    if confirmed not in valid_confirmations:
        return "The previous release changed"
    if not _rollback_owned(state, provider_id, row, target):
        return "The catalog source binding changed"
    return None


def _provider_rollback_plan(state, provider_id, row, target, settings_copy=_UNSET):
    if kind_of(row) != SUBTITLE_PROVIDER:
        return None
    try:
        if settings_copy is _UNSET:
            settings_copy = release_settings.read(
                release_settings.record_for(row, target)
            )
        return release_settings.provider_restore_plan(
            state, provider_id, row, target.manifest, settings_copy
        )
    except ValueError as error:
        raise ProviderHubInstallError(str(error)) from None


def rollback_consent(
    provider_id: str, *, _state=None, _row=None, _target=None, _provider_plan=_UNSET
) -> dict[str, Any] | None:
    """What going back to the previous release adds to what the active release is allowed, or None.

    Uses the retained manifest and settings rather than relying on the catalog to list the old release.
    A subtitle provider with neither added access nor restored destination changes returns None. The digest
    in the result is what ``rollback_release`` takes as ``consent_digest``.
    """
    state = _state if _state is not None else load_state()
    row = (
        _row
        if _row is not None
        else (state.get("installations") or {}).get(provider_id)
    )
    target = _target if _target is not None else _previous_release(provider_id)
    if not isinstance(row, dict) or target is None or target.manifest is None:
        return None
    settings_copy = release_settings.read(release_settings.record_for(row, target))
    delta = consent.update_delta(
        state, row.get("manifest"), {"manifest": target.manifest}, closure.Closure()
    )
    if kind_of(row) == SUBTITLE_PROVIDER:
        plan = (
            _provider_rollback_plan(state, provider_id, row, target, settings_copy)
            if _provider_plan is _UNSET
            else _provider_plan
        )
        changed = plan["changed"]
        if not changed:
            return delta if delta["needs_consent"] else None
        restored = [address for addresses in changed.values() for address in addresses]
        delta["added"]["destination_fields"] = sorted(
            set(delta["added"]["destination_fields"]) | set(changed)
        )
    elif settings_copy and kind_of(row) == TRANSLATOR:
        from .kinds.translator import _store
        from subtitles.tools.translate.runtime.plugin_update import (
            rollback_settings_destinations,
        )

        restored = rollback_settings_destinations(
            _store(), provider_id, target.manifest, settings_copy.get("owners", {})
        )
        if not restored:
            return delta
    else:
        return delta
    # The consent pins the restored address. The confirmation shows only its origin.
    origins = set(delta["added"]["destinations"])
    for address in restored:
        try:
            parsed = urlparse(address)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
            ):
                origins.add(f"{parsed.scheme}://{parsed.netloc}")
        except ValueError:
            continue
    delta["added"]["destinations"] = sorted(origins)
    delta["digest"] = consent.digest_of((delta["digest"], sorted(restored)))
    delta["needs_consent"] = True
    return delta


def _checked_rollback_target(state, provider_id, target, *, verify_files=True):
    """The existing rollback guards, shared by its read preview and its writer."""
    row = (state.get("installations") or {}).get(provider_id)
    if (
        not isinstance(row, dict)
        or not row.get("active_version")
        or row.get("state") == "removed"
    ):
        raise ProviderHubInstallError(f"{provider_id} is not installed")
    if release_settings.provider_restore_pending(row):
        raise ProviderHubInstallError(
            "The previous provider settings have not finished restoring"
        )
    if row.get("staged_version"):
        if row.get(releases.STAGED_ROLLBACK):
            status = "waiting for restart" if needs_restart(row) else "in progress"
            raise ProviderHubInstallError(f"{provider_id} has a rollback {status}")
        raise ProviderHubInstallError(
            f"{provider_id} has an update waiting; restart Bazarr+ to finish it"
        )
    if target is None:
        raise ProviderHubInstallError(
            f"{provider_id} has no previous release to go back to"
        )
    name = row.get("name") or provider_id
    if not _rollback_owner_recorded(target):
        raise ProviderHubInstallError(
            f"The catalog registration for {name} v{target.version} could not be verified, so it is not restored"
        )
    if not _rollback_owned(state, provider_id, row, target):
        raise ProviderHubInstallError(
            f"{name} v{target.version} was installed from another source than {name} is now, so it is not restored"
        )
    found = revocation.lookup(_revocations(state), provider_id, target.version)
    if found is not None:
        raise ProviderHubInstallError(
            _revocation_text(
                revocation.refusal, found, name, target.version, "installed"
            )
        )
    if target.manifest is None or not target.bundle_path or not target.python_path:
        raise ProviderHubInstallError(
            f"{name} v{target.version} is no longer on disk, so it cannot be restored"
        )
    # What activation checks again later, checked now, so a release that cannot come back is refused before
    # anything changes.
    try:
        kind = get_kind(kind_of(row))
        manifest = _validate_kind_manifest(
            kind,
            target.manifest,
            bool(row.get("trusted", False)),
            allow_local_source=(
                getattr(target, "origin", None) == "local"
                or row.get("origin") == "local"
            ),
        )
        if target.bundle_digest and manifest.bundle_sha256 != target.bundle_digest:
            raise ProviderHubInstallError("bundle digest changed")
        if verify_files:
            runtime = seed.resolve_paths(
                provider_hub_dir(),
                manifest.raw,
                target.bundle_path,
                target.python_path,
                require_signed=target.signed_seed,
            )
            if runtime is None or not runtime[0].is_dir() or not runtime[1].exists():
                raise ProviderHubInstallError("not on disk")
            verify_bundle_tree(manifest, runtime[0])
    except Exception as error:
        raise ProviderHubInstallError(
            f"{name} v{target.version} is no longer on disk, or no longer matches what it was, "
            f"so it cannot be restored ({refusal_text(error)})"
        ) from error
    if verify_files:
        try:
            snapshot = release_settings.read(release_settings.record_for(row, target))
            _provider_rollback_plan(state, provider_id, row, target, snapshot)
        except ValueError as error:
            raise ProviderHubInstallError(str(error)) from None
    plugin = (
        parse_plugin_manifest(target.manifest)
        if target.manifest.get("schema_version") == 2
        else None
    )
    # An early answer. The check that counts runs again inside the write that stages the release.
    refusal = _rollback_needs_refusal(state, plugin, provider_id, name, target)
    if refusal:
        raise ProviderHubInstallError(refusal)
    return row, plugin


def rollback_preview(
    provider_id: str, *, state=None, verify_files=True, include_consent=True
) -> dict[str, Any]:
    """The server-selected previous version and why it cannot return, without changing anything.

    Listings skip file hashing and consent calculation. Opening the preview and submitting the rollback both
    perform the full target checks; the listing is only a current hint.
    """
    state = state if state is not None else load_state()
    target = _previous_release(provider_id)
    result = {
        "previous_version": target.version if target is not None else None,
        "blocked_reason": None,
    }
    if include_consent:
        row = (state.get("installations") or {}).get(provider_id)
        result["consent"] = None
        result["restores_settings"] = bool(
            isinstance(row, dict) and release_settings.record_for(row, target)
        )
        result["confirmation_identity"] = (
            _rollback_confirmation(state, row, target)
            if isinstance(row, dict) and target is not None
            else None
        )
    try:
        row, _plugin = _checked_rollback_target(
            state, provider_id, target, verify_files=verify_files
        )
        _refuse_a_release_that_breaks_dependents(
            state, provider_id, target.version, target.manifest
        )
    except ProviderHubInstallError as error:
        result["blocked_reason"] = refusal_text(error)
    else:
        if include_consent:
            try:
                result["consent"] = rollback_consent(
                    provider_id, _state=state, _row=row, _target=target
                )
            except ProviderHubInstallError as error:
                result["blocked_reason"] = refusal_text(error)
    return result


@datadir.serialized
def rollback_release(
    provider_id: str,
    consent_digest: str | None = None,
    *,
    expected_version: str | None = None,
    confirmation_identity: str | None = None,
) -> Activation:
    """Go back to the release this plugin ran before its active one.

    The previous release is checked against what it was (its files are on disk and match its manifest, it comes
    from the source the plugin comes from now, it is not revoked), then staged again under its own identity by the
    same rules a new release is staged by (a plugin that relies on what the active release supplies refuses
    it, its bindings are worked out again, what it adds over the active release needs consent), and activated by
    ``activate_release``: a kind that attaches on restart waits for the boot, a kind that attaches live switches
    now. Raises ``ProviderHubInstallError`` when there is nothing to go back to or the rules refuse it, and then
    changes nothing: the previous release stays recorded. A confirmation pins the server-selected release
    and its source binding independently of permission consent.
    """
    _require_release_available(provider_id)
    state = load_state()
    target = _previous_release(provider_id)
    row = (state.get("installations") or {}).get(provider_id)
    if expected_version is not None or confirmation_identity is not None:
        if (
            not isinstance(row, dict)
            or target is None
            or target.version != expected_version
            or confirmation_identity != _rollback_confirmation(state, row, target)
        ):
            raise ProviderHubConsentError(_ROLLBACK_CHANGED, changed=True)
    row, plugin = _checked_rollback_target(state, provider_id, target)
    name = row.get("name") or provider_id

    def matches_retained(document):
        latest = max(
            (
                release
                for release in getattr(document, "retained_releases", ())
                if release.get("plugin_id") == provider_id
                and release.get("state") == releases.RETIRED
            ),
            key=lambda release: (release.get("ended_seq") or 0, release["id"]),
            default=None,
        )
        return (
            latest is not None
            and _rollback_release_identity(releases.release_of(latest))
            == release_identity
        )

    release_identity = _rollback_release_identity(target)
    if not matches_retained(state):
        raise ProviderHubConsentError(_ROLLBACK_CHANGED, changed=True)
    provider_plan = _provider_rollback_plan(state, provider_id, row, target)
    # Compute once so the acknowledged digest and the persisted approved destinations describe the same plan.
    delta = (
        rollback_consent(
            provider_id,
            _state=state,
            _row=row,
            _target=target,
            _provider_plan=provider_plan,
        )
        if provider_plan is not None
        else rollback_consent(provider_id, _state=state, _row=row, _target=target)
    )
    if (
        expected_version is not None
        and consent_digest is not None
        and (delta is None or consent_digest != delta["digest"])
    ):
        raise ProviderHubConsentError(
            "The rollback consent changed; review the rollback again", changed=True
        )
    if delta and delta["needs_consent"] and consent_digest != delta["digest"]:
        raise ProviderHubConsentError(consent.delta_text(delta))

    binding = {
        "release_id": target.id,
        "confirmation_identity": _rollback_confirmation(state, row, target),
        "source_binding": _rollback_source_binding(state, row),
        "active_identity": _rollback_active_identity(state, provider_id, row),
    }
    if provider_plan is not None:
        binding["provider_destination_digest"] = _rollback_hash(
            provider_plan["changed"]
        )
    staged_identity = {
        releases.STAGED_ROLLBACK: binding,
        "staged_version": target.version,
        "staged_path": target.bundle_path,
        "staged_python_path": target.python_path,
        "staged_manifest": target.manifest,
        "staged_data_key": target.data_key,
        "staged_data_rollback": datadir.declared(target.manifest),
        releases.STAGED_SIGNED_SEED: True if target.signed_seed else None,
    }

    def stage(state: dict[str, Any]) -> bool:
        current = (state.get("installations") or {}).get(provider_id)
        if (
            not isinstance(current, dict)
            or _rollback_active_identity(state, provider_id, current)
            != binding["active_identity"]
            or _rollback_source_binding(state, current) != binding["source_binding"]
            or not _rollback_owned(state, provider_id, current, target)
            or not matches_retained(state)
            or (
                provider_plan is not None and current.get("config") != row.get("config")
            )
            or current.get("staged_version")
            or current.get("state") == "removed"
        ):
            return False
        # The rule every staging is held to: a plugin that relies on what the active release supplies refuses it.
        _refuse_a_release_that_breaks_dependents(
            state, provider_id, target.version, target.manifest
        )
        # What the release relies on has to be supplied by what runs after the restart, judged on the state this
        # write commits to, so a supplier changed since the early check still refuses it.
        refusal = _rollback_needs_refusal(state, plugin, provider_id, name, target)
        if refusal:
            raise ProviderHubInstallError(refusal)
        current["previous_source"] = _installation_source(current)
        if current.get("catalog_list"):
            current["previous_catalog_list"] = current["catalog_list"]
        current.update(
            staged_identity, state="staged", pending_restart=True, last_error=None
        )
        if plugin is not None:
            current["staged_supplied_by"] = closure.supplier_map(
                state, plugin, provider_id
            )
        return True

    if not mutate_state(stage):
        raise ProviderHubConsentError(
            f"{provider_id} changed while it was being rolled back", changed=True
        )
    return activate_release(provider_id, _expected_staged=staged_identity)


def _translator_removed(row) -> bool:
    return (
        isinstance(row, dict)
        and row.get("state") == "removed"
        and kind_of(row) == TRANSLATOR
    )


def _translator_removal_pending(row) -> bool:
    # Older writers had no completion marker. Even an ambiguous removal needs its data protected
    # and its selection settled before the Hub can forget about it.
    return (
        _translator_removed(row) and row.get("translator_cleanup_pending") is not False
    )


def _translator_cleanup_enabled() -> bool:
    from app.config import settings

    return getattr(getattr(settings, "translator", None), "runtime_v2", False) is True


def _boot_data_workers_ready(
    provider_id: str,
    installation: dict[str, Any],
    previous_stopped: bool | None = None,
) -> tuple[bool, bool | None]:
    removal = installation.get("state") == "removed"
    translator_removal = _translator_removed(installation)
    if translator_removal and not _translator_cleanup_enabled():
        return False, previous_stopped
    has_previous_data = (
        translator_removal
        or installation.get("data_worker_cleanup_pending")
        or installation.get("data_activation_waiting")
        or installation.get("staged_data_rollback")
        or (not removal and _active_data_path(provider_id, installation) is not None)
    )
    if not has_previous_data or not _has_removable_data(provider_id, installation):
        return True, previous_stopped

    from .worker import _client_gone

    if previous_stopped is None:
        previous_stopped = _previous_workers_stopped()
    if previous_stopped and all(
        _client_gone(client, 0) for client in detach.snapshot_workers(provider_id)
    ):
        return True, previous_stopped

    logging.getLogger(__name__).warning(
        "Keeping %s data in place until its previous workers are confirmed stopped",
        provider_id,
    )
    if not removal:
        _wait_for_data_activation(provider_id, installation, previous_run=True)
    return False, previous_stopped


def _finish_removal(provider_id: str, previous_stopped: bool | None) -> bool:
    """The restart that follows a staged removal takes the plugin's row, and with it its releases, away."""
    state = load_state()
    installation = (state.get("installations") or {}).get(provider_id)
    # A removal that was being finished live when the last run ended is marked removed without the restart flag.
    if not isinstance(installation, dict) or installation.get("state") != "removed":
        return False
    target_name = installation.get("name") or provider_id
    with record_job(
        "uninstall",
        target_kind="provider",
        target_id=provider_id,
        target_name=target_name,
        from_version=installation.get("active_version"),
    ) as job:
        removed = _drop_removed_row(provider_id, previous_stopped=previous_stopped)
        if removed:
            job.update(message=f"Removed plugin '{target_name}' on restart")
    return removed


def activate_staged_installations() -> list[str]:
    """The boot step: finish the removals staged in the last run and activate what was staged, through
    ``activate_release``. Returns the ids that activated."""
    try:
        close_stale_jobs()
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not close the job rows an earlier run left open", exc_info=True
        )
    try:
        _enforce_kept_data_ownership()
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not check who owns the data kept for staged plugins", exc_info=True
        )
    try:
        _note_orphan_releases()
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not look for release records without an installation", exc_info=True
        )
    try:
        _retire_stale_draining()
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not retire the releases an earlier run left draining", exc_info=True
        )
    state = load_state()
    activated = []
    previous_stopped = None
    try:
        for provider_id, installation in list(
            (state.get("installations") or {}).items()
        ):
            if not isinstance(installation, dict):
                continue
            removal = installation.get("state") == "removed"
            if not removal and (
                not installation.get("pending_restart")
                or installation.get("state") != "staged"
            ):
                continue
            if not removal and installation.get("migration_install") is not None:
                # Its migration receipt, demand and retry window are reconciled later in application startup.
                continue
            # One plugin that cannot be handled never keeps the others from starting.
            try:
                ready, previous_stopped = _boot_data_workers_ready(
                    provider_id, installation, previous_stopped
                )
                if not ready:
                    continue
                if removal:
                    if _finish_removal(provider_id, previous_stopped):
                        state["installations"].pop(provider_id, None)
                elif activate_release(provider_id, at_boot=True).activated:
                    activated.append(provider_id)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Could not activate or remove %s at startup", provider_id
                )
    finally:
        # What actually activated is known now. A plugin whose active release relies on one that is not
        # running does not start, and says why.
        probe = load_state()
        if _apply_unmet_needs(probe.get("installations") or {}, _revocations(probe)):

            def hold(state: dict[str, Any]) -> None:
                _apply_unmet_needs(
                    state.setdefault("installations", {}), _revocations(state)
                )

            mutate_state(hold)
    try:
        from .state import load_state_strict

        datadir.cleanup(provider_hub_dir(), load_state_strict())
    except (OSError, ValueError):
        logging.getLogger(__name__).warning(
            "Could not clean unused plugin data folders", exc_info=True
        )
    return activated


def ensure_autotranslate_settings_migrated() -> bool:
    """Copy legacy ``settings.autotranslate.*`` into an installed autotranslate row once."""
    state = load_state()
    installations = state.get("installations") or {}
    if not isinstance(installations.get("autotranslate"), dict):
        return False
    if not migrate_autotranslate_settings(copy.deepcopy(state)):
        return False
    return bool(mutate_state(migrate_autotranslate_settings))


def _note_orphan_releases() -> None:
    """Say so when the tables hold releases of plugins the document does not list. They are never deleted
    silently: a plugin listed again is matched to them, and ``state_store.discard_orphan_releases`` ends them."""
    from .state import _uses_file

    if _uses_file(None):
        return
    from . import state_store

    orphans = state_store.orphan_plugin_ids()
    if orphans:
        logging.getLogger(__name__).warning(
            "Provider Hub: the release records of %s have no installation in the state document. They and their "
            "files are kept; an administrator ends them with state_store.discard_orphan_releases",
            ", ".join(orphans),
        )


def _retire_stale_draining() -> None:
    """A release left draining by the last run has no worker now: it is the previous release."""
    from .state import _uses_file

    if not _uses_file(None):
        from . import state_store

        state_store.retire_draining()


def _snapshot_time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise datadir.SnapshotBusy("The plugin check timed out. Try again.")
    return remaining


@contextlib.contextmanager
def _snapshot_lock(deadline: float, lock=datadir.release_lock):
    if not lock.acquire(timeout=_snapshot_time_left(deadline)):
        raise datadir.SnapshotBusy(_PLUGIN_BUSY)
    try:
        _snapshot_time_left(deadline)
        yield
    finally:
        lock.release()


def _same_data_release(current, expected, slot: str) -> bool:
    return all(
        current.get(f"{slot}_{field}") == expected.get(f"{slot}_{field}")
        for field in ("version", "path", "data_key")
    )


def _probe_copy_in_progress(plugin_id: str) -> bool:
    with _PROBE_COPIES_LOCK:
        return plugin_id in _PROBE_COPIES


def _require_release_available(plugin_id: str) -> None:
    # Release mutations check while holding release_lock, as does reservation.
    if _probe_copy_in_progress(plugin_id):
        raise ProviderHubInstallError(_PLUGIN_BUSY)


@contextlib.contextmanager
def _reserve_probe_copy(plugin_id: str):
    with _PROBE_COPIES_LOCK:
        if plugin_id in _PROBE_COPIES:
            raise datadir.SnapshotBusy(_PLUGIN_BUSY)
        _PROBE_COPIES.add(plugin_id)
    try:
        yield
    finally:
        with _PROBE_COPIES_LOCK:
            _PROBE_COPIES.remove(plugin_id)


@contextlib.contextmanager
def _release_data_source(
    plugin_id: str, kind: str, deadline: float, select_source, *, probe: bool = False
):
    """Keep the selected source stable while it is copied."""
    with contextlib.ExitStack() as held:

        def hold_source():
            if probe:
                held.enter_context(_reserve_probe_copy(plugin_id))
            else:
                held.enter_context(datadir.release_lock)

        with _snapshot_lock(deadline):
            if _probe_copy_in_progress(plugin_id):
                raise datadir.SnapshotBusy(_PLUGIN_BUSY)
            source, active = select_source()
            if not active:
                hold_source()

        if active:
            # Neither checking the previous host nor draining this host's writers
            # needs the release lock.
            previous_stopped = _previous_workers_stopped(deadline=deadline)
            remaining = _snapshot_time_left(deadline)
            if not previous_stopped:
                raise datadir.SnapshotRefused(
                    "Could not confirm the previous plugin workers stopped."
                )
            settled = held.enter_context(
                datadir.quiesced(
                    plugin_id, get_kind(kind).settle_data, remaining, bounded=True
                )
            )
            if not settled:
                raise datadir.SnapshotBusy("The active plugin data is busy. Try again.")
            with _snapshot_lock(deadline):
                if select_source() != (source, active):
                    raise datadir.SnapshotRefused(
                        "The plugin release changed. Try again."
                    )
                if _probe_copy_in_progress(plugin_id):
                    raise datadir.SnapshotBusy(_PLUGIN_BUSY)
                hold_source()
        _snapshot_time_left(deadline)
        yield source, active


def _copy_staged_release_data(
    validated,
    expected_state,
    source_id,
    origin,
    target: Path,
    deadline: float,
    check_catalog,
):
    plugin_id = validated.provider_id
    expected = (expected_state.get("installations") or {}).get(plugin_id) or {}
    expected_slot = _release_slots(expected_state, plugin_id).get(releases.ACTIVE)
    expected_source = _stage_data_source(
        expected_state,
        plugin_id,
        expected,
        source_id,
        validated.kind,
        origin,
        validated.raw,
    )

    def select_source():
        state = load_state()
        current = (state.get("installations") or {}).get(plugin_id) or {}
        check_catalog(state)
        source = _stage_data_source(
            state, plugin_id, current, source_id, validated.kind, origin, validated.raw
        )
        if (
            not _same_data_release(current, expected, "active")
            or _release_slots(state, plugin_id).get(releases.ACTIVE) != expected_slot
            or source != expected_source
        ):
            raise datadir.SnapshotRefused("The plugin release changed. Try again.")
        return source

    with _release_data_source(plugin_id, validated.kind, deadline, select_source) as (
        source,
        active,
    ):
        return datadir.copy_folder(source, target), active


def _same_probe_release(current, expected, slot: str) -> bool:
    python_key = "staged_python_path" if slot == "staged" else "python_path"
    return (
        isinstance(current, dict)
        and current.get("state") != "removed"
        and not current.get("revoked")
        and _same_data_release(current, expected, slot)
        and current.get(python_key) == expected.get(python_key)
        and current.get("blocked") == expected.get("blocked")
    )


def _probe_release_data(
    plugin_id: str,
    row,
    files: contextlib.ExitStack,
    *,
    staged: bool = False,
    deadline: float,
) -> Path | None:
    """Copy the release data and register its explicit cleanup with the probe owner."""
    manifest = row.get("staged_manifest" if staged else "manifest")
    if not datadir.declared(manifest):
        return None
    slot = releases.STAGED if staged else releases.ACTIVE
    root = provider_hub_dir()
    expected_slot = _UNSET

    def select_source():
        nonlocal expected_slot
        state = load_state()
        current = (state.get("installations") or {}).get(plugin_id)
        current_slot = _release_slots(state, plugin_id).get(slot)
        if expected_slot is _UNSET:
            expected_slot = current_slot
        if current_slot != expected_slot or not _same_probe_release(current, row, slot):
            raise datadir.SnapshotRefused("The plugin release changed. Try again.")
        key = current.get(f"{slot}_data_key")
        source = (
            datadir.release_path(root, plugin_id, key)
            if key
            else datadir.legacy_path(root, plugin_id, manifest)
        )
        # Older slots can share the same legacy folder.
        return source, source is not None and (
            not staged or source == _active_data_path(plugin_id, current)
        )

    try:
        with _release_data_source(
            plugin_id, kind_of(row), deadline, select_source, probe=True
        ) as (source, active):
            with contextlib.ExitStack() as copy_files:
                # A later release removal can delete the plugin's data root.
                temporary = datadir.probe_workspace(root)
                copy_files.callback(datadir.finish_probe_workspace, temporary)
                target = temporary / "data"
                datadir.copy_folder(source, target, probe_deadline=deadline)
                if select_source() != (source, active):
                    raise datadir.SnapshotRefused(
                        "The plugin release changed. Try again."
                    )
                _snapshot_time_left(deadline)
                files.enter_context(copy_files.pop_all())
    except datadir.SnapshotRefused:
        raise
    except (OSError, datadir.DataFolderError):
        # A filesystem error can contain names from the plugin's private data.
        raise datadir.SnapshotRefused(
            "Could not copy the plugin data for the check."
        ) from None
    # The probe uses its own folder. Live dispatch can resume before it starts.
    return target


def reconcile_plugin_environments() -> dict[str, list[str]]:
    """Boot step: adopt the environments installations already use.

    Runs no pip and needs no network. An active installation whose environment
    is gone is marked ``needs_repair`` instead of being rebuilt here.
    """

    def validate(row: dict[str, Any], staged: bool):
        raw = (
            row.get("staged_manifest")
            if staged and isinstance(row.get("staged_manifest"), dict)
            else row.get("manifest")
        )
        # Each kind validates its own manifests; the subtitle provider kind delegates to the provider validator.
        return _validate_kind_manifest(
            get_kind(kind_of(row)),
            raw,
            bool(row.get("trusted", False)),
            allow_local_source=(row.get("origin") == "local"),
        )

    def probe_data(
        validated, bundle_path: Path, python_path: Path, row, staged: bool
    ) -> None:
        refusal = seed.runtime_refusal(validated.raw)
        if refusal:
            raise ProviderHubInstallError(refusal)
        deadline = time.monotonic() + PROBE_TIMEOUT
        with (
            contextlib.ExitStack() as probe_files,
            datadir.keep_unconfirmed_probe_files(probe_files),
        ):
            folder = _probe_release_data(
                validated.provider_id,
                row,
                probe_files,
                staged=staged,
                deadline=deadline,
            )
            get_kind(kind_of(validated)).smoke_test(
                validated,
                bundle_path,
                python_path,
                **(
                    {"data_dir": folder, "timeout": _snapshot_time_left(deadline)}
                    if folder is not None
                    else {}
                ),
            )

    try:
        return env_registry.reconcile_environments(
            validate=validate,
            probe_data=probe_data,
            verify_bundle=_verify_bundle_for_run,
        )
    finally:
        # The startup updater can restart before the background sweep starts.
        # Save what the bounded checks saw without writing inside those checks.
        from .sandbox.sweep import persist_previous_worker_observations

        persist_previous_worker_observations(provider_hub_dir().parent)


def clear_resolved_compatibility_failures() -> list[str]:
    """Drop uninstalled ``failed`` records caused by an older host-version floor once compatible."""
    host = current_host()

    def clean(state: dict[str, Any]) -> list[str]:
        installations = state.get("installations")
        if not isinstance(installations, dict) or not installations:
            return []
        entries = list((state.get("catalog_entries") or {}).values())
        if not entries:
            return []
        cleared: list[str] = []
        for pid, row in list(installations.items()):
            if not isinstance(row, dict):
                continue
            if (
                row.get("state") != "failed"
                or row.get("active_version")
                or row.get("pending_restart")
            ):
                continue
            if not str(row.get("last_error") or "").startswith("needs Bazarr+ "):
                continue
            if (
                select_entry(
                    entries,
                    pid,
                    usable=lambda entry: entry_compatibility(entry, host)[0],
                )
                is not None
            ):
                installations.pop(pid, None)
                cleared.append(pid)
        return cleared

    return mutate_state(clean)


def repair_installation_environment(
    provider_id: str, checkpoint=None
) -> dict[str, Any]:
    """Rebuild an active installation's environment into a new directory; see ``_repair_environment``.

    The environment the installation runs from now is held for the whole repair,
    so a cleanup cannot remove it between the repoint and the moment the old
    workers that still run from it have been drained.
    """
    deadline = time.monotonic() + PROBE_TIMEOUT
    with _snapshot_lock(deadline, _ENV_LOCK):
        row = (load_state().get("installations") or {}).get(provider_id)
        old_python = row.get("python_path") if isinstance(row, dict) else None
        release = (
            hold_environment(env_registry.env_dir_of(old_python))
            if old_python
            else None
        )
    try:
        return _repair_environment(provider_id, row, deadline, checkpoint)
    finally:
        if release is not None:
            release()


def _repair_environment(
    provider_id: str, row, deadline: float, checkpoint=None
) -> dict[str, Any]:
    """Rebuild an active installation's environment into a new directory.

    The old directory is left alone, because other plugins may share it. The new
    one is recorded and the installation pointed at it only after the worker
    check passes there. A bundle that carries its own wheels rebuilds from them;
    any other needs the network. It is an explicit action and never runs at boot.
    """
    step = checkpoint or (lambda message: None)
    if not isinstance(row, dict) or not row.get("active_version"):
        raise ProviderHubInstallError(f"{provider_id} has no active version to repair")
    if row.get("revoked"):
        # The check after a rebuild starts the plugin, and a revoked release is not run for that or anything else.
        raise ProviderHubInstallError(
            row.get("revoked_reason")
            or f"{provider_id} was revoked by the official catalog, so it is not repaired"
        )
    active_path = row.get("active_path")
    manifest_data = row.get("manifest")
    if not active_path or not isinstance(manifest_data, dict):
        raise ProviderHubInstallError(f"{provider_id} has no bundle to repair")
    bundle_path = validated_bundle_path(provider_hub_dir(), active_path)
    if bundle_path is None:
        raise ProviderHubInstallError(
            f"{provider_id} has a bundle path outside the hub's bundles; nothing was changed"
        )
    name = row.get("name") or provider_id
    with (
        record_job(
            "repair",
            target_kind="provider",
            target_id=provider_id,
            target_name=name,
            from_version=row.get("active_version"),
        ) as job,
        pin_scope(),
        contextlib.ExitStack() as probe_files,
    ):
        env_path = None
        try:
            kind = get_kind(kind_of(row))
            validated = _validate_kind_manifest(
                kind,
                manifest_data,
                bool(row.get("trusted", False)),
                allow_local_source=(row.get("origin") == "local"),
            )
            try:
                _verify_bundle_for_run(validated, bundle_path)
            except Exception:
                # Modified or foreign code is not run, and nothing is built for it.
                env_registry.mark_needs_repair(provider_id)
                raise
            step("Rebuilding the plugin's dependencies")
            data = _probe_release_data(provider_id, row, probe_files, deadline=deadline)
            env_path = PluginEnvironment(provider_hub_dir()).install(
                validated,
                rebuild=True,
                **_bundled_wheels_argument(validated, bundle_path),
            )
            python_path = python_executable(env_path)
            step("Checking that the plugin starts")
            with _snapshot_lock(time.monotonic() + PROBE_TIMEOUT):
                current = (load_state().get("installations") or {}).get(provider_id)
                if not _same_probe_release(current, row, "active"):
                    raise datadir.SnapshotRefused(
                        "The plugin release changed. Try again."
                    )
            with datadir.keep_unconfirmed_probe_files(probe_files):
                kind.smoke_test(
                    validated,
                    bundle_path,
                    python_path,
                    **({"data_dir": data} if data is not None else {}),
                )
            # A stop pressed during the check ends the repair here, before the
            # installation is pointed at the new environment.
            step("Recording the repair")
        except Exception:
            if env_path is not None:
                release_pins()
                env_registry.discard_if_unused(provider_hub_dir(), env_path)
            raise

        def record_repair(state: dict[str, Any]) -> dict[str, Any] | None:
            current = (state.get("installations") or {}).get(provider_id)
            if not isinstance(current, dict):
                return None
            if not _same_probe_release(current, row, "active"):
                # Another repair or an activation moved the installation while
                # this one was building; theirs stands.
                return {}
            rollback_field = _TRANSLATOR_SEED_ROLLBACK_FIELDS.get(provider_id)
            if rollback_field:
                slot = _release_slots(state, provider_id).get(releases.ACTIVE)
                if _seed_rollback_held(current, slot, rollback_field):
                    current[rollback_field] = _rollback_artifact_identity(current, slot)
            current["python_path"] = str(python_path)
            if current.pop("needs_repair", None):
                # A plugin held back at boot keeps saying why.
                current["last_error"] = closure.held_back_error(current)
            env_registry.register_environment(
                state, environment_fingerprint(validated), env_path
            )
            return dict(current)

        try:
            with datadir.release_lock:
                _require_release_available(provider_id)
                with env_registry.recording_environment(env_path):
                    repaired = mutate_state(record_repair)
        except env_registry.EnvironmentGone as error:
            release_pins()
            raise ProviderHubInstallError(str(error)) from error
        except ProviderHubInstallError:
            release_pins()
            env_registry.discard_if_unused(provider_hub_dir(), env_path)
            raise
        if repaired is None:
            raise ProviderHubInstallError(
                f"{provider_id} was removed while it was being repaired"
            )
        if repaired == {}:
            release_pins()
            env_registry.discard_if_unused(provider_hub_dir(), env_path)
            raise ProviderHubInstallError(
                f"{provider_id} changed while it was being repaired"
            )
        if kind_of(repaired) == SUBTITLE_PROVIDER:
            # Only a subtitle provider has a registered class and pooled workers to refresh.
            try:
                from .registry import register_active_provider_classes

                register_active_provider_classes(
                    [
                        item
                        for item in running_installations(kind=None)
                        if item.provider_id == provider_id
                    ]
                )
            except Exception:
                logging.getLogger(__name__).exception(
                    "Provider Hub: could not re-register %s after its repair",
                    provider_id,
                )
            try:
                # Pools keep the instance, and the worker, they built before the
                # repair. They drop it now; it drains, and the old environment
                # stays held until its worker has exited.
                from .registry import retire_provider_instances

                retire_provider_instances(provider_id)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Provider Hub: could not retire the workers of %s after its repair; "
                    "its previous environment is kept in place",
                    provider_id,
                )
                old_python = row.get("python_path")
                if old_python:
                    # Never released: a worker may still run from it, and a cleanup
                    # must leave it alone until the process restarts.
                    hold_environment(env_registry.env_dir_of(old_python))
        job.update(message=f"Rebuilt the environment of '{name}'")
        return _redact_installation(repaired)


def cleanup_plugin_environments() -> list[str]:
    """Remove environments no installation references. Not for boot."""
    return env_registry.cleanup_environments(provider_hub_dir())


def dependents_refusal_text(provider_id: str, names: list[str], action: str) -> str:
    """The refusal for removing or switching off a plugin that others depend on."""
    return closure.dependents_text(provider_id, names, action)


def installed_dependents(
    provider_id: str, *, enabled_only: bool = False, state: dict[str, Any] | None = None
) -> list[str]:
    """The ids of the installed plugins that depend on ``provider_id``: the one answer the refusal to remove or
    switch it off and the listing both give. With ``enabled_only``, plugins that are switched off do not count."""
    return closure.dependents(
        state if state is not None else load_state(),
        provider_id,
        enabled_only=enabled_only,
    )


def dependent_refusal(
    provider_id: str, action: str, *, enabled_only: bool = False
) -> str | None:
    """Why ``provider_id`` cannot be removed or switched off while others depend on it, or None."""
    names = installed_dependents(provider_id, enabled_only=enabled_only)
    return closure.dependents_text(provider_id, names, action) if names else None


@datadir.serialized
def remove_installation(
    provider_id: str,
    *,
    ignoring_dependents: frozenset[str] = frozenset(),
    keep_data: bool = True,
    rollback: bool = False,
) -> bool:
    """Stage the removal of an installation, or remove it at once when it was never active.

    A kind that stops a release while Bazarr+ runs finishes the removal without a restart: the row is marked
    removed, the release is detached (it leaves the registry and the pools, its worker ends once its calls are
    done) and the row is deleted when that is over. Only when the release cannot be stopped does the removal wait
    for the restart, as it does for every other kind.

    A plugin another one depends on is refused. ``ignoring_dependents`` names plugins that do not count as
    dependents, which is how a failed install discards the plugins it staged for itself while any other
    plugin that has come to depend on them still protects them. ``keep_data`` is the person's choice to keep the
    plugin's saved settings and data folder, which the kind honours; the default keeps them.

    ``rollback`` is for discarding what a failed or stopped install staged. It deletes only what that install made:
    data an earlier removal kept (it has a record), and the settings of a subtitle provider, which may be older than
    the install, are left exactly as they were, and no record is written or changed.
    """
    _require_release_available(provider_id)
    state = load_state()
    installations = state.setdefault("installations", {})
    if provider_id not in installations:
        return False
    names = [
        name
        for name in closure.dependents(state, provider_id)
        if name not in ignoring_dependents
    ]
    if names:
        raise ProviderHubInstallError(
            closure.dependents_text(provider_id, names, "removed")
        )
    item = installations[provider_id]
    target_name = (item.get("name") if isinstance(item, dict) else None) or provider_id
    active_version = item.get("active_version") if isinstance(item, dict) else None
    if rollback:
        keep_data = (
            keep_data
            or bool((state.get("kept_data") or {}).get(provider_id))
            or (isinstance(item, dict) and kind_of(item) == SUBTITLE_PROVIDER)
        )

    with record_job(
        "uninstall",
        target_kind="provider",
        target_id=provider_id,
        target_name=target_name,
        from_version=active_version,
    ) as job:
        # Disabled first: once the removal is staged, a list that still names
        # the provider after the restart would bring it back, and a failure
        # here leaves nothing changed.
        kind_hooks = get_kind(kind_of(item))
        live_removal = kind_hooks.detach_policy == DETACH_LIVE
        translator_removal = kind_of(item) == TRANSLATOR
        # The hooks read the row keyed by the id the caller passed, so a row
        # that is not an object still answers for its own id.
        row = dict(item) if isinstance(item, dict) else {}
        row["provider_id"] = provider_id
        was_enabled = kind_hooks.is_enabled(row)
        if not kind_hooks.on_removed(provider_id):
            raise ProviderHubSettingsError(ENABLED_PROVIDERS_NOT_SAVED)

        def remove_or_stage(state: dict[str, Any]) -> str:
            installations = state.setdefault("installations", {})
            item = installations.get(provider_id)
            if not isinstance(item, dict):
                return "missing"
            # Checked against the document this write commits to, so a dependent installed since the
            # early check above still blocks the removal.
            names = [
                name
                for name in closure.dependents(state, provider_id)
                if name not in ignoring_dependents
            ]
            if names:
                raise ProviderHubInstallError(
                    closure.dependents_text(provider_id, names, "removed")
                )
            kept = (state.get("kept_data") or {}).get(provider_id)
            if not rollback:
                _record_kept_data(state, provider_id, item, kind_hooks, keep_data)
            if (
                rollback
                and isinstance(kept, dict)
                and not kept.get("config")
                and item.get("config")
            ):
                # An install that took the kept settings over put them on this row and cleared the record's copy.
                # The row is going, so they go back to the record, as they were.
                kept["config"] = copy.deepcopy(item["config"])
            pending_install = not item.get("active_version")
            if pending_install and not translator_removal:
                del installations[provider_id]
                return "removed_pending"
            if not pending_install and item.get("staged_version"):
                _abandon_staged_catalog_list(item)
                _restore_active_source(state, provider_id, item)
            item["state"] = "removed"
            # A kind that stops a release while Bazarr+ runs needs no restart to finish this: the release is
            # detached right after, and the row goes once its calls are done. The row stays marked removed until
            # then, so a process that ends first finishes the removal at its next start.
            item["pending_restart"] = not live_removal
            if live_removal and not pending_install:
                item["data_worker_cleanup_pending"] = True
            if translator_removal:
                item["translator_cleanup_pending"] = True
                if rollback:
                    item["translator_removal_rollback"] = True
                else:
                    item.pop("translator_removal_rollback", None)
                    state.setdefault(TRANSLATOR_MIGRATION_SUPPRESSED, {})[
                        provider_id
                    ] = True
            item["staged_version"] = None
            item["staged_path"] = None
            item["staged_python_path"] = None
            item["staged_manifest"] = None
            item.pop(releases.STAGED_ROLLBACK, None)
            item.pop("staged_supplied_by", None)
            _clear_staged_data(item)
            item["last_error"] = None
            item["delete_release_data"] = not keep_data
            if not keep_data:
                # Its settings go with the choice to delete, now and not at the restart, so installing it again
                # before then does not find them.
                item["config"] = {}
            return "removed_pending" if pending_install else "staged"

        try:
            result = mutate_state(remove_or_stage)
        except Exception:
            # Nothing was staged, so the provider is still installed and has to
            # stay enabled as it was rather than silently switched off.
            if was_enabled:
                kind_hooks.set_enabled(row, True)
            raise
        if result == "missing":
            job.update(message=f"Plugin '{target_name}' not found")
            return False
        from . import runtime_status

        runtime_status.clear(provider_id)
        try:
            if translator_removal:
                _finish_translator_removal(provider_id)
            else:
                kind_hooks.after_removed(provider_id, keep_data=keep_data)
        except Exception:
            logging.getLogger(__name__).exception(
                "Cleanup after the removal of %s failed", provider_id
            )
            if translator_removal:
                _defer_removal(provider_id)
                job.update(
                    message=f"Staged removal of '{target_name}' (restart Bazarr+ to finalize)"
                )
                return True
        if result == "removed_pending":
            if translator_removal:
                _drop_removed_row(provider_id)
            else:
                _settle_release_data(provider_id, item, keep_data)
            job.update(message=f"Removed pending install of '{target_name}'")
            return True
        if live_removal and _detach_removed(provider_id, kind_of(item)):
            job.update(message=f"Removed plugin '{target_name}'")
            return True
        job.update(
            message=f"Staged removal of '{target_name}' (restart Bazarr+ to finalize)"
        )
        return True


def _detach_removed(provider_id: str, kind_name: str) -> bool:
    """A removal is saved and the release is still running: take its consumers away now, and delete the row once
    the calls it holds are done. False when that could not be done, and then the row asks for the restart that
    finishes the removal, as it did before releases could be stopped live."""
    try:
        workers = detach.snapshot_workers(provider_id)
        drains = detach.detach(
            provider_id, kind_name, withdraw=True, grace=detach.REMOVE_GRACE_SECONDS
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Provider Hub: could not stop %s live; its removal finishes at the next restart",
            provider_id,
        )

        _defer_removal(provider_id)
        return False

    def finish() -> None:
        from .worker import _client_gone

        # Only finish the same removal. A reinstall can take over the slot
        # before the preceding release finishes draining.
        with datadir.release_lock:
            row = (load_state().get("installations") or {}).get(provider_id)
            if not isinstance(row, dict) or row.get("state") != "removed":
                return
            clients = list(
                {
                    id(client): client
                    for client in (*workers, *detach.snapshot_workers(provider_id))
                }.values()
            )
            detach.stop_stragglers(clients, cut=True)
            try:
                if _has_removable_data(provider_id, row) and not all(
                    _client_gone(client, 0) for client in clients
                ):
                    _defer_removal(provider_id)
                    return
                removed = _drop_removed_row(provider_id)
            except (OSError, datadir.DataFolderError):
                logging.getLogger(__name__).warning(
                    "Could not finish the removal of %s", provider_id, exc_info=True
                )
                _defer_removal(provider_id)
                return
            if removed:
                try:
                    get_kind(kind_name).removal_finished(provider_id)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "Provider Hub: the step after removing %s failed",
                        provider_id,
                        exc_info=True,
                    )

    detach.when_drained(drains, finish, name=provider_id)
    return True


def _defer_removal(provider_id: str) -> None:
    def mark(state: dict[str, Any]) -> None:
        row = (state.get("installations") or {}).get(provider_id)
        if isinstance(row, dict) and row.get("state") == "removed":
            row["pending_restart"] = True
            row["data_worker_cleanup_pending"] = True
            row["last_error"] = "Restart Bazarr+ to finish removing the plugin's data."

    mutate_state(mark)


def _has_removable_data(provider_id: str, installation) -> bool:
    root = provider_hub_dir()
    if (
        installation.get("active_data_key")
        or datadir.plugin_root(root, provider_id).exists()
    ):
        return True
    kind = kind_of(installation)
    if kind not in {SUBTITLE_PROVIDER, TRANSLATOR}:
        return False
    legacy = datadir.legacy_data_path(root, provider_id)
    return legacy.parent.exists() if kind == TRANSLATOR else legacy.exists()


def _previous_workers_stopped(*, deadline: float | None = None) -> bool:
    """Use the same prior-process evidence for activation, uninstall and snapshots."""
    from .sandbox.sweep import previous_workers_stopped

    return previous_workers_stopped(provider_hub_dir().parent, deadline=deadline)


def _settle_release_data(provider_id: str, installation, keep_data: bool) -> None:
    root = provider_hub_dir()
    folder = datadir.plugin_root(root, provider_id)
    kind = kind_of(installation)
    legacy = (
        datadir.legacy_data_path(root, provider_id)
        if kind in {SUBTITLE_PROVIDER, TRANSLATOR}
        else None
    )
    if not keep_data:
        datadir.remove(folder)
        if legacy is not None:
            datadir.remove(legacy)
            if kind == TRANSLATOR:
                datadir.remove(legacy.parent / "tmp")
        return
    # Legacy workers find their HOME at the same path on reinstall, including
    # packages that predate the data_dir permission.
    active = (
        _active_data_path(provider_id, installation)
        if installation.get("active_data_key")
        else None
    )
    kept = folder / "kept"
    if installation.get("active_version") and active is not None:
        if active.is_dir() and not active.is_symlink() and not active.is_junction():
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            datadir.remove(kept)
            active.rename(kept)
        # On retry a missing active path can mean the rename already ran.
        # The older HOME may still need cleaning, but must not displace kept.
        if (
            kept.is_dir()
            and not kept.is_symlink()
            and not kept.is_junction()
            and legacy is not None
        ):
            datadir.remove(legacy)
    elif installation.get("active_version") and legacy is not None and legacy.is_dir():
        datadir.remove(kept)
    if folder.is_dir():
        for child in folder.iterdir():
            if child != kept and not child.name.startswith(".copy-"):
                datadir.remove(child)


@datadir.serialized
def _finish_translator_removal(provider_id: str) -> None:
    """Finish the kind cleanup recorded with the removal, before dropping or replacing its row."""
    row = (load_state().get("installations") or {}).get(provider_id)
    if not _translator_removal_pending(row):
        return
    if not _translator_cleanup_enabled():
        raise ProviderHubSettingsError(
            f"Translator cleanup is disabled for {provider_id}"
        )
    # On development the old writer could commit the removed row before recording any data choice.
    # Only an explicit delete indicator authorizes deleting translator data during recovery.
    if (
        get_kind(TRANSLATOR).after_removed(
            provider_id, keep_data=row.get("delete_release_data") is not True
        )
        is False
    ):
        raise ProviderHubSettingsError(f"Could not finish the removal of {provider_id}")

    def settled(state: dict[str, Any]) -> None:
        current = (state.get("installations") or {}).get(provider_id)
        if isinstance(current, dict) and current.get("state") == "removed":
            current["translator_cleanup_pending"] = False

    mutate_state(settled)


@datadir.serialized
def _drop_removed_row(
    provider_id: str, *, previous_stopped: bool | None = None
) -> bool:
    """Delete the row of a removed plugin, and with it its releases. A row that is not marked removed any more (it
    was installed again meanwhile) stays."""
    _require_release_available(provider_id)
    row = (load_state().get("installations") or {}).get(provider_id)
    if not isinstance(row, dict) or row.get("state") != "removed":
        return False
    translator_removal = _translator_removed(row)

    def drop(state: dict[str, Any]) -> bool:
        row = (state.get("installations") or {}).get(provider_id)
        if isinstance(row, dict) and row.get("state") == "removed":
            if _translator_removed(row):
                if not row.get("translator_removal_rollback"):
                    # Older writers recorded removal only in the installation row.
                    state.setdefault(TRANSLATOR_MIGRATION_SUPPRESSED, {})[
                        provider_id
                    ] = True
                kept = state.setdefault("kept_data", {})
                if row.get("delete_release_data") is True:
                    kept.pop(provider_id, None)
                elif _translator_kept_owner_unknown(row) and not row.get(
                    "translator_removal_rollback"
                ):
                    # An older writer could save the selected source without a binding.
                    kept[provider_id] = {"kind": TRANSLATOR}
                elif not isinstance(kept.get(provider_id), dict):
                    if (
                        _release_slots(state, provider_id).get(releases.ACTIVE)
                        is not None
                    ):
                        _record_kept_data(
                            state, provider_id, row, get_kind(TRANSLATOR), True
                        )
                    # Retained data with no recorded owner must go through claim_kept_data too.
                    if not isinstance(kept.get(provider_id), dict):
                        kept[provider_id] = {"kind": TRANSLATOR}
            del state["installations"][provider_id]
            return True
        return False

    workers_idle = contextlib.nullcontext(True)
    if translator_removal:
        from subtitles.tools.translate.runtime.worker_binding import (
            removal_workers_idle,
        )

        # A live reinstall can reach here before the detach callback. Fence admissions for this ID
        # and check the existing pool without stopping its workers or waiting out the detach grace.
        workers_idle = datadir.quiesced(provider_id, removal_workers_idle, 1.0)
    with workers_idle as idle:
        if not idle:
            _defer_removal(provider_id)
            return False
        if (
            translator_removal or row.get("data_worker_cleanup_pending")
        ) and _has_removable_data(provider_id, row):
            if previous_stopped is None:
                previous_stopped = _previous_workers_stopped()
            if not previous_stopped:
                _defer_removal(provider_id)
                return False
        if _translator_removal_pending(row):
            _finish_translator_removal(provider_id)
        delete_data = row.get("delete_release_data", False)
        if translator_removal:
            delete_data = delete_data is True
        _settle_release_data(provider_id, row, not delete_data)
        return bool(mutate_state(drop))


def _translator_kept_owner_unknown(row) -> bool:
    return (
        kind_of(row) == TRANSLATOR
        and row.get("origin") != "local"
        and (
            row.get("source_bound", True) is not True
            or (row.get("source_id") is None and not row.get("staged_version"))
        )
    )


def _record_kept_data(
    state, provider_id: str, row, kind_hooks, keep_data: bool
) -> None:
    """Remember whose data was kept, so only the same plugin from the same source finds it again.

    The kept data belongs to a plugin id, a source and a kind. A later install of the same id from another source,
    or as another kind, is a different package, and ``claim_kept_data`` discards what was kept instead of handing
    it over. The plugin's saved settings travel in the record, because the installation row that holds them goes at
    the next restart. A removal that deletes the data takes the record with it.
    """
    if keep_data and (kind_hooks.keeps_data or datadir.declared(row.get("manifest"))):
        if _translator_kept_owner_unknown(row):
            state.setdefault("kept_data", {})[provider_id] = {"kind": TRANSLATOR}
            return
        active = _release_slots(state, provider_id).get(releases.ACTIVE)
        config = row.get("config")
        registration = None
        if active is not None:
            source_id = (
                active.source_id if _active_release_owned(state, row, active) else None
            )
            origin = active.origin
            registration = (
                active.catalog_registration if source_id is not None else None
            )
        elif (
            not isinstance(state, releases.StateDocument)
            and row.get("active_version")
            and not row.get("active_data_key")
            and not datadir.declared(row.get("manifest"))
        ):
            # File-backed tooling can still keep settings when there is no release data folder.
            source_id, origin = row.get("source_id"), row.get("origin")
            registration = releases.catalog_registration(state, source_id)
        else:
            kept = (state.get("kept_data") or {}).get(provider_id)
            if (
                config
                and _owned_kept_data(
                    state, kept, row.get("source_id"), kind_of(row), row.get("origin")
                )
                and not kept.get("config")
            ):
                kept["config"] = copy.deepcopy(config)
            return
        state.setdefault("kept_data", {})[provider_id] = {
            "source_id": source_id,
            "origin": origin,
            "kind": kind_of(row),
            **({"catalog_registration": registration} if registration else {}),
            "config": copy.deepcopy(config)
            if isinstance(config, dict) and config
            else None,
        }
    else:
        (state.get("kept_data") or {}).pop(provider_id, None)


def claim_kept_data(
    provider_id: str, source_id: str | None, kind: str, origin: str | None = None
) -> bool:
    """A first install, or a reinstall of a plugin removed in this run, has staged its row. Data kept by an earlier
    removal is handed over only when it is the same plugin from the same source and of the same kind, with its
    saved settings put back; otherwise it is discarded, so a different package under the same id never inherits
    settings and keys it was not given. Returns True when data was handed over.

    The record stays until a removal rewrites it, and only the copy of the settings is dropped once they are put
    back. An install that fails after this therefore leaves the data owned by the source it was kept for.
    """
    state = load_state()
    entry = (state.get("kept_data") or {}).get(provider_id)
    if not isinstance(entry, dict):
        return False
    # An upload takes back what an upload kept, and nothing a catalog source kept. A row that says nothing of its
    # origin is judged by its source alone.
    if _owned_kept_data(state, entry, source_id, kind, origin):
        config = entry.get("config")

        def hand_over(state: dict[str, Any]) -> None:
            row = (state.get("installations") or {}).get(provider_id)
            if (
                isinstance(config, dict)
                and config
                and isinstance(row, dict)
                and not row.get("config")
            ):
                row["config"] = copy.deepcopy(config)
            kept = (state.get("kept_data") or {}).get(provider_id)
            if isinstance(kept, dict):
                kept["config"] = None

        mutate_state(hand_over)
        get_kind(kind).kept_data_reclaimed(provider_id)
        return True
    try:
        old_kind = entry.get("kind")
        get_kind(str(old_kind)).discard_kept_data(provider_id)
        root = provider_hub_dir()
        datadir.remove(datadir.plugin_root(root, provider_id) / "kept")
        row = (state.get("installations") or {}).get(provider_id) or {}
        if old_kind in {SUBTITLE_PROVIDER, TRANSLATOR} and not row.get(
            "active_version"
        ):
            datadir.remove(datadir.legacy_data_path(root, provider_id))
    except Exception as error:
        # The data stays, with its record, and the install is refused: going on would hand it to a package it
        # was not kept for.
        logging.getLogger(__name__).warning(
            "Could not discard the kept data of %s", provider_id, exc_info=True
        )
        raise ProviderHubInstallError(
            f"{provider_id} was removed earlier with its data kept, and that data belongs to another source. "
            "It could not be cleared, so nothing was installed."
        ) from error

    def forget(state: dict[str, Any]) -> None:
        (state.get("kept_data") or {}).pop(provider_id, None)

    mutate_state(forget)
    return False


def check_updates(*, kind: str | None = None) -> dict[str, Any]:
    job_id: str | None = None
    with record_job("check_updates", target_kind="system") as job:
        job_id = job.data["id"]
        state = load_state()
        for plugin_id, row in (state.get("installations") or {}).items():
            if (
                isinstance(row, dict)
                and row.get("data_activation_waiting")
                and (kind is None or kind_of(row) == kind)
            ):
                activate_release(plugin_id)
        state = load_state()
        available = 0
        provider_summaries: list[str] = []
        needs_consent: list[str] = []
        refusals: list[str] = []
        for provider_id, installation in (state.get("installations") or {}).items():
            if not isinstance(installation, dict):
                continue
            if kind is not None and kind_of(installation) != kind:
                continue
            if installation.get("origin") == "local":
                # Local packages are owned by their uploaded file, not the catalog.
                continue
            active_version = installation.get("active_version")
            if not active_version:
                continue
            catalog_list = _installed_catalog_list(installation)
            update = _latest_catalog_update(
                state,
                provider_id,
                active_version,
                _bound_source_id(installation),
                catalog_list,
                installed_kind=kind_of(installation),
            )
            latest_version = (
                update[0]["manifest"].get("version") if update is not None else None
            )
            refusal = _refused_update_reason(
                state,
                provider_id,
                latest_version or active_version,
                _bound_source_id(installation),
                catalog_list,
                installed_kind=kind_of(installation),
            )
            if refusal:
                refusals.append(f"{installation.get('name') or provider_id}: {refusal}")
            if update is None or not latest_version:
                continue
            available += 1
            delta = _update_delta(state, installation, *update)
            if delta and delta["needs_consent"]:
                needs_consent.append(provider_id)
            display_name = installation.get("name") or provider_id
            provider_summaries.append(
                f"{display_name}: {active_version} -> {latest_version}"
            )
        if available:
            message = (
                f"{available} update(s) available: {', '.join(provider_summaries)}"
            )
        else:
            message = "Catalog metadata checked. No new updates available."
        if refusals:
            message = f"{message} (newer version not offered for {'; '.join(refusals)})"
        job.update(
            message=message,
            details={
                "updates_available": available,
                "providers": provider_summaries,
                "needs_consent": needs_consent,
            },
        )
    persisted = get_job(job_id) if job_id else None
    return persisted or {}


def _bound_source_id(installation: dict[str, Any]) -> str | None:
    """The source an install updates from: the one it is bound to, if any."""
    return installation.get("source_id") if installation.get("source_bound") else None


def _offerable_as_update(entry: dict[str, Any], installed_kind: str) -> bool:
    """Whether a catalog entry may be offered as an update to an installation of ``installed_kind``.

    A candidate of another kind is never an update: a source replacing a subtitle provider with a
    translator under the same id is not one. ``stage_install`` stages every kind with that kind's own
    rules, so an installation is offered updates of its own kind.
    """
    return catalog_kind_of(entry) == installed_kind


def _latest_catalog_update(
    state: dict[str, Any],
    provider_id: str,
    active_version: Any,
    source_id: str | None,
    catalog_list: str | None = None,
    installed_kind: str = SUBTITLE_PROVIDER,
) -> tuple[dict[str, Any], closure.Closure] | None:
    """The newest admissible update entry and the dependency closure that qualified it.

    An install updates only from its bound source and prefers the catalog list it came from.
    Keep the selected closure for consent and staging, since service bindings can change at any time.
    """
    if source_id is None or _install_refusal(
        state, source_id, provider_id, installed_kind
    ):
        return None
    host = current_host()
    resolved_entries: dict[int, closure.Closure] = {}

    def usable(entry: dict[str, Any]) -> bool:
        if not _offerable_as_update(entry, installed_kind):
            return False
        # A revoked release is never offered; the newest one that is not revoked still is.
        if _revocation_refusal(state, provider_id, entry.get("version")):
            return False
        manifest = entry["manifest"]
        try:
            get_kind(catalog_kind_of(entry)).validate_manifest(
                manifest, bool(entry.get("trusted", False))
            )
        except ValueError:
            return False
        if (
            entry.get("origin") == ORIGIN_BUNDLED
            or _host_refusal(entry, host) is not None
        ):
            return False
        resolved = (
            _closure_of(state, entry, host)
            if closure.has_needs(manifest)
            else closure.Closure()
        )
        if not resolved.resolved or closure.broken_by(state, provider_id, manifest):
            return False
        resolved_entries[id(entry)] = resolved
        return True

    entry = select_entry(
        _stored_manifest_entries(state),
        provider_id,
        usable=usable,
        source_id=source_id,
        above_version=active_version,
        catalog_list=catalog_list,
    )
    return (entry, resolved_entries[id(entry)]) if entry is not None else None


def _latest_catalog_manifest(
    state: dict[str, Any],
    provider_id: str,
    active_version: Any,
    source_id: str | None,
    catalog_list: str | None = None,
    installed_kind: str = SUBTITLE_PROVIDER,
) -> dict[str, Any] | None:
    update = _latest_catalog_update(
        state, provider_id, active_version, source_id, catalog_list, installed_kind
    )
    return update[0]["manifest"] if update is not None else None


def offered_update_version(provider_id: str) -> str | None:
    """The newer version the hub offers for an installed plugin, or None. Reads the stored catalog, changes nothing.

    It is the same answer an update check gives, so a page that shows an "update available" chip never
    names a version the Updates tab would not offer.
    """
    state = load_state()
    installation = (state.get("installations") or {}).get(provider_id)
    if not isinstance(installation, dict) or installation.get("origin") == "local":
        return None
    active_version = installation.get("active_version")
    if not active_version or installation.get("state") == "removed":
        return None
    latest = _latest_catalog_manifest(
        state,
        provider_id,
        active_version,
        _bound_source_id(installation),
        _installed_catalog_list(installation),
        installed_kind=kind_of(installation),
    )
    version = latest.get("version") if isinstance(latest, dict) else None
    return str(version) if version else None


def installable_catalog_plugins(kind: str) -> list[dict[str, Any]]:
    """The newest installable entry of each catalog plugin of ``kind`` that is not installed or staged.

    It asks what the install path asks, with the same functions: the entry's source may supply its kind (a kind
    other than the subtitle provider only from the trusted official source, whose signed feed must be current),
    this host can run it, its kind accepts its manifest and its dependencies resolve. An entry any of those
    refuses is left out, so the page never starts an install the Hub
    would refuse. A trusted source is preferred when two list the same version. Consent is not a refusal: the
    install asks for it. Each item is the stored entry: ``source``, ``provider_id``, ``name``, ``version``,
    ``trusted`` and ``manifest``.
    """
    state = load_state()
    # A row that only records a failed install is not an installation, so the engine can be offered again.
    installed = {
        str(plugin_id)
        for plugin_id, row in (state.get("installations") or {}).items()
        if isinstance(row, dict)
        and (row.get("active_version") or row.get("staged_version"))
    }
    host = current_host()
    entries = sorted(
        (
            entry
            for entry in _stored_manifest_entries(state)
            if catalog_kind_of(entry) == kind
        ),
        key=lambda entry: not bool(entry.get("trusted", False)),
    )
    entry_usable = _entry_usable(state, host)

    def usable(entry: dict[str, Any]) -> bool:
        return entry_usable(entry) and _closure_refusal(state, entry, host) is None

    found = []
    for provider_id in sorted(
        {str(entry.get("provider_id") or "") for entry in entries} - installed - {""}
    ):
        entry = select_entry(entries, provider_id, usable=usable)
        if entry is not None:
            found.append(entry)
    return found


def _refused_update_reason(
    state: dict[str, Any],
    provider_id: str,
    active_version: Any,
    source_id: str | None,
    catalog_list: str | None = None,
    installed_kind: str = SUBTITLE_PROVIDER,
) -> str | None:
    """The host refusal of the newest refused version ``source_id`` lists for ``provider_id``
    above ``active_version``, or None when no refused version is above it. Callers pass the
    offered version, or the installed version (the staged version when nothing is active) when none is offered."""
    if source_id is None or _install_refusal(
        state, source_id, provider_id, installed_kind
    ):
        return None
    host = current_host()

    def refused(entry: dict[str, Any]) -> bool:
        return (
            entry.get("origin") != ORIGIN_BUNDLED
            and _offerable_as_update(entry, installed_kind)
            and (
                _revocation_refusal(state, provider_id, entry.get("version"))
                is not None
                or _host_refusal(entry, host) is not None
                or _closure_refusal(state, entry, host) is not None
                or bool(closure.broken_by(state, provider_id, entry["manifest"]))
            )
        )

    entry = select_entry(
        _stored_manifest_entries(state),
        provider_id,
        usable=refused,
        source_id=source_id,
        above_version=active_version,
        catalog_list=catalog_list,
    )
    if not entry:
        return None
    broken = closure.broken_by(state, provider_id, entry["manifest"])
    return (
        _revocation_refusal(
            state,
            provider_id,
            entry.get("version"),
            entry.get("name"),
            "offered as an update",
        )
        or _host_refusal(entry, host)
        or _closure_refusal(state, entry, host)
        or (
            closure.breaks_text(provider_id, entry["manifest"].get("version"), broken)
            if broken
            else None
        )
    )


def _update_delta(
    state: dict[str, Any],
    provider: dict[str, Any],
    entry: dict[str, Any],
    resolved: closure.Closure,
    *,
    marks: bool = False,
) -> dict[str, Any] | None:
    """What updating ``provider`` to the selected entry with this closure adds.

    ``marks`` asks the sandbox probe which permissions this host enforces, which only a summary shown to
    a person needs; the digest and the decision do not.
    """
    return consent.update_delta(
        state,
        provider.get("manifest"),
        entry,
        resolved,
        consent.sandbox_status() if marks else None,
    )


def update_consent(provider_id: str) -> dict[str, Any] | None:
    """The consent delta of the update ``apply_update`` would stage, or None for an unavailable update."""
    provider = get_provider(provider_id, redact=False)
    if not provider or provider.get("origin") == "local":
        return None
    state = load_state()
    source_id = _bound_source_id(provider)
    update = _latest_catalog_update(
        state,
        provider_id,
        provider.get("active_version") or provider.get("staged_version"),
        source_id,
        _installed_catalog_list(provider),
        installed_kind=kind_of(provider),
    )
    return (
        _update_delta(state, provider, *update, marks=True)
        if update is not None
        else None
    )


def _update_catalog_binding(state, row) -> str:
    source_id = _bound_source_id(row)
    return _rollback_hash((source_id, releases.catalog_registration(state, source_id)))


def update_catalog_binding(provider_id: str) -> str:
    """Pin a queued update to the installation's catalog registration."""
    state = load_state()
    row = (state.get("installations") or {}).get(provider_id)
    return _update_catalog_binding(state, row if isinstance(row, dict) else {})


def apply_update(
    provider_id: str,
    checkpoint=None,
    consent_digest: str | None = None,
    *,
    expected_catalog_binding: str | None = None,
) -> dict[str, Any] | None:
    state = load_state()
    row = (state.get("installations") or {}).get(provider_id)
    if not isinstance(row, dict) or not row:
        return None
    catalog_binding = _update_catalog_binding(state, row)
    if (
        expected_catalog_binding is not None
        and catalog_binding != expected_catalog_binding
    ):
        raise CatalogRegistrationChanged(
            "the catalog registration changed while the update was waiting"
        )
    provider = _with_origin(row, state)
    if provider.get("origin") == "local":
        # A local package is never replaced by a catalog update; ignore the request.
        return _redact_installation(provider)
    source_id = _bound_source_id(provider)
    catalog_list = _installed_catalog_list(provider)
    update = _latest_catalog_update(
        state,
        provider_id,
        provider.get("active_version") or provider.get("staged_version"),
        source_id,
        catalog_list,
        installed_kind=kind_of(provider),
    )
    if update is None:
        message = (
            _refused_update_reason(
                state,
                provider_id,
                provider.get("active_version") or provider.get("staged_version"),
                source_id,
                catalog_list,
                installed_kind=kind_of(provider),
            )
            or (
                _supply_refusal(state, source_id)
                if is_official_catalog_source(source_id)
                else None
            )
            or (provider.get("trust_note") if source_id is None else None)
            or "No update manifest is available"
        )
        return _record_failed_update(provider_id, provider, message, catalog_binding)
    entry, resolved = update
    registration = releases.catalog_registration(state, source_id)
    registration_kwargs = (
        {"expected_registration": registration} if registration is not None else {}
    )
    # An update that adds a destination, a permission, a binary or a plugin asks again first.
    delta = _update_delta(state, provider, entry, resolved)
    if delta and delta["needs_consent"] and consent_digest != delta["digest"]:
        return _record_failed_update(
            provider_id, provider, consent.delta_text(delta), catalog_binding
        )
    members: list[str] = []
    if len(resolved.members) > 1:
        # A plugin the new release needs is staged first, as an install does.
        try:
            members = _stage_closure_members(
                resolved, source_id, checkpoint, **registration_kwargs
            )
        except CatalogRegistrationChanged:
            raise
        except ProviderHubInstallError as error:
            return _record_failed_update(
                provider_id, provider, refusal_text(error), catalog_binding
            )
    try:
        staged_row = stage_install(
            entry["manifest"],
            checkpoint=checkpoint,
            source_id=source_id,
            activate_live=not members,
            **registration_kwargs,
        )
        if members:
            return _activate_closure_live(members, provider_id)
        return staged_row
    except ProviderHubSettingsError:
        raise
    except CatalogRegistrationChanged:
        _discard_staged_members(members, provider_id)
        raise
    except ProviderHubInstallError:
        _discard_staged_members(members, provider_id)
        return get_provider(provider_id)
    except ManifestValidationError as error:
        # The install path refused the manifest before it started a job, so the refusal is
        # recorded here as a failed update, the way a missing manifest is.
        _discard_staged_members(members, provider_id)
        return _record_failed_update(
            provider_id, provider, refusal_text(error), catalog_binding
        )
    except Exception:
        _discard_staged_members(members, provider_id)
        raise


def _record_failed_update(
    provider_id: str, provider: dict[str, Any], message: str, catalog_binding: str
) -> dict[str, Any] | None:
    """Record an update that could not be staged: the reason on the installation and a failed job."""
    with record_job(
        "stage_update",
        target_kind="provider",
        target_id=provider_id,
        target_name=provider.get("name") or provider_id,
        from_version=provider.get("active_version") or provider.get("staged_version"),
    ) as job:

        def record_failure(state: dict[str, Any]) -> dict[str, Any] | None:
            current = (state.get("installations") or {}).get(provider_id)
            if not isinstance(current, dict) or current.get("state") == "removed":
                return None
            if (
                current.get("origin") == "local"
                or _update_catalog_binding(state, current) != catalog_binding
            ):
                raise CatalogRegistrationChanged(
                    "the catalog registration changed while the update was being prepared"
                )
            current["last_error"] = message
            return _with_origin(current, state)

        current = mutate_state(record_failure)
        job.data["state"] = "failed"
        job.update(
            error=message,
            message=message,
        )
    return _redact_installation(current) if current is not None else None


def _parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def close_stale_jobs(now: datetime | None = None) -> int:
    """Mark as failed every job row that is still open although nothing can finish it.

    A row is left ``pending`` or ``running`` when the process that wrote it stopped, and nothing closes it: the
    page would show the plugin as busy for good. A row written by another run of Bazarr+ (or by a build that
    did not say which) is dead, and a row of this run that has not reported within ``JOB_TIME_LIMIT_SECONDS``
    is given up on. Returns how many were closed.
    """
    now = now or datetime.now(timezone.utc)
    limit = JOB_TIME_LIMIT_SECONDS

    def stale(job: Any) -> str | None:
        if not isinstance(job, dict) or job.get("state") not in ("pending", "running"):
            return None
        if job.get("session") != _PROCESS_SESSION:
            return JOB_STOPPED_MESSAGE
        reported = _parse_time(job.get("updated_at") or job.get("created_at"))
        if reported is not None:
            if reported.tzinfo is None:
                reported = reported.replace(tzinfo=timezone.utc)
            if (now - reported).total_seconds() > limit:
                return JOB_TIMED_OUT_MESSAGE
        return None

    if not any(stale(job) for job in load_state().get("jobs") or []):
        return 0
    closed: list[int] = []

    def close(state: dict[str, Any]) -> None:
        closed.clear()
        for job in state.get("jobs") or []:
            reason = stale(job)
            if reason:
                stamp = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
                job.update(
                    state="failed", error=reason, completed_at=stamp, updated_at=stamp
                )
                closed.append(1)

    mutate_state(close)
    return len(closed)


def list_jobs() -> list[dict[str, Any]]:
    try:
        close_stale_jobs()
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not close the job rows that were left open", exc_info=True
        )
    return list(load_state().get("jobs") or [])


def get_job(job_id: str) -> dict[str, Any] | None:
    for job in list_jobs():
        if job.get("id") == job_id:
            return job
    return None
