# coding=utf-8
import ast
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import os
import pickle
import re
from stat import S_ISREG

from app.config import settings
from app.database import (
    TableArrInstances,
    TableEpisodes,
    TableMovies,
    TableSportsEvents,
    database,
    update,
    select,
)
from arr_instances.resolution import scoped
from languages.custom_lang import CustomLanguage
from languages.get_languages import (
    language_from_alpha2,
    language_from_alpha3,
    alpha3_from_alpha2,
    alpha3_from_alpha3b,
)
from utilities.path_mappings import path_mappings

from knowit.api import know, KnowitException


# knowit derives a subtitle track's hearing-impaired flag from the track title
# (via trakit) but has no equivalent rule for forced tracks, so an encode that
# labels a track title="Forced" while leaving disposition.forced=0 is read as a
# plain track. Mirror the title heuristic here so those tracks are stored as
# forced. See https://github.com/LavX/bazarr/issues/162
# Match the word "forced" delimited by anything that is not a letter, so
# space-, bracket-, dash- and underscore-separated titles ("English Forced",
# "[Forced]", "English_Forced") all match, while "enforced"/"reinforced" do not.
_FORCED_TITLE_RE = re.compile(r"(?<![a-z])forced(?![a-z])", re.IGNORECASE)
# Titles like "Non-Forced" / "Not Forced" / "Non_Forced" / "Unforced" distinguish
# a full track from the forced-only one and must NOT be treated as forced.
_NEGATED_FORCED_RE = re.compile(
    r"(?<![a-z])(?:non|not|un)[\s_-]*forced(?![a-z])", re.IGNORECASE
)


def _title_is_forced(title):
    text = title or ""
    if _NEGATED_FORCED_RE.search(text):
        return False
    return bool(_FORCED_TITLE_RE.search(text))


def alpha3_from_language_value(language):
    """Alpha3 code from a knowit/ffprobe language value, or None.

    knowit normally yields a babelfish Language object, but replayed metadata
    caches can hand the language through as a bare string. A string is accepted
    only when it is exactly a known three-letter code, and it is normalized to
    the terminological alpha3 (ger -> deu) so indexing, extraction and scoring
    all see the same code a Language object would have produced.
    """
    if hasattr(language, "alpha3"):
        return language.alpha3
    if isinstance(language, str):
        code = language.strip().lower()
        if code == "und":
            # Not in the languages table, but a Language("und") object returns
            # it, so the string form must resolve the same way.
            return code
        return alpha3_from_alpha3b(code)
    return None


def _handle_alpha3(detected_language: dict):
    language = detected_language.get("language")
    alpha3 = alpha3_from_language_value(language)

    if alpha3 is None:
        return None

    custom = CustomLanguage.from_value(alpha3, "official_alpha3")

    if not custom:
        return alpha3

    # language_found needs a Language object; a bare string code can only be
    # matched through the track name.
    found = custom.language_found(language) if hasattr(language, "alpha3") else False
    if not found:
        found = custom.ffprobe_found(detected_language)

    if found:
        logging.debug("Custom embedded language found: %s", custom.name)
        return custom.alpha3

    return alpha3


def embedded_track_language(track, und_default_language=None):
    """The language the indexer files this track under, or None to ignore it.

    One place for the two rules that decide whether an in-container subtitle
    exists as far as Bazarr is concerned, because indexing and extraction both
    have to reach the same answer. When they disagree the user is offered a
    track that can never be extracted, or gets a different track than the one
    they picked, and neither says anything in the log.

    Commentary is excluded by title: it is a different programme, not a
    different language, and translating it produces confident nonsense. A track
    with no language of its own takes the configured undefined-language default
    when there is one, and is otherwise not a subtitle we can name.
    """
    name = (track.get("name") or "").lower()
    if "commentary" in name:
        return None

    if "language" in track:
        language = _handle_alpha3(track)
        if language is None:
            # A language tag that exists but cannot be parsed is not the same
            # as no tag at all: the undefined-language default must not claim
            # it, and silence here would hide the drop.
            logging.debug(
                "BAZARR unusable embedded subtitle track language, ignoring: %s",
                track.get("language"),
            )
        return language
    return und_default_language or None


