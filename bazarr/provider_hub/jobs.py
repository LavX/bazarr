# coding=utf-8
"""Provider Hub lifecycle actions as queued jobs.

Install, update, uninstall and catalog refresh used to run inside the HTTP
request: a bundle download, a hash check, a venv build and a worker smoke test,
all while the button spun, and none of it visible in the jobs list. Each action
is now a job on the application's queue. The Hub keeps writing its own activity
log exactly as before, because the service functions below still record it;
the queue is what reports progress and failure. A failure raises with the
provider's name and the reason, which is what marks the job failed.
"""

import inspect
import threading
import time
from typing import Any

from app.job_errors import reason_of
from app.jobs_queue import JobCancelled, JobFailed, jobs_queue

from . import service
from .kinds import SUBTITLE_PROVIDER, UnknownKindError, catalog_kind_of, get_kind

JOB_MODULE = "provider_hub.jobs"
_INSTALL_STEPS = 6
_REPAIR_STEPS = 3
_PREPARE_POLL_INTERVAL = 0.5
_PROGRESS_MAX_BY_FUNC = {
    "install_provider": _INSTALL_STEPS,
    "install_local_provider": _INSTALL_STEPS,
    "update_provider": _INSTALL_STEPS,
    "repair_provider": _REPAIR_STEPS,
    "prepare_service_job": 100,
    "run_plugin_action_job": 100,
}

# Short-lived in-memory handoff for unsaved draft secrets on queued plugin actions,
# keyed by job_id so job_kwargs stay deterministic for deduplication and never carry secrets.
_EPHEMERAL_SECRETS: dict[int, tuple[float, dict[str, str]]] = {}
_EPHEMERAL_SECRETS_LOCK = threading.Lock()
_EPHEMERAL_SECRET_TTL = 3600.0

# The spooled package of every local install queued since startup. A job
# removed before it runs never removes its package, so each new local install
# discards the ones whose job has left the queue.
_queued_packages = set()
_queued_packages_lock = threading.Lock()


def _checkpoint(job_id: int | None):
    """Report a step on the job, and stop there when Stop was pressed.

    The queue only honours Stop when a job reports progress, and these jobs never
    did, so a stopped install carried on through the download, the dependency
    build and the smoke test. The service calls this between its steps, where
    stopping leaves nothing half installed.
    """
    step_count = [0]

    def checkpoint(message):
        if job_id is None:
            return
        try:
            progress = jobs_queue.get_job_progress(job_id)
            max_steps = (
                int(progress.get("progress_max") or 0)
                if isinstance(progress, dict)
                else 0
            )
            if max_steps > 0:
                step_count[0] = min(step_count[0] + 1, max_steps)
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_value=step_count[0],
                    progress_max=max_steps,
                    progress_message=message,
                )
            else:
                jobs_queue.update_job_progress(job_id=job_id, progress_message=message)
        except JobCancelled as error:
            raise service.ProviderHubStopped(str(error)) from error

    return checkpoint


def _active_job_ids() -> set[int]:
    try:
        with jobs_queue._queue_lock:
            return {
                job.job_id
                for job in (
                    *jobs_queue.jobs_pending_queue,
                    *jobs_queue.jobs_running_queue,
                )
            }
    except Exception:
        return set()


def _purge_stale_action_secrets_locked(now: float, active: set[int]) -> None:
    """Drop expired entries and entries whose job is no longer pending or running.

    Caller must hold ``_EPHEMERAL_SECRETS_LOCK``.
    """
    stale = [
        key
        for key, (ts, _val) in _EPHEMERAL_SECRETS.items()
        if (now - ts > _EPHEMERAL_SECRET_TTL) or (active and key not in active)
    ]
    for key in stale:
        _EPHEMERAL_SECRETS.pop(key, None)


def _clean_action_secrets(secrets) -> dict[str, str] | None:
    if not isinstance(secrets, dict):
        return None
    cleaned = {
        str(key): value.strip()
        for key, value in secrets.items()
        if isinstance(value, str) and value.strip()
    }
    return cleaned or None


def _discard_action_secrets(job_id):
    if not isinstance(job_id, int):
        return
    with _EPHEMERAL_SECRETS_LOCK:
        _EPHEMERAL_SECRETS.pop(job_id, None)


