# coding=utf-8

"""Subtitle editor translations, run as ordinary Bazarr jobs.

The editor used to hand its lines straight to the AI Subtitle Translator and poll
the service from the browser, so the work never appeared in Jobs and was lost when
the editor closed. It now queues a job that sends the same request the library
translation sends, mirrors the service's progress onto the job, and leaves the
translated lines as the job's returned value for the editor to pick up.
"""

import threading
import time
from collections import OrderedDict

from app import activity
from app.jobs_queue import jobs_queue, JobCancelled, JobFailed, UNEXPECTED_JOB_ERROR
from secret_store.scrub import scrub_text
from utilities.job_dedupe import enqueue_or_existing

from . import pick
from .services.openrouter_translator import OpenRouterTranslatorService

EDITOR_TRANSLATION_MODULE = "subtitles.tools.translate.editor"
EDITOR_TRANSLATION_FUNC = "translate_editor_lines"

# The queue keeps only the last ten finished jobs across everything it runs, so a
# translation the editor has not collected yet could be pushed out by unrelated
# work. Finished editor results, and the reasons failed ones gave, are kept here
# too, bounded and for an hour.
RESULT_RETENTION_SECONDS = 3600
RESULT_RETENTION_COUNT = 32
_results = OrderedDict()
_results_lock = threading.Lock()


# The editors following each job. The queue hands a second request for the same
# lines the job already running, so two editors can wait on one translation; one
# of them pressing Stop must not end the other's. Counted per job and bounded,
# the way the results are.
_followers = OrderedDict()
_followers_lock = threading.Lock()


def _follow(job_id):
    with _followers_lock:
        _followers[job_id] = _followers.get(job_id, 0) + 1
        _followers.move_to_end(job_id)
        while len(_followers) > RESULT_RETENTION_COUNT:
            _followers.popitem(last=False)


def _let_go(job_id):
    """One editor stops waiting. True when others still are, so the job must go on."""
    with _followers_lock:
        remaining = _followers.get(job_id, 1) - 1
        if remaining > 0:
            _followers[job_id] = remaining
            return True
        _followers.pop(job_id, None)
        return False


def _retain_result(job_id, result):
    now = time.monotonic()
    with _results_lock:
        _results[job_id] = (now + RESULT_RETENTION_SECONDS, result)
        _results.move_to_end(job_id)
        while len(_results) > RESULT_RETENTION_COUNT or (
            _results and next(iter(_results.values()))[0] < now
        ):
            _results.popitem(last=False)


def _retained_result(job_id):
    with _results_lock:
        entry = _results.get(job_id)
    if entry and entry[0] >= time.monotonic():
        return entry[1]
    return None


def editor_translation_label(title, source_language, target_language, line_count):
    """The job name, in the queue's "Translating <what> (<from> to <to>)" form.

    It has to start with "Translating", because the completion rename below
    swaps that word for "Translated".
    """
    languages = f"{source_language or 'auto-detected'} to {target_language}"
    if line_count == 1:
        what = f"one line of {title}" if title else "one line"
    else:
        what = title or "subtitle"
    return f"Translating {what} in the editor ({languages})"


def enqueue_editor_translation(
    lines,
    source_language,
    target_language,
    title="",
    media_type="",
    pinned_connection_id=None,
):
    """Queue an editor translation and return its job id.

    ``lines`` is the editor's list of ``{"position", "line"}``. Sending the same
    lines to the same language twice while the first is still running follows the
    first job instead of paying for the translation again.

    ``pinned_connection_id`` runs the lines on that one back end (or engine with none) of the v2 runtime, with no failover.
    """
    ordered = sorted(lines, key=lambda item: item["position"])
    kwargs = {
        "lines": [str(item["line"]) for item in ordered],
        "positions": [int(item["position"]) for item in ordered],
        "source_language": source_language or "",
        "target_language": target_language,
        "title": title or "",
        "media_type": media_type or "",
    }
    if pinned_connection_id is not None:
        # Only a pick adds the key, so a job queued without one is exactly what it always was.
        kwargs["pinned_connection_id"] = int(pinned_connection_id)
    label = editor_translation_label(
        title, source_language, target_language, len(ordered)
    )
    job_id = enqueue_or_existing(
        label,
        EDITOR_TRANSLATION_MODULE,
        EDITOR_TRANSLATION_FUNC,
        kwargs,
        is_progress=True,
        progress_max=100,
    )
    if job_id:
        _follow(job_id)
    return job_id