def embedded_subs_reader(
    file,
    file_size,
    episode_file_id=None,
    movie_file_id=None,
    use_cache=True,
    arr_instance_id=None,
    *,
    sports_event_id=None,
):
    sports = {"sports_event_id": sports_event_id} if sports_event_id is not None else {}
    data = parse_video_metadata(
        file,
        file_size,
        episode_file_id,
        movie_file_id,
        use_cache=use_cache,
        arr_instance_id=arr_instance_id,
        **sports,
    )
    # None is a read that failed (no file, no parser binary, a probe error), not
    # a file without tracks. Raise so the indexer keeps what it stored before.
    if data is None:
        raise OSError(f"Could not read the embedded subtitle tracks of {file}")
    return embedded_subtitles_from_metadata(data)


class EmbeddedSubtitleTrack(list):
    """A 4- or 5-element embedded track entry that also carries its 0-based stream index.

    Subclasses ``list`` so callers and tests comparing or unpacking the entry as
    ``[language, forced, hi, codec]`` (or with trailing title) stay unchanged while
    indexers read ``track.stream_index`` without changing the function signature.
    """

    def __init__(self, values, *, stream_index=None):
        super().__init__(values)
        self.stream_index = stream_index


def embedded_subtitles_from_metadata(data):
    und_default_language = alpha3_from_alpha2(
        settings.general.default_und_embedded_subtitles_lang
    )

    subtitles_list = []

    if not data:
        return subtitles_list

    cache_provider = None
    if "ffprobe" in data and data["ffprobe"] and "subtitle" in data["ffprobe"]:
        cache_provider = "ffprobe"
    elif "mediainfo" in data and data["mediainfo"] and "subtitle" in data["mediainfo"]:
        cache_provider = "mediainfo"

    if cache_provider:
        for stream_index, detected_language in enumerate(
            data[cache_provider]["subtitle"]
        ):
            name = detected_language.get("name", "").lower()
            language = embedded_track_language(detected_language, und_default_language)
            if not language:
                logging.debug("Ignoring embedded subtitle track: %s", name or "unnamed")
                continue

            forced = detected_language.get("forced", False) or _title_is_forced(name)
            hearing_impaired = detected_language.get("hearing_impaired", False)
            codec = detected_language.get("format")  # or None
            title = (detected_language.get("name") or "").strip() or None
            entry = [language, forced, hearing_impaired, codec]
            if title:
                entry.append(title)
            subtitles_list.append(
                EmbeddedSubtitleTrack(entry, stream_index=stream_index)
            )

    return subtitles_list


def audio_languages_from_metadata(data, file):
    """Audio track languages from an already-parsed metadata blob.

    Split out of embedded_audio_reader so a caller that has just parsed the
    file (the sports indexer does, to read embedded subtitles) can derive the
    audio languages from the same blob instead of probing a second time.

    Returns language NAMES, not ISO codes: get_audio_profile_languages resolves
    entries by name, and handing it a code makes it return code2 None.
    """
    audio_list = []

    if not data:
        return audio_list

    cache_provider = None
    if "ffprobe" in data and data["ffprobe"] and "audio" in data["ffprobe"]:
        cache_provider = "ffprobe"
    elif "mediainfo" in data and data["mediainfo"] and "audio" in data["mediainfo"]:
        cache_provider = "mediainfo"

    if cache_provider:
        for detected_language in data[cache_provider]["audio"]:
            if "language" not in detected_language:
                audio_list.append(None)
                continue

            alpha3 = _handle_alpha3(detected_language)
            if alpha3 is None:
                logging.error(
                    f"Cannot identify audio track language for this file: {file}. Value detected is "  # noqa: G004
                    f"{detected_language['language']}."
                )
                continue

            language = language_from_alpha3(alpha3)

            if language not in audio_list:
                audio_list.append(language)

    return audio_list


