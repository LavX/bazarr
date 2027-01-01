# coding=utf-8

import logging
import os
from contextlib import nullcontext
import sys

from flask_restx import Resource, Namespace, reqparse, fields, marshal
from sqlalchemy.exc import OperationalError

from app.database import (
    TableArrInstances,
    TableShows,
    TableEpisodes,
    TableMovies,
    TableSportsEvents,
    database,
    is_indexed_subtitle_path,
    select,
)
from sportarr.subtitles import sports_manual_operation
from arr_instances.resolution import scoped
from languages.get_languages import alpha3_from_alpha2
from utilities.path_mappings import path_mappings
from utilities.security_guards import subtitle_path_within_area
from utilities.video_analyzer import subtitles_sync_references
from subtitles.tools.subsyncer import SubSyncer  # noqa: F401
from subtitles.tools.subsync_engines import (
    apply_mode_best_effort,
    is_sync_engine_output,
    is_sync_stream_reference,
)
from subtitles.tools.translate.availability import translation_available
from subtitles.tools.translate.main import pin_translation, translate_subtitles_file
from subtitles.tools.translate.pick import pin_value
from subtitles.tools.translate.batch import extract_embedded_subtitle
from subtitles.tools.mods import apply_subtitle_mods
from subtitles.indexer.series import store_subtitles
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.score_override import set_score_override
from subtitles.sync import sync_subtitles
from app.config import settings, empty_values, get_array_from
from app.event_handler import event_stream
from api.queued_job import queued_job_response
from api.swaggerui import job_queued_model


from ..utils import authenticate

api_ns_subtitles = Namespace(
    "Subtitles", description="Apply mods/tools on external subtitles"
)


