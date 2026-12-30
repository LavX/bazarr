# coding=utf-8

from apprise import Apprise, AppriseAsset, NotifyFormat
import logging
import re
from urllib.parse import quote

from .config import settings
from .database import (
    TableSettingsNotifier,
    TableEpisodes,
    TableShows,
    TableMovies,
    TableSportsEvents,
    TableSportsLeagues,
    database,
    insert,
    delete,
    select,
)
from arr_instances.resolution import scoped


# Notifier providers that accept `{bazarr_*}` placeholders in the URL and
# need the full media record's columns to expand them. Any other provider
# uses the URL verbatim, so the variable expansion + full-row fetch is
# pure overhead - notably TableEpisodes carries a large ffprobe_cache
# blob that we should not pull on every sub download for non-custom
# notifier deployments.
_CUSTOM_NOTIFIER_NAMES = frozenset({"Form", "XML", "JSON"})


def _has_custom_notifier(providers):
    """True iff any enabled provider is one of Form / XML / JSON, the
    only notifiers whose URL accepts `{bazarr_*}` placeholders."""
    return any(p.name in _CUSTOM_NOTIFIER_NAMES for p in providers)


def _format_year_suffix(year):
    """Render a `(year)` suffix only when the year is actually populated.
    Tracks the existing notification body shape so behaviour stays
    identical to the pre-refactor code."""
    if year in (None, "", "0"):
        return ""
    return f" ({year})"


def update_notifier():
    # define apprise object
    a = Apprise()

    # Retrieve all the details
    results = a.details()

    notifiers_added = []
    notifiers_kept = []

    notifiers_in_db = [
        row.name for row in database.execute(select(TableSettingsNotifier.name)).all()
    ]

    for x in results["schemas"]:
        if x["service_name"] not in notifiers_in_db:
            notifiers_added.append({"name": str(x["service_name"]), "enabled": 0})
            logging.debug(f"Adding new notifier agent: {x['service_name']}")  # noqa: G004
        else:
            notifiers_kept.append(x["service_name"])

    notifiers_to_delete = [
        item for item in notifiers_in_db if item not in notifiers_kept
    ]

    for item in notifiers_to_delete:
        database.execute(
            delete(TableSettingsNotifier).where(TableSettingsNotifier.name == item)
        )

    database.execute(
        insert(TableSettingsNotifier).values(notifiers_added).on_conflict_do_nothing()
    )


def get_notifier_providers():
    return database.execute(
        select(TableSettingsNotifier.name, TableSettingsNotifier.url).where(
            TableSettingsNotifier.enabled == 1,
            TableSettingsNotifier.url.is_not(None),
        )
    ).all()


def _has_notifier_plugins():
    try:
        from provider_hub.hooks.dispatch import has_active_plugins_of_kind
        from provider_hub.kinds import NOTIFIER

        return has_active_plugins_of_kind(NOTIFIER)
    except Exception:
        return False


def _has_any_notifier(providers):
    return bool(providers) or _has_notifier_plugins()


