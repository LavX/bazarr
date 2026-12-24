# coding=utf-8
# fmt: off

import logging
from contextlib import nullcontext
import gc
import sys
from media_servers.events import publication_callback

from app.config import settings
from app.jobs_queue import jobs_queue, JobCancelled, JobFailed
from sportarr.connection import check_cancelled
from sportarr.output import validate_output_path
from subtitles.tools.subsyncer import SubSyncer
from utilities.cpu_features import usable_sync_engines
from subtitles.tools.subsync_engines import (
    DEFAULT_ENABLED_ENGINES,
    ENGINE_LABELS,
    OUTPUT_MODE_KEEP_ALL,
    OUTPUT_MODE_OVERWRITE,
    REASON_ENGINE_DECLINED,
    REASON_ENGINE_FAILED,
    REASON_ENGINE_UNAVAILABLE,
    REASON_FAILURE_THRESHOLD,
    REASON_GENERATED_SOURCE,
    REASON_MISSING_ENGINE,
    REASON_NO_USABLE_ENGINE,
    REASON_OUTPUT_EXISTS,
    REASON_RESULT_REJECTED,
    REASON_SOURCE_CHANGED,
    REASON_DESTINATION_CHANGED,
    REASON_DESTINATION_AMBIGUOUS,
    apply_mode_best_effort,
    is_sync_engine_output,
    subtitle_source_version,
    subtitle_write_locks,
    normalize_enabled_engines,
    release_subtitle_publication,
    release_unqueued_subtitle_publication,
)


# How a per-engine outcome is phrased for the user. Every reason code the runner can
# emit gets a sentence here: the point of the vocabulary is that "ALASS is not
# installed" and "ALASS ran and rejected this file" are different problems and only
# one of them is the user's to fix.
_ENGINE_OUTCOME_SENTENCES = {
    REASON_MISSING_ENGINE: "{label} is not installed.",
    REASON_ENGINE_UNAVAILABLE: "{label} is unavailable: {message}",
    REASON_FAILURE_THRESHOLD: "{label} was skipped after repeated failures.",
    REASON_OUTPUT_EXISTS: "{label} output already existed and was kept.",
    # {message} carries whatever the engine measured, e.g. the quality of fit
    # and the threshold it was judged against. Without it the card said only
    # that the engine declined, which is the report this text exists to answer.
    REASON_ENGINE_DECLINED: ("{label} rejected its own result as unreliable, which is normal "
                             "when it cannot confidently align a file. {message}"),
    REASON_RESULT_REJECTED: "{label} result rejected: {message}",
    REASON_ENGINE_FAILED: "{label} failed: {message}",
    REASON_SOURCE_CHANGED: "The uploaded subtitle was replaced or deleted. Sync was skipped.",
    REASON_DESTINATION_CHANGED: "The synchronized subtitle destination was changed or deleted. Sync was skipped.",
    REASON_NO_USABLE_ENGINE: "No usable sync engine on this CPU. {message}",
    REASON_DESTINATION_AMBIGUOUS: "The synchronized subtitle destination has no unique media owner. Sync was skipped.",
}
_ENGINE_MESSAGE_LIMIT = 160


def _short_engine_message(message, engine=None):
    """Flatten an engine message to one bounded line the label can be prefixed to.

    Two things get in the way. An engine failure message can be a whole captured
    stderr, and this text lands in a job card in the notification drawer, so it has to
    stay a sentence. And engines name themselves in their own messages, which reads as
    a stutter once the sentence already starts with the engine label, so a leading
    engine token is dropped.
    """
    text = " ".join(str(message or "").split())
    if engine and text.lower().startswith(f"{engine.lower()} "):
        text = text[len(engine) + 1:]
    if not text:
        return ""
    if len(text) > _ENGINE_MESSAGE_LIMIT:
        return f"{text[:_ENGINE_MESSAGE_LIMIT].rstrip()}..."
    return text