def _rename(job_id, replacement):
    name = jobs_queue.get_job_name(job_id)
    if name and name.startswith("Translating"):
        jobs_queue.update_job_name(
            job_id=job_id, new_job_name=replacement + name[len("Translating") :]
        )


class _RuntimeEditorService:
    """The v2 runtime behind the editor job: the selected engine, with its failover, fallback and history.

    It stands where ``OpenRouterTranslatorService`` stands in ``translate_editor_lines``, so the job's
    progress, results and failure reasons are the ones the editor already knows.
    """

    def __init__(self, media_type, pinned_connection_id=None):
        self.media_type = media_type
        self.pinned_connection_id = pinned_connection_id
        self.partial_error = None

    def submit_content(
        self,
        lines,
        source_language,
        target_language,
        title,
        bazarr_job_id=None,
        **_ignored,
    ):
        from .runtime import failure
        from .runtime.dispatch import Declined, GateClosed
        from .runtime.service import TranslationRuntimeError, translate_lines

        try:
            result = translate_lines(
                lines,
                source_language,
                target_language,
                title,
                self.media_type,
                job_id=bazarr_job_id,
                pinned_connection_id=self.pinned_connection_id,
            )
        except GateClosed as closed:
            raise TranslationRuntimeError(
                f"{closed.reason}. Fix it on the Translation page.", failure.GATE_CLOSED
            ) from closed
        except Declined as declined:
            raise TranslationRuntimeError(
                f"The translator could not take this job: {declined}", failure.DECLINED
            ) from declined
        if result is None:
            raise TranslationRuntimeError(
                "This translation is already running.", "skipped"
            )
        self.partial_error = result.partial_error
        return [
            {"position": index, "line": line} for index, line in enumerate(result.lines)
        ]


def _runtime_editor_service(media_type, pinned_connection_id=None):
    """The runtime's stand-in for the editor's translation service, or None with the runtime off."""
    from .availability import runtime_active

    return (
        _RuntimeEditorService(media_type, pinned_connection_id)
        if runtime_active()
        else None
    )


def translate_editor_lines(
    lines,
    positions,
    source_language,
    target_language,
    title,
    media_type,
    job_id=None,
    pinned_connection_id=None,
):
    """Translate editor lines through the AI Subtitle Translator.

    Returns ``{"lines": [{"position", "line"}], "partial": <reason or None>}``.
    Raises with the service's reason when nothing usable comes back, so the job is
    recorded as failed.
    """
    activity.register(
        activity.activity_id_for_job(job_id),
        operation="translation",
        scope_kind="editor",
        title=title or None,
        language=target_language or None,
        source_language=source_language or None,
    )
    jobs_queue.update_job_progress(
        job_id=job_id,
        progress_value=0,
        progress_max=100,
        progress_message="Sending to the AI Subtitle Translator",
    )

    try:
        runtime_service = _runtime_editor_service(media_type, pinned_connection_id)
        service = runtime_service
        try:
            if runtime_service is None:
                if pinned_connection_id is not None:
                    # The new translator was switched off while the job waited: the old service cannot honour a
                    # pick.
                    raise JobFailed(
                        pick.SWITCHED_OFF,
                        reason=pick.SWITCHED_OFF_REASON,
                        retryable=False,
                    )
                service = OpenRouterTranslatorService(
                    source_srt_file=None,
                    dest_srt_file=None,
                    lang_obj=None,
                    to_lang=None,
                    from_lang=None,
                    media_type=media_type,
                    video_path=None,
                    orig_to_lang=None,
                    forced=False,
                    hi=False,
                    sonarr_series_id=None,
                    sonarr_episode_id=None,
                    radarr_id=None,
                )
            translated = service.submit_content(
                lines,
                source_language,
                target_language,
                title,
                bazarr_job_id=job_id,
                mediaType=media_type,
            )
        except JobCancelled:
            # submit_content has already cancelled the sidecar's job.
            raise
        except Exception as exc:
            # A TranslationServiceError is a JobFailed, so its reason becomes the
            # job's error, which the editor, the failure toast and the drawer show.
            _rename(job_id, "Failed")
            if job_id:
                # The same sentence the queue records, scrubbed the same way, so
                # the editor can still say why after the job has left the queue
                # without carrying a credential the reason quoted.
                message = (
                    scrub_text(str(exc))
                    if isinstance(exc, JobFailed)
                    else UNEXPECTED_JOB_ERROR["message"]
                )
                _retain_result(job_id, {"error": message})
            raise

        if job_id:
            # The service's synchronous fallback has no cancel check of its own, so
            # a Stop pressed while it ran is only seen here. Raising before the
            # lines are kept leaves a stopped job stopped, not translated.
            jobs_queue.update_job_progress(
                job_id=job_id, progress_message="Collecting the translation"
            )

        result_lines = []
        for item in translated:
            index = item.get("position") if isinstance(item, dict) else None
            if isinstance(index, int) and 0 <= index < len(positions):
                result_lines.append(
                    {"position": positions[index], "line": item.get("line", "")}
                )

        _rename(
            job_id, "Partially translated" if service.partial_error else "Translated"
        )
        result = {"lines": result_lines, "partial": service.partial_error}
        if job_id:
            _retain_result(job_id, result)
        return result
    finally:
        with _followers_lock:
            _followers.pop(job_id, None)