def _take_action_secrets(job_id):
    now = time.monotonic()
    with _EPHEMERAL_SECRETS_LOCK:
        entry = (
            _EPHEMERAL_SECRETS.pop(job_id, None) if isinstance(job_id, int) else None
        )
        # Keep lock order consistent: _EPHEMERAL_SECRETS_LOCK -> jobs_queue._queue_lock.
        _purge_stale_action_secrets_locked(now, _active_job_ids())
    if entry is None:
        return None
    ts, secrets = entry
    if now - ts > _EPHEMERAL_SECRET_TTL:
        return None
    return secrets


def _enqueue(label, func, kwargs):
    # An identical job that is already pending or running is what the caller
    # follows instead. The queue names it in the same step that matches it, so
    # it is not lost when that job finishes a moment later.
    progress_max = _PROGRESS_MAX_BY_FUNC.get(func, 0)
    return jobs_queue.feed_jobs_pending_queue(
        job_name=label,
        module=JOB_MODULE,
        func=func,
        kwargs=kwargs,
        is_progress=progress_max > 0,
        progress_max=progress_max,
        return_existing=True,
    )


def _noun(source_id, provider_id, version, entry_key=None):
    """What the job list calls the plugin: "provider" for a subtitle provider, else "plugin"."""
    entry = service._held_catalog_entry(
        service.load_state(), source_id, provider_id, version, entry_key
    )
    kind = catalog_kind_of(entry) if entry else SUBTITLE_PROVIDER
    try:
        return get_kind(kind).noun
    except UnknownKindError:
        return "plugin"


def queue_install(
    source_id,
    provider_id,
    version,
    name=None,
    entry_key=None,
    consent=None,
    catalog_registration=None,
):
    """Queue the install of the entry ``source_id`` lists for ``provider_id``.

    The job carries the reference, not a manifest: it installs what the source
    holds when it runs, bound to that source. ``entry_key`` pins the stored entry
    that was resolved, for a source that lists one id and version twice. ``consent`` is the digest of
    the summary the person agreed to; the job refuses to install a set that no longer matches it.
    """
    kwargs = {
        "source_id": source_id,
        "provider_id": provider_id,
        "version": version,
        "name": name,
    }
    if entry_key is not None:
        kwargs["entry_key"] = entry_key
    if consent is not None:
        kwargs["consent"] = consent
    if catalog_registration is not None:
        kwargs["catalog_registration"] = catalog_registration
    return _enqueue(
        f"Installing {_noun(source_id, provider_id, version, entry_key)} {name or provider_id}",
        "install_provider",
        kwargs,
    )


def _discard_abandoned_packages():
    """Remove the packages of local installs that left the queue without running.

    Only packages a job was queued for are considered: any other file in the
    spool belongs to an upload that is still arriving.
    """
    with _queued_packages_lock:
        with jobs_queue._queue_lock:
            waiting = {
                job.kwargs.get("package_path")
                for job in (
                    *jobs_queue.jobs_pending_queue,
                    *jobs_queue.jobs_running_queue,
                )
                if job.module == JOB_MODULE and job.func == "install_local_provider"
            }
        for package_path in _queued_packages - waiting:
            service.discard_local_package(package_path)
        _queued_packages.intersection_update(waiting)


def queue_install_local(package_path, filename=None):
    """Queue the install of a subtitle provider package the upload route spooled to disk."""
    _discard_abandoned_packages()
    label = (
        f"Installing provider package {filename}"
        if filename
        else "Installing provider package"
    )
    job_id = _enqueue(
        label,
        "install_local_provider",
        {"package_path": str(package_path), "filename": filename},
    )
    with _queued_packages_lock:
        _queued_packages.add(str(package_path))
    return job_id


def queue_install_local_plugin(
    package_path, filename=None, *, consent=None, replace=False
):
    """Queue the install of a plugin package the upload route spooled to disk."""
    _discard_abandoned_packages()
    label = (
        f"Installing plugin package {filename}"
        if filename
        else "Installing plugin package"
    )
    kwargs = {
        "package_path": str(package_path),
        "filename": filename,
        "allow_non_provider": True,
        "noun": "plugin",
    }
    if consent is not None:
        kwargs["consent"] = consent
    if replace:
        kwargs["replace"] = True
    job_id = _enqueue(
        label,
        "install_local_provider",
        kwargs,
    )
    with _queued_packages_lock:
        _queued_packages.add(str(package_path))
    return job_id


