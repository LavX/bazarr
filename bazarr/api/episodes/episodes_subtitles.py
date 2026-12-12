# coding=utf-8

import os

from io import BytesIO
from flask import request
from flask_restx import Resource, Namespace, inputs, reqparse
from subliminal_patch.core import SUBTITLE_EXTENSIONS
from werkzeug.datastructures import FileStorage

from app.database import TableShows, TableEpisodes, get_profile_id, database, select  # noqa: F401
from arr_instances.resolution import scoped
from utilities.path_mappings import path_mappings
from subtitles.upload import manual_upload_subtitle
from subtitles.mass_download.series import episode_download_specific_subtitles
from subtitles.download import generate_subtitles  # noqa: F401
from subtitles.tools.delete import delete_subtitles
from subtitles.tools.delete_ownership import (
    SubtitleDeletionError,
    resolve_subtitle_for_deletion,
)
from subtitles.tools.combine.main import try_combine_for_video
from app.jobs_queue import jobs_queue  # noqa: F401
from app.event_handler import event_stream  # noqa: F401
from app.config import settings  # noqa: F401
from api.queued_job import queued_job_model, queued_job_response
from api.swaggerui import job_queued_model
from subtitles.whisper import WhisperUnavailableError, queue_whisper_transcription

from ..utils import (
    MAX_SUBTITLE_UPLOAD_SIZE,
    UploadTooLarge,
    authenticate,
    read_bounded_upload,
    upload_declared_too_large,
    upload_too_large_message,
)

api_ns_episodes_subtitles = Namespace(
    "Episodes Subtitles", description="Download, upload or delete episodes subtitles"
)


