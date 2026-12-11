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

from app.job_errors import reason_of
from app.jobs_queue import JobCancelled, JobFailed, jobs_queue

from . import service
from .kinds import SUBTITLE_PROVIDER, UnknownKindError, catalog_kind_of, get_kind

JOB_MODULE = "provider_hub.jobs"

# The spooled package of every local install queued since startup. A job
# removed before it runs never removes its package, so each new local install
# discards the ones whose job has left the queue.
_queued_packages = set()
_queued_packages_lock = threading.Lock()


def _checkpoint(job_id):
    """Report a step on the job, and stop there when Stop was pressed.

    The queue only honours Stop when a job reports progress, and these jobs never
    did, so a stopped install carried on through the download, the dependency
    build and the smoke test. The service calls this between its steps, where
    stopping leaves nothing half installed.
    """

    def checkpoint(message):
        try:
            jobs_queue.update_job_progress(job_id=job_id, progress_message=message)
        except JobCancelled as error:
            raise service.ProviderHubStopped(str(error)) from error

    return checkpoint


def _enqueue(label, func, kwargs):
    # An identical job that is already pending or running is what the caller
    # follows instead. The queue names it in the same step that matches it, so
    # it is not lost when that job finishes a moment later.
    return jobs_queue.feed_jobs_pending_queue(
        job_name=label,
        module=JOB_MODULE,
        func=func,
        kwargs=kwargs,
        is_progress=False,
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


def queue_install_local_plugin(package_path, filename=None, *, consent=None):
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
    job_id = _enqueue(label, "install_local_provider", kwargs)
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
        f"Updating provider {name or provider_id}", "update_provider", kwargs
    )


def queue_repair(provider_id, name=None):
    return _enqueue(
        f"Repairing provider {name or provider_id}",
        "repair_provider",
        {"provider_id": provider_id, "name": name},
    )


def queue_catalog_refresh():
    return _enqueue("Refreshing provider catalog", "refresh_catalog", {})


def _finish_progress(job_id, message):
    """Replace the last intermediate step text with a clear completion message."""
    if job_id is None:
        return
    jobs_queue.update_job_progress(
        job_id=job_id, progress_message=message, allow_cancelled=True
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
        _finish_progress(job_id, f"Staged v{staged_ver}; restart Bazarr+ to apply")
    elif isinstance(result, dict) and result.get("active_version"):
        _finish_progress(job_id, f"Installed and activated v{result['active_version']}")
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
):
    label = filename or "the uploaded package"
    try:
        kwargs = {"checkpoint": _checkpoint(job_id)}
        params = inspect.signature(service.stage_install_local).parameters
        if "allow_non_provider" in params:
            kwargs["allow_non_provider"] = allow_non_provider
        if consent is not None and "consent_digest" in params:
            kwargs["consent_digest"] = consent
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
        _finish_progress(job_id, f"Staged{suffix}; restart Bazarr+ to apply")
    elif isinstance(installation, dict) and installation.get("active_version"):
        _finish_progress(
            job_id, f"Installed and activated v{installation['active_version']}"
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
        _finish_progress(job_id, f"Updated to v{result['active_version']}")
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


def refresh_catalog(job_id=None):
    try:
        result = service.refresh_catalog(checkpoint=_checkpoint(job_id))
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