def _engine_outcome_sentence(engine_result):
    if engine_result.reason == REASON_GENERATED_SOURCE:
        return "A generated sync output cannot be synchronized again."

    label = ENGINE_LABELS.get(engine_result.engine, engine_result.engine)
    template = _ENGINE_OUTCOME_SENTENCES.get(engine_result.reason)
    if not template:
        return f"{label} produced no output."

    message = _short_engine_message(engine_result.message, engine_result.engine)
    # A template may carry an optional {message}: an engine that measured nothing
    # would otherwise leave a dangling space or a stray fragment in the card.
    sentence = " ".join(template.format(label=label, message=message).split())
    return sentence if sentence.endswith((".", "...")) else f"{sentence}."


def _engine_outcome_sentences(engine_results):
    return [_engine_outcome_sentence(item) for item in engine_results]


def _unsuccessful_results(sync_result):
    return [item for item in sync_result.results if not item.success]


def _sync_complete_job_name(srt_path, sync_result):
    if not sync_result:
        return f"Failed to sync {srt_path}"

    if sync_result.success:
        successes = sync_result.successful_results
        if sync_result.output_mode == OUTPUT_MODE_KEEP_ALL:
            count = len(successes)
            # Keep-all asks every enabled engine, so the result list is the roll call.
            # Naming both numbers is the whole point: "Generated 1 sync output" reads
            # like a complete run when two of the three engines produced nothing.
            attempted = len(sync_result.results)
            if count < attempted:
                return f"Generated {count} of {attempted} sync outputs for {srt_path}"
            noun = "output" if count == 1 else "outputs"
            return f"Generated {count} sync {noun} for {srt_path}"
        engine = successes[0].engine if successes else "sync engine"
        return f"Synced {srt_path} using {engine}"

    if sync_result.skipped_results and not sync_result.failed_results:
        return f"Skipped sync for {srt_path}"

    return f"Failed to sync {srt_path}"


class _SyncSkipped:
    """What ``sync_subtitles`` answers when it left a file alone on purpose.

    It is falsy, so a caller that only asks whether the file was synced reads it
    as it always read ``False``. A batch that has to tell a deliberate skip from a
    failure compares with ``SYNC_SKIPPED``.
    """

    def __bool__(self):
        return False

    def __repr__(self):
        return 'SYNC_SKIPPED'


SYNC_SKIPPED = _SyncSkipped()


def _sync_only_skipped(sync_result):
    return bool(sync_result and sync_result.skipped_results and not sync_result.failed_results)


def _sync_outcome_message(sync_result):
    """The progress line the notification drawer shows under the job name.

    This is the only place a user sees why an engine produced nothing: the runner's own
    account of it goes to System > Logs, which nobody opens after being told the job
    succeeded.
    """
    if not sync_result:
        return "Sync failed"

    unsuccessful = _unsuccessful_results(sync_result)

    if sync_result.success:
        # Overwrite mode stops at the first success, so the engines behind it were
        # never asked to run and a count would be meaningless. Only keep-all, which
        # asks every engine, can report a partial outcome.
        if not unsuccessful or sync_result.output_mode != OUTPUT_MODE_KEEP_ALL:
            return "Sync complete"
        produced = len(sync_result.successful_results)
        attempted = len(sync_result.results)
        head = f"Sync partially complete: {produced} of {attempted} engines produced output."
        return " ".join([head] + _engine_outcome_sentences(unsuccessful))

    if [item.reason for item in unsuccessful] == [REASON_NO_USABLE_ENGINE]:
        # One row stands for every engine that was asked for, so counting it as
        # "no output from 1 engine" would misstate what happened.
        return " ".join(["Sync failed:"] + _engine_outcome_sentences(unsuccessful))

    if sync_result.skipped_results and not sync_result.failed_results:
        head = "Sync skipped: no engine produced output."
    else:
        count = len(unsuccessful)
        noun = "engine" if count == 1 else "engines"
        head = f"Sync failed: no output from {count} {noun}."
    return " ".join([head] + _engine_outcome_sentences(unsuccessful))