@api_ns_episodes_subtitles.route("episodes/subtitles")
class EpisodesSubtitles(Resource):
    patch_request_parser = reqparse.RequestParser()
    patch_request_parser.add_argument(
        "seriesid", type=int, required=True, help="Series ID"
    )
    patch_request_parser.add_argument(
        "episodeid", type=int, required=True, help="Episode ID"
    )
    patch_request_parser.add_argument(
        "language", type=str, required=True, help="Language code2"
    )
    patch_request_parser.add_argument(
        "forced", type=str, required=True, help="Forced true/false as string"
    )
    patch_request_parser.add_argument(
        "hi", type=str, required=True, help="HI true/false as string"
    )
    patch_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr/Radarr instance id (#156)",
    )

    patch_response_model = api_ns_episodes_subtitles.model(
        "JobQueued", job_queued_model
    )

    @authenticate
    @api_ns_episodes_subtitles.doc(parser=patch_request_parser)
    @api_ns_episodes_subtitles.response(
        202, "Subtitle search queued", patch_response_model
    )
    @api_ns_episodes_subtitles.response(401, "Not Authenticated")
    @api_ns_episodes_subtitles.response(404, "Episode not found")
    @api_ns_episodes_subtitles.response(
        409, "Unable to save subtitles file. Permission or path mapping issue?"
    )
    @api_ns_episodes_subtitles.response(500, "Custom error messages")
    def patch(self):
        """Download an episode subtitles"""
        args = self.patch_request_parser.parse_args()

        job_id = episode_download_specific_subtitles(
            sonarr_series_id=args.get("seriesid"),
            sonarr_episode_id=args.get("episodeid"),
            language=args.get("language"),
            hi=args.get("hi").capitalize(),
            forced=args.get("forced").capitalize(),
            job_id=None,
            arr_instance_id=args.get("arr_instance_id"),
        )

        return {"job_id": job_id or None}, 202

    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "seriesid", type=int, required=True, help="Series ID"
    )
    post_request_parser.add_argument(
        "episodeid", type=int, required=True, help="Episode ID"
    )
    post_request_parser.add_argument(
        "language", type=str, required=True, help="Language code2"
    )
    post_request_parser.add_argument(
        "forced", type=str, required=True, help="Forced true/false as string"
    )
    post_request_parser.add_argument(
        "hi", type=str, required=True, help="HI true/false as string"
    )
    post_request_parser.add_argument(
        "file",
        type=FileStorage,
        location="files",
        required=True,
        help="Subtitles file as file upload object",
    )
    post_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr/Radarr instance id (#156)",
    )

    @authenticate
    @api_ns_episodes_subtitles.doc(parser=post_request_parser)
    @api_ns_episodes_subtitles.response(204, "Success")
    @api_ns_episodes_subtitles.response(
        400, "A subtitle of an invalid format was uploaded"
    )
    @api_ns_episodes_subtitles.response(401, "Not Authenticated")
    @api_ns_episodes_subtitles.response(404, "Episode not found")
    @api_ns_episodes_subtitles.response(
        409, "Unable to save subtitles file. Permission or path mapping issue?"
    )
    @api_ns_episodes_subtitles.response(413, "Subtitle file is too large")
    @api_ns_episodes_subtitles.response(
        500, "Episode file not found. Path mapping issue?"
    )
    def post(self):
        """Upload an episode subtitles"""
        # Refused from the declared length before the form is parsed.
        if upload_declared_too_large(MAX_SUBTITLE_UPLOAD_SIZE):
            return upload_too_large_message(
                "Subtitle file", MAX_SUBTITLE_UPLOAD_SIZE
            ), 413
        args = self.post_request_parser.parse_args()

        uploaded_file = args.get("file")
        _, ext = os.path.splitext(uploaded_file.filename)

        if not isinstance(ext, str) or ext.lower() not in SUBTITLE_EXTENSIONS:
            return "A subtitle of an invalid format was uploaded.", 400

        sonarrSeriesId = args.get("seriesid")
        sonarrEpisodeId = args.get("episodeid")
        arr_instance_id = args.get("arr_instance_id")
        episodeInfo = database.execute(
            scoped(
                select(TableEpisodes.path, TableEpisodes.audio_language).where(
                    TableEpisodes.sonarrEpisodeId == sonarrEpisodeId
                ),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).first()

        if not episodeInfo:
            return "Episode not found", 404

        episodePath = path_mappings.path_replace(episodeInfo.path)

        if not os.path.exists(episodePath):
            return "Episode file not found. Path mapping issue?", 500

        try:
            subtitle_content = BytesIO(
                read_bounded_upload(uploaded_file, MAX_SUBTITLE_UPLOAD_SIZE)
            )
        except UploadTooLarge:
            return upload_too_large_message(
                "Subtitle file", MAX_SUBTITLE_UPLOAD_SIZE
            ), 413

        manual_upload_subtitle(
            path=episodePath,
            language=args.get("language"),
            forced=True if args.get("forced") == "true" else False,
            hi=True if args.get("hi") == "true" else False,
            media_type="series",
            subtitle=subtitle_content,
            filename=uploaded_file.filename,
            audio_language=episodeInfo.audio_language,
            sonarrSeriesId=sonarrSeriesId,
            sonarrEpisodeId=sonarrEpisodeId,
            arr_instance_id=arr_instance_id,
        )

        return "", 204

    delete_request_parser = reqparse.RequestParser()
    delete_request_parser.add_argument(
        "seriesid", type=int, required=True, help="Series ID"
    )
    delete_request_parser.add_argument(
        "episodeid", type=int, required=True, help="Episode ID"
    )
    delete_request_parser.add_argument(
        "language", type=str, required=True, help="Language code2"
    )
    delete_request_parser.add_argument(
        "forced", type=str, required=True, help="Forced true/false as string"
    )
    delete_request_parser.add_argument(
        "hi", type=str, required=True, help="HI true/false as string"
    )
    delete_request_parser.add_argument(
        "path", type=str, required=True, help="Path of the subtitles file"
    )
    delete_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr/Radarr instance id (#156)",
    )

    @authenticate
    @api_ns_episodes_subtitles.doc(parser=delete_request_parser)
    @api_ns_episodes_subtitles.response(204, "Success")
    @api_ns_episodes_subtitles.response(401, "Not Authenticated")
    @api_ns_episodes_subtitles.response(
        403, "Subtitle is not one of this episode's current subtitles"
    )
    @api_ns_episodes_subtitles.response(404, "Episode not found")
    @api_ns_episodes_subtitles.response(
        409, "Owning instance is ambiguous, or ownership changed before deletion"
    )
    @api_ns_episodes_subtitles.response(
        500, "Subtitles file not found or permission issue."
    )
    def delete(self):
        """Delete an episode subtitles"""
        args = self.delete_request_parser.parse_args()
        sonarrEpisodeId = args.get("episodeid")

        try:
            # The path only selects one of this episode's indexed subtitles; the
            # file removed is that entry, mapped through the owning instance.
            target = resolve_subtitle_for_deletion(
                "series",
                sonarrEpisodeId,
                args.get("path"),
                args.get("arr_instance_id"),
                session=database,
            )
            removed = delete_subtitles(
                media_type="series",
                language=args.get("language"),
                forced=args.get("forced"),
                hi=args.get("hi"),
                media_path=target.media_path,
                subtitles_path=target.stored_path,
                sonarr_series_id=target.row.sonarrSeriesId,
                sonarr_episode_id=sonarrEpisodeId,
                arr_instance_id=target.row.arr_instance_id,
                revalidate=target.revalidate,
            )
        except SubtitleDeletionError as exc:
            return str(exc), exc.status

        if removed:
            return "", 204
        else:
            return "Subtitles file not found or permission issue.", 500


@api_ns_episodes_subtitles.route("episodes/<int:episode_id>/subtitles/combine")
class EpisodesSubtitlesCombine(Resource):
    @authenticate
    @api_ns_episodes_subtitles.response(200, "Result of combine attempt")
    @api_ns_episodes_subtitles.response(401, "Not Authenticated")
    @api_ns_episodes_subtitles.response(404, "Episode not found")
    @api_ns_episodes_subtitles.response(500, "Combine failed")
    def post(self, episode_id):
        """Build (or rebuild) the combined subtitle file for this episode."""
        payload = request.get_json(silent=True) or {}
        languages = payload.get("languages")
        format_ = payload.get("format")

        arr_instance_id = request.args.get("arr_instance_id", type=int)
        row = database.execute(
            scoped(
                select(
                    TableEpisodes.path,
                    TableEpisodes.sonarrSeriesId,
                    TableEpisodes.arr_instance_id,
                ).where(TableEpisodes.sonarrEpisodeId == episode_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not row:
            return {"status": "not_found"}, 404
        arr_instance_id = row.arr_instance_id
        video_path = path_mappings.path_replace_instance(
            row.path, arr_instance_id, "episode"
        )

        result = try_combine_for_video(
            video_path=video_path,
            media_type="series",
            radarr_id=None,
            sonarr_series_id=row.sonarrSeriesId,
            sonarr_episode_id=episode_id,
            languages=languages,
            format=format_,
            arr_instance_id=arr_instance_id,
        )
        body = {
            "status": result.status,
            "path": result.path,
            "alignment": result.alignment,
            "reason": result.reason,
            "error": result.error,
        }
        http_status = 500 if result.status == "failed" else 200
        return body, http_status


@api_ns_episodes_subtitles.route("episodes/whisper")
class EpisodesWhisper(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "seriesid",
        type=int,
        required=True,
        location=("args", "form", "json"),
        help="Series ID",
    )
    post_request_parser.add_argument(
        "episodeid",
        type=int,
        required=True,
        location=("args", "form", "json"),
        help="Episode ID",
    )
    post_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Owning Sonarr instance id",
    )
    post_request_parser.add_argument(
        "language",
        type=str,
        required=True,
        location=("args", "form", "json"),
        help="Language code2",
    )
    post_request_parser.add_argument(
        "hi",
        type=inputs.boolean,
        required=False,
        default=False,
        location=("args", "form", "json"),
        help="Hearing impaired flag",
    )
    post_request_parser.add_argument(
        "forced",
        type=inputs.boolean,
        required=False,
        default=False,
        location=("args", "form", "json"),
        help="Forced flag",
    )
    post_request_parser.add_argument(
        "translate",
        type=inputs.boolean,
        required=False,
        default=False,
        location=("args", "form", "json"),
        help="Translate into other profile languages after transcription",
    )

    post_response_model = api_ns_episodes_subtitles.model(
        "EpisodeWhisperQueued", queued_job_model
    )

    @authenticate
    @api_ns_episodes_subtitles.doc(parser=post_request_parser)
    @api_ns_episodes_subtitles.response(
        202, "WhisperAI transcription queued", post_response_model
    )
    @api_ns_episodes_subtitles.response(400, "Bad request")
    @api_ns_episodes_subtitles.response(401, "Not Authenticated")
    @api_ns_episodes_subtitles.response(404, "Episode not found")
    @api_ns_episodes_subtitles.response(
        409, "WhisperAI disabled/unconfigured or ambiguous episode"
    )
    @api_ns_episodes_subtitles.response(503, "WhisperAI unavailable")
    def post(self):
        """Queue an on-demand WhisperAI transcription for an episode"""
        args = self.post_request_parser.parse_args()
        try:
            job_id, error = queue_whisper_transcription(
                "episode",
                series_id=args.get("seriesid"),
                episode_id=args.get("episodeid"),
                arr_instance_id=args.get("arr_instance_id"),
                language=args.get("language"),
                hi=bool(args.get("hi")),
                forced=bool(args.get("forced")),
                translate=bool(args.get("translate")),
            )
        except WhisperUnavailableError as exc:
            return {"message": exc.message}, exc.status_code
        except ValueError as exc:
            return {"message": str(exc)}, 400
        if error:
            return {"message": error[0]}, error[1]
        return queued_job_response(job_id or None), 202
