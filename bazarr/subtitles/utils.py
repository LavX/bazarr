# coding=utf-8
# fmt: off

import logging
import os
import json

from urllib.parse import unquote

from subliminal import Video
from subzero.language import Language
from subzero.video import parse_video
from guessit.jsonutils import GuessitEncoder
from subliminal_patch.score import MAX_SCORES, DEFAULT_SCORES

from app.config import settings
from languages.custom_lang import CustomLanguage
from app.database import get_profiles_list

from .refiners import registered as registered_refiners


def upload_fake_score(media_type, local_score):
    """Score recorded for a hand upload: the local score when it is above 0,
    otherwise the full scale of the media type."""
    full = MAX_SCORES['episode' if media_type == 'series' else 'movie']
    return round(full * local_score / 100) if local_score > 0 else full


def get_video(path, title, sceneName, providers=None, media_type="movie", context=None, cancel=None, source=None):
    """
    Construct `Video` instance
    :param path: path to video
    :param title: series/movie title
    :param sceneName: sceneName
    :param providers: provider list for selective hashing
    :param media_type: movie/series
    :param source: the context of a media source item, which replaces the arr lookups
    :return: `Video` instance
    """
    if source is not None:
        if context is not None:
            raise ValueError('A source item cannot be combined with a sports context')
        return _get_source_video(path, title, sceneName, providers, source)
    if media_type == 'sports':
        from sportarr.video import get_sports_video
        return get_sports_video(path, title, sceneName, providers, context, cancel)
    if context is not None:
        raise ValueError('Sports context requires sports media type')
    hints = {"title": title, "type": "movie" if media_type == "movie" else "episode"}

    try:
        logging.debug(f'BAZARR guessing video object using video file path: {path}')  # noqa: G004
        skip_hashing = settings.general.skip_hashing
        video = parse_video(path, hints=hints, skip_hashing=skip_hashing, dry_run=False, providers=providers)
        if sceneName != "None":
            # Refine the video object using the sceneName. A scene name we can't parse
            # (e.g. a URL-encoded release title from some indexers) must never discard the
            # good on-disk parse and abort the search (LavX/bazarr#198): _parse_scenename_video
            # returns None on failure so we keep the video parsed from the file path.
            scenename_video = _parse_scenename_video(sceneName, os.path.splitext(path)[1], hints)
            if scenename_video is not None:
                refine_video_with_scenename(initial_video=video, scenename_video=scenename_video)
                sync_original_series_from_scenename(initial_video=video, scenename_video=scenename_video,
                                                    media_type=media_type)
                logging.debug('BAZARR resulting video object once refined using scene name: %s',
                              json.dumps(vars(video), cls=GuessitEncoder, indent=4, ensure_ascii=False))

        for key, refiner in registered_refiners.items():
            logging.debug("Running refiner: %s", key)
            refiner(path, video)

        logging.debug('BAZARR is using these video object properties: %s', json.dumps(vars(video),
                                                                                      cls=GuessitEncoder, indent=4,
                                                                                      ensure_ascii=False))
        return video

    except Exception as error:
        logging.exception("BAZARR Error (%s) trying to get video information for this file: %s", error, path)


def _get_source_video(path, title, sceneName, providers, source):
    """The `Video` of a source item: parsed from the path, then filled from the item's context. The arr
    refiners are skipped, since for a file an arr also holds they would read the arr row. AniDB and AniList
    still run for episodes, and a sports event runs no registered refiner at all."""
    from media_sources.refiner import refine_from_source

    is_episode = source.kind == 'episode'
    hints = {"title": title, "type": "episode" if is_episode else "movie"}
    try:
        logging.debug('BAZARR guessing video object for a source item using its path: %s', path)
        fallback = dict(type=hints['type'], title=title or source.title)
        if is_episode:
            fallback.update(season=source.season, episode=source.episode)
        video = parse_video(path, hints=hints, skip_hashing=settings.general.skip_hashing, dry_run=False,
                            providers=providers, fallback_guess=fallback)
        if sceneName and sceneName != "None":
            scenename_video = _parse_scenename_video(sceneName, os.path.splitext(path)[1], hints)
            if scenename_video is not None:
                refine_video_with_scenename(initial_video=video, scenename_video=scenename_video)
                sync_original_series_from_scenename(
                    initial_video=video,
                    scenename_video=scenename_video,
                    media_type="series" if is_episode else "movie",
                )
        video.source_context = source
        refine_from_source(path, video, source)
        if source.kind != "sports_event":
            plugin_refiner = registered_refiners.get("plugin_metadata")
            if plugin_refiner is not None:
                plugin_refiner(path, video)
        if is_episode and video.episode is not None:
            for key in ("anidb", "anilist"):
                refiner = registered_refiners.get(key)
                if refiner is not None:
                    refiner(path, video)
        return video
    except Exception as error:
        logging.exception("BAZARR Error (%s) trying to get video information for this file: %s", error, path)


