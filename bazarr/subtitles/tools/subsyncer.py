# coding=utf-8

import json
import logging
import os
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Event, Thread

from utilities.binaries import get_binary
from utilities.cpu_features import (
    describe_flags,
    numpy_cpu_missing_flags,
    usable_sync_engines,
)
from radarr.history import history_log_movie
from sonarr.history import history_log
from subtitles.processing import ProcessSubtitlesResult
from subtitles.tools import alass_ffprobe_shim
from subtitles.tools.alass_analysis import analyze_alass_output
from subtitles.tools.subsync_engines import (
    DEFAULT_ENABLED_ENGINES,
    ENGINE_LABELS,
    InMemorySubsyncFailureStore,
    OUTPUT_MODE_OVERWRITE,
    REASON_NO_USABLE_ENGINE,
    RESULT_FAILED,
    SyncEngineResult,
    SyncRunResult,
    is_sync_engine_output,
    is_sync_stream_reference,
    UNCONSTRAINED_MAX_OFFSET_SECONDS,
    SubsyncEngineRunner,
    MissingSyncEngineError,
    SyncEngineDeclinedError,
    normalize_enabled_engines,
    normalize_output_mode,
    validate_engine_result,
    subtitle_write_lock,
    SubtitlePublication,
    SubtitleDestinationChanged,
    SubtitleSourceChanged,
    sync_output_owner_is_unique,
    subtitle_source_version,
    quarantine_sync_outputs_after_mutation,
)
from languages.get_languages import audio_language_from_name, language_from_alpha2
from utilities.path_mappings import path_mappings
from utilities.video_analyzer import subtitles_sync_references
from app.config import settings
from app.database import TableMovies, TableShows, database, select
from app.jobs_queue import JobCancelled, jobs_queue
from arr_instances.resolution import scoped, default_instance_id


WORKER_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "subsync_worker.py"
)
FFSUBSYNC_WORKER_TIMEOUT_SECONDS = 1800


# Set once the first sync that had no usable engine has been logged as an error.
_no_usable_engine_logged = False


def _autosubsync_model_file():
    from autosubsync import main as autosubsync_main

    return str(
        (
            Path(autosubsync_main.__file__).resolve().parent
            / ".."
            / "trained-model.bin"
        ).resolve()
    )


def _run_autosubsync_api(
    reference, subtitle_file, output_file, model_file, parallelism
):
    from autosubsync.main import synchronize

    # return_parameters gets the numbers out: (success, quality, skew, shift).
    # Without it the call answers a bare bool, and the user is told only that
    # the run "did not meet the quality threshold", with no way to tell a near
    # miss from a total mismatch. Older builds do not accept the argument, so a
    # TypeError falls back to the plain call rather than failing the sync.
    try:
        return synchronize(
            reference,
            subtitle_file,
            output_file,
            verbose=False,
            model_file=model_file,
            parallelism=parallelism,
            return_parameters=True,
        )
    except TypeError as exc:
        # Only a signature mismatch. autosubsync does minutes of work and writes
        # its output before returning, so re-running the whole synchronization
        # for any internal TypeError would repeat that work and rewrite the file.
        if "return_parameters" not in str(exc):
            raise
        logging.debug(
            "BAZARR autosubsync does not support return_parameters; "
            "synchronising without diagnostics"
        )
        return synchronize(
            reference,
            subtitle_file,
            output_file,
            verbose=False,
            model_file=model_file,
            parallelism=parallelism,
        )


def _distinguishable(measured, threshold, minimum=2, maximum=6):
    """Format two nearby numbers so the pair does not read as one number.

    A near miss is the case this message exists to explain, and two decimals
    turn 0.749 against 0.75 into "0.75, below its 0.75 threshold", which
    contradicts itself. Precision grows only until the two differ, so an
    ordinary number keeps its two decimals instead of a tail of zeros.
    """
    for places in range(minimum, maximum + 1):
        left, right = f"{measured:.{places}f}", f"{threshold:.{places}f}"
        if left != right:
            return left, right

    # Closer than six decimals. Quoting one number twice would contradict
    # itself, and quoting seventeen would be unreadable, so the caller says it
    # in words instead.
    return None, f"{threshold:.{minimum}f}"


def _autosubsync_quality_threshold():
    """The threshold autosubsync judges its own work against, or None.

    Hard-coded upstream at 0.75. Read rather than copied, so a message quoting
    it cannot drift from what the engine actually applied.
    """
    try:
        from autosubsync import quality_of_fit

        return float(quality_of_fit.threshold)
    except Exception:
        return None