def cancel_editor_translation(job_id):
    """Stop an editor translation whether it is still queued or already running.

    Returns False when there is no such job left to stop. A job leaves the
    pending queue and enters the running one in a single step, so trying pending
    first and running second cannot miss a job that starts in between.
    """
    job = next(iter(jobs_queue.list_jobs_from_queue(job_id=job_id)), None)
    if (
        not job
        or job.get("module") != EDITOR_TRANSLATION_MODULE
        or job.get("func") != EDITOR_TRANSLATION_FUNC
    ):
        return False
    if _let_go(job_id):
        # Another editor asked for the same translation and is still waiting.
        return True
    if jobs_queue.remove_job_from_pending_queue(job_id=job_id):
        return True
    return jobs_queue.cancel_running_job(job_id=job_id)


def release_editor_translation(job_id):
    """One editor stops following a translation without stopping it.

    An editor that is closed lets go of the job it was waiting on. That is not a Stop: the work was queued to
    outlive the editor, so the job runs on even when this was the last follower. It only keeps the count
    honest, so that a follower still waiting, pressing Stop later, is the last one and the stop takes effect.

    Returns False when there is no editor translation with this id.
    """
    job = next(iter(jobs_queue.list_jobs_from_queue(job_id=job_id)), None)
    if (
        not job
        or job.get("module") != EDITOR_TRANSLATION_MODULE
        or job.get("func") != EDITOR_TRANSLATION_FUNC
    ):
        return False
    _let_go(job_id)
    return True


def editor_translation_state(job_id):
    """What the editor needs to know about one of its translation jobs, or None.

    Only editor translation jobs are answered, so this cannot be used to read the
    returned value of some other job.
    """
    job = next(iter(jobs_queue.list_jobs_from_queue(job_id=job_id)), None)
    if job is None:
        retained = _retained_result(job_id)
        if retained is None:
            return None
        if "error" in retained:
            return {
                "jobId": job_id,
                "status": "failed",
                "error": retained["error"] or "Translation failed.",
            }
        return {
            "jobId": job_id,
            "status": "completed",
            "lines": retained.get("lines") or [],
            "partial": retained.get("partial"),
        }
    if (
        job.get("module") != EDITOR_TRANSLATION_MODULE
        or job.get("func") != EDITOR_TRANSLATION_FUNC
    ):
        return None
    status = job.get("status")
    state = {"jobId": job["job_id"], "status": status}
    if status == "completed":
        returned = job.get("job_returned_value")
        if not isinstance(returned, dict):
            # The queue completes a cancelled job without a returned value.
            state["status"] = "cancelled"
        else:
            state["lines"] = returned.get("lines") or []
            state["partial"] = returned.get("partial")
    elif status == "failed":
        state["error"] = (job.get("error") or {}).get(
            "message"
        ) or "Translation failed."
    return state