def queue_uninstall(provider_id, name=None, keep_data=True):
    kwargs = {"provider_id": provider_id, "name": name}
    # A removal keeps what the plugin stored unless it is asked to delete it. Only the other answer is carried.
    if not keep_data:
        kwargs["keep_data"] = False
    return _enqueue(
        f"Uninstalling provider {name or provider_id}", "uninstall_provider", kwargs
    )


def queue_update(provider_id, name=None, consent=None):
    kwargs = {
        "provider_id": provider_id,
        "name": name,
        "catalog_binding": service.update_catalog_binding(provider_id),
    }
    if consent is not None:
        kwargs["consent"] = consent
    return _enqueue(
        f"Updating provider {name or provider_id}",
        "update_provider",
        kwargs,
    )


def queue_repair(provider_id, name=None):
    return _enqueue(
        f"Repairing provider {name or provider_id}",
        "repair_provider",
        {"provider_id": provider_id, "name": name},
    )


def queue_catalog_refresh(force=False):
    kwargs = {"force": True} if force else {}
    return _enqueue("Refreshing provider catalog", "refresh_catalog", kwargs)


def _cancel_service_prepare(service_id):
    from . import managed_services

    try:
        managed_services.invalidate_managed_service_prepare(service_id, cancel=True)
    except Exception:
        pass


def queue_prepare_service(service_id, name=None):
    """Queue managed service setup (image pull + startup) as a progress job."""
    label = f"Preparing service {name or service_id}"
    job_id = _enqueue(
        label,
        "prepare_service_job",
        {"service_id": service_id, "name": name},
    )
    if isinstance(job_id, int):
        setter = getattr(jobs_queue, "set_pending_remove_callback", None)
        if callable(setter):
            setter(job_id, lambda: _cancel_service_prepare(service_id))
    return job_id


def queue_plugin_action(
    plugin_id,
    action_id,
    payload=None,
    *,
    label=None,
    plugin_name=None,
):
    """Queue a long-running plugin settings action (e.g. model download) as a progress job."""
    safe_payload = dict(payload) if isinstance(payload, dict) else {}
    draft_secrets = safe_payload.pop("secrets", None)
    safe_payload.pop("async", None)
    action_label = label or action_id
    target = safe_payload.get("value")
    suffix = f" ({target})" if isinstance(target, str) and target.strip() else ""
    job_name = f"{plugin_name or plugin_id}: {action_label}{suffix}"
    job_kwargs = {
        "plugin_id": plugin_id,
        "action_id": action_id,
        "payload": safe_payload,
        "label": action_label,
    }
    cleaned_secrets = _clean_action_secrets(draft_secrets)
    if cleaned_secrets:
        # Hold _EPHEMERAL_SECRETS_LOCK across enqueue + stash so an immediately
        # starting worker thread can never call _take_action_secrets(job_id)
        # before the draft secrets are registered for job_id.
        with _EPHEMERAL_SECRETS_LOCK:
            job_id = _enqueue(job_name, "run_plugin_action_job", job_kwargs)
            if isinstance(job_id, int):
                now = time.monotonic()
                _purge_stale_action_secrets_locked(now, _active_job_ids())
                _EPHEMERAL_SECRETS[job_id] = (now, cleaned_secrets)
                setter = getattr(jobs_queue, "set_pending_remove_callback", None)
                if callable(setter):
                    setter(job_id, lambda: _discard_action_secrets(job_id))
        return job_id
    return _enqueue(job_name, "run_plugin_action_job", job_kwargs)


def _finish_progress(job_id, message):
    """Replace the last intermediate step text with a clear completion message."""
    if job_id is None:
        return
    progress = jobs_queue.get_job_progress(job_id)
    has_max = isinstance(progress, dict) and int(progress.get("progress_max") or 0) > 0
    if has_max:
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value="max",
            progress_message=message,
            allow_cancelled=True,
        )
    else:
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_message=message,
            allow_cancelled=True,
        )


