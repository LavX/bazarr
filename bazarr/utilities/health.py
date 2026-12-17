# coding=utf-8

import logging

import json

from sqlalchemy import func

from app.config import settings
from app.database import (
    TableArrInstances,
    TableShowsRootfolder,
    TableMoviesRootfolder,
    TableSportsLeaguesRootfolder,
    TableSportsLeagues,
    TableLanguagesProfiles,
    database,
    select,
    TableShows,
    TableMovies,
)
from app.event_handler import event_stream
from app.jobs_queue import jobs_queue
from secret_store.migration import decrypt_failure_issues, replaced_secret_issues
from utilities.path_mappings import path_mappings
from sonarr.rootfolder import check_sonarr_rootfolder
from radarr.rootfolder import check_radarr_rootfolder
from arr_instances.repository import ArrInstanceRepository
from arr_instances.resolution import client_for_instance


def check_health(job_id=None, wait_for_completion=False):
    if not job_id:
        # The id of the queued check, or of the identical one already queued or
        # running, so a caller that has to answer can name the job to follow.
        return jobs_queue.add_job_from_function(
            "Checking Health",
            is_progress=False,
            wait_for_completion=wait_for_completion,
            return_existing=True,
        )

    # Re-validate rootfolders per enabled instance. Mirrors the scheduler's
    # fan-out: a single default instance keeps the unscoped scalar-client path
    # (byte-identical); with multiple instances each is checked against its own
    # server, scoped, so one instance's health check can't fetch the wrong
    # server's rootfolders or delete another instance's rows. (#156)
    repo = ArrInstanceRepository(database)
    if settings.general.use_sonarr:
        sonarr_instances = repo.list("sonarr", enabled_only=True)
        if len(sonarr_instances) > 1:
            for inst in sonarr_instances:
                check_sonarr_rootfolder(
                    arr_instance_id=inst.id,
                    arr_client=client_for_instance(database, inst.id),
                )
        else:
            check_sonarr_rootfolder()
    if settings.general.use_radarr:
        radarr_instances = repo.list("radarr", enabled_only=True)
        if len(radarr_instances) > 1:
            for inst in radarr_instances:
                check_radarr_rootfolder(
                    arr_instance_id=inst.id,
                    arr_client=client_for_instance(database, inst.id),
                )
        else:
            check_radarr_rootfolder()
    if settings.general.use_sportarr:
        from sportarr.rootfolder import sync_rootfolders

        for inst in repo.list("sportarr", enabled_only=True):
            # sync_rootfolders raises on an offline instance, a non-200 answer or
            # a malformed root-folder payload, unlike the Sonarr and Radarr
            # helpers above which absorb transport failures themselves. Left
            # unguarded, one unreachable Sportarr aborted the whole health job:
            # the remaining owners were never checked and the badge event and
            # backup rotation below never ran, so the job had no terminal state.
            try:
                sync_rootfolders(inst.id)
            except Exception:
                logging.exception(
                    "BAZARR could not refresh the root folders of Sportarr instance %s",
                    inst.id,
                )
    event_stream(type="badges")

    from .backup import backup_rotation

    backup_rotation()

    jobs_queue.update_job_name(job_id=job_id, new_job_name="Checked Health")


def _every_instance_settles_its_own_default(kind):
    """True when no enabled instance of ``kind`` still depends on the global default.

    The global default is not the only source any more: media synced by an
    instance with an override gets that profile, so reporting "you must assign a
    profile" while one is configured sends the user to fix something that is
    already set up.

    Every instance has to answer for itself, though. Suppressing as soon as ONE
    of them has an override hides the others: an instance with no override
    resolves through the empty global and assigns nothing to everything it
    syncs, which is exactly the misconfiguration this check exists to report.

    Three ways an instance settles it: a valid profile override, an explicit
    "assign no profile", or being disabled, since a disabled instance never
    syncs. An install with no enabled instance at all is not settled: the
    setting is still on with nothing behind it, and that is worth saying.

    Never raises: a health check that throws takes the whole page with it.
    """
    try:
        from arr_instances.media_defaults import (
            instance_default_profile,
            read_media_defaults,
        )
        from arr_instances.repository import ArrInstanceRepository

        rows = list(ArrInstanceRepository(database).list(kind=kind, enabled_only=True))
        if not rows:
            return False

        for row in rows:
            has_override, profile = instance_default_profile(
                read_media_defaults(row.options)
            )
            if not has_override:
                return False
            if profile is None:
                # "assign no profile" is a decision, and it needs no profile.
                continue
            # A profile can be deleted after the override was saved, in which
            # case resolve_default_profile falls back to the global default, so
            # this check has to agree with it.
            if (
                database.execute(
                    select(TableLanguagesProfiles.profileId).where(
                        TableLanguagesProfiles.profileId == profile
                    )
                ).first()
                is None
            ):
                return False
        return True
    except Exception:
        logging.exception(
            "BAZARR could not read the per-instance default language profiles"
        )

    return False