@api_ns_subtitles.route("subtitles")
class Subtitles(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "subtitlesPath", type=str, required=True, help="External subtitles file path"
    )
    get_request_parser.add_argument(
        "sonarrEpisodeId", type=int, required=False, help="Sonarr Episode ID"
    )
    get_request_parser.add_argument(
        "radarrMovieId", type=int, required=False, help="Radarr Movie ID"
    )
    get_request_parser.add_argument(
        "sportsEventId", type=int, required=False, help="Local sports event id"
    )
    get_request_parser.add_argument(
        "sourceItemId", type=int, help="Local media source item id"
    )
    get_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr/Radarr/Sportarr instance id",
    )

    audio_tracks_data_model = api_ns_subtitles.model(
        "audio_tracks_data_model",
        {
            "stream": fields.String(),
            "name": fields.String(),
            "language": fields.String(),
        },
    )

    embedded_subtitles_data_model = api_ns_subtitles.model(
        "embedded_subtitles_data_model",
        {
            "stream": fields.String(),
            "name": fields.String(),
            "language": fields.String(),
            "forced": fields.Boolean(),
            "hearing_impaired": fields.Boolean(),
        },
    )

    external_subtitles_data_model = api_ns_subtitles.model(
        "external_subtitles_data_model",
        {
            "name": fields.String(),
            "path": fields.String(),
            "language": fields.String(),
            "forced": fields.Boolean(),
            "hearing_impaired": fields.Boolean(),
        },
    )

    get_response_model = api_ns_subtitles.model(
        "SubtitlesGetResponse",
        {
            "audio_tracks": fields.Nested(audio_tracks_data_model),
            "embedded_subtitles_tracks": fields.Nested(embedded_subtitles_data_model),
            "external_subtitles_tracks": fields.Nested(external_subtitles_data_model),
        },
    )

    @authenticate
    @api_ns_subtitles.response(200, "Success")
    @api_ns_subtitles.response(401, "Not Authenticated")
    @api_ns_subtitles.doc(parser=get_request_parser)
    def get(self):
        """Return available audio and embedded subtitles tracks with external subtitles. Used for manual subsync
        modal"""
        args = self.get_request_parser.parse_args()
        subtitlesPath = args.get("subtitlesPath")
        episodeId = args.get("sonarrEpisodeId", None)
        movieId = args.get("radarrMovieId", None)
        sportsEventId = args.get("sportsEventId", None)
        arr_instance_id = args.get("arr_instance_id")
        source_id = args.get("sourceItemId")
        if source_id is not None:
            from media_sources.subtitle_tools import (
                SourceToolError,
                indexed_sidecar,
                tool_item,
            )

            if any(value is not None for value in (episodeId, movieId, sportsEventId)):
                return "Source and Arr media identifiers cannot be combined", 400
            try:
                source, item = tool_item(source_id, arr_instance_id)
                subtitle = indexed_sidecar(source, item, path=subtitlesPath)
            except SourceToolError as error:
                return str(error), error.status
            result = subtitles_sync_references(
                subtitles_path=subtitle.path, source_item=(source, item)
            )
            return marshal(result, self.get_response_model, envelope="data")

        result = subtitles_sync_references(
            subtitles_path=subtitlesPath,
            sonarr_episode_id=episodeId,
            radarr_movie_id=movieId,
            sports_event_id=sportsEventId,
            arr_instance_id=arr_instance_id,
        )

        return marshal(result, self.get_response_model, envelope="data")

    patch_request_parser = reqparse.RequestParser()
    patch_request_parser.add_argument(
        "action",
        type=str,
        required=True,
        help='Action from ["sync", "translate" or mods name]',
    )
    patch_request_parser.add_argument(
        "language", type=str, required=True, help="Language code2"
    )
    patch_request_parser.add_argument(
        "path",
        type=str,
        required=False,
        help="Subtitles file path (empty for embedded tracks)",
    )
    patch_request_parser.add_argument(
        "from_language",
        type=str,
        required=False,
        help="Source language code2 (required when path is empty, i.e. embedded track)",
    )
    patch_request_parser.add_argument(
        "from_hi",
        type=str,
        required=False,
        help='HI flag of the embedded source track from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "from_forced",
        type=str,
        required=False,
        help='Forced flag of the embedded source track from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "type",
        type=str,
        required=True,
        help='Media type from ["episode", "movie", "sports", "source"]',
    )
    patch_request_parser.add_argument(
        "id",
        type=int,
        required=True,
        help="Upstream episode or movie ID, local sports event ID, or source item ID",
    )
    patch_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr/Radarr/Sportarr instance id",
    )
    patch_request_parser.add_argument(
        "forced",
        type=str,
        required=False,
        help='Forced subtitles from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "hi", type=str, required=False, help='HI subtitles from ["True", "False"]'
    )
    patch_request_parser.add_argument(
        "original_format",
        type=str,
        required=False,
        help='Use original subtitles format from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "reference",
        type=str,
        required=False,
        help="Reference to use for sync from video file track number (a:0) or some "
        "subtitles file path",
    )
    patch_request_parser.add_argument(
        "max_offset_seconds",
        type=str,
        required=False,
        help="Maximum offset seconds to allow",
    )
    patch_request_parser.add_argument(
        "no_fix_framerate",
        type=str,
        required=False,
        help='Don\'t try to fix framerate from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "gss",
        type=str,
        required=False,
        help='Use Golden-Section Search from ["True", "False"]',
    )
    patch_request_parser.add_argument(
        "output_mode",
        type=str,
        required=False,
        help='Output mode from ["overwrite", "keep_all"]',
    )
    patch_request_parser.add_argument(
        "enabled_engines",
        type=str,
        required=False,
        help="Comma-separated sync engines to use",
    )
    patch_request_parser.add_argument(
        "connection_id",
        type=int,
        required=False,
        help="Translate only: the id of one back end of the new translator to run the job on, with no failover",
    )
    patch_request_parser.add_argument(
        "engine_id",
        type=int,
        required=False,
        help="Translate only: the id of one engine with no back ends to run the job on (not with connection_id)",
    )
    patch_request_parser.add_argument(
        "codec",
        type=str,
        required=False,
        help="Codec the embedded track's row shows (extract picks between same-language tracks by it)",
    )
    patch_request_parser.add_argument(
        "stream_index",
        type=int,
        required=False,
        help="0-based container subtitle stream index the embedded track's row shows",
    )
    patch_request_parser.add_argument(
        "plugin_id",
        type=str,
        required=False,
        help="Plugin ID for post_process or plugin_action",
    )
    patch_request_parser.add_argument(
        "action_id",
        type=str,
        required=False,
        help="Plugin-contributed action ID for plugin_action",
    )
    patch_request_parser.add_argument(
        "option_id",
        type=str,
        required=False,
        help="Optional plugin-contributed option ID for plugin_action",
    )
    patch_request_parser.add_argument(
        "params",
        type=str,
        required=False,
        help="Optional JSON object of plugin parameters",
    )

    # Its own name: models register by name and the last wins, and series and
    # movies answer with {job_id, session} under theirs. Not every answer here
    # carries a session or a path, so neither is required.
    patch_job_model = api_ns_subtitles.model(
        "SubtitleJobQueued",
        {
            **job_queued_model,
            "session": fields.String(
                description="The backend run that owns the job, which job ids restart with. "
                "Sent by the translate, extract and OCR answers; the sync and "
                "subtitle mod answers carry the job id alone."
            ),
            "path": fields.String(
                description="Embedded track extraction or OCR only: the file the job will write."
            ),
        },
    )

    @authenticate
    @api_ns_subtitles.doc(parser=patch_request_parser)
    @api_ns_subtitles.response(204, "Movie or sports sync/translation accepted")
    @api_ns_subtitles.response(
        202,
        "Episode sync, translate or subtitle mod, or an embedded track tool, queued as a job",
        patch_job_model,
    )
    @api_ns_subtitles.response(401, "Not Authenticated")
    @api_ns_subtitles.response(
        400,
        "Unknown media type or generated sync output files cannot be synchronized again",
    )
    @api_ns_subtitles.response(
        404, "Episode/movie not found or subtitles file not indexed"
    )
    @api_ns_subtitles.response(409, "Unable to edit subtitles file. Check logs.")
    @api_ns_subtitles.response(
        415,
        "The embedded track is image-based and the tool needs text, or OCR cannot read it",
    )
    @api_ns_subtitles.response(500, "Subtitles file not found. Path mapping issue?")
    @api_ns_subtitles.response(501, "OCR is not available on this installation")
    def patch(self):
        """Apply mods/tools on external subtitles"""
        args = self.patch_request_parser.parse_args()
        action = args.get("action")

        # The gate refuses before anything else a translate can do. A sports
        # translate extracts its embedded track inside this request, into the
        # persistent extracted_subs directory, so a closed gate must not run
        # the extractor, and it must not lose to the missing-file error for a
        # request it refuses anyway.
        pin = None
        if action == "translate":
            try:
                pin = pin_value(args.get("connection_id"), args.get("engine_id"))
            except ValueError as exc:
                return str(exc), 400
            availability = (
                translation_available(pin=pin)
                if pin is not None
                else translation_available()
            )
            if not availability.available:
                return availability.reason, 409

        language = args.get("language")
        subtitles_path = args.get("path") or ""
        user_supplied_path = bool(subtitles_path.strip())
        media_type = args.get("type")
        id = args.get("id")
        arr_instance_id = args.get("arr_instance_id")
        forced = True if args.get("forced") == "True" else False
        hi = True if args.get("hi") == "True" else False

        if media_type not in ("episode", "movie", "sports", "source"):
            return "Unknown media type", 400

        if action == "extract" and subtitles_path:
            return "Extract to file works on an embedded track, which has no path.", 400
        if action == "ocr" and subtitles_path:
            return (
                "OCR to text works on an embedded image-based track, which has no path.",
                400,
            )
        if media_type == "source" and not subtitles_path and action != "translate":
            return _embedded_track_action(
                action, args, language, hi, forced, media_type, id, arr_instance_id
            )
        if media_type == "source":
            return _source_subtitle_action(
                args, subtitles_path, language, hi, forced, pin
            )

        # Embedded track (empty path), anything but translate: Extract to file,
        # OCR to text, or a tool that runs on the extracted file next to the video.
        if not subtitles_path and action != "translate":
            return _embedded_track_action(
                action, args, language, hi, forced, media_type, id, arr_instance_id
            )

        # Embedded track: path is absent/empty, the subtitle comes out of the
        # video container into {config_dir}/extracted_subs/.
        # An embedded text track is extracted into this cache-only path: only
        # the translated file lands next to the video. An image track (PGS or
        # VobSub) named by its codec is read with OCR first, and that SRT does
        # land next to the video as an ordinary subtitle, because the user asked
        # for the OCR by choosing "Translate from" on that row.
        # Episodes and movies extract inside the queued translation job, so this
        # request returns at once; ffmpeg takes seconds per track. A sports
        # translation binds its source file into the profile operation before
        # it is queued, so sports still extracts here.
        # The extracted_subs/ directory is intentionally persistent.
        embedded_source = None
        ocr_source = False
        if not subtitles_path and action == "translate":
            from_language_arg = args.get("from_language")
            if not from_language_arg:
                return (
                    "from_language is required when path is empty (embedded track)",
                    400,
                )
            if len(from_language_arg) != 2 or not alpha3_from_alpha2(from_language_arg):
                return "from_language must be a valid alpha2 language code", 400

            # The hi/forced args describe the OUTPUT subtitle. The source embedded
            # track to extract can be a different variant (e.g. translating a normal
            # subtitle from the HI English track), so honour from_hi/from_forced when
            # the caller sends them and fall back to the output flags otherwise (the
            # direct-embedded-translate path where source == output).
            from_hi_arg = args.get("from_hi")
            from_forced_arg = args.get("from_forced")
            source_hi = (from_hi_arg == "True") if from_hi_arg is not None else hi
            source_forced = (
                (from_forced_arg == "True") if from_forced_arg is not None else forced
            )

            # Resolve the video path from the DB using the media ID
            if media_type == "sports":
                sports_stmt = scoped(
                    select(TableSportsEvents.path, TableSportsEvents.arr_instance_id)
                    # Joined to an ENABLED sportarr owner: the mapping below
                    # has no global fallback and raises for a disabled one,
                    # which left this handler answering 500 where the row is
                    # simply not reachable. Defaulting the owner id is not
                    # enough on its own.
                    .join(
                        TableArrInstances,
                        TableSportsEvents.arr_instance_id == TableArrInstances.id,
                    )
                    .where(
                        TableSportsEvents.id == id,
                        TableArrInstances.kind == "sportarr",
                        TableArrInstances.enabled == 1,
                    ),
                    TableSportsEvents.arr_instance_id,
                    arr_instance_id,
                )
                sports_meta = database.execute(sports_stmt).first()
                if not sports_meta:
                    return "Sports event not found", 404
                # Take the owner off the row when the caller did not send one,
                # for the same reason the metadata lookup below does: the
                # sports mapping has no global fallback and needs an enabled
                # owner, so an unset arr_instance_id raised out of the handler.
                arr_instance_id = arr_instance_id or sports_meta.arr_instance_id
                # The owning instance's mapping, like the non-embedded sports
                # branch below: extraction reverses this path with
                # path_replace_reverse_instance, and the two only round-trip
                # when the same mapping made both.
                embedded_video_path = path_mappings.path_replace_instance(
                    sports_meta.path, arr_instance_id, "sports"
                )
            elif media_type == "episode":
                ep_stmt = scoped(
                    select(TableEpisodes.path).where(
                        TableEpisodes.sonarrEpisodeId == id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
                ep_meta = database.execute(ep_stmt).first()
                if not ep_meta:
                    return "Episode not found", 404
            else:
                mv_stmt = scoped(
                    select(TableMovies.path).where(TableMovies.radarrId == id),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
                mv_meta = database.execute(mv_stmt).first()
                if not mv_meta:
                    return "Movie not found", 404

            from subtitles.indexer.entries import normalize_stream_index
            from subtitles.tools.embedded_streams import is_ocr_codec

            source_codec = (args.get("codec") or "").strip().lower() or None
            source_stream_index = normalize_stream_index(args.get("stream_index"))
            ocr_source = is_ocr_codec(source_codec)
            if media_type == "sports":
                if ocr_source:
                    # A sports translation binds its source file into the
                    # profile operation before it is queued, so the source has
                    # to exist at this point. Reading it with OCR is a job, so
                    # the user reads the track first (OCR to text works on a
                    # sports event) and translates the SRT that lands.
                    return (
                        "Translating from an image-based track is not available for sports events. "
                        "Read the track with OCR to text first, then translate the subtitle it writes.",
                        400,
                    )
                extracted = extract_embedded_subtitle(
                    embedded_video_path,
                    from_language_arg,
                    media_type,
                    hi=source_hi,
                    forced=source_forced,
                    arr_instance_id=arr_instance_id,
                    codec=source_codec,
                    stream_index=source_stream_index,
                )
                if not extracted:
                    return (
                        "Could not extract embedded subtitle: codec may be bitmap (PGS/VobSub) "
                        "or the language track was not found",
                        400,
                    )
                subtitles_path = extracted
            else:
                # The job extracts from video_path, which the metadata lookup
                # below maps with the owning instance's mapping: extraction
                # reverses it with path_replace_reverse_instance, and the two
                # only round-trip when the same mapping made both.
                embedded_source = {
                    "language": from_language_arg,
                    "hi": source_hi,
                    "forced": source_forced,
                }
                if source_codec:
                    embedded_source["codec"] = source_codec
                if source_stream_index is not None:
                    embedded_source["stream_index"] = source_stream_index
                if ocr_source:
                    from subtitles.tools.ocr.tesseract import UNAVAILABLE, ocr_available

                    if not ocr_available():
                        return UNAVAILABLE, 501
                    refusal = _refuse_unreadable_ocr_source(
                        media_type,
                        id,
                        arr_instance_id,
                        from_language_arg,
                        source_hi,
                        source_forced,
                        source_codec,
                    )
                    if refusal:
                        return refusal

        if (
            user_supplied_path
            and media_type in ("episode", "movie")
            and not is_indexed_subtitle_path(subtitles_path, session=database)
        ):
            return "Subtitles file is not indexed by Bazarr", 404

        if (
            media_type != "sports"
            and embedded_source is None
            and (not subtitles_path or not os.path.exists(subtitles_path))
        ):
            return "Subtitles file not found. Path mapping issue?", 500

        if action == "sync" and is_sync_engine_output(subtitles_path):
            return "Generated sync output files cannot be synchronized again.", 400

        if media_type == "sports":
            # The manual toolbox was unreachable for sports: this endpoint fell
            # through to the movie branch and answered "Movie not found" for a
            # perfectly valid sports event.
            sports_metadata_stmt = scoped(
                select(
                    TableSportsEvents.path,
                    TableSportsEvents.subtitles,
                    TableSportsEvents.league_id,
                    TableSportsEvents.arr_instance_id,
                )
                # Same enabled-owner join as the sync lookup above, and for the
                # same reason: the sports path mapping refuses a disabled owner
                # by raising, which surfaces as a 500 rather than a 404.
                .join(
                    TableArrInstances,
                    TableSportsEvents.arr_instance_id == TableArrInstances.id,
                )
                .where(
                    TableSportsEvents.id == id,
                    TableArrInstances.kind == "sportarr",
                    TableArrInstances.enabled == 1,
                ),
                TableSportsEvents.arr_instance_id,
                arr_instance_id,
            )
            metadata = database.execute(sports_metadata_stmt).first()

            if not metadata:
                return "Sports event not found", 404

            # Take the owner off the row when the caller did not send one.
            # arr_instance_id is optional on this parser and scoped() is a
            # no-op for None, so the row was found and then the sports mapping,
            # which requires an enabled owner, raised ValueError out of the
            # handler as a 500. The local event id already identifies the row
            # uniquely, so the row's own owner is the right one, and every
            # sports branch in content.py, editor.py and download.py resolves
            # it this way. Binding it here also fixes the owner that the
            # sports operation, sync and translate guards below compare
            # against.
            arr_instance_id = arr_instance_id or metadata.arr_instance_id

            video_path = path_mappings.path_replace_instance(
                metadata.path, arr_instance_id, "sports"
            )
            if user_supplied_path:
                subtitles_path = path_mappings.path_replace_instance(
                    subtitles_path, arr_instance_id, "sports"
                )
        elif media_type == "episode":
            metadata_stmt = scoped(
                select(
                    TableEpisodes.path,
                    TableEpisodes.sonarrSeriesId,
                    TableEpisodes.subtitles,
                    TableEpisodes.season,
                    TableEpisodes.episode,
                    TableShows.imdbId,
                    TableShows.tvdbId,
                )
                .join(TableShows)
                .where(TableEpisodes.sonarrEpisodeId == id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
            metadata = database.execute(metadata_stmt).first()

            if not metadata:
                return "Episode not found", 404

            # The owning instance's mapping again, for the same reason the
            # extraction branch above uses it: everything downstream (sync,
            # translation, mods, the re-index) resolves this path against the
            # instance that owns the media, and a global mapping here points at
            # another instance's library whenever the two differ.
            video_path = path_mappings.path_replace_instance(
                metadata.path, arr_instance_id, "episode"
            )
        else:
            metadata_stmt = scoped(
                select(
                    TableMovies.path,
                    TableMovies.subtitles,
                    TableMovies.imdbId,
                    TableMovies.tmdbId,
                ).where(TableMovies.radarrId == id),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
            metadata = database.execute(metadata_stmt).first()

            if not metadata:
                return "Movie not found", 404

            video_path = path_mappings.path_replace_instance(
                metadata.path, arr_instance_id, "movie"
            )

        # Path-traversal containment (#GHSA): a user-supplied subtitle path must
        # stay where Bazarr stores subtitles for this video (alongside it / a
        # subfolder under it / the configured absolute custom folder). The
        # embedded-track branch sets a server-generated path (user_supplied_path
        # is False) and is intentionally exempt.
        if user_supplied_path and not subtitle_path_within_area(
            subtitles_path,
            video_path,
            subfolder_mode=settings.general.subfolder,
            custom_subfolder=settings.general.subfolder_custom,
        ):
            return "Subtitle path is outside the media library.", 403

        if media_type == "sports":
            if user_supplied_path:
                indexed_paths = {
                    os.path.realpath(
                        path_mappings.path_replace_instance(
                            entry[1], arr_instance_id, "sports"
                        )
                    )
                    for entry in get_array_from(metadata.subtitles)
                    if len(entry) >= 2 and entry[1]
                }
                if os.path.realpath(subtitles_path) not in indexed_paths:
                    return "Subtitle path does not belong to the sports event.", 403
            if not subtitles_path or not os.path.exists(subtitles_path):
                return "Subtitles file not found. Path mapping issue?", 500

        if action == "sync":
            reference = args.get("reference")
            if not _is_valid_sync_reference(
                reference, video_path, media_type, arr_instance_id
            ):
                return "Reference subtitles file is not indexed by Bazarr", 404
            try:

                def postprocess_callback():
                    return postprocess_subtitles(
                        subtitles_path,
                        video_path,
                        media_type,
                        metadata,
                        id,
                        arr_instance_id=arr_instance_id,
                    )

                # Sports publishes under an owned boundary that pins the file
                # signature, so an operation that started before a resync
                # replaced the recording cannot write over the new file.
                sports_op = (
                    sports_manual_operation(id, arr_instance_id)
                    if media_type == "sports"
                    else nullcontext((None, None, None, None))
                )
                with (
                    sports_op as (
                        sports_context,
                        sports_validate,
                        sports_guard,
                        sports_path,
                    )
                ):
                    if media_type == "sports":
                        video_path = sports_path
                    job_id = sync_subtitles(
                        video_path=video_path,
                        srt_path=subtitles_path,
                        srt_lang=language,
                        hi=hi,
                        forced=forced,
                        percent_score=0,  # make sure to always sync when requested manually
                        reference=args.get("reference")
                        if args.get("reference") not in empty_values
                        else video_path,
                        # Fall back to None (not the global value) so an unset Max
                        # Offset resolves the owning instance's per-instance override
                        # inside sync_subtitles (#227), mirroring enabled_engines below.
                        max_offset_seconds=args.get("max_offset_seconds")
                        if args.get("max_offset_seconds") not in empty_values
                        else None,
                        no_fix_framerate=args.get("no_fix_framerate") == "True",
                        gss=args.get("gss") == "True",
                        output_mode=args.get("output_mode")
                        if args.get("output_mode") not in empty_values
                        else None,
                        enabled_engines=args.get("enabled_engines")
                        if args.get("enabled_engines") not in empty_values
                        else None,
                        sonarr_series_id=metadata.sonarrSeriesId
                        if media_type == "episode"
                        else None,
                        sonarr_episode_id=id if media_type == "episode" else None,
                        radarr_id=id if media_type == "movie" else None,
                        force_sync=True,
                        # Sports finalizes the verified output paths inside sync,
                        # including partial results from a cancelled engine run.
                        callback=postprocess_callback
                        if media_type != "sports"
                        else None,
                        # Thread the owning instance (#156) so the subsync
                        # original-language lookup reads the exact owner, not the
                        # default-preferred instance on an upstream-id collision.
                        arr_instance_id=arr_instance_id,
                        # Sports runs the same owned publication boundary
                        # the provider path uses; the other two pass None
                        # and keep their existing behaviour untouched.
                        context=sports_context,
                        validate=sports_validate,
                        publication_guard=sports_guard,
                        return_job_id=media_type == "episode",
                    )
                if media_type == "episode":
                    return {"job_id": job_id or None}, 202
            except OSError:
                return "Unable to edit subtitles file. Check logs.", 409
        elif action == "translate":
            dest_language = language
            # from_language may be pre-set by the embedded track extraction branch above
            from_language = args.get("from_language") or None

            if from_language and (
                len(from_language) != 2 or not alpha3_from_alpha2(from_language)
            ):
                return "from_language must be a valid alpha2 language code", 400

            if not from_language and metadata.subtitles:
                subtitles_list = get_array_from(metadata.subtitles)
                subtitles_filename = os.path.basename(subtitles_path)

                for subtitle_entry in subtitles_list:
                    if len(subtitle_entry) >= 2 and subtitle_entry[1] is not None:
                        db_subtitle_filename = os.path.basename(subtitle_entry[1])
                        if db_subtitle_filename == subtitles_filename:
                            # Remove any suffix (e.g., :hi, :forced) from language code
                            from_language = subtitle_entry[0].split(":")[0]
                            break

            if not from_language or not alpha3_from_alpha2(from_language):
                from_language = subtitles_lang_from_filename(subtitles_path)
            if not from_language or not alpha3_from_alpha2(from_language):
                return "Invalid source language code", 400

            try:
                # A sports translation publishes under the owned boundary and
                # carries no native media metadata; translate_subtitles_file
                # refuses one without a bound operation, so this request used
                # to be accepted and then die inside the queued job.
                sports_operation = None
                if media_type == "sports":
                    from sportarr.profile_hooks import manual_translation_operation

                    sports_operation = manual_translation_operation(
                        id,
                        arr_instance_id,
                        subtitles_path,
                        dest_language,
                        from_language=from_language,
                        forced=forced,
                        hi=hi,
                    )
                # A translation that reads an image track with OCR is one of
                # the OCR jobs: one at a time, and the check and the queueing
                # are one step, as for OCR to text and the mass OCR.
                reads_with_ocr = embedded_source is not None and ocr_source
                if reads_with_ocr:
                    from subtitles.tools.embedded_ocr import (
                        BUSY,
                        ocr_job_waiting_or_running,
                        ocr_queue_lock,
                    )

                    queue_lock = ocr_queue_lock()
                else:
                    queue_lock = nullcontext()
                with queue_lock:
                    if reads_with_ocr and ocr_job_waiting_or_running():
                        return BUSY, 409
                    # A manual pick is recorded on the job first, and the request below joins it.
                    pin_translation(
                        video_path,
                        subtitles_path,
                        dest_language,
                        forced,
                        hi,
                        embedded_source,
                        pin,
                    )
                    job_id = translate_subtitles_file(
                        video_path=video_path,
                        source_srt_file=subtitles_path,
                        from_lang=from_language,
                        to_lang=dest_language,
                        forced=forced,
                        hi=hi,
                        media_type=media_type,
                        sonarr_series_id=metadata.sonarrSeriesId
                        if media_type == "episode"
                        else None,
                        sonarr_episode_id=id if media_type == "episode" else None,
                        radarr_id=id if media_type == "movie" else None,
                        metadata=None if media_type == "sports" else metadata,
                        arr_instance_id=arr_instance_id,
                        sports_operation=sports_operation,
                        embedded_source=embedded_source,
                    )
                if media_type == "episode":
                    return queued_job_response(job_id or None), 202
            except ValueError as exc:
                return str(exc), 409
            except OSError:
                return "Unable to edit subtitles file. Check logs.", 409
        elif action in ("post_process", "plugin_action"):
            return _queue_patch_plugin_action(
                args=args,
                action=action,
                media_type=media_type,
                media_id=id,
                arr_instance_id=arr_instance_id,
                subtitles_path=subtitles_path,
                language=language,
                hi=hi,
                forced=forced,
            )
        else:
            # Queued, like sync and translate above: a mod rewrites the file and
            # re-indexes the media, which used to hold this request, and its
            # failures answered 409, which nothing on the client reported. The
            # job raises with the reason instead, so it lands on the standard
            # failed path.
            job_id = apply_subtitle_mods(
                language=language,
                subtitle_path=subtitles_path,
                mods=[action],
                video_path=video_path,
                media_type=media_type,
                media_id=id,
                # Resolve keep-lyrics against the owning instance (#227).
                arr_instance_id=arr_instance_id,
                # Checked above for this request, and again when the job runs.
                require_within_area=bool(user_supplied_path),
            )
            return {"job_id": job_id or None}, 202

        return "", 204


def _is_valid_sync_reference(reference, video_path, media_type, arr_instance_id):
    """Validate a sync reference: stream spec (a:N/s:N), the media video, or an indexed subtitle."""
    if not reference or reference in empty_values:
        return True
    if is_sync_stream_reference(reference):
        return True
    if not isinstance(reference, str):
        return False
    resolved_ref = reference
    if media_type == "sports":
        try:
            resolved_ref = path_mappings.path_replace_instance(
                reference, arr_instance_id, "sports"
            )
        except ValueError:
            return False
    if not isinstance(resolved_ref, str):
        return False
    if isinstance(video_path, str) and (
        resolved_ref == video_path
        or os.path.realpath(resolved_ref) == os.path.realpath(video_path)
    ):
        return True
    return is_indexed_subtitle_path(resolved_ref, session=database)


def _queue_patch_plugin_action(
    *,
    args,
    action,
    media_type,
    media_id,
    arr_instance_id,
    subtitles_path,
    language,
    hi,
    forced,
):
    import json
    from app.jobs_queue import jobs_queue
    from provider_hub import contributions, plugin_host
    from provider_hub.traits import is_installation_active_and_enabled

    plugin_id = str(args.get("plugin_id") or "").strip()
    if not plugin_id:
        return "plugin_id is required.", 400
    row = plugin_host.installation(plugin_id)
    if not is_installation_active_and_enabled(plugin_id, row):
        return f"Plugin '{plugin_id}' is not active.", 404
    raw_params = args.get("params")
    params = {}
    if raw_params:
        try:
            parsed = json.loads(raw_params)
            if not isinstance(parsed, dict):
                return "params must be a JSON object.", 400
            params = parsed
        except ValueError:
            return "params must be valid JSON.", 400
    action_id = str(args.get("action_id") or "").strip() or None
    option_id = str(args.get("option_id") or "").strip() or None
    lookup_id = action_id or option_id
    contribs = contributions.get_plugin_contributions(plugin_id)
    default_op = "process" if action == "post_process" else None
    matched_action = None
    for bucket in ("subtitle_actions", "media_actions"):
        for item in contribs.get(bucket) or ():
            if lookup_id and item.get("id") == lookup_id:
                matched_action = item
                break
            if not lookup_id and default_op and item.get("op") == default_op:
                matched_action = item
                break
        if matched_action is not None:
            break
    if matched_action is None and not action_id and option_id:
        for opts in (contribs.get("selectable_options") or {}).values():
            for item in opts or ():
                if item.get("id") == option_id:
                    matched_action = item
                    break
            if matched_action is not None:
                break
    if matched_action is None:
        return "Unknown plugin action.", 404
    op = str(matched_action.get("op") or "run")
    if op not in ("process", "run"):
        return f"Unsupported action op '{op}'.", 400
    req_payload = {
        "target": {
            "media_type": media_type,
            "id": media_id,
            "arr_instance_id": arr_instance_id,
        },
        "action_id": lookup_id,
        "mode": "manual",
        "language": language,
        "hi": bool(hi),
        "forced": bool(forced),
        "params": params,
        "write": True,
        "subtitle_ref": {"language": language, "hi": bool(hi), "forced": bool(forced)},
    }
    if option_id is not None:
        req_payload["option_id"] = option_id
    job_kwargs = {"plugin_id": plugin_id, "op": op, "request_payload": req_payload}
    if op == "process" and subtitles_path:
        job_kwargs["host_subtitle_path"] = subtitles_path
    jid = jobs_queue.feed_jobs_pending_queue(
        job_name=f"Plugin {plugin_id}: {lookup_id or op}",
        module="provider_hub.host_ops",
        func="run_queued_plugin_job",
        kwargs=job_kwargs,
        is_progress=True,
    )
    return queued_job_response(jid or None), 202


def _source_subtitle_action(args, subtitles_path, language, hi, forced, pin):
    from media_sources.subtitle_tools import (
        SourceSubtitleTool,
        SourceToolError,
        indexed_sidecar,
        tool_item,
    )
    from subtitles.tools.translate.core.translator_utils import SourceTranslationChanged

    action = args["action"]
    if not subtitles_path or action in ("extract", "ocr"):
        return "Source subtitle tools require an indexed external subtitle.", 400
    try:
        source, item = tool_item(args["id"], args["arr_instance_id"])
        subtitle = indexed_sidecar(source, item, path=subtitles_path)
        if action == "translate":
            from_language = args["from_language"] or subtitle.language.split(":", 1)[0]
            if any(
                not code or len(code) != 2 or not alpha3_from_alpha2(code)
                for code in (from_language, language)
            ):
                return "Source and target languages must be valid alpha2 codes.", 400
            source_tool = SourceSubtitleTool.capture(source, subtitle)
            job_id = translate_subtitles_file(
                video_path=source.path,
                source_srt_file=subtitle.path,
                from_lang=from_language,
                to_lang=language,
                forced=forced,
                hi=hi,
                media_type="episode" if source.kind == "episode" else "movies",
                sonarr_series_id=None,
                sonarr_episode_id=None,
                radarr_id=None,
                metadata=None,
                source=source,
                source_tool=source_tool,
                source_pin=pin,
            )
            return queued_job_response(job_id or None), 202

        if action == "sync":
            source_tool, reference = SourceSubtitleTool.capture_sync(
                source, item, subtitle, args["reference"]
            )
            code, *flags = subtitle.language.split(":")
            job_id = sync_subtitles(
                video_path=source.path,
                srt_path=subtitle.path,
                srt_lang=code,
                hi=any(flag.lower() == "hi" for flag in flags),
                forced="forced" in flags,
                percent_score=0,
                reference=reference,
                max_offset_seconds=args["max_offset_seconds"]
                if args["max_offset_seconds"] not in empty_values
                else None,
                no_fix_framerate=args["no_fix_framerate"] == "True",
                gss=args["gss"] == "True",
                output_mode=args["output_mode"]
                if args["output_mode"] not in empty_values
                else None,
                enabled_engines=args["enabled_engines"]
                if args["enabled_engines"] not in empty_values
                else None,
                force_sync=True,
                return_job_id=True,
                source=source,
                source_tool=source_tool,
            )
            return queued_job_response(job_id or None), 202

        if action in ("post_process", "plugin_action"):
            return _queue_patch_plugin_action(
                args=args,
                action=action,
                media_type="source",
                media_id=source.item_id,
                arr_instance_id=None,
                subtitles_path=subtitle.path,
                language=subtitle.language.split(":", 1)[0],
                hi=hi,
                forced=forced,
            )

        job_id = apply_subtitle_mods(
            language=subtitle.language.split(":", 1)[0],
            subtitle_path=subtitle.path,
            mods=[action],
            video_path=source.path,
            media_type="source",
            media_id=source.item_id,
            never_replace=True,
            require_within_area=True,
            source_tool=SourceSubtitleTool.capture(source, subtitle),
        )
        return queued_job_response(job_id or None), 202
    except SourceToolError as error:
        return str(error), error.status
    except (OSError, ValueError, SourceTranslationChanged) as error:
        return str(error), 409


def _embedded_track_action(
    action, args, language, hi, forced, media_type, media_id, arr_instance_id
):
    """Queue Extract to file, or a tool that first extracts, for one embedded track.

    Answers before anything is copied out of the video: 404 for an unknown
    row, 409 when the file the extraction would write is already there
    (nothing is overwritten), 415 when a tool is asked of an image-based
    track, then 202 with the job id and the file the job will write. A row
    with no stored codec may read the video's cached probe to tell which file
    that is.
    """
    from subtitles.tools.embedded_extract import (
        ExtractionError,
        embedded_tool_allowed,
        extract_embedded_track,
        output_paths,
        resolve_track,
        run_tool_on_embedded_track,
        taken_output,
        tool_output_paths,
    )
    from subtitles.tools.embedded_streams import (
        OUTPUT_EXTENSIONS,
        bitmap_family,
        output_extensions,
    )
    from subtitles.tools.translate.batch import embedded_track_family

    if media_type not in ("movie", "episode", "sports", "source"):
        return "Invalid media type", 400
    if action == "ocr":
        return _embedded_ocr_action(
            args, language, hi, forced, media_type, media_id, arr_instance_id
        )
    if action != "extract" and not embedded_tool_allowed(action):
        return f"{action} cannot run on an embedded track.", 400
    if not language or len(language) != 2 or not alpha3_from_alpha2(language):
        return "language must be a valid alpha2 language code", 400
    from subtitles.indexer.entries import normalize_stream_index

    codec = (args.get("codec") or "").strip().lower() or None
    stream_index = normalize_stream_index(args.get("stream_index"))
    if action != "extract" and bitmap_family(codec):
        return (
            "This embedded track is image-based, and the tools need text. Extract to file copies "
            "it out as it is, for players."
        ), 415
    try:
        track = resolve_track(
            media_type, media_id, arr_instance_id, language, hi, forced
        )
    except ExtractionError as error:
        return str(error), error.status
    # The file the extraction writes comes first. In single-language mode the
    # language-less name a download takes counts too, and Remove HI saves its
    # result under the language's plain name: both may be a file the user
    # downloaded, and neither is ever replaced.
    if action != "extract":
        extensions = output_extensions(None)
    elif codec:
        extensions = output_extensions(codec)
    else:
        # A row with no stored codec: the track the job will copy decides the
        # file it writes, so the answer matches what lands (a DVB track is a
        # .mks even though its row looks like text). When stream_index is
        # present, it identifies the exact stream (so a codec-less WebVTT track
        # beside a DVB track reports .srt).
        if stream_index is not None:
            family = embedded_track_family(
                track.video_path,
                language,
                media_type,
                hi,
                forced,
                track.arr_instance_id,
                stream_index=stream_index,
            )
        else:
            family = embedded_track_family(
                track.video_path,
                language,
                media_type,
                hi,
                forced,
                track.arr_instance_id,
            )
        extensions = OUTPUT_EXTENSIONS.get(family) or output_extensions(None)
    if action == "sync":
        reference = args.get("reference")
        if not _is_valid_sync_reference(
            reference, track.video_path, media_type, track.arr_instance_id
        ):
            return "Reference subtitles file is not indexed by Bazarr", 404
    destinations = output_paths(track.video_path, language, hi, forced, extensions)
    clash = taken_output(track, extensions, tool_output_paths(track, action))
    if clash:
        advice = (
            "Delete it first to extract this track again."
            if action == "extract"
            else "Use the tool on that file's row instead."
        )
        return (
            f"A subtitle file named {os.path.basename(clash)} already exists. {advice}",
            409,
        )
    label = f"{track.title}, {track.label}" if track.title else track.label
    stream_kw = {"stream_index": stream_index} if stream_index is not None else {}
    if action == "extract":
        job_id = extract_embedded_track(
            media_type,
            media_id,
            track.arr_instance_id,
            language,
            hi,
            forced,
            codec=codec,
            label=label,
            **stream_kw,
        )
    else:
        job_id = run_tool_on_embedded_track(
            action,
            media_type,
            media_id,
            track.arr_instance_id,
            language,
            hi,
            forced,
            options={
                "reference": args.get("reference")
                if args.get("reference") not in empty_values
                else None,
                "max_offset_seconds": args.get("max_offset_seconds")
                if args.get("max_offset_seconds") not in empty_values
                else None,
                "no_fix_framerate": args.get("no_fix_framerate") == "True",
                "gss": args.get("gss") == "True",
                "output_mode": args.get("output_mode")
                if args.get("output_mode") not in empty_values
                else None,
                "enabled_engines": args.get("enabled_engines")
                if args.get("enabled_engines") not in empty_values
                else None,
            },
            label=label,
            codec=codec,
            **stream_kw,
        )
    return {**queued_job_response(job_id or None), "path": destinations[0]}, 202


def _refuse_unreadable_ocr_source(
    media_type, media_id, arr_instance_id, language, hi, forced, codec
):
    """The (message, status) a translation from an image track is refused with, or None.

    The same early checks as OCR to text: 404 for an unknown row or a track the
    row does not list (a hidden one included), 415 for a track that is not PGS
    or VobSub, 409 when the SRT the OCR would write is already there. Without
    them these only surface as a failed job.
    """
    from subtitles.tools.embedded_extract import (
        ExtractionError,
        resolve_track,
        taken_output,
    )
    from subtitles.tools.embedded_ocr import ocr_codec
    from subtitles.tools.embedded_streams import TEXT_OUTPUT_EXTENSIONS

    try:
        track = resolve_track(
            media_type, media_id, arr_instance_id, language, hi, forced
        )
        ocr_codec(track, codec)
    except ExtractionError as error:
        return str(error), error.status
    clash = taken_output(track, TEXT_OUTPUT_EXTENSIONS)
    if clash:
        return (
            f"A subtitle file named {os.path.basename(clash)} already exists. Delete it first to read this "
            f"track with OCR."
        ), 409
    return None


def _embedded_ocr_action(
    args, language, hi, forced, media_type, media_id, arr_instance_id
):
    """Queue OCR to text for one embedded image-based track.

    Answers before anything is read: 501 when OCR cannot run here, 404 for an
    unknown row or a track the row does not list (a hidden one included), 415
    for a track that is not PGS or VobSub (naming what it is), 409 when the
    SRT it would write is already there or another OCR job is queued or
    running, then 202 with the job id and the file the job will write.
    """
    from subtitles.tools.embedded_extract import (
        ExtractionError,
        output_paths,
        resolve_track,
        taken_output,
    )
    from subtitles.tools.embedded_ocr import (
        BUSY,
        ocr_codec,
        ocr_embedded_track,
        ocr_job_waiting_or_running,
        ocr_queue_lock,
    )
    from subtitles.tools.embedded_streams import TEXT_OUTPUT_EXTENSIONS
    from subtitles.tools.ocr.tesseract import UNAVAILABLE, ocr_available

    if not language or len(language) != 2 or not alpha3_from_alpha2(language):
        return "language must be a valid alpha2 language code", 400
    if not ocr_available():
        return UNAVAILABLE, 501
    try:
        track = resolve_track(
            media_type, media_id, arr_instance_id, language, hi, forced
        )
        codec = ocr_codec(track, args.get("codec"))
    except ExtractionError as error:
        return str(error), error.status
    destinations = output_paths(
        track.video_path, language, hi, forced, TEXT_OUTPUT_EXTENSIONS
    )
    # The language-less name a download takes in single-language mode counts
    # too, and the file next to the video when a subfolder is set: neither is
    # ever replaced.
    clash = taken_output(track, TEXT_OUTPUT_EXTENSIONS)
    if clash:
        return (
            f"A subtitle file named {os.path.basename(clash)} already exists. Delete it first to read this "
            f"track with OCR."
        ), 409
    # One OCR job at a time: a second one would sit in a running slot of the
    # jobs queue for the whole first run. The check and the queueing are one
    # step, so two requests cannot both find the queue empty.
    from subtitles.indexer.entries import normalize_stream_index

    stream_index = normalize_stream_index(args.get("stream_index"))
    stream_kw = {"stream_index": stream_index} if stream_index is not None else {}
    with ocr_queue_lock():
        if ocr_job_waiting_or_running():
            return BUSY, 409
        label = f"{track.title}, {track.label}" if track.title else track.label
        job_id = ocr_embedded_track(
            media_type,
            media_id,
            track.arr_instance_id,
            language,
            hi,
            forced,
            codec=codec,
            label=label,
            **stream_kw,
        )
    return {**queued_job_response(job_id or None), "path": destinations[0]}, 202


def _score_override_integer(value):
    if type(value) is float and value.is_integer():
        return int(value)
    if type(value) not in (int, str):
        raise ValueError("A whole number is required")
    return int(value)


_score_override_integer.__schema__ = {"type": "integer"}


@api_ns_subtitles.route("subtitles/score-override")
class SubtitleScoreOverride(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "subtitlesPath",
        type=str,
        required=True,
        help="Listed external subtitle file path",
    )
    post_request_parser.add_argument(
        "radarrMovieId", type=int, required=False, help="Radarr Movie ID"
    )
    post_request_parser.add_argument(
        "sonarrEpisodeId", type=int, required=False, help="Sonarr Episode ID"
    )
    post_request_parser.add_argument(
        "sportsEventId",
        type=_score_override_integer,
        required=False,
        help="Local sports event id",
    )
    post_request_parser.add_argument(
        "score",
        type=_score_override_integer,
        required=True,
        help="Manual score, a percentage from 0 to 100",
    )
    post_request_parser.add_argument(
        "arr_instance_id",
        type=_score_override_integer,
        required=False,
        help="Owning Sonarr/Radarr/Sportarr instance id",
    )

    @authenticate
    @api_ns_subtitles.doc(parser=post_request_parser)
    @api_ns_subtitles.response(204, "Score set")
    @api_ns_subtitles.response(
        400,
        "Give exactly one media ID, a non-empty "
        "subtitlesPath, and a score from 0 to 100",
    )
    @api_ns_subtitles.response(401, "Not Authenticated")
    @api_ns_subtitles.response(404, "Media not found, or the path is not listed for it")
    @api_ns_subtitles.response(409, "The sports event changed. Please retry.")
    def post(self):
        """Pin a manual score on one listed external subtitle"""
        args = self.post_request_parser.parse_args()
        movie_id = args.get("radarrMovieId")
        episode_id = args.get("sonarrEpisodeId")
        sports_event_id = args.get("sportsEventId")
        score = args.get("score")
        subtitles_path = args.get("subtitlesPath")
        arr_instance_id = args.get("arr_instance_id")
        if sum(id_ is not None for id_ in (movie_id, episode_id, sports_event_id)) != 1:
            return (
                "Give exactly one of radarrMovieId, sonarrEpisodeId or sportsEventId.",
                400,
            )
        # reqparse accepts null and empty values for a required argument, and an
        # empty path would match an embedded track's listing, so refuse it here.
        if not subtitles_path:
            return "The subtitlesPath must be a listed subtitle file path.", 400
        if score is None or not 0 <= score <= 100:
            return "The score must be a percentage from 0 to 100.", 400
        if sports_event_id is not None:
            from sportarr.db import error_sqlstate
            from sportarr.errors import SportsNotFound
            from sportarr.workflows import require_sports_enabled

            try:
                require_sports_enabled()
                set_score_override(
                    database,
                    "sports",
                    sports_event_id,
                    subtitles_path,
                    score,
                    arr_instance_id=arr_instance_id,
                )
            except (SportsNotFound, LookupError) as exc:
                return str(exc), 404
            except ValueError as exc:
                return str(exc), 400
            except OperationalError as exc:
                if error_sqlstate(exc) not in ("40001", "40P01"):
                    raise
                return "The sports event changed. Please retry.", 409
            return "", 204

        media, item_id = (
            ("movie", movie_id) if movie_id is not None else ("episode", episode_id)
        )
        # The tables show a path through the global path mappings, while the
        # stored listing and the history rows keep the arr's own path. Take the
        # path as sent first, then its reverse through the same global mapping
        # the tables forward with, then the instance's own mapping, and use the
        # first one the item lists.
        reverse_global = (
            path_mappings.path_replace_reverse_movie
            if media == "movie"
            else path_mappings.path_replace_reverse
        )
        candidates = []
        for candidate in (
            subtitles_path,
            reverse_global(subtitles_path),
            path_mappings.path_replace_reverse_instance(
                subtitles_path, arr_instance_id, media
            ),
        ):
            if candidate not in candidates:
                candidates.append(candidate)
        error = None
        for candidate in candidates:
            try:
                set_score_override(
                    database,
                    media,
                    item_id,
                    candidate,
                    score,
                    arr_instance_id=arr_instance_id,
                )
                break
            except LookupError as lookup_error:
                return str(lookup_error), 404
            except ValueError as value_error:
                error = value_error
        else:
            return str(error), 404
        return "", 204


def postprocess_subtitles(
    subtitles_path,
    video_path,
    media_type,
    metadata,
    id,
    arr_instance_id=None,
    source=None,
    reindex=True,
):
    if media_type == "source" and source is None:
        raise ValueError("A source subtitle requires its media item context")
    # apply chmod if required
    chmod = (
        int(settings.general.chmod, 8)
        if not sys.platform.startswith("win") and settings.general.chmod_enabled
        else None
    )
    if chmod:
        # Path-injection containment for the chmod sink only: a crafted `path` must
        # not steer chmod at an arbitrary file. Only chmod a subtitle that lives
        # where Bazarr stores subtitles for this video (alongside it / a relative
        # subfolder under it, or the configured absolute custom subfolder). This
        # gates ONLY the chmod; the store/refresh below uses video_path and runs
        # regardless. commonpath raises across different Windows drives, so guard it.
        real_sub = os.path.realpath(subtitles_path)
        contained = False
        try:
            video_dir = os.path.realpath(os.path.dirname(video_path))
            contained = os.path.commonpath([video_dir, real_sub]) == video_dir
            if not contained and settings.general.subfolder == "absolute":
                custom = str(settings.general.subfolder_custom).strip()
                if custom:
                    custom_dir = os.path.realpath(custom)
                    contained = os.path.commonpath([custom_dir, real_sub]) == custom_dir
        except ValueError:
            contained = False  # paths on different Windows drives: not contained
        if contained:
            apply_mode_best_effort(real_sub, chmod)
        else:
            logging.warning(
                "BAZARR refusing to chmod a subtitle outside the video's subtitle folder: %s",
                subtitles_path,
            )

    if source is not None:
        from media_sources.indexer import index_and_notify_item

        if reindex:
            index_and_notify_item(source)
        return

    if media_type == "sports":
        from subtitles.indexer.sports import store_subtitles_sports

        try:
            store_subtitles_sports(id, arr_instance_id)
        except Exception:
            logging.exception(
                "BAZARR could not reindex sports event %s after a subtitle action", id
            )
        event_stream(type="sports", payload=id)
        return

    if media_type == "episode":
        store_subtitles(
            path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "episode"
            ),
            video_path,
            arr_instance_id=arr_instance_id,
        )
        event_stream(type="series", payload=metadata.sonarrSeriesId)
        # Emit the LOCAL episode id (#156): `id` is the upstream sonarrEpisodeId
        # (not unique across instances), but the frontend caches episode detail
        # by local id. Resolve it scoped to the owning instance.
        from utilities.media_ids import local_episode_id

        event_stream(type="episode", payload=local_episode_id(id, arr_instance_id))
    else:
        store_subtitles_movie(
            path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "movie"
            ),
            video_path,
            arr_instance_id=arr_instance_id,
        )
        event_stream(type="movie", payload=id)


def subtitles_lang_from_filename(path):
    split_extensionless_path = os.path.splitext(path.lower())[0].rsplit(".", 2)

    if len(split_extensionless_path) < 2:
        return None
    elif len(split_extensionless_path) == 2:
        return_lang = split_extensionless_path[-1]
    else:
        first_ext = split_extensionless_path[-1]
        second_ext = split_extensionless_path[-2]

        if first_ext in ["hi", "sdh", "cc"]:
            if alpha3_from_alpha2(second_ext):
                return_lang = second_ext
            else:
                return first_ext
        else:
            return_lang = first_ext

    return return_lang.replace("_", "-")