def install_provider(
    source_id,
    provider_id,
    version,
    name=None,
    job_id=None,
    entry_key=None,
    consent=None,
    catalog_registration=None,
):
    label = name or provider_id
    try:
        result = service.install_catalog_entry(
            source_id,
            provider_id,
            version,
            checkpoint=_checkpoint(job_id),
            entry_key=entry_key,
            consent_digest=consent,
            **(
                {"expected_registration": catalog_registration}
                if catalog_registration is not None
                else {}
            ),
        )
    except service.ProviderHubStopped as stopped:
        raise JobCancelled(str(stopped)) from stopped
    except Exception as error:
        raise JobFailed(f"Could not install {label}: {reason_of(error)}") from error
    if isinstance(result, dict) and result.get("needs_restart"):
        staged_ver = result.get("staged_version") or version
        _finish_progress(
            job_id,
            f"Staged v{staged_ver}; restart Bazarr+ to apply",
        )
    elif isinstance(result, dict) and result.get("active_version"):
        _finish_progress(
            job_id,
            f"Installed and activated v{result['active_version']}",
        )
    else:
        _finish_progress(job_id, "Installed")
    return result


def install_local_provider(
    package_path,
    filename=None,
    job_id=None,
    *,
    consent=None,
    allow_non_provider=False,
    noun="provider",
    replace=False,
):
    label = filename or "the uploaded package"
    try:
        kwargs: dict[str, Any] = {"checkpoint": _checkpoint(job_id)}
        params = inspect.signature(service.stage_install_local).parameters
        if "allow_non_provider" in params:
            kwargs["allow_non_provider"] = allow_non_provider
        if consent is not None and "consent_digest" in params:
            kwargs["consent_digest"] = consent
        if replace and "replace" in params:
            kwargs["replace"] = True
        installation = service.stage_install_local(package_path, **kwargs)
    except service.ProviderHubStopped as stopped:
        raise JobCancelled(str(stopped)) from stopped
    except Exception as error:
        raise JobFailed(f"Could not install {label}: {reason_of(error)}") from error
    finally:
        service.discard_local_package(package_path)
    name = None
    if isinstance(installation, dict):
        name = installation.get("name") or installation.get("provider_id")
    if name:
        jobs_queue.update_job_name(
            job_id=job_id, new_job_name=f"Installing {noun} {name}"
        )
    if isinstance(installation, dict) and installation.get("needs_restart"):
        staged_ver = installation.get("staged_version")
        suffix = f" v{staged_ver}" if staged_ver else ""
        _finish_progress(
            job_id,
            f"Staged{suffix}; restart Bazarr+ to apply",
        )
    elif isinstance(installation, dict) and installation.get("active_version"):
        _finish_progress(
            job_id,
            f"Installed and activated v{installation['active_version']}",
        )
    else:
        _finish_progress(job_id, "Installed")
    return installation


def uninstall_provider(provider_id, name=None, keep_data=True, job_id=None):
    label = name or provider_id
    # The removal is a single state write, so the only place to stop is before it.
    jobs_queue.update_job_progress(job_id=job_id, progress_message=f"Removing {label}")
    try:
        removed = service.remove_installation(provider_id, keep_data=keep_data)
    except Exception as error:
        raise JobFailed(f"Could not uninstall {label}: {reason_of(error)}") from error
    if not removed:
        raise JobFailed(f"Could not uninstall {label}: it is not installed")
    current = service.get_provider(provider_id)
    if isinstance(current, dict) and current.get("needs_restart"):
        _finish_progress(job_id, "Staged removal; restart Bazarr+ to apply")
    else:
        _finish_progress(job_id, "Removed")


def repair_provider(provider_id, name=None, job_id=None):
    label = name or provider_id
    try:
        result = service.repair_installation_environment(
            provider_id, checkpoint=_checkpoint(job_id)
        )
    except service.ProviderHubStopped as stopped:
        raise JobCancelled(str(stopped)) from stopped
    except Exception as error:
        raise JobFailed(f"Could not repair {label}: {reason_of(error)}") from error
    _finish_progress(job_id, f"Repaired {label}")
    return result