def _parse_scenename_video(scene_name, extension, hints):
    """Parse a scene name into a Video for refinement, degrading gracefully.

    Some indexers store a URL-encoded release title as the scene name (e.g.
    ``Rick%20and%20Morty%20S09E02%20...``). guessit can't make sense of that and
    subliminal raises, which previously bubbled up and made ``get_video`` return None,
    discarding the good on-disk parse and aborting subtitle search (LavX/bazarr#198).
    Try the scene name as-is, then URL-decoded; if both fail, return None so the caller
    keeps the video parsed from the on-disk filename.
    """
    candidates = [scene_name]
    decoded = unquote(scene_name)
    if decoded != scene_name:
        candidates.append(decoded)

    last_error = None
    for candidate in candidates:
        scenename_with_extension = candidate + extension
        try:
            logging.debug('BAZARR guessing video object using scene name: %s', scenename_with_extension)
            return parse_video(scenename_with_extension, hints=hints, dry_run=True)
        except Exception as error:
            last_error = error

    logging.warning("BAZARR could not parse the scene name %r (%s); falling back to the on-disk "
                    "filename for subtitle search", scene_name, last_error)
    return None


def _get_download_code3(subtitle):
    custom = CustomLanguage.from_value(subtitle.language, "language")
    if custom is None:
        return subtitle.language.alpha3
    return custom.alpha3


def _get_lang_obj(alpha3):
    sub = CustomLanguage.from_value(alpha3, "alpha3")
    if sub is None:
        return Language(alpha3)

    return sub.subzero_language()


def _get_scores(media_type, min_movie=None, min_ep=None):
    series = "series" == media_type
    handler = DEFAULT_SCORES['episode'] if series else DEFAULT_SCORES['movie']

    max_score = MAX_SCORES['episode' if series else 'movie']

    min_movie = max_score / 2 if min_movie is None else min_movie
    min_ep = 2/3 * max_score if min_ep is None else min_ep
    min_score = int(min_ep if series else min_movie)

    return (
        max_score * min_score / 100,
        max_score,
        handler.keys(),
    )


def get_ban_list(profile_id):
    if profile_id:
        profile = get_profiles_list(profile_id)
        if profile:
            return {'must_contain': profile['mustContain'] or [],
                    'must_not_contain': profile['mustNotContain'] or []}
    return None


def refine_video_with_scenename(initial_video, scenename_video):
    for key, value in vars(scenename_video).items():
        if value and getattr(initial_video, key, None) in [None, (), {}, []]:
            setattr(initial_video, key, value)
    return initial_video


def sync_original_series_from_scenename(initial_video: Video, scenename_video: Video, media_type: str) -> Video:
    """Take ``original_series`` from the scene name for episodes.

    ``original_series`` is ``False`` whenever the file name carries a year, so a year found in a renamed path
    (for example ``Series (2025) - S01E01``) disables the year-less release match even though the release name
    has no year. The scene name is the release name, so it decides this flag. ``year`` itself is left untouched
    and keeps coming from the path or database.

    :param initial_video: video built from the file path, updated in place.
    :param scenename_video: video built from the scene name.
    :param media_type: ``"movie"`` or ``"series"``. Movies are not changed.
    :return: the updated ``initial_video``.
    """
    if media_type == "movie" or not initial_video or not scenename_video:
        return initial_video
    if not hasattr(scenename_video, "original_series"):
        return initial_video
    setattr(initial_video, "original_series", getattr(scenename_video, "original_series"))
    return initial_video