def _sync_progress_total(enabled_engines):
    configured_engines = (
        enabled_engines if enabled_engines is not None
        else getattr(settings.subsync, 'enabled_engines', DEFAULT_ENABLED_ENGINES)
    )
    # Count what will actually run, so the total the job is queued with is the one
    # the syncer reports. A CPU that cannot host numpy drops two of the engines.
    return max(len(usable_sync_engines(normalize_enabled_engines(configured_engines))), 1)


def _is_series_item(sonarr_episode_id, source):
    return bool(sonarr_episode_id) or (source is not None and source.kind == 'episode')


def _resolve_subsync_overrides(arr_instance_id, is_series, enabled_engines, max_offset_seconds):
    """Resolve the audio-sync settings against the owning instance's per-instance
    overrides (#227), honouring any explicit caller-supplied values.

    ``enabled_engines``/``max_offset_seconds`` of None mean "not supplied", so the
    per-instance value (else the global default) applies; a non-None value is an
    explicit caller override (e.g. the manual sync dialog) and is respected. A
    None instance returns the global values unchanged. ``max_offset_seconds`` is
    coerced to a string to match the legacy parameter shape.
    """
    from arr_instances.resolution import resolve_subtitle_setting as _resolve
    use_subsync = _resolve(arr_instance_id, "subsync.use_subsync", settings.subsync.use_subsync)
    if is_series:
        use_threshold = _resolve(arr_instance_id, "subsync.use_subsync_threshold",
                                 settings.subsync.use_subsync_threshold)
        threshold = _resolve(arr_instance_id, "subsync.subsync_threshold",
                             settings.subsync.subsync_threshold)
    else:
        use_threshold = _resolve(arr_instance_id, "subsync.use_subsync_movie_threshold",
                                 settings.subsync.use_subsync_movie_threshold)
        threshold = _resolve(arr_instance_id, "subsync.subsync_movie_threshold",
                             settings.subsync.subsync_movie_threshold)
    if enabled_engines is None:
        enabled_engines = _resolve(arr_instance_id, "subsync.enabled_engines", None)
    if max_offset_seconds is None:
        max_offset_seconds = str(_resolve(arr_instance_id, "subsync.max_offset_seconds",
                                          settings.subsync.max_offset_seconds))
    return use_subsync, use_threshold, threshold, enabled_engines, max_offset_seconds


def auto_sync_slot(arr_instance_id, *, job_id=None, cancel=None):
    """Acquire a sync slot before media write locks when automatic sync is enabled."""
    from arr_instances.resolution import resolve_subtitle_setting as _resolve

    if not _resolve(arr_instance_id, "subsync.use_subsync", settings.subsync.use_subsync):
        return nullcontext()
    if hasattr(jobs_queue, "sync_execution_slot"):
        return jobs_queue.sync_execution_slot(
            job_id=job_id, owns_sync_job=False, cancel=cancel
        )
    return nullcontext()


def _index_keep_all_outputs(video_path, sonarr_series_id=None, sonarr_episode_id=None, radarr_id=None,
                            arr_instance_id=None, source=None):
    if source is not None:
        from media_sources.indexer import index_item

        index_item(source.item_id)
        return

    if sonarr_episode_id:
        from app.event_handler import event_stream
        from subtitles.indexer.series import store_subtitles
        from utilities.media_ids import local_episode_id
        from utilities.path_mappings import path_mappings

        store_subtitles(path_mappings.path_replace_reverse_instance(video_path, arr_instance_id, 'episode'), video_path, arr_instance_id=arr_instance_id)
        if sonarr_series_id:
            event_stream(type='series', payload=sonarr_series_id)
        # Emit the LOCAL episode id (#156): the frontend caches episode detail by
        # local id; the upstream sonarrEpisodeId is not unique across instances.
        event_stream(type='episode', payload=local_episode_id(sonarr_episode_id, arr_instance_id))
        return

    if radarr_id:
        from app.event_handler import event_stream
        from subtitles.indexer.movies import store_subtitles_movie
        from utilities.path_mappings import path_mappings

        store_subtitles_movie(path_mappings.path_replace_reverse_instance(video_path, arr_instance_id, 'movie'), video_path, arr_instance_id=arr_instance_id)
        event_stream(type='movie', payload=radarr_id)
        return

    logging.warning('BAZARR cannot index synchronized subtitles for %s because there is no media owner. '
                    'To index these outputs, provide an indexing callback.', video_path)