def send_notifications(
    sonarr_series_id, sonarr_episode_id, message, arr_instance_id=None
):
    # ``arr_instance_id`` (#156) scopes the media lookups to the OWNING instance.
    # In multi-instance the upstream ids (sonarrSeriesId/sonarrEpisodeId) are no
    # longer globally unique, so an unscoped lookup could expand the wrong
    # instance's title/path into a custom-notifier URL. None = legacy unscoped
    # path (single default instance), byte-identical to before.
    providers = get_notifier_providers()
    if not _has_any_notifier(providers):
        return

    # When no custom notifier is enabled, only the title/year/season/
    # episode/title fields land in the notification body - we MUST NOT
    # SELECT * on TableEpisodes (which includes the heavy ffprobe_cache
    # blob) just to throw the rest away. Review flagged this as a
    # noticeable cost on bulk subtitle ops.
    custom_notifier_used = _has_custom_notifier(providers)

    if custom_notifier_used:
        series = (
            database.execute(
                scoped(
                    select(TableShows).where(
                        TableShows.sonarrSeriesId == sonarr_series_id
                    ),
                    TableShows.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .first()
        )
        if not series:
            return
        series_title = series.title
        series_year = series.year
        series_imdb_id = series.imdbId
        series_tvdb_id = series.tvdbId
        episode = (
            database.execute(
                scoped(
                    select(TableEpisodes).where(
                        TableEpisodes.sonarrEpisodeId == sonarr_episode_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .first()
        )
        if not episode:
            return
        episode_season = episode.season
        episode_number = episode.episode
        episode_title = episode.title
        media_variables = {}
        media_variables.update(_build_media_variables(series, "series"))
        media_variables.update(_build_media_variables(episode, "episode"))
    else:
        series_row = database.execute(
            scoped(
                select(
                    TableShows.title,
                    TableShows.year,
                    TableShows.imdbId,
                    TableShows.tvdbId,
                ).where(TableShows.sonarrSeriesId == sonarr_series_id),
                TableShows.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not series_row:
            return
        series_title, series_year, series_imdb_id, series_tvdb_id = series_row
        episode_row = database.execute(
            scoped(
                select(
                    TableEpisodes.season, TableEpisodes.episode, TableEpisodes.title
                ).where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not episode_row:
            return
        episode_season, episode_number, episode_title = episode_row
        media_variables = None  # not consulted on this path

    series_year_suffix = _format_year_suffix(series_year)
    media_title = (
        f"{series_title}{series_year_suffix} - "
        f"S{episode_season:02d}E{episode_number:02d} - {episode_title}"
    )
    _send(
        providers,
        media_variables,
        media_title,
        message,
        _series_links(series_imdb_id, series_tvdb_id),
    )


def send_notifications_movie(radarr_id, message, arr_instance_id=None):
    # ``arr_instance_id`` (#156) scopes the lookup to the OWNING instance so a
    # colliding radarrId under another instance never leaks its metadata into a
    # custom-notifier URL. None = legacy unscoped path.
    providers = get_notifier_providers()
    if not _has_any_notifier(providers):
        return

    custom_notifier_used = _has_custom_notifier(providers)

    if custom_notifier_used:
        movie = (
            database.execute(
                scoped(
                    select(TableMovies).where(TableMovies.radarrId == radarr_id),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .first()
        )
        if not movie:
            return
        movie_title = movie.title
        movie_year = movie.year
        movie_tmdb_id = movie.tmdbId
        movie_imdb_id = movie.imdbId
        media_variables = _build_media_variables(movie, "movie")
    else:
        movie_row = database.execute(
            scoped(
                select(
                    TableMovies.title,
                    TableMovies.year,
                    TableMovies.tmdbId,
                    TableMovies.imdbId,
                ).where(TableMovies.radarrId == radarr_id),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not movie_row:
            return
        movie_title, movie_year, movie_tmdb_id, movie_imdb_id = movie_row
        media_variables = None  # not consulted on this path

    movie_year_suffix = _format_year_suffix(movie_year)
    _send(
        providers,
        media_variables,
        f"{movie_title}{movie_year_suffix}",
        message,
        _movie_links(movie_tmdb_id, movie_imdb_id),
    )


def send_notifications_sports(sports_event_id, message, arr_instance_id=None):
    # Mirrors send_notifications_movie. Scoped to the OWNING instance for the
    # same reason: sports event ids are per-instance, so an unscoped lookup
    # could expand another Sportarr's title into a custom-notifier URL.
    providers = get_notifier_providers()
    if not _has_any_notifier(providers):
        return

    custom_notifier_used = _has_custom_notifier(providers)

    if custom_notifier_used:
        event = (
            database.execute(
                scoped(
                    select(TableSportsEvents).where(
                        TableSportsEvents.id == sports_event_id
                    ),
                    TableSportsEvents.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .first()
        )
        if not event:
            return
        event_title = event.title
        league_title = _sports_league_title(event.league_id, arr_instance_id)
        media_variables = _build_media_variables(event, "sports")
    else:
        # Same reason the series/movies paths avoid SELECT *: the sports row
        # carries the heavy ffprobe_cache blob and the body needs two columns.
        event_row = database.execute(
            scoped(
                select(TableSportsEvents.title, TableSportsEvents.league_id).where(
                    TableSportsEvents.id == sports_event_id
                ),
                TableSportsEvents.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not event_row:
            return
        event_title, league_id = event_row
        league_title = _sports_league_title(league_id, arr_instance_id)
        media_variables = None  # not consulted on this path

    prefix = f"{league_title} - " if league_title else ""
    _send(providers, media_variables, f"{prefix}{event_title}", message)


def send_notifications_sports_league(league_id, message, arr_instance_id=None):
    """League-level sports notification, for syncs that found nothing missing.

    Mirrors ``send_notifications_sports`` at league granularity: the missing
    subtitle check runs per league on the sports sync path, so the notification
    names the league rather than one of its events. Scoped to the OWNING
    instance for the same reason the event variant is.
    """
    providers = get_notifier_providers()
    if not _has_any_notifier(providers):
        return

    custom_notifier_used = _has_custom_notifier(providers)

    if custom_notifier_used:
        league = (
            database.execute(
                scoped(
                    select(TableSportsLeagues).where(
                        TableSportsLeagues.id == league_id
                    ),
                    TableSportsLeagues.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .first()
        )
        if not league:
            return
        league_title = league.title
        media_variables = _build_media_variables(league, "sports")
    else:
        league_title = _sports_league_title(league_id, arr_instance_id)
        if not league_title:
            return
        media_variables = None  # not consulted on this path

    _send(providers, media_variables, league_title, message)


def send_notifications_source(source, message):
    """Notify for a source download using its own item and group."""
    providers = get_notifier_providers()
    if not _has_any_notifier(providers):
        return

    from media_sources.context import source_item_title

    variables = {}
    if _has_custom_notifier(providers):
        variables = {
            f"bazarr_source_{key}": value for key, value in vars(source).items()
        }

    label = source_item_title(source)
    if source.kind == "movie":
        label += _format_year_suffix(source.year)
    _send(providers, variables, label, message, _source_links(source))


def _movie_links(tmdb_id, imdb_id):
    """Metadata links matching Radarr notifications."""
    links = []
    if tmdb_id:
        links.append(("TMDb", f"https://www.themoviedb.org/movie/{tmdb_id}"))
    if imdb_id:
        links.append(("IMDb", f"https://www.imdb.com/title/{imdb_id}"))
        links.append(("Trakt", f"https://trakt.tv/movies/{imdb_id}"))
    return links


def _series_links(imdb_id, tvdb_id):
    """Metadata links matching Sonarr notifications (TVMaze is not stored by Bazarr)."""
    links = []
    if imdb_id:
        links.append(("IMDb", f"https://www.imdb.com/title/{imdb_id}"))
    if tvdb_id:
        links.append(("TVDb", f"https://www.thetvdb.com/?tab=series&id={tvdb_id}"))
        links.append(("Trakt", f"https://trakt.tv/search/tvdb/{tvdb_id}?id_type=show"))
    return links


def _source_links(source):
    """Metadata links for standalone media source items when ids are present."""
    kind = getattr(source, "kind", None)
    if kind == "movie":
        return _movie_links(
            getattr(source, "tmdb_id", None),
            getattr(source, "imdb_id", None),
        )
    if kind == "episode":
        return _series_links(
            getattr(source, "series_imdb_id", None),
            getattr(source, "series_tvdb_id", None),
        )
    return []


_SUBTITLE_ACTIONS = (
    (" subtitles manually downloaded from ", "Manually Downloaded"),
    (" subtitles upgraded from ", "Upgraded"),
    (" subtitles downloaded from ", "Downloaded"),
)
_SCORE_MARKER = " with a score of "
_UPLOAD_SUFFIX = " Subtitles manually uploaded."


def _is_score_number(value):
    if not value or value.count(".") > 1:
        return False
    return any(ch.isdigit() for ch in value) and all(
        ch.isdigit() or ch == "." for ch in value
    )


def _parse_subtitle_result(message):
    """Parse subtitle result messages produced by subtitles/processing.py in linear time."""
    if not isinstance(message, str) or not message.endswith("%."):
        return None
    for marker, action_title in _SUBTITLE_ACTIONS:
        language, sep, remainder = message.partition(marker)
        if not sep or not language.strip():
            continue
        provider, score_sep, score_tail = remainder.rpartition(_SCORE_MARKER)
        if not score_sep or not provider.strip():
            continue
        score = score_tail[:-2]
        if not _is_score_number(score):
            continue
        return action_title, language.strip(), provider.strip(), score
    return None


def _format_enhanced_notification(media_title, message, links=()):
    """Format a Radarr/Sonarr-style plain-text notification title and body."""
    title = "Bazarr - Notification"
    lines = [media_title] if media_title else []
    text = message if isinstance(message, str) else str(message)

    if text.startswith("There are no missing subtitles"):
        title = "Bazarr - No Missing Subtitles"
        lines.append(text)
    elif parsed := _parse_subtitle_result(text):
        action_title, language, provider, score = parsed
        title = f"Bazarr - Subtitle {action_title}"
        lines.extend(
            [
                f"Language: {language}",
                f"Provider: {provider}",
                f"Score: {score}%",
            ]
        )
    elif text.endswith(_UPLOAD_SUFFIX) and text[: -len(_UPLOAD_SUFFIX)].strip():
        title = "Bazarr - Subtitle Manually Uploaded"
        lines.append(f"Language: {text[: -len(_UPLOAD_SUFFIX)].strip()}")
    elif text:
        lines.append(text)

    lines.extend(f"{label}: {url}" for label, url in links)
    return title, "\n".join(lines)


def _send(providers, media_variables, media_title, message, links=()):
    asset = AppriseAsset(async_mode=False)
    apobj = Apprise(asset=asset)
    enhanced_enabled = bool(getattr(settings.general, "enhanced_notifications", False))
    enhanced = Apprise(asset=asset) if enhanced_enabled else None

    has_legacy = False
    has_enhanced = False
    for provider in providers:
        if provider.name in _CUSTOM_NOTIFIER_NAMES:
            # Machine-readable endpoints always keep the legacy payload
            apobj.add(_expand_notifier_url(provider.url, media_variables))
            has_legacy = True
        elif enhanced is not None:
            enhanced.add(provider.url)
            has_enhanced = True
        else:
            apobj.add(provider.url)
            has_legacy = True

    if has_legacy:
        apobj.notify(
            title="Bazarr notification",
            body=f"{media_title} : {message}",
        )

    if has_enhanced and enhanced is not None:
        title, body = _format_enhanced_notification(media_title, message, links)
        enhanced.notify(
            title=title,
            body=body,
            body_format=NotifyFormat.TEXT,
        )

    try:
        from provider_hub.hooks.dispatch import dispatch_notifier_plugins

        plugin_title, plugin_body = _format_enhanced_notification(
            media_title, message, links
        )
        dispatch_notifier_plugins(
            title=plugin_title,
            message=plugin_body,
            media={"title": media_title},
            links=links,
        )
    except Exception:
        logging.debug("Could not dispatch notifier plugins", exc_info=True)


def _sports_league_title(league_id, arr_instance_id=None):
    if league_id is None:
        return None
    return database.execute(
        scoped(
            select(TableSportsLeagues.title).where(TableSportsLeagues.id == league_id),
            TableSportsLeagues.arr_instance_id,
            arr_instance_id,
        )
    ).scalar()


def _build_media_variables(record, prefix):
    if record is None or not prefix:
        return {}

    return {f"bazarr_{prefix}_{key}": value for key, value in record.to_dict().items()}


def _expand_notifier_url(url, media_variables):
    if url is None or not media_variables:
        return url

    # Looks for {bazarr_*} placeholders in the URL string
    placeholder_pattern = re.compile(r"\{(bazarr_[A-Za-z0-9_]+)\}")

    def replace(match):
        key = match.group(1)
        if key not in media_variables:
            return ""

        value = media_variables[key]
        if value is None:
            return ""

        return quote(str(value), safe="")

    return placeholder_pattern.sub(replace, url)