def embedded_audio_reader(
    file,
    file_size,
    episode_file_id=None,
    movie_file_id=None,
    use_cache=True,
    arr_instance_id=None,
    *,
    sports_event_id=None,
):
    sports = {"sports_event_id": sports_event_id} if sports_event_id is not None else {}
    data = parse_video_metadata(
        file,
        file_size,
        episode_file_id,
        movie_file_id,
        use_cache=use_cache,
        arr_instance_id=arr_instance_id,
        **sports,
    )
    return audio_languages_from_metadata(data, file)


def subtitles_sync_references(
    subtitles_path,
    sonarr_episode_id=None,
    radarr_movie_id=None,
    arr_instance_id=None,
    sports_event_id=None,
    source_item=None,
):
    references_dict = {
        "audio_tracks": [],
        "embedded_subtitles_tracks": [],
        "external_subtitles_tracks": [],
    }
    data = None

    if source_item is not None:
        from media_sources.analysis import local_stat, probe_item

        _, media_data = source_item
        stat = local_stat(media_data.path)
        if stat is not None:
            data, _ = probe_item(media_data, stat)
        # The file may have no probes yet. Its indexed sidecars are still references.
        data = data or {"ffprobe": {"audio": []}}
    elif sports_event_id:
        # Without this branch the manual sync dialog opened on a sports event
        # with an empty reference list, so the audio track and embedded
        # subtitle track pickers had nothing to offer. parse_video_metadata has
        # taken a sports_event_id all along; nothing passed one.
        media_data = database.execute(
            scoped(
                select(
                    TableSportsEvents.path,
                    TableSportsEvents.file_size,
                    TableSportsEvents.file_id,
                    TableSportsEvents.subtitles,
                    TableSportsEvents.arr_instance_id,
                )
                # Joined to an ENABLED sportarr owner, the way
                # resolve_subtitle_path is: the sports mapping below has no
                # global fallback and raises for a disabled or missing owner,
                # and this function has no caller that catches it, so an event
                # whose instance was disabled answered 500 instead of an empty
                # reference list.
                .join(
                    TableArrInstances,
                    TableSportsEvents.arr_instance_id == TableArrInstances.id,
                )
                .where(
                    TableSportsEvents.id == sports_event_id,
                    TableArrInstances.kind == "sportarr",
                    TableArrInstances.enabled == 1,
                ),
                TableSportsEvents.arr_instance_id,
                arr_instance_id,
            )
        ).first()

        if not media_data:
            return references_dict

        if arr_instance_id is None:
            arr_instance_id = media_data.arr_instance_id
        mapped_path = path_mappings.path_replace_instance(
            media_data.path, arr_instance_id, "sports"
        )

        data = parse_video_metadata(
            mapped_path,
            media_data.file_size,
            None,
            None,
            use_cache=True,
            arr_instance_id=arr_instance_id,
            sports_event_id=sports_event_id,
        )
    elif sonarr_episode_id:
        media_data = database.execute(
            scoped(
                select(
                    TableEpisodes.path,
                    TableEpisodes.file_size,
                    TableEpisodes.episode_file_id,
                    TableEpisodes.subtitles,
                ).where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).first()

        if not media_data:
            return references_dict

        mapped_path = path_mappings.path_replace(media_data.path)

        data = parse_video_metadata(
            mapped_path,
            media_data.file_size,
            media_data.episode_file_id,
            None,
            use_cache=True,
            arr_instance_id=arr_instance_id,
        )
    elif radarr_movie_id:
        media_data = database.execute(
            scoped(
                select(
                    TableMovies.path,
                    TableMovies.file_size,
                    TableMovies.movie_file_id,
                    TableMovies.subtitles,
                ).where(TableMovies.radarrId == radarr_movie_id),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        ).first()

        if not media_data:
            return references_dict

        mapped_path = path_mappings.path_replace_movie(media_data.path)

        data = parse_video_metadata(
            mapped_path,
            media_data.file_size,
            None,
            media_data.movie_file_id,
            use_cache=True,
            arr_instance_id=arr_instance_id,
        )

    if not data:
        return references_dict

    cache_provider = None
    if "ffprobe" in data and data["ffprobe"]:
        cache_provider = "ffprobe"
    elif "mediainfo" in data and data["mediainfo"]:
        cache_provider = "mediainfo"

    if cache_provider:
        if "audio" in data[cache_provider]:
            track_id = 0
            for detected_language in data[cache_provider]["audio"]:
                name = (
                    detected_language.get("name", "").replace("(", "").replace(")", "")
                )

                if "language" not in detected_language:
                    language = "Undefined"
                else:
                    alpha3 = _handle_alpha3(detected_language)
                    language = language_from_alpha3(alpha3) if alpha3 else "Undefined"

                references_dict["audio_tracks"].append(
                    {"stream": f"a:{track_id}", "name": name, "language": language}
                )

                track_id += 1

        if "subtitle" in data[cache_provider]:
            track_id = 0
            bitmap_subs = ["dvd", "pgs"]
            for detected_language in data[cache_provider]["subtitle"]:
                if any(
                    [
                        x in detected_language.get("name", "").lower()
                        for x in bitmap_subs
                    ]
                ):
                    # skipping bitmap based subtitles
                    track_id += 1
                    continue

                name = (
                    detected_language.get("name", "").replace("(", "").replace(")", "")
                )

                if "language" not in detected_language:
                    language = "Undefined"
                else:
                    alpha3 = _handle_alpha3(detected_language)
                    language = language_from_alpha3(alpha3) if alpha3 else "Undefined"

                forced = detected_language.get("forced", False) or _title_is_forced(
                    name
                )
                hearing_impaired = detected_language.get("hearing_impaired", False)

                references_dict["embedded_subtitles_tracks"].append(
                    {
                        "stream": f"s:{track_id}",
                        "name": name,
                        "language": language,
                        "forced": forced,
                        "hearing_impaired": hearing_impaired,
                    }
                )

                track_id += 1

        if source_item is not None:
            from media_sources.subtitle_tools import (
                SourceToolError,
                indexed_sidecar,
                indexed_subtitles,
            )

            source, item = source_item
            for code, path in indexed_subtitles(item):
                if path == subtitles_path:
                    continue
                try:
                    indexed_sidecar(source, item, path=path)
                except SourceToolError:
                    continue
                language = languages_from_colon_seperated_string(code)
                references_dict["external_subtitles_tracks"].append(
                    {
                        "name": os.path.basename(path),
                        "path": path,
                        "language": language["language"],
                        "forced": language["forced"],
                        "hearing_impaired": language["hi"],
                    }
                )
            return references_dict

        # The stored subtitle paths are arr-side, the reference handed back to
        # the sync engine has to be local, so both directions are needed. Named
        # per media type rather than inlined as ternaries: a third media type
        # made the ternary chain unreadable, and the movie branch had been
        # reversing the path it hands out instead of mapping it to local.
        if sports_event_id:

            def to_stored(value):
                return path_mappings.path_replace_reverse_instance(
                    value, arr_instance_id, "sports"
                )

            def to_local(value):
                return path_mappings.path_replace_instance(
                    value, arr_instance_id, "sports"
                )
        elif sonarr_episode_id:
            to_stored = path_mappings.path_replace_reverse
            to_local = path_mappings.path_replace
        else:
            to_stored = path_mappings.path_replace_reverse_movie
            to_local = path_mappings.path_replace_movie

        try:
            parsed_subtitles = ast.literal_eval(media_data.subtitles)
        except ValueError:
            pass
        else:
            reversed_subtitles_path = to_stored(subtitles_path)
            for subtitles in parsed_subtitles:
                if subtitles[1] and subtitles[1] != reversed_subtitles_path:
                    language_dict = languages_from_colon_seperated_string(subtitles[0])
                    references_dict["external_subtitles_tracks"].append(
                        {
                            "name": os.path.basename(subtitles[1]),
                            "path": to_local(subtitles[1]),
                            "language": language_dict["language"],
                            "forced": language_dict["forced"],
                            "hearing_impaired": language_dict["hi"],
                        }
                    )
                else:
                    # excluding subtitles that is going to be synced from the external subtitles list
                    continue

    return references_dict


def parse_video_metadata(
    file,
    file_size,
    episode_file_id=None,
    movie_file_id=None,
    use_cache=True,
    arr_instance_id=None,
    *,
    sports_event_id=None,
):
    """
    This function return the video file properties as parsed by knowit using ffprobe or mediainfo using the cached
    value by default.

    @type file: string
    @param file: Properly mapped path of a video file
    @type file_size: int
    @param file_size: File size in bytes of the video file
    @type episode_file_id: int or None
    @param episode_file_id: episode ID of the video file from Sonarr (or None if it's a movie)
    @type movie_file_id: int or None
    @param movie_file_id: movie ID of the video file from Radarr (or None if it's an episode)
    @type use_cache: bool
    @param use_cache:
    @type arr_instance_id: int or None
    @param arr_instance_id: the instance that owns the media (#156). The file ids come from
        the arr server, so two instances can hand out the same one for different files; without
        this the cache read can return the other instance's stream list and the write can
        overwrite its row. None means no filter, which is what a single-instance install passes.

    @rtype: dict or None
    @return: return a dictionary including the video file properties as parsed by ffprobe or mediainfo
    """

    if sports_event_id is not None:
        if episode_file_id is not None or movie_file_id is not None:
            raise ValueError("Sports probes cannot include episode or movie file IDs")
        from subtitles.indexer.sports import parse_sports_video_metadata

        return parse_sports_video_metadata(
            sports_event_id, arr_instance_id, use_cache, file=file
        )

    # Define default data keys value
    data = {
        "ffprobe": {},
        "mediainfo": {},
        "file_id": episode_file_id or movie_file_id,
        "file_size": file_size,
    }

    embedded_subs_parser = settings.general.embedded_subtitles_parser

    if use_cache:
        # Get the actual cache value form database
        if episode_file_id:
            cache_key = database.execute(
                scoped(
                    select(TableEpisodes.ffprobe_cache).where(
                        TableEpisodes.episode_file_id == episode_file_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
        elif movie_file_id:
            cache_key = database.execute(
                scoped(
                    select(TableMovies.ffprobe_cache).where(
                        TableMovies.movie_file_id == movie_file_id
                    ),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
        else:
            cache_key = None

        # check if we have a value for that cache key
        try:
            # Unpickle ffprobe cache
            cached_value = pickle.loads(cache_key.ffprobe_cache)
        except Exception:
            # No cached value available, we'll parse the file
            pass
        else:
            # Check if file size and file id matches and if so, we return the cached value if available for the
            # desired parser
            if cached_value["file_size"] == file_size and cached_value["file_id"] in [
                episode_file_id,
                movie_file_id,
            ]:
                if (
                    embedded_subs_parser in cached_value
                    and cached_value[embedded_subs_parser]
                ):
                    return cached_value
                else:
                    # no valid cache
                    pass
            else:
                # cache must be renewed
                pass

    # if not, we retrieve the metadata from the file
    from utilities.binaries import get_binary

    ffprobe_path = mediainfo_path = None
    if embedded_subs_parser == "ffprobe":
        ffprobe_path = get_binary("ffprobe")
    elif embedded_subs_parser == "mediainfo":
        mediainfo_path = get_binary("mediainfo")

    video_path = file
    if (
        settings.general.enable_strm_support
        and file.lower().endswith(".strm")
        and os.path.exists(file)
    ):
        try:
            with open(file, "r") as f:
                content = f.read().strip()
                if content:
                    video_path = content
                    logging.debug(f"Stream URL extracted from .strm file: {video_path}")  # noqa: G004
        except PermissionError:
            pass
        except Exception:
            logging.exception(f"Failed to read content of .strm file: {file}")  # noqa: G004

    # see if file exists and is readable (perhaps offline or denied)
    if not video_path.lower().startswith("http") and not _ensure_local_video_readable(
        video_path
    ):
        return None

    # if we have ffprobe available
    if ffprobe_path:
        try:
            data["ffprobe"] = know(
                video_path=video_path,
                context={"provider": "ffmpeg", "ffmpeg": ffprobe_path},
            )
        except KnowitException as e:
            logging.error(
                f"BAZARR ffprobe cannot analyze this video file {file}. Could it be corrupted? {e}"  # noqa: G004
            )
            return None
    # or if we have mediainfo available
    elif mediainfo_path:
        try:
            data["mediainfo"] = know(
                video_path=video_path,
                context={"provider": "mediainfo", "mediainfo": mediainfo_path},
            )
        except KnowitException as e:
            logging.error(
                f"BAZARR mediainfo cannot analyze this video file {file}. Could it be corrupted? {e}"  # noqa: G004
            )
            return None
    # else, we warn user of missing binary
    else:
        logging.error(
            "BAZARR require ffmpeg/ffprobe or mediainfo, please install it and make sure to choose it in "
            "Settings-->Subtitles."
        )
        return None

    # knowit answers {} when the selected provider cannot load. That is a read
    # that failed, not a file without tracks, so it is neither cached nor returned.
    if not data[embedded_subs_parser]:
        logging.error(
            f"BAZARR {embedded_subs_parser} returned nothing for this video file {file}"  # noqa: G004
        )
        return None

    # we write to db the result and return the newly cached ffprobe dict
    if episode_file_id:
        database.execute(
            scoped(
                update(TableEpisodes)
                .values(ffprobe_cache=pickle.dumps(data, pickle.HIGHEST_PROTOCOL))
                .where(TableEpisodes.episode_file_id == episode_file_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        )
    elif movie_file_id:
        database.execute(
            scoped(
                update(TableMovies)
                .values(ffprobe_cache=pickle.dumps(data, pickle.HIGHEST_PROTOCOL))
                .where(TableMovies.movie_file_id == movie_file_id),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        )
    return data


_permission_error_sink: ContextVar[dict[str, str | None] | None] = ContextVar(
    "video_analyzer_permission_errors", default=None
)


@contextmanager
def capture_permission_errors(errors=None):
    """Collect paths denied with PermissionError while reading media in this scope."""
    sink = {} if errors is None else errors
    token = _permission_error_sink.set(sink)
    try:
        yield sink
    finally:
        _permission_error_sink.reset(token)


def record_permission_error(path, detail=None):
    sink = _permission_error_sink.get()
    if sink is not None and path:
        sink.setdefault(path, detail)


def was_permission_denied(path):
    sink = _permission_error_sink.get()
    return sink is not None and path in sink


def _identity_hint():
    if hasattr(os, "geteuid") and hasattr(os, "getegid"):
        return f" (uid={os.geteuid()}, gid={os.getegid()})"
    return ""


def _log_permission_denied(display_path, error):
    detail = error.strerror or str(error)
    record_permission_error(display_path, detail)
    logging.error(
        "BAZARR cannot read video file %s: %s. Check file permissions and the user and group Bazarr+ runs as%s.",
        display_path,
        detail,
        _identity_hint(),
    )


def _ensure_local_video_readable(video_path):
    if not os.path.exists(video_path):
        try:
            os.stat(video_path)
        except PermissionError as error:
            _log_permission_denied(video_path, error)
            return False
        except (OSError, ValueError):
            pass
        logging.error(f'Video file "{video_path}" cannot be found for analysis')  # noqa: G004
        return False
    try:
        info = os.stat(video_path)
    except PermissionError as error:
        _log_permission_denied(video_path, error)
        return False
    except (OSError, ValueError):
        # Leave other errors (including tests that stub os.path.exists) to the probe.
        return True
    if not S_ISREG(info.st_mode):
        return True
    try:
        with open(video_path, "rb"):
            pass
    except PermissionError as error:
        _log_permission_denied(video_path, error)
        return False
    except (OSError, ValueError):
        pass
    return True


def languages_from_colon_seperated_string(lang):
    splitted_language = lang.split(":")
    language = language_from_alpha2(splitted_language[0])
    forced = hi = False
    if len(splitted_language) > 1:
        if splitted_language[1] == "forced":
            forced = True
        elif splitted_language[1] == "hi":
            hi = True
    return {"language": language, "forced": forced, "hi": hi}