def series_default_profile_is_missing():
    """The global series default is enabled but nothing supplies a profile."""
    if not settings.general.serie_default_enabled:
        return False
    if settings.general.serie_default_profile != "":
        return False
    return not _every_instance_settles_its_own_default("sonarr")


def movie_default_profile_is_missing():
    if not settings.general.movie_default_enabled:
        return False
    if settings.general.movie_default_profile != "":
        return False
    return not _every_instance_settles_its_own_default("radarr")


def sports_default_profile_is_missing():
    """The global sports default is enabled but nothing supplies a profile.

    Sports mirrors the series and movie checks, including the instance escape:
    an enabled Sportarr that carries its own override (or an explicit "assign no
    profile") settles it without the global.
    """
    if not settings.general.sports_default_enabled:
        return False
    if settings.general.sports_default_profile != "":
        return False
    return not _every_instance_settles_its_own_default("sportarr")


def get_health_issues():
    # this function must return a list of dictionaries consisting of to keys: object and issue
    health_issues = []

    # get Sonarr rootfolder issues
    if settings.general.use_sonarr:
        rootfolder = database.execute(
            select(
                TableShowsRootfolder.path,
                TableShowsRootfolder.accessible,
                TableShowsRootfolder.error,
            ).where(TableShowsRootfolder.accessible == 0)
        ).all()
        for item in rootfolder:
            health_issues.append(  # noqa: PERF401
                {
                    "object": path_mappings.path_replace(item.path),
                    "issue": item.error,
                }
            )

    # get Radarr rootfolder issues
    if settings.general.use_radarr:
        rootfolder = database.execute(
            select(
                TableMoviesRootfolder.path,
                TableMoviesRootfolder.accessible,
                TableMoviesRootfolder.error,
            ).where(TableMoviesRootfolder.accessible == 0)
        ).all()
        for item in rootfolder:
            health_issues.append(  # noqa: PERF401
                {
                    "object": path_mappings.path_replace_movie(item.path),
                    "issue": item.error,
                }
            )

    # get Sportarr rootfolder issues
    # sportarr/rootfolder.py already writes accessible and error per league
    # root; nothing read them, so a broken sports path mapping produced no
    # health issue and no status badge, and downloads just failed per event.
    if settings.general.use_sportarr:
        # Joined to the owner and filtered to enabled Sportarr instances. The
        # rows of a disabled instance survive, and mapping one below calls
        # path_replace_instance, whose sports owner lookup requires an enabled
        # instance and raises otherwise. Unfiltered, disabling an instance that
        # had an inaccessible root folder took down the whole health and badges
        # request rather than just hiding its issue.
        rootfolder = database.execute(
            select(
                TableSportsLeaguesRootfolder.path,
                TableSportsLeaguesRootfolder.accessible,
                TableSportsLeaguesRootfolder.error,
                TableSportsLeaguesRootfolder.arr_instance_id,
            )
            .join(
                TableArrInstances,
                TableSportsLeaguesRootfolder.arr_instance_id == TableArrInstances.id,
            )
            .where(
                TableSportsLeaguesRootfolder.accessible == 0,
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        ).all()
        health_issues.extend(
            {
                "object": path_mappings.path_replace_instance(
                    item.path, item.arr_instance_id, "sports"
                ),
                "issue": item.error,
            }
            for item in rootfolder
        )

    # get languages profiles duplicate ids issues when there's a cutoff set
    languages_profiles = database.execute(
        select(
            TableLanguagesProfiles.items,
            TableLanguagesProfiles.name,
            TableLanguagesProfiles.cutoff,
        )
    ).all()
    for languages_profile in languages_profiles:
        if not languages_profile.cutoff:
            # ignore profiles that don't have a cutoff set
            continue
        languages_profile_ids = []
        for items in json.loads(languages_profile.items):
            if items["id"] in languages_profile_ids:
                health_issues.append(
                    {
                        "object": languages_profile.name,
                        "issue": "This languages profile has duplicate IDs. You need to edit this profile"
                        " and make sure to select the proper cutoff if required.",
                    }
                )
                break
            else:
                languages_profile_ids.append(items["id"])

    # check if there's at least one languages profile created
    languages_profiles_count = database.execute(
        select(func.count(TableLanguagesProfiles.profileId))
    ).scalar()
    series_with_profile = database.execute(
        select(func.count(TableShows.sonarrSeriesId)).where(
            TableShows.profileId.is_not(None)
        )
    ).scalar()
    movies_with_profile = database.execute(
        select(func.count(TableMovies.radarrId)).where(
            TableMovies.profileId.is_not(None)
        )
    ).scalar()
    sports_with_profile = database.execute(
        select(func.count(TableSportsLeagues.id))
        .join(
            TableArrInstances,
            TableSportsLeagues.arr_instance_id == TableArrInstances.id,
        )
        .where(
            TableSportsLeagues.profileId.is_not(None),
            TableArrInstances.kind == "sportarr",
            TableArrInstances.enabled == 1,
        )
    ).scalar()
    default_series_profile_empty = series_default_profile_is_missing()
    default_movies_profile_empty = movie_default_profile_is_missing()
    default_sports_profile_empty = sports_default_profile_is_missing()
    if languages_profiles_count == 0:
        health_issues.append(
            {
                "object": "Missing languages profile",
                "issue": "You must create at least one languages profile and assign it to your content.",
            }
        )
    elif languages_profiles_count > 0 and (
        (
            settings.general.use_sonarr
            and series_with_profile == 0
            and default_series_profile_empty
        )
        or (
            settings.general.use_radarr
            and movies_with_profile == 0
            and default_movies_profile_empty
        )
        or (
            settings.general.use_sportarr
            and sports_with_profile == 0
            and default_sports_profile_empty
        )
    ):
        health_issues.append(
            {
                "object": "No assigned languages profile",
                "issue": "Although you have created at least one languages profile, you must assign it "
                "to your content.",
            }
        )

    health_issues.extend(_postprocessing_command_issues())
    health_issues.extend(translate_from_profile_issues())

    # A stored credential that will not decrypt is withheld from every
    # consumer, so the provider it belongs to stops authenticating with no
    # visible cause. The issue names the setting path, never the value.
    health_issues.extend(decrypt_failure_issues())
    # Credentials this boot replaced because their stored value would not
    # decrypt (the API key): nothing to re-enter, but the tools holding the
    # old value still have to be told.
    health_issues.extend(replaced_secret_issues())
    health_issues.extend(_host_allowlist_issues())
    health_issues.extend(_proxy_scheme_issues())
    health_issues.extend(_media_source_issues())

    return health_issues


def translate_from_profile_issues():
    """One line per profile that translates a language from another one while
    translation is unavailable, with the gate's reason.

    Those profiles still work: their missing languages fall back to the provider
    search, exactly as if the profile had no translate-from for them. The line
    exists so the owner can decide between fixing the translator and editing the
    profile, instead of wondering why nothing is being translated.
    """
    from subtitles.tools.translate.availability import translation_available

    availability = translation_available()
    if availability.available:
        return []

    issues = []
    profiles = database.execute(
        select(TableLanguagesProfiles.name, TableLanguagesProfiles.items)
    ).all()
    for profile in profiles:
        try:
            stored = json.loads(profile.items)
        except (TypeError, ValueError):
            continue
        # The settings page stores the profile's items as a bare list. An
        # object with an items key is read tolerantly, but nothing writes that
        # shape; treating it as the only one meant no profile was ever named.
        entries = stored.get("items") if isinstance(stored, dict) else stored
        if not isinstance(entries, list):
            continue
        if not any(
            isinstance(entry, dict) and entry.get("translate_from") for entry in entries
        ):
            continue
        issues.append(
            {
                "object": profile.name,
                "issue": f"This languages profile translates some languages from another one, "
                f"and translation is unavailable: {availability.reason}. Those languages "
                f"are searched on providers instead of being translated.",
            }
        )
    return issues


def _host_allowlist_issues():
    """The request-host check's items: the wildcard switch and refused hosts.

    Never raises: a health check that throws takes the whole page with it.
    """
    try:
        from app.host_allowlist import health_issues

        return health_issues()
    except Exception:
        logging.exception("BAZARR could not report the request-host health issues")
        return []


_MEDIA_SOURCE_STATUS_LABELS = {
    "partial": "Partial scan",
    "root_missing": "Folder unavailable",
    "error": "Scan failed",
}


def _media_source_issues():
    """Report enabled media source libraries whose latest scan did not finish cleanly.

    Never raises: a health check that throws takes the whole page with it.
    """
    try:
        from app.database import TableMediaSourceLibraries, TableMediaSources

        rows = database.execute(
            select(
                TableMediaSources.name.label("source_name"),
                TableMediaSourceLibraries.name.label("library_name"),
                TableMediaSourceLibraries.locator,
                TableMediaSourceLibraries.last_scan_status,
                TableMediaSourceLibraries.last_scan_message,
            )
            .join(
                TableMediaSources,
                TableMediaSourceLibraries.source_id == TableMediaSources.id,
            )
            .where(
                TableMediaSources.enabled == 1,
                TableMediaSourceLibraries.enabled == 1,
                TableMediaSourceLibraries.last_scan_status.in_(
                    tuple(_MEDIA_SOURCE_STATUS_LABELS)
                ),
            )
            .order_by(TableMediaSources.name, TableMediaSourceLibraries.id)
        ).all()
    except Exception:
        logging.exception("BAZARR could not report media source health issues")
        return []

    issues = []
    for row in rows:
        library_label = row.library_name or row.locator
        status_label = _MEDIA_SOURCE_STATUS_LABELS[row.last_scan_status]
        detail = (row.last_scan_message or "").strip()
        issues.append(
            {
                "object": f"{row.source_name}: {library_label}",
                "issue": f"{status_label}: {detail}" if detail else status_label,
            }
        )
    return issues


def _proxy_scheme_issues():
    """Report Socket.IO handshakes refused due to reverse-proxy scheme mismatch.

    Never raises: a health check that throws takes the whole page with it.
    """
    try:
        from app.proxy_monitor import scheme_mismatch_count

        mismatches = scheme_mismatch_count()
        if not mismatches:
            return []
        return [
            {
                "object": "Reverse proxy scheme not applied",
                "issue": (
                    f"{mismatches} Socket.IO connection(s) were refused because the browser uses "
                    "HTTPS while Bazarr received plain HTTP. Your reverse proxy is probably not "
                    "forwarding X-Forwarded-Proto from a trusted address. Add the IP address or "
                    "CIDR network of your proxy under Settings > General > Host > Trusted Proxy. "
                    "This count resets on restart or when Trusted Proxy is updated."
                ),
            }
        ]
    except Exception:
        logging.exception(
            "BAZARR could not report the reverse-proxy scheme health issues"
        )
        return []


def _postprocessing_command_issues():
    """A stored post-processing command that no longer runs is skipped on every
    download, so name it here rather than only in the log. One that is missing
    entirely is the same silent skip, so it gets its own line."""
    from arr_instances.subtitle_settings import read_subtitle_settings
    from utilities.post_processing import parse_postprocessing_command

    issues = []

    def unusable(command):
        if not isinstance(command, str) or not command.strip():
            return None
        try:
            parse_postprocessing_command(command)
            return None
        except ValueError as error:
            return str(error)

    def report(name, error):
        issues.append(
            {
                "object": name,
                "issue": f"{error}. Post-processing is skipped until the command is changed.",
            }
        )

    def report_blank(name):
        issues.append(
            {"object": name, "issue": "Post-processing is on with no command"}
        )

    global_command = settings.general.postprocessing_cmd
    global_error = unusable(global_command)
    global_reported = False
    if settings.general.use_postprocessing:
        if not isinstance(global_command, str) or not global_command.strip():
            report_blank("Post-processing command")
            global_reported = True
        elif global_error:
            report("Post-processing command", global_error)
            global_reported = True

    instances = database.execute(
        select(TableArrInstances.name, TableArrInstances.options)
        .where(TableArrInstances.enabled == 1)
        .order_by(TableArrInstances.id)
    ).all()
    for instance in instances:
        general = read_subtitle_settings(instance.options).get("general")
        if not (
            isinstance(general, dict)
            and ("postprocessing_cmd" in general or "use_postprocessing" in general)
        ):
            continue
        own = general.get("postprocessing_cmd")
        if own is None:
            command, inherited = settings.general.postprocessing_cmd, True
        else:
            command, inherited = own, own == settings.general.postprocessing_cmd
        enabled = general.get("use_postprocessing", settings.general.use_postprocessing)
        if not enabled:
            continue
        if not isinstance(command, str) or not command.strip():
            # An instance inheriting the missing global command is already
            # named by the global line above; one with its own blank command
            # is not, so it gets its own line.
            if not (
                inherited and settings.general.use_postprocessing and global_reported
            ):
                report_blank(f"Post-processing command for {instance.name}")
            continue
        error = unusable(command)
        if error is None:
            continue
        if inherited and settings.general.use_postprocessing and global_reported:
            # The global line above already names this command, and one line
            # is enough for it. An instance overriding the global command with
            # its own broken one is still named, and so is a second instance
            # with the same broken command: the health page did not name the
            # second owner before.
            continue
        report(f"Post-processing command for {instance.name}", error)
    return issues