def update_provider(
    provider_id, name=None, job_id=None, consent=None, catalog_binding=None
):
    label = name or provider_id
    provider = service.get_provider(provider_id, redact=False)
    if not provider:
        raise JobFailed(f"Could not update {label}: it is not installed")
    if provider.get("origin") == "local":
        # A local package is never replaced from a catalog; the request has
        # always been accepted and ignored.
        return service.get_provider(provider_id)
    try:
        result = service.apply_update(
            provider_id,
            checkpoint=_checkpoint(job_id),
            consent_digest=consent,
            expected_catalog_binding=catalog_binding,
        )
    except service.ProviderHubStopped as stopped:
        raise JobCancelled(str(stopped)) from stopped
    except Exception as error:
        raise JobFailed(f"Could not update {label}: {reason_of(error)}") from error
    # apply_update reports its failures on the installation rather than by
    # raising: a failed stage or a missing manifest leaves last_error set and
    # nothing staged, while a staged update clears last_error.
    if not result:
        raise JobFailed(f"Could not update {label}: it is not installed")
    if result.get("last_error"):
        raise JobFailed(f"Could not update {label}: {result['last_error']}")
    if result.get("needs_restart") and result.get("staged_version"):
        _finish_progress(
            job_id,
            f"Staged update v{result['staged_version']}; restart Bazarr+ to apply",
        )
    elif result.get("active_version"):
        _finish_progress(
            job_id,
            f"Updated to v{result['active_version']}",
        )
    else:
        _finish_progress(job_id, "Updated")
    return result


def failed_catalog_sources():
    """The catalog sources the last refresh could not fetch, each with its reason.

    A source that could not be fetched is recorded on the source and the
    refresh carries on with the others, so its reason is read back here.
    """
    sources = (service.load_state().get("catalog_sources") or {}).values()
    return [
        f"{source.get('name') or source.get('id') or 'source'} ({source['last_error']})"
        for source in sources
        if isinstance(source, dict) and source.get("last_error")
    ]


def refresh_catalog(job_id=None, force=False):
    try:
        result = service.refresh_catalog(
            checkpoint=_checkpoint(job_id), force=bool(force)
        )
    except service.ProviderHubStopped as stopped:
        raise JobCancelled(str(stopped)) from stopped
    except Exception as error:
        raise JobFailed(
            f"Could not refresh the provider catalog: {reason_of(error)}"
        ) from error
    failed = failed_catalog_sources()
    if failed:
        raise JobFailed(
            f"Could not refresh the provider catalog from {', '.join(failed)}"
        )
    if isinstance(result, dict) and "entries" in result:
        _finish_progress(job_id, f"Refreshed ({result['entries']} entries)")
    else:
        _finish_progress(job_id, "Catalog refreshed")
    return result


def _progress_percent(event):
    if not isinstance(event, dict):
        return None
    raw_percent = event.get("percent")
    if isinstance(raw_percent, (int, float)) and not isinstance(raw_percent, bool):
        return max(0, min(100, int(round(raw_percent))))
    raw_progress = event.get("progress")
    if isinstance(raw_progress, (int, float)) and not isinstance(raw_progress, bool):
        scaled = (
            raw_progress * 100
            if 0.0 <= raw_progress <= 1.0 and isinstance(raw_progress, float)
            else raw_progress
        )
        return max(0, min(100, int(round(scaled))))
    for num_key, den_key in (("downloaded_bytes", "total_bytes"), ("current", "total")):
        num = event.get(num_key)
        den = event.get(den_key)
        if (
            isinstance(num, (int, float))
            and isinstance(den, (int, float))
            and not isinstance(num, bool)
            and not isinstance(den, bool)
            and den > 0
        ):
            return max(0, min(100, int(round((num * 100.0) / den))))
    return None