def _record_sports_sync(subsync, sync_result, context, publication_guard, versions, srt_lang, hi, forced):
    """Record each still-current successful output once, under its owned guard."""
    if settings.subsync.debug:
        return
    outputs = {result.output_path: result for result in sync_result.successful_results}
    with subtitle_write_locks(context.mapped_path, *outputs):
        with publication_guard() as (session, validate):
            validate()
            for path, result in outputs.items():
                if versions.get(path) is None or subtitle_source_version(path) != versions[path]:
                    raise ValueError('Synchronized sports subtitle changed before history was recorded')
                subsync._log_sync_history(
                    result, sync_result.output_mode, srt_lang.split(':')[0], hi, forced,
                    arr_instance_id=context.arr_instance_id, sports_context=context, history_session=session)


def _refresh_current_sports_outputs(context, signature, result, versions):
    """Reconcile real partial publications even when a later engine was cancelled."""
    from app.database import database
    from sportarr.output import SportsOutputNamespace
    from sportarr.subtitles import candidate_signature
    from utilities.post_processing import set_chmod

    namespace = SportsOutputNamespace(context, database)
    outputs = [item.output_path for item in result.successful_results]
    with subtitle_write_locks(context.mapped_path, *outputs):
        if candidate_signature(context) != signature:
            return
        namespace.validate(database)
        current_outputs = [path for path in outputs if versions.get(path) is not None
                           and subtitle_source_version(path) == versions[path]]
        if not current_outputs:
            return
        for path in current_outputs:
            set_chmod(path)
    _index_sports_outputs(context)


def _prepare_source_overwrite(staged_path):
    if not sys.platform.startswith('win') and settings.general.chmod_enabled:
        mode = int(settings.general.chmod, 8)
        if mode:
            apply_mode_best_effort(staged_path, mode)


def _finish_source_tool_sync(subsync, completed, source_tool, srt_lang, hi, forced, overwrite_version):
    from api.subtitles.subtitles import postprocess_subtitles
    from media_sources.indexer import index_and_notify_item, remember_single_language_upload

    source = source_tool.source
    sidecar = source_tool.sidecar
    preserve_role = sidecar.versioned_role and completed.output_mode == OUTPUT_MODE_OVERWRITE
    indexed_entry = None
    for output in completed.successful_results:
        subsync._log_sync_history(output, completed.output_mode, srt_lang, hi, forced, source=source)
        if not preserve_role:
            postprocess_subtitles(output.output_path, source.path, 'source', None, source.item_id,
                                  source=source, reindex=False)
    if preserve_role and overwrite_version is not None:
        indexed_entry = [sidecar.language, sidecar.path, overwrite_version[2], overwrite_version]
        try:
            with subtitle_write_locks(source.path, sidecar.path):
                remember_single_language_upload(source, indexed_entry)
        except Exception:
            logging.warning('BAZARR could not retain the language of the synchronized subtitle', exc_info=True)
    index_and_notify_item(source, uploaded_entry=indexed_entry)


def _index_sports_outputs(context):
    from app.event_handler import event_stream
    from subtitles.indexer.sports import store_subtitles_sports

    store_subtitles_sports(context.event_id, context.arr_instance_id)
    try:
        event_stream(type='sports', payload=context.event_id)
    except Exception:
        logging.exception('BAZARR sports subtitles were indexed but the UI refresh failed')