class SubSyncer:
    def __init__(self):
        self.reference = None
        self.srtin = None
        self.srtout = None
        self.ffmpeg_path = None
        self.args = None
        try:
            import webrtcvad  # noqa: F401
        except ImportError:
            self.vad = "subs_then_auditok"
        else:
            self.vad = "subs_then_webrtc"
        self.progress_callback = None
        self.sync_result = None
        self.job_id = None
        # Set when the sync belongs to a request that can be given up without stopping a job.
        self.cancel = None

    def _report_progress(self, message, value, total):
        if self.progress_callback:
            self.progress_callback(message, value, total)

    @staticmethod
    def _original_language_name(sonarr_series_id, radarr_id, arr_instance_id=None):
        """Read originalLanguage from the local DB, scoped to the OWNING instance.

        The column is populated by the regular Sonarr/Radarr series/movies sync.
        Returns None if the row is missing or the column hasn't been backfilled
        yet. ``arr_instance_id`` (#156) scopes the lookup; when it is None and
        the upstream id collides across instances, the default instance is
        preferred so a sibling instance's originalLanguage is never read."""
        try:
            if sonarr_series_id:
                owner = SubSyncer._owner_for_upstream(
                    TableShows.arr_instance_id,
                    TableShows.sonarrSeriesId,
                    int(sonarr_series_id),
                    arr_instance_id,
                    "sonarr",
                )
                row = database.execute(
                    scoped(
                        select(TableShows.originalLanguage).where(
                            TableShows.sonarrSeriesId == int(sonarr_series_id)
                        ),
                        TableShows.arr_instance_id,
                        owner,
                    )
                ).first()
                return row.originalLanguage if row else None
            if radarr_id:
                owner = SubSyncer._owner_for_upstream(
                    TableMovies.arr_instance_id,
                    TableMovies.radarrId,
                    int(radarr_id),
                    arr_instance_id,
                    "radarr",
                )
                row = database.execute(
                    scoped(
                        select(TableMovies.originalLanguage).where(
                            TableMovies.radarrId == int(radarr_id)
                        ),
                        TableMovies.arr_instance_id,
                        owner,
                    )
                ).first()
                return row.originalLanguage if row else None
        except Exception:
            logging.exception(
                "BAZARR could not retrieve originalLanguage from database."
            )
        return None

    @staticmethod
    def _owner_for_upstream(
        owner_col, upstream_col, upstream_value, arr_instance_id, kind
    ):
        """Resolve the owning arr_instance_id for an upstream id when the caller
        didn't supply one. Returns ``arr_instance_id`` verbatim if given; on a
        cross-instance collision prefers the default instance; otherwise returns
        None (legacy unscoped, single match)."""
        if arr_instance_id is not None:
            return arr_instance_id
        owners = [
            r[0]
            for r in database.execute(
                select(owner_col).where(upstream_col == upstream_value)
            ).all()
        ]
        distinct_owners = {o for o in owners}
        if len(distinct_owners) <= 1:
            return None  # single (or NULL) owner: legacy unscoped behaviour
        default_id = default_instance_id(database, kind)
        if default_id in distinct_owners:
            logging.debug(
                "BAZARR subsync: %s id %s collides across instances; using default instance %s",
                kind,
                upstream_value,
                default_id,
            )
            return default_id
        return None

    @classmethod
    def _audio_stream_for_original_language(
        cls,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        arr_instance_id=None,
    ):
        """Return the ffmpeg audio stream specifier (e.g. 'a:1') matching the show/movie's
        original language as reported by Sonarr/Radarr, or None if not found.

        ``arr_instance_id`` (#156) scopes both the originalLanguage lookup and
        the audio-track enumeration to the OWNING instance so a colliding
        upstream id can't read a sibling instance's metadata."""
        logging.debug(
            "BAZARR subsync: looking up original language "
            "(sonarr_series_id=%s, sonarr_episode_id=%s, radarr_id=%s, arr_instance_id=%s)",
            sonarr_series_id,
            sonarr_episode_id,
            radarr_id,
            arr_instance_id,
        )
        target_name = cls._original_language_name(
            sonarr_series_id=sonarr_series_id,
            radarr_id=radarr_id,
            arr_instance_id=arr_instance_id,
        )
        logging.debug(
            "BAZARR subsync: original language reported by Sonarr/Radarr = %r",
            target_name,
        )
        if not target_name:
            return None
        try:
            refs = subtitles_sync_references(
                subtitles_path="",
                sonarr_episode_id=sonarr_episode_id,
                radarr_movie_id=radarr_id,
                arr_instance_id=arr_instance_id,
            )
        except Exception:
            logging.exception(
                "BAZARR could not enumerate audio tracks for original-language matching."
            )
            return None
        audio_tracks = refs.get("audio_tracks", []) if isinstance(refs, dict) else []
        logging.debug(
            "BAZARR subsync: file audio tracks = %s",
            [(t.get("stream"), t.get("language")) for t in audio_tracks],
        )
        # Direct name match (covers most cases)
        for track in audio_tracks:
            if track.get("language") == target_name:
                logging.debug(
                    "BAZARR subsync: matched original language %r to audio track %s",
                    target_name,
                    track.get("stream"),
                )
                return track.get("stream")
        # Bazarr renames a couple of languages internally (Chinese -> Chinese Simplified, Modern Greek -> Greek);
        # try the normalized form as a fallback.
        normalized = audio_language_from_name(target_name)
        if normalized and normalized != target_name:
            for track in audio_tracks:
                if track.get("language") == normalized:
                    logging.debug(
                        "BAZARR subsync: matched normalized original language %r "
                        "(from %r) to audio track %s",
                        normalized,
                        target_name,
                        track.get("stream"),
                    )
                    return track.get("stream")
        logging.debug(
            "BAZARR subsync: original language %r not found in audio tracks; falling back",
            target_name,
        )
        return None

    def _ensure_ffmpeg_path(self):
        ffprobe_exe = get_binary("ffprobe")
        if not ffprobe_exe:
            raise MissingSyncEngineError("ffsubsync", "FFprobe not found")
        logging.debug("BAZARR FFprobe used is %s", ffprobe_exe)

        ffmpeg_exe = get_binary("ffmpeg")
        if not ffmpeg_exe:
            raise MissingSyncEngineError("ffsubsync", "FFmpeg not found")
        logging.debug("BAZARR FFmpeg used is %s", ffmpeg_exe)

        self.ffmpeg_path = os.path.dirname(ffmpeg_exe)
        return self.ffmpeg_path

    def _build_ffsubsync_unparsed_args(
        self,
        output_path,
        no_fix_framerate,
        gss,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        force_sync=False,
        arr_instance_id=None,
        log_dir_path=None,
    ):
        """Build the ffsubsync CLI argument list.

        The configured maximum offset is deliberately NOT passed as
        ``--max-offset-seconds``: that flag is a search window, and a window makes
        ffsubsync return the best alignment *inside* it rather than the one it would
        really have picked, so a subtitle that is further out than the maximum comes
        back looking synchronized. The engine searches unconstrained and the host
        applies the maximum afterwards, in ``validate_engine_result``.

        ``log_dir_path`` is given for a subsync debug run only. ffsubsync then writes
        its own ffsubsync.log there and makes a test case, which archives that log.
        The two go together because a test case without a folder writes the log
        into the working directory. Any other run gets neither: ffsubsync appends
        to that file on every run and never rotates it, and its records already
        reach bazarr.log.
        """
        ffmpeg_path = self._ensure_ffmpeg_path()
        unparsed_args = [
            self.reference,
            "-i",
            self.srtin,
            "-o",
            str(output_path),
            "--ffmpegpath",
            ffmpeg_path,
            "--vad",
            self.vad,
            "--max-offset-seconds",
            str(UNCONSTRAINED_MAX_OFFSET_SECONDS),
            "--output-encoding",
            "same",
        ]
        if log_dir_path:
            unparsed_args += ["--log-dir-path", log_dir_path, "--make-test-case"]

        if no_fix_framerate:
            unparsed_args.append("--no-fix-framerate")

        if gss:
            unparsed_args.append("--gss")

        logging.debug(
            "BAZARR subsync: settings: force_audio=%s use_original_language=%s "
            "auto_use_original_language=%s force_sync=%s",
            settings.subsync.force_audio,
            settings.subsync.use_original_language,
            settings.subsync.auto_use_original_language,
            force_sync,
        )
        if is_sync_stream_reference(reference):
            unparsed_args.append("--reference-stream")
            unparsed_args.append(reference)
        elif settings.subsync.force_audio and not force_sync:
            stream_spec = "a:0"
            if settings.subsync.use_original_language:
                matched = self._audio_stream_for_original_language(
                    sonarr_series_id=sonarr_series_id,
                    sonarr_episode_id=sonarr_episode_id,
                    radarr_id=radarr_id,
                    arr_instance_id=arr_instance_id,
                )
                if matched:
                    stream_spec = matched
            logging.debug("BAZARR subsync: using --reference-stream %s", stream_spec)
            unparsed_args.append("--reference-stream")
            unparsed_args.append(stream_spec)
        elif (
            settings.subsync.use_original_language
            or settings.subsync.auto_use_original_language
        ):
            matched = self._audio_stream_for_original_language(
                sonarr_series_id=sonarr_series_id,
                sonarr_episode_id=sonarr_episode_id,
                radarr_id=radarr_id,
                arr_instance_id=arr_instance_id,
            )
            if matched:
                logging.debug("BAZARR subsync: using --reference-stream %s", matched)
                unparsed_args.append("--reference-stream")
                unparsed_args.append(matched)
            else:
                logging.debug(
                    "BAZARR subsync: no original-language match; using ffsubsync default reference"
                )

        return unparsed_args

    def _build_ffsubsync_args(
        self,
        output_path,
        no_fix_framerate,
        gss,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        force_sync=False,
        arr_instance_id=None,
        log_dir_path=None,
    ):
        """Build the parsed ffsubsync argument namespace."""
        from ffsubsync.ffsubsync import make_parser

        unparsed_args = self._build_ffsubsync_unparsed_args(
            output_path=output_path,
            no_fix_framerate=no_fix_framerate,
            gss=gss,
            reference=reference,
            sonarr_series_id=sonarr_series_id,
            sonarr_episode_id=sonarr_episode_id,
            radarr_id=radarr_id,
            force_sync=force_sync,
            arr_instance_id=arr_instance_id,
            log_dir_path=log_dir_path,
        )
        parser = make_parser()
        return parser.parse_args(args=unparsed_args)

    def _on_ffsubsync_progress(
        self, processed_seconds, total_seconds, engine_position=1, progress_total=1
    ):
        if processed_seconds is None or total_seconds is None:
            return
        try:
            total = float(total_seconds)
            processed = float(processed_seconds)
        except (TypeError, ValueError):
            return
        if total <= 0:
            return
        fraction = min(max(processed / total, 0.0), 1.0)
        percent = int(round(fraction * 100))
        engine_label = ENGINE_LABELS.get("ffsubsync", "ffsubsync")
        self._report_progress(
            f"Running {engine_label} ({engine_position}/{progress_total}) ({percent}%)",
            engine_position - 1,
            progress_total,
        )

    def _on_lapse_progress(self, phase, percent, engine_position=1, progress_total=1):
        try:
            clamped = min(max(int(percent), 0), 100)
        except (TypeError, ValueError):
            return
        engine_label = ENGINE_LABELS.get("lapse", "LAPSE")
        phase_text = str(phase or "").strip()
        if phase_text:
            message = (
                f"Running {engine_label} ({engine_position}/{progress_total}): "
                f"{phase_text} ({clamped}%)"
            )
        else:
            message = (
                f"Running {engine_label} ({engine_position}/{progress_total}) "
                f"({clamped}%)"
            )
        self._report_progress(message, engine_position - 1, progress_total)

    def _build_lapse_options(
        self,
        video_path,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        force_sync=False,
        arr_instance_id=None,
    ):
        source = video_path
        stream = reference if is_sync_stream_reference(reference) else None
        no_embedded = False
        if (
            reference
            and not stream
            and reference != video_path
            and os.path.isfile(reference)
        ):
            source = reference
        elif not stream:
            force_audio = settings.subsync.force_audio and not force_sync
            if settings.subsync.use_original_language or (
                settings.subsync.auto_use_original_language and not force_audio
            ):
                stream = self._audio_stream_for_original_language(
                    sonarr_series_id=sonarr_series_id,
                    sonarr_episode_id=sonarr_episode_id,
                    radarr_id=radarr_id,
                    arr_instance_id=arr_instance_id,
                )
            no_embedded = bool(force_audio and not stream)

        kind, track = (stream[0], int(stream[2:])) if stream else (None, None)
        options = {
            "no_embedded": no_embedded or kind == "a",
            "audio_track": track if kind == "a" else None,
            "sub_track": track if kind == "s" else None,
        }
        return source, options

    def _run_lapse_engine(
        self,
        output_path,
        video_path,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        force_sync=False,
        arr_instance_id=None,
        engine_position=1,
        progress_total=1,
    ):
        from subtitles.tools.lapse import run_lapse

        source, options = self._build_lapse_options(
            video_path=video_path,
            reference=reference,
            sonarr_series_id=sonarr_series_id,
            sonarr_episode_id=sonarr_episode_id,
            radarr_id=radarr_id,
            force_sync=force_sync,
            arr_instance_id=arr_instance_id,
        )
        return run_lapse(
            video_path=video_path,
            source=source,
            srt_path=self.srtin,
            output_path=output_path,
            options=options,
            job_id=self.job_id,
            progress_callback=lambda phase, percent: self._on_lapse_progress(
                phase,
                percent,
                engine_position=engine_position,
                progress_total=progress_total,
            ),
        )

    @staticmethod
    def _forward_worker_logs(stream):
        if stream is None:
            return
        for line in stream:
            line = line.rstrip("\n")
            if not line:
                continue
            try:
                record = json.loads(line)
                logging.getLogger(record["name"]).log(
                    int(record["levelno"]), record["msg"]
                )
            except (ValueError, KeyError, TypeError):
                logging.debug("BAZARR subsync worker: %s", line)

    @staticmethod
    def _terminate_worker_process(process, grace_seconds=2.0):
        """Terminate the worker process (and its process group on POSIX) cleanly."""
        if process.poll() is not None:
            return
        if sys.platform != "win32":
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.terminate()
                except OSError:
                    pass
        else:
            try:
                process.terminate()
            except OSError:
                pass

        try:
            process.wait(timeout=grace_seconds)
            return
        except subprocess.TimeoutExpired:
            pass

        if sys.platform != "win32":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    process.kill()
                except OSError:
                    pass
        else:
            try:
                process.kill()
            except OSError:
                pass

    @classmethod
    def _watch_worker(
        cls,
        process,
        cancel_event,
        job,
        done_event,
        timeout,
        timed_out_event,
        cancelled_event,
    ):
        deadline = time.monotonic() + float(timeout) if timeout is not None else None
        while not done_event.is_set():
            if cancel_event.is_set() or (
                job is not None and getattr(job, "cancelled", False)
            ):
                cancelled_event.set()
                logging.debug(
                    "BAZARR terminating subsync worker process %s because the job was cancelled",
                    process.pid,
                )
                cls._terminate_worker_process(process)
                return

            wait_slice = 0.1
            if deadline is not None and timeout is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out_event.set()
                    logging.warning(
                        "BAZARR terminating subsync worker process %s after %.1fs timeout",
                        process.pid,
                        float(timeout),
                    )
                    cls._terminate_worker_process(process)
                    return
                wait_slice = min(wait_slice, remaining)

            cancel_event.wait(timeout=wait_slice)

    def _run_ffsubsync_in_subprocess(
        self,
        unparsed_args,
        timeout=FFSUBSYNC_WORKER_TIMEOUT_SECONDS,
        engine_position=1,
        progress_total=1,
    ):
        """Run ffsubsync in an isolated worker subprocess (see subsync_worker.py).

        Isolates native crashes and memory bloat from the main daemon, streams
        progress and logs back over JSON lines, and enforces job cancellation
        and timeout with process-group termination and guaranteed reaping.
        """
        job = jobs_queue.get_job(self.job_id) if self.job_id is not None else None
        # The watcher also reads the job's own flag, so a stopped job is seen either way.
        cancel_event = self.cancel or getattr(job, "cancel_event", None) or Event()
        if cancel_event.is_set() or (
            job is not None and getattr(job, "cancelled", False)
        ):
            raise JobCancelled(job_id=self.job_id)

        popen_kwargs = {}
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
            )
        else:
            popen_kwargs["start_new_session"] = True

        process = subprocess.Popen(
            [sys.executable, WORKER_PATH],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )

        stderr_thread = Thread(
            target=self._forward_worker_logs,
            args=(process.stderr,),
            daemon=True,
        )
        stderr_thread.start()

        done_event = Event()
        timed_out_event = Event()
        cancelled_event = Event()
        watcher_thread = Thread(
            target=self._watch_worker,
            args=(
                process,
                cancel_event,
                job,
                done_event,
                timeout,
                timed_out_event,
                cancelled_event,
            ),
            daemon=True,
        )
        watcher_thread.start()

        result = None
        error = None
        returncode = None
        try:
            try:
                if process.stdin is not None:
                    process.stdin.write(
                        json.dumps(
                            {
                                "args": list(unparsed_args),
                                "log_level": logging.getLogger(
                                    "ffsubsync.ffsubsync"
                                ).getEffectiveLevel(),
                            }
                        )
                    )
                    process.stdin.close()
            except (BrokenPipeError, OSError):
                # Worker exited or was killed before reading stdin; handled below.
                pass

            if process.stdout is not None:
                for line in process.stdout:
                    try:
                        message = json.loads(line)
                    except ValueError:
                        logging.debug("BAZARR subsync worker: %s", line.rstrip())
                        continue
                    message_type = message.get("type")
                    if message_type == "progress":
                        self._on_ffsubsync_progress(
                            message.get("processed"),
                            message.get("total"),
                            engine_position=engine_position,
                            progress_total=progress_total,
                        )
                    elif message_type == "result":
                        result = message.get("result")
                    elif message_type == "error":
                        error = message.get("message")
        finally:
            done_event.set()
            if process.poll() is None:
                self._terminate_worker_process(process)
            returncode = process.wait()
            watcher_thread.join(timeout=5)
            stderr_thread.join(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        if (
            cancelled_event.is_set()
            or cancel_event.is_set()
            or (job is not None and getattr(job, "cancelled", False))
        ):
            raise JobCancelled(job_id=self.job_id)
        if timed_out_event.is_set():
            raise RuntimeError(f"ffsubsync worker timed out after {timeout} seconds")
        if error:
            raise RuntimeError(f"ffsubsync worker failed: {error}")
        if result is None:
            raise RuntimeError(
                f"ffsubsync worker exited with code {returncode} without returning a result"
            )
        return result

    def _run_ffsubsync_engine(
        self,
        output_path,
        no_fix_framerate,
        gss,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        force_sync=False,
        arr_instance_id=None,
        engine_position=1,
        progress_total=1,
    ):
        # The debug test case archives ffsubsync's log, so that run gets a folder
        # of its own: the archive then holds this run's log alone, and nothing is
        # left to grow in the log folder. Any other run needs no file at all. The
        # setting is read once, since the folder and the test case go together.
        log_dir_path = (
            tempfile.mkdtemp(prefix="bazarr-ffsubsync-")
            if settings.subsync.debug
            else None
        )
        try:
            unparsed_args = self._build_ffsubsync_unparsed_args(
                output_path=output_path,
                no_fix_framerate=no_fix_framerate,
                gss=gss,
                reference=reference,
                sonarr_series_id=sonarr_series_id,
                sonarr_episode_id=sonarr_episode_id,
                radarr_id=radarr_id,
                force_sync=force_sync,
                arr_instance_id=arr_instance_id,
                log_dir_path=log_dir_path,
            )
            self.args = unparsed_args
            return self._run_ffsubsync_in_subprocess(
                unparsed_args,
                engine_position=engine_position,
                progress_total=progress_total,
            )
        finally:
            if log_dir_path:
                shutil.rmtree(log_dir_path, ignore_errors=True)

    def _run_external_engine(self, engine, output_path, video_path, no_fix_framerate):
        if engine == "autosubsync":
            return self._run_autosubsync_engine(
                output_path=output_path, video_path=video_path
            )

        executable = None
        if engine == "alass":
            executable = shutil.which("alass") or shutil.which("alass-cli")

        if not executable:
            raise MissingSyncEngineError(
                engine, f"{engine} executable not found on PATH"
            )

        reference = (
            self.reference
            if self.reference and os.path.isfile(self.reference)
            else video_path
        )
        command = [executable, reference, self.srtin, str(output_path)]
        if engine == "alass" and no_fix_framerate:
            command.append("-g")
        try:
            completed = subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1800,
                env=self._alass_environment() if engine == "alass" else None,
            )
        except subprocess.CalledProcessError as exc:
            details = (
                getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or str(exc)
            ).strip()
            raise RuntimeError(
                f"{engine} exited with code {exc.returncode}: {details}"
            ) from exc
        raw_result = {
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "returncode": completed.returncode,
        }
        if engine == "alass":
            metrics = analyze_alass_output(
                self.srtin,
                output_path,
                stdout=completed.stdout or "",
                stderr=completed.stderr or "",
                no_fix_framerate=bool(no_fix_framerate),
            )
            if metrics:
                logging.debug(
                    "BAZARR alass measured %s: offset=%s, scale=%s, p90=%s, clamped=%s",
                    self.srtin,
                    metrics.get("offset_seconds"),
                    metrics.get("framerate_scale_factor"),
                    metrics.get("p90_offset_seconds"),
                    metrics.get("clamped_to_zero_count"),
                )
                raw_result.update(metrics)
        return raw_result

    def _alass_environment(self):
        """Environment for alass, pointing its ffprobe at our shim.

        alass probes the reference video itself and cannot parse the output for
        a stream whose codec ffprobe could not identify, which any MKV with an
        application/octet-stream attachment produces. It honours
        ALASS_FFPROBE_PATH, so the shim goes in there rather than in a patched
        build. If either half is unavailable the environment is left alone and
        alass runs exactly as it did before.
        """
        environment = dict(os.environ)

        # An ALASS_FFPROBE_PATH already in the environment is somebody's
        # deliberate choice of ffprobe, which alass honoured before this shim
        # existed. The shim runs it rather than replacing it.
        configured = os.environ.get("ALASS_FFPROBE_PATH")
        if configured:
            launcher = alass_ffprobe_shim.ensure_launcher()
            if not launcher:
                return environment
            environment[alass_ffprobe_shim.REAL_FFPROBE_ENV] = configured
            environment["ALASS_FFPROBE_PATH"] = launcher
            return environment

        try:
            ffprobe_exe = get_binary("ffprobe")
        except Exception:
            # get_binary raises when it can neither find nor fetch the binary.
            # An install that runs alass off an inherited PATH worked before
            # this shim existed and has to keep working.
            logging.debug(
                "BAZARR no ffprobe for the alass shim, running alass unshimmed",
                exc_info=True,
            )
            return environment

        launcher = alass_ffprobe_shim.ensure_launcher()
        if not ffprobe_exe or not launcher:
            return environment

        environment[alass_ffprobe_shim.REAL_FFPROBE_ENV] = ffprobe_exe
        environment["ALASS_FFPROBE_PATH"] = launcher
        return environment

    def _run_autosubsync_engine(self, output_path, video_path):
        reference = (
            self.reference
            if self.reference and os.path.isfile(self.reference)
            else video_path
        )
        try:
            raw = _run_autosubsync_api(
                reference=reference,
                subtitle_file=self.srtin,
                output_file=str(output_path),
                model_file=_autosubsync_model_file(),
                parallelism=1,
            )
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.split(".")[0] == "autosubsync":
                raise MissingSyncEngineError(
                    "autosubsync", "autosubsync Python package not installed"
                ) from exc
            raise

        # (success, quality, skew, shift) with return_parameters, a bare bool
        # without it.
        if isinstance(raw, tuple):
            success, quality, skew, shift = (list(raw) + [None, None, None])[:4]
        else:
            success, quality, skew, shift = raw, None, None, None

        if not success:
            # autosubsync's own quality check said no. That is a verdict, not a
            # fault, so it is reported as a decline rather than an engine failure.
            threshold = _autosubsync_quality_threshold()
            if quality is not None and threshold is not None:
                measured, limit = _distinguishable(quality, threshold)
                if measured is None:
                    message = (
                        f"autosubsync measured a quality of fit just below its {limit} "
                        f"threshold; the subtitle may not match this audio."
                    )
                else:
                    message = (
                        f"autosubsync measured a quality of fit of {measured}, below its "
                        f"{limit} threshold; the subtitle may not match this audio."
                    )
            elif quality is not None:
                message = (
                    f"autosubsync measured a quality of fit of {quality:.2f} and rejected "
                    f"its own result."
                )
            else:
                message = (
                    "autosubsync completed but did not meet its quality threshold."
                )
            raise SyncEngineDeclinedError("autosubsync", message)

        logging.debug(
            "BAZARR autosubsync aligned %s with quality %s, skew %s, shift %s",
            self.srtin,
            quality,
            skew,
            shift,
        )

        return {
            "success": success,
            # The measured shift, under the same key ffsubsync reports, so the
            # acceptance threshold applies to autosubsync too instead of it
            # being exempt for want of a number.
            "offset_seconds": shift,
            "quality_of_fit": quality,
            "skew": skew,
            # The same quantity ffsubsync calls framerate_scale_factor, under
            # the key the history entry reads: without it a run with a real
            # skew was recorded as a scale factor of 0.00.
            "framerate_scale_factor": skew,
            "stdout": "",
            "stderr": "",
            "returncode": 0,
        }

    def _log_sync_history(
        self,
        success_result,
        output_mode,
        srt_lang,
        hi,
        forced,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        arr_instance_id=None,
        sports_context=None,
        history_session=None,
        source=None,
    ):
        raw_result = (
            success_result.raw_result
            if isinstance(success_result.raw_result, dict)
            else {}
        )
        offset_seconds = raw_result.get("offset_seconds") or 0
        framerate_scale_factor = raw_result.get("framerate_scale_factor") or 0
        message = (
            f"{language_from_alpha2(srt_lang)} subtitles synchronization using "
            f"{success_result.engine} ({output_mode}) ended with an offset of "
            f"{offset_seconds} seconds and a framerate scale factor of "
            f"{f'{framerate_scale_factor:.2f}'}."
        )

        # Whatever confidence the engine measured, where it measures one. Without
        # it a recorded sync says how far it moved the subtitle but nothing about
        # how sure it was, which is the question a user asks when the result
        # looks wrong.
        quality_of_fit = raw_result.get("quality_of_fit")
        if quality_of_fit is not None:
            message += f" Quality of fit: {quality_of_fit:.2f}."

        lapse_parts = raw_result.get("lapse_parts")
        if isinstance(lapse_parts, int) and lapse_parts > 1:
            message += f" The subtitles were split in {lapse_parts} parts."

        if source is not None:
            # The stored path of a source item is already the Bazarr-visible one: nothing is mapped.
            def prr(path):
                return path
        elif sports_context is not None:

            def prr(path):
                return path_mappings.path_replace_reverse_instance(
                    path, sports_context.arr_instance_id, "sports"
                )
        else:
            # The rows downloads write go through the owning instance's mapping,
            # so a sync row has to as well, or the two name one file differently.
            history_media_type = "series" if sonarr_series_id else "movie"

            def prr(path):
                return path_mappings.path_replace_reverse_instance(
                    path, arr_instance_id, history_media_type
                )

        result = ProcessSubtitlesResult(
            message=message,
            reversed_path=(
                source.path
                if source is not None
                else sports_context.original_path
                if sports_context is not None
                else prr(self.reference)
            ),
            downloaded_language_code2=srt_lang,
            downloaded_provider=None,
            score=None,
            forced=forced,
            subtitle_id=None,
            reversed_subtitles_path=prr(success_result.output_path),
            hearing_impaired=hi,
        )

        if source is not None:
            from media_sources.history import history_log_source

            history_log_source(5, source, result)
        elif sports_context is not None:
            from sportarr.subtitles import sports_history

            sports_history(history_session, sports_context, result, action=5)
        elif sonarr_episode_id:
            history_log(
                action=5,
                sonarr_series_id=sonarr_series_id,
                sonarr_episode_id=sonarr_episode_id,
                result=result,
                arr_instance_id=arr_instance_id,
            )
        else:
            history_log_movie(
                action=5,
                radarr_id=radarr_id,
                result=result,
                arr_instance_id=arr_instance_id,
            )

    def _no_usable_engine_result(self, requested_engines, output_mode):
        missing = describe_flags(numpy_cpu_missing_flags())
        labels = [ENGINE_LABELS.get(engine, engine) for engine in requested_engines]
        verb = "needs" if len(labels) == 1 else "need"
        message = (
            f"{' and '.join(labels)} {verb} {missing}, which this CPU lacks. "
            "Enable ALASS to synchronize on this machine."
        )
        # Every subtitle of a batch ends here, so only the first one is an error.
        global _no_usable_engine_logged
        level = logging.DEBUG if _no_usable_engine_logged else logging.ERROR
        _no_usable_engine_logged = True
        logging.log(
            level,
            "BAZARR unable to sync subtitles: no usable sync engine on this CPU. %s (%s)",
            message,
            self.srtin,
        )
        self._report_progress("No usable sync engine on this CPU", 0, 1)
        self.sync_result = SyncRunResult(
            source_path=self.srtin,
            output_mode=output_mode,
            results=[
                SyncEngineResult(
                    engine="all",
                    status=RESULT_FAILED,
                    reason=REASON_NO_USABLE_ENGINE,
                    message=message,
                )
            ],
        )
        return self.sync_result

    def sync(
        self,
        video_path,
        srt_path,
        srt_lang,
        hi,
        forced,
        max_offset_seconds,
        no_fix_framerate,
        gss,
        reference=None,
        sonarr_series_id=None,
        sonarr_episode_id=None,
        radarr_id=None,
        progress_callback=None,
        job_id=None,
        force_sync=False,
        output_mode=None,
        enabled_engines=None,
        write_history=True,
        arr_instance_id=None,
        source_version=None,
        on_publish=None,
        validate=None,
        publication_guard=None,
        source=None,
        path_publication_guard=None,
        *,
        expected_source_version=None,
        before_overwrite=None,
        on_overwrite_version=None,
        measure_only=False,
        cancel=None,
    ):
        self.cancel = cancel
        self.reference = video_path
        self.srtin = srt_path
        self.progress_callback = progress_callback
        self.sync_result = None

        if self.srtin.casefold().endswith(".ass"):
            # try to preserve the original subtitle style
            # ffmpeg will be able to handle this automatically as long as it has the libass filter
            extension = ".ass"
        else:
            extension = ".srt"
        self.srtout = f"{os.path.splitext(self.srtin)[0]}.synced{extension}"
        self.args = None
        self.job_id = job_id

        if (
            reference
            and reference != video_path
            and not is_sync_stream_reference(reference)
            and os.path.isfile(reference)
        ):
            # subtitles path provided
            self.reference = reference

        output_mode = normalize_output_mode(
            output_mode
            or getattr(settings.subsync, "output_mode", OUTPUT_MODE_OVERWRITE)
        )
        requested_engines = normalize_enabled_engines(
            enabled_engines
            if enabled_engines is not None
            else getattr(settings.subsync, "enabled_engines", DEFAULT_ENABLED_ENGINES)
        )
        # The saved settings are not touched: engines that need a CPU feature this
        # machine lacks are only left out of this run, since importing numpy there
        # kills the whole process rather than raising.
        enabled_engines = usable_sync_engines(requested_engines)
        # A generated output is not a source, and the runner reports that on its own,
        # so it keeps its "skipped" answer on every CPU.
        if (
            requested_engines
            and not enabled_engines
            and not is_sync_engine_output(self.srtin)
        ):
            return self._no_usable_engine_result(requested_engines, output_mode)
        progress_total = max(len(enabled_engines), 1)
        engine_positions = {
            engine: index + 1 for index, engine in enumerate(enabled_engines)
        }
        self._report_progress("Preparing synchronization", 0, progress_total)

        def execute_engine(engine, output_path):
            if validate is not None:
                validate()
            engine_position = engine_positions.get(engine, 1)
            engine_label = ENGINE_LABELS.get(engine, engine)
            self._report_progress(
                f"Running {engine_label} ({engine_position}/{progress_total})",
                engine_position - 1,
                progress_total,
            )
            if engine == "ffsubsync":
                raw_result = self._run_ffsubsync_engine(
                    output_path=output_path,
                    no_fix_framerate=no_fix_framerate,
                    gss=gss,
                    reference=reference,
                    sonarr_series_id=sonarr_series_id,
                    sonarr_episode_id=sonarr_episode_id,
                    radarr_id=radarr_id,
                    force_sync=force_sync,
                    arr_instance_id=arr_instance_id,
                    engine_position=engine_position,
                    progress_total=progress_total,
                )
            elif engine == "lapse":
                raw_result = self._run_lapse_engine(
                    output_path=output_path,
                    video_path=video_path,
                    reference=reference,
                    sonarr_series_id=sonarr_series_id,
                    sonarr_episode_id=sonarr_episode_id,
                    radarr_id=radarr_id,
                    force_sync=force_sync,
                    arr_instance_id=arr_instance_id,
                    engine_position=engine_position,
                    progress_total=progress_total,
                )
            else:
                raw_result = self._run_external_engine(
                    engine=engine,
                    output_path=output_path,
                    video_path=video_path,
                    no_fix_framerate=no_fix_framerate,
                )
            # The engines search unconstrained, so the maximum offset is enforced here.
            # Raising leaves the runner to delete the engine output, keep the original
            # subtitle and move on to the next engine.
            validate_engine_result(engine, raw_result, max_offset_seconds)
            self._report_progress(
                f"Finished {engine_label} ({engine_position}/{progress_total})",
                engine_position,
                progress_total,
            )
            return raw_result

        runner = (
            SubsyncEngineRunner(InMemorySubsyncFailureStore(), measure_only=True)
            if measure_only
            else SubsyncEngineRunner()
        )
        owner_index = {}
        source_guard = {}
        cleanup_outputs = (
            output_mode == OUTPUT_MODE_OVERWRITE and source_version is None
        )
        if source is not None:
            from media_sources.indexer import SourcePublicationOwnerIndex

            owners = SourcePublicationOwnerIndex()
            owner_index = {"ownership_index": owners}

            @contextmanager
            def guarded_destination(destination):
                def prepare():
                    for path in {srt_path, str(destination)}:
                        if not sync_output_owner_is_unique(
                            video_path, path, ownership_index=owners
                        ):
                            raise SubtitleDestinationChanged(
                                "The source sync destination has no unique owner"
                            )

                with owners.publication(
                    source,
                    prepare,
                    destination=destination,
                    cleanup_outputs=cleanup_outputs,
                ) as (current, _, _):
                    if current is None or current.path != video_path:
                        raise SubtitleSourceChanged(
                            "The source item moved or was removed"
                        )
                    yield

            if path_publication_guard is None:
                source_guard["destination_guard"] = guarded_destination
        publication_lock = subtitle_write_lock(video_path, os.path.dirname(srt_path))
        publication = source_version
        if publication is None:
            with publication_lock:
                if expected_source_version is not None:
                    version = expected_source_version
                    owner_index["regular_source"] = True
                else:
                    version = subtitle_source_version(srt_path)
                publication = SubtitlePublication(
                    video_path, srt_path, version, **owner_index
                )

        if path_publication_guard is not None:

            def guarded_tool_destination(destination):
                # The publication captured these versions before running the engine.
                return path_publication_guard(
                    destination,
                    cleanup_matches=publication.destination_unchanged
                    if cleanup_outputs
                    else None,
                )

            source_guard["path_publication_guard"] = guarded_tool_destination

        def publish():
            if (
                validate is not None
                and publication_guard is None
                and path_publication_guard is None
            ):
                validate()
            self._report_progress("Saving synchronized subtitle", None, None)

        try:
            self.sync_result = runner.run(
                srt_path=self.srtin,
                output_mode=output_mode,
                enabled_engines=enabled_engines,
                execute_engine=execute_engine,
                force_sync=force_sync,
                source_version=publication,
                before_publish=publish,
                publication_lock=publication_lock,
                on_publish=on_publish,
                **(
                    {"publication_guard": publication_guard}
                    if publication_guard is not None
                    else {}
                ),
                **(
                    {"before_overwrite": before_overwrite}
                    if before_overwrite is not None
                    else {}
                ),
                **(
                    {"on_overwrite_version": on_overwrite_version}
                    if on_overwrite_version is not None
                    else {}
                ),
                **source_guard,
                after_publish=(
                    lambda: quarantine_sync_outputs_after_mutation(video_path, srt_path)
                )
                if source is None and cleanup_outputs
                else None,
            )
        finally:
            # Preserve successful destinations even if a later engine is cancelled.
            self.sync_result = getattr(runner, "result", self.sync_result)
            if source_version is None:
                publication.release()

        if settings.subsync.debug:
            return self.sync_result

        if not self.sync_result.success:
            # A check that no engine could answer is a result for the caller, not an error.
            if not measure_only:
                logging.error(f"BAZARR unable to sync subtitles: {self.srtin}")  # noqa: G004
        elif write_history and (source is not None or sonarr_episode_id or radarr_id):
            for success_result in self.sync_result.successful_results:
                self._log_sync_history(
                    success_result=success_result,
                    output_mode=output_mode,
                    srt_lang=srt_lang,
                    hi=hi,
                    forced=forced,
                    sonarr_series_id=sonarr_series_id,
                    sonarr_episode_id=sonarr_episode_id,
                    radarr_id=radarr_id,
                    arr_instance_id=arr_instance_id,
                    **({} if source is None else {"source": source}),
                )

        return self.sync_result