def prepare_service_job(service_id, name=None, job_id: int | None = None):
    """Monitor managed service preparation so pull and startup appear in Jobs.

    If preparation was already started by ``plugin_host.prepare_service()``, monitor
    that existing run (including reporting any failure it already hit) instead of
    silently restarting a failed pull. Only start preparation here when the service
    is still idle and not yet ready.
    """
    from . import managed_services

    label = name or service_id
    try:
        status = managed_services.get_managed_service_status(
            service_id, include_image_inspect=False
        )
        initial_prepare = status.get("prepare") if isinstance(status, dict) else None
        initial_phase = (
            str(initial_prepare.get("phase") or "idle")
            if isinstance(initial_prepare, dict)
            else "idle"
        )
        if initial_phase == "idle" and not (
            isinstance(status, dict) and status.get("ready")
        ):
            status = managed_services.prepare_managed_service(service_id)
    except Exception as error:
        raise JobFailed(f"Could not prepare {label}: {reason_of(error)}") from error

    while True:
        prepare = status.get("prepare") if isinstance(status, dict) else None
        prepare = prepare if isinstance(prepare, dict) else {}
        phase = str(prepare.get("phase") or "idle")
        message = str(prepare.get("message") or "").strip()
        raw_pct = prepare.get("percent")
        pct = (
            max(0, min(99, int(round(raw_pct))))
            if isinstance(raw_pct, (int, float)) and not isinstance(raw_pct, bool)
            else (99 if phase == "starting" else 0)
        )

        if phase == "ready" or (
            phase == "idle" and isinstance(status, dict) and status.get("ready")
        ):
            _finish_progress(
                job_id,
                message or f"{label} is running and healthy.",
            )
            if job_id is not None:
                jobs_queue.publish_job_result(job_id, status)
            return status

        if phase == "error":
            err = str(
                prepare.get("error") or message or "Service setup failed."
            ).strip()
            raise JobFailed(f"Could not prepare {label}: {err}")

        if phase == "idle":
            raise JobCancelled(f"Preparation of {label} was cancelled")

        if job_id is not None:
            try:
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_value=pct,
                    progress_max=100,
                    progress_message=message or f"Preparing {label}...",
                )
            except JobCancelled:
                try:
                    managed_services.invalidate_managed_service_prepare(
                        service_id, cancel=True
                    )
                except Exception:
                    pass
                raise

        time.sleep(_PREPARE_POLL_INTERVAL)
        try:
            status = managed_services.get_managed_service_status(
                service_id, include_image_inspect=False
            )
        except Exception as error:
            raise JobFailed(
                f"Could not check preparation of {label}: {reason_of(error)}"
            ) from error
        if not isinstance(status, dict):
            raise JobFailed(f"Could not prepare {label}: service status unavailable")


def run_plugin_action_job(
    plugin_id,
    action_id,
    payload=None,
    label=None,
    job_id: int | None = None,
):
    """Run a heavy plugin settings action inside Jobs with live progress and cancellation."""
    from . import plugin_host

    action_label = label or action_id
    cancelled = threading.Event()
    last_percent = [0]
    draft_secrets = _take_action_secrets(job_id)
    effective_payload = dict(payload) if isinstance(payload, dict) else {}
    if draft_secrets:
        effective_payload["secrets"] = draft_secrets

    def on_progress(event):
        if job_id is None:
            return
        pct = _progress_percent(event)
        if pct is not None:
            last_percent[0] = min(99, pct)
        msg = ""
        if isinstance(event, dict):
            msg = str(event.get("message") or event.get("status") or "").strip()
        try:
            jobs_queue.update_job_progress(
                job_id=job_id,
                progress_value=last_percent[0],
                progress_max=100,
                progress_message=msg or f"Running {action_label}...",
            )
        except JobCancelled:
            cancelled.set()

    def cancel_check():
        if cancelled.is_set():
            return True
        if job_id is None:
            return False
        try:
            jobs_queue.raise_if_cancelled(job_id)
            return False
        except JobCancelled:
            cancelled.set()
            return True

    if job_id is not None:
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value=0,
            progress_max=100,
            progress_message=f"Starting {action_label}...",
        )

    try:
        result = plugin_host.run_plugin_action(
            plugin_id,
            action_id,
            effective_payload,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )
    except plugin_host.PluginHostError as error:
        if error.code == "cancelled" or cancelled.is_set():
            raise JobCancelled(f"{action_label} was cancelled") from error
        raise JobFailed(f"{action_label} failed: {error.message}") from error
    except JobCancelled:
        raise
    except Exception as error:
        if cancelled.is_set():
            raise JobCancelled(f"{action_label} was cancelled") from error
        raise JobFailed(f"{action_label} failed: {reason_of(error)}") from error

    if job_id is not None and isinstance(result, dict):
        jobs_queue.publish_job_result(job_id, result)
    done_message = (
        str(result.get("message") or "").strip() if isinstance(result, dict) else ""
    )
    _finish_progress(
        job_id,
        done_message or f"{action_label} finished",
    )
    return result