def _report_progress(job_id, track_job_progress, owns_job_progress, message,
                     value=None, total=None, name=None):
    """Report sync progress to the jobs queue.

    The job owner (a standalone sync job) updates the progress value/max and the
    job name. A sub-step (an auto-sync running inside a download/wanted job)
    sends a message-only update: it still passes through ``update_job_progress``
    -- preserving the cancellation checkpoint that aborts the job when the user
    presses Stop -- but never overwrites the parent job's value/max or name,
    which previously produced >100% progress rings.
    """
    if not (job_id and track_job_progress):
        return
    if owns_job_progress:
        progress = {'job_id': job_id, 'progress_message': message}
        if value is not None:
            progress['progress_value'] = value
        if total is not None:
            progress['progress_max'] = total
        jobs_queue.update_job_progress(**progress)
        if name is not None:
            jobs_queue.update_job_name(job_id=job_id, new_job_name=name)
    else:
        jobs_queue.update_job_progress(job_id=job_id, progress_message=message)


def sync_subtitles(video_path,
                   srt_path,
                   srt_lang,
                   forced,
                   hi,
                   percent_score,
                   sonarr_series_id=None,
                   sonarr_episode_id=None,
                   radarr_id=None,
                   job_id=None,
                   max_offset_seconds=None,
                   gss=settings.subsync.gss,
                   no_fix_framerate=None,
                   reference=None,
                   force_sync=False,
                   output_mode=None,
                   enabled_engines=None,
                   callback=None,
                   track_job_progress=True,
                   arr_instance_id=None,
                   owns_job_progress=True,
                   source_version=None,
                   on_success=None,
                   publication_operation='sync',
                   context=None,
                   validate=None,
                   cancel=None,
                   publication_guard=None,
                   return_job_id=False,
                   source=None,
                   source_tool=None,
                   *, expected_source_version=None, on_overwrite_version=None):
    """Synchronize a subtitle. For keep-all output without a media owner, pass an indexing callback."""
    if source is not None and context is not None:
        raise ValueError('A source item cannot be combined with a sports context')
    if source_tool is not None and (source != source_tool.source or srt_path != source_tool.sidecar.path
                                    or video_path != source_tool.source.path):
        raise ValueError('Synchronization requires the captured source item and subtitle')
    try:
        if context is not None:
            if validate is None or publication_guard is None:
                raise ValueError('Sports sync requires its owned publication guard')
            check_cancelled(cancel)
            validate()
            validate_output_path(context, srt_path)
            if (video_path != context.mapped_path or arr_instance_id != context.arr_instance_id
                    or sonarr_series_id is not None or sonarr_episode_id is not None or radarr_id is not None):
                raise ValueError('Sports sync requires its exact event and owner')
        # The audio-sync settings resolve against the owning instance (#227); a None
        # owner / unset override yields the global value, so legacy paths are
        # unchanged. The use_subsync gate is evaluated inline via the module-level
        # helper so NO non-signature local is created before add_job_from_function
        # below, which re-passes the frame's locals as kwargs on re-invocation.
        # A source item is a series item or a movie by its kind, where an arr item is by its Sonarr id. No
        # local is bound here: the queueing call below re-passes the frame's locals as the job's arguments.
        if (not _resolve_subsync_overrides(
                arr_instance_id, _is_series_item(sonarr_episode_id, source), enabled_engines,
                max_offset_seconds)[0]
                and not force_sync):
            logging.debug('BAZARR automatic syncing is disabled in settings. Skipping sync routine.')
            release_subtitle_publication(source_version)
            return SYNC_SKIPPED

        if is_sync_engine_output(srt_path):
            logging.debug('BAZARR generated sync output cannot be synchronized again. Skipping: %s', srt_path)
            _report_progress(job_id, track_job_progress, owns_job_progress, 'Sync skipped',
                             value='max', name=f"Skipped sync for {srt_path}")
            release_subtitle_publication(source_version)
            return SYNC_SKIPPED

        if not job_id and track_job_progress:
            # HTTP callers need the id to refresh only after the queued sync
            # finishes. Internal callers retain the boolean outcome contract.
            if return_job_id:
                return jobs_queue.add_job_from_function(
                    f"Syncing {srt_path}", is_progress=True,
                    progress_max=_sync_progress_total(enabled_engines), return_existing=True,
                )
            if not jobs_queue.add_job_from_function(
                f"Syncing {srt_path}",
                is_progress=True,
                progress_max=_sync_progress_total(enabled_engines),
            ):
                release_unqueued_subtitle_publication(source_version, jobs_queue)
            return False

    except BaseException:
        if job_id:
            release_subtitle_publication(source_version)
        else:
            release_unqueued_subtitle_publication(source_version, jobs_queue)
        raise

    try:
        # Past the enqueue point it is safe to bind locals. Resolve the per-instance
        # overrides for the real run (the use_subsync gate already passed above).
        (_, use_subsync_threshold, subsync_threshold,
         enabled_engines, max_offset_seconds) = _resolve_subsync_overrides(
            arr_instance_id, _is_series_item(sonarr_episode_id, source), enabled_engines, max_offset_seconds)
        if no_fix_framerate is None:
            no_fix_framerate = settings.subsync.no_fix_framerate
        progress_total = _sync_progress_total(enabled_engines)

        def report(message, value=None, total=None, name=None):
            _report_progress(job_id, track_job_progress, owns_job_progress, message, value, total, name)

        report('Preparing synchronization', value=0, total=progress_total, name=f"Syncing {srt_path}")
        # This call is the queued sync job itself, not a step inside a download
        # or a batch that owns the job.
        owns_sync_job = bool(job_id and track_job_progress and owns_job_progress)

        def update_progress(message, value, total):
            report(message, value=value, total=total)

        if forced:
            logging.debug('BAZARR cannot sync forced subtitles. Skipping sync routine.')
            report('Sync skipped', value='max', name=f"Skipped sync for {srt_path}")
            release_subtitle_publication(source_version)
            return SYNC_SKIPPED

        logging.debug(f'BAZARR automatic syncing is enabled in settings. We\'ll try to sync this '  # noqa: G004
                      f'subtitles: {srt_path}.')
        if not use_subsync_threshold or (use_subsync_threshold and percent_score <= float(subsync_threshold)):
            subsync = SubSyncer()
            published_versions = {}
            overwrite_version = None
            notify_publication = publication_callback(
                'sports' if context is not None else source.publication_type if source is not None
                else 'episode' if sonarr_episode_id is not None else 'movie',
                video_path, publication_operation, arr_instance_id,
                **({'source': source} if source is not None else {}))

            def on_publish(path):
                if context is not None:
                    published_versions[path] = subtitle_source_version(path)
                notify_publication(path)

            sync_kwargs = {
                'video_path': video_path,
                'srt_path': srt_path,
                'srt_lang': srt_lang,
                'forced': forced,
                'hi': hi,
                'max_offset_seconds': max_offset_seconds,
                'no_fix_framerate': no_fix_framerate,
                'gss': gss,
                'reference': reference,
                'sonarr_series_id': sonarr_series_id,
                'sonarr_episode_id': sonarr_episode_id,
                'radarr_id': radarr_id,
                'job_id': job_id,
                'force_sync': force_sync,
                'output_mode': output_mode,
                'enabled_engines': enabled_engines,
                'progress_callback': update_progress if track_job_progress else None,
                'arr_instance_id': arr_instance_id,
                'on_publish': on_publish,
            }
            if source is not None:
                sync_kwargs['source'] = source
            if expected_source_version is not None:
                sync_kwargs.update(expected_source_version=expected_source_version,
                                   on_overwrite_version=on_overwrite_version)
            if source_tool is not None:
                sync_kwargs.update(write_history=False, validate=source_tool.validate,
                                   path_publication_guard=source_tool.publication)
                if source_tool.sidecar.versioned_role:
                    def track_overwrite(version):
                        nonlocal overwrite_version
                        overwrite_version = version

                    sync_kwargs['on_overwrite_version'] = track_overwrite
            if source is not None and sync_kwargs.get('on_overwrite_version') is not None:
                sync_kwargs['before_overwrite'] = _prepare_source_overwrite
            if context is not None:
                from sportarr.subtitles import candidate_signature
                sports_signature = candidate_signature(context)

                def validate_sports_sync():
                    check_cancelled(cancel)
                    validate()
                validate_sports_sync()
                sync_kwargs.update(write_history=False, validate=validate_sports_sync, reference=reference or 'a:0',
                                   publication_guard=publication_guard)
            sync_result = None
            cancelled = False
            sports_refresh_attempted = False
            if source_version is not None:
                sync_kwargs['source_version'] = source_version
            try:
                slot_cm = (
                    jobs_queue.sync_execution_slot(
                        job_id=job_id, owns_sync_job=owns_sync_job, cancel=cancel
                    )
                    if hasattr(jobs_queue, "sync_execution_slot")
                    else nullcontext()
                )
                with slot_cm:
                    sync_result = subsync.sync(**sync_kwargs)
                if sync_result and sync_result.success:
                    if context is not None:
                        _record_sports_sync(subsync, sync_result, context, publication_guard,
                                           published_versions, srt_lang, hi, forced)
                    if callback:
                        if source_version is None:
                            callback()
                    elif source_tool is None and context is None and (
                            getattr(sync_result, 'output_mode', None) == OUTPUT_MODE_KEEP_ALL):
                        _index_keep_all_outputs(
                            video_path,
                            sonarr_series_id=sonarr_series_id,
                            sonarr_episode_id=sonarr_episode_id,
                            radarr_id=radarr_id,
                            arr_instance_id=arr_instance_id,
                            **({} if source is None else {'source': source}),
                        )
                    if context is not None and not callback:
                        sports_refresh_attempted = True
                        _refresh_current_sports_outputs(context, sports_signature, sync_result,
                                                       published_versions)
            except JobCancelled:
                cancelled = True
                logging.info('BAZARR subtitles synchronization cancelled by user: %s', srt_path)
                if owns_sync_job and job_id is not None:
                    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Sync cancelled {srt_path}")
                raise
            except Exception as e:
                logging.exception(f'BAZARR an unhandled exception occurs during the synchronization process for this '  # noqa: G004
                                  f'subtitle file: {srt_path}')
                if owns_sync_job:
                    raise JobFailed(f'Sync failed: {e}') from e
                return False
            else:
                if sync_result and sync_result.success:
                    return True
                if owns_sync_job and not _sync_only_skipped(sync_result):
                    # The queue marks a job failed only when it raises. A caller
                    # that runs this inside its own job (a download, a batch)
                    # still gets False and decides for itself.
                    raise JobFailed(_sync_outcome_message(sync_result))
                return SYNC_SKIPPED if _sync_only_skipped(sync_result) else False
            finally:
                try:
                    try:
                        completed = sync_result or getattr(subsync, 'sync_result', None)
                        if source_tool is not None and completed and completed.success:
                            _finish_source_tool_sync(subsync, completed, source_tool, srt_lang, hi, forced,
                                                     overwrite_version)
                        if (context is not None and not callback and not sports_refresh_attempted
                                and completed and completed.success):
                            try:
                                _refresh_current_sports_outputs(context, sports_signature, completed,
                                                               published_versions)
                            except Exception:
                                logging.exception('BAZARR could not refresh published sports sync outputs')
                        if callback and source_version is not None:
                            callback()
                    finally:
                        if on_success and (sync_result or getattr(subsync, 'sync_result', None)) and (
                            sync_result or subsync.sync_result).success:
                            on_success()
                    if not cancelled:
                        report(_sync_outcome_message(sync_result), value='max',
                               name=_sync_complete_job_name(srt_path, sync_result))
                finally:
                    release_subtitle_publication(source_version)
                    del subsync
                    gc.collect()

        logging.debug(f"BAZARR subsync skipped because subtitles score isn't below this "  # noqa: G004
                      f"threshold value: {subsync_threshold}%")
        report('Sync skipped', value='max', name=f"Skipped sync for {srt_path}")
        release_subtitle_publication(source_version)
        return SYNC_SKIPPED
    finally:
        release_subtitle_publication(source_version)
