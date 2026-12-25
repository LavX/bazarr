# coding=utf-8

import json
import os
import signal
import threading
import time
import typing
import logging
from io import StringIO

import srt
import pysubs2
from sportarr.profile_hooks import finish_translation
from sportarr.connection import check_cancelled
from subtitles.tools.subsync_engines import staged_subtitle_write
from media_servers.events import publication_callback
import requests
import unicodedata as ud
from collections import Counter
from typing import List
from srt import Subtitle

from app.config import settings
from utilities.cpu_features import numpy_engines_usable
from sonarr.history import history_log
from radarr.history import history_log_movie
from utilities.path_mappings import path_mappings  # noqa: F401
from subtitles.processing import ProcessSubtitlesResult  # noqa: F401
from app.jobs_queue import JobCancelled, jobs_queue
from languages.get_languages import (
    alpha3_from_alpha2,  # noqa: F401
    language_from_alpha2,
    language_from_alpha3,
)
from ..core import subrip_cues
from ..core.translator_utils import (
    load_translation_input,
    validate_source_translation_input,
    add_translator_info,
    get_description,
    create_process_result,
    record_source_translation,
    require_source_translation,
    translation_write_kwargs,
)

logger = logging.getLogger(__name__)
DEFAULT_GEMINI_BATCH_SIZE = 300
DEFAULT_GEMINI_KEY_COOLDOWN_SECONDS = 60
# Connect and read seconds. Gemini sends nothing until a whole batch is
# translated, so the read budget has to cover a large batch; a hung call then
# fails into the normal retry path instead of holding the job forever.
GEMINI_REQUEST_TIMEOUT = (10, 600)
_GEMINI_KEY_COOLDOWNS = {}
_GEMINI_KEY_COOLDOWNS_LOCK = threading.Lock()


def _loads_reply(text):
    """Parse the JSON reply, keeping json_tricks' leniency wherever it can load.

    json_tricks imports numpy, which ends the process with an illegal instruction
    on an x86-64 CPU without SSE4.2 or POPCNT. There the plain parser is used.
    """
    if numpy_engines_usable():
        import json_tricks

        return json_tricks.loads(text)
    return json.loads(text)


class SubtitleObject(typing.TypedDict):
    """
    TypedDict for subtitle objects used in translation
    """

    index: str
    content: str


def _clean_json_string(json_string):
    cleaned = json_string.strip()
    if len(cleaned) >= 10 and cleaned.startswith("```json") and cleaned.endswith("```"):
        return cleaned[7:-3].strip()
    return cleaned


class GeminiTranslatorService:
    def __init__(
        self,
        source_srt_file,
        dest_srt_file,
        to_lang,
        media_type,
        sonarr_series_id,
        sonarr_episode_id,
        radarr_id,
        forced,
        hi,
        video_path,
        from_lang,
        orig_to_lang,
        arr_instance_id=None,
        sports_operation=None,
        cancel=None,
        expected_destination_versions=(),
        source=None,
        source_video_version=None,
        **kwargs,
    ):
        self.source_srt_file = source_srt_file
        self.dest_srt_file = dest_srt_file
        self.to_lang = to_lang
        self.media_type = media_type
        self.sonarr_series_id = sonarr_series_id
        self.radarr_id = radarr_id
        # The owning arr instance (#156): radarrId and sonarrSeriesId are only
        # unique together with it, so every media lookup below carries it.
        self.arr_instance_id = arr_instance_id
        self.sports_operation = sports_operation
        self.source = source
        self.source_video_version = source_video_version
        self.cancel = cancel
        self.from_lang = from_lang
        self.video_path = video_path
        self.forced = forced
        self.hi = hi
        self.sonarr_series_id = sonarr_series_id
        self.sonarr_episode_id = sonarr_episode_id
        self.radarr_id = radarr_id
        self.orig_to_lang = orig_to_lang
        # The destination's versions as the queueing sighting found them; an
        # empty tuple means this translation was not queued by an auto path and
        # may replace whatever sits at the destination.
        self.expected_destination_versions = tuple(expected_destination_versions or ())

        self.gemini_api_key = None
        self.api_keys = []
        self.current_api_key = None
        self.current_api_index = -1
        self.current_api_number = 1
        self.backup_api_number = 2
        self.target_language = None
        self.input_file = None
        self.output_file = None
        self.start_line = 1
        self.description = None
        self.model_name = "gemini-3.6-flash"
        self.batch_size = DEFAULT_GEMINI_BATCH_SIZE
        self.free_quota = True
        self.error_log = False
        self.interrupt_flag = False
        self.progress_file = None
        self.current_progress = 0
        self.job_id = None
        # Set when a batch came back short: the cues it did return are kept and
        # the rest stay in the source language, which the job reports as a
        # partial translation instead of failing the item.
        self.partial_error = None

    def translate(self, job_id):
        self.job_id = job_id
        subs = load_translation_input(self, pysubs2.load)
        subs.remove_miscellaneous_events()

        try:
            logger.debug(f"BAZARR is sending subtitle file to Gemini for translation")  # noqa: F541, G004
            logger.info(
                f"BAZARR is sending subtitle file to Gemini for translation "  # noqa: F541, G003
                + self.source_srt_file
            )

            self.api_keys = self._get_configured_api_keys()
            self.current_api_key = self._select_next_api_key()
            self.gemini_api_key = self.current_api_key
            self.target_language = language_from_alpha3(self.to_lang)
            self.input_file = self.source_srt_file
            self.model_name = settings.translator.gemini_model
            self.batch_size = self._get_batch_size()
            self.description = get_description(
                self.media_type,
                self.radarr_id,
                self.sonarr_series_id,
                arr_instance_id=self.arr_instance_id,
                **(
                    {"sports_context": self.sports_operation.context}
                    if self.sports_operation
                    else {}
                ),
                **({"source": self.source} if self.source else {}),
            )

            if self.input_file:
                self.progress_file = os.path.join(
                    os.path.dirname(self.input_file),
                    f".{os.path.basename(self.input_file)}.progress",
                )

            try:
                with staged_subtitle_write(
                    self.video_path,
                    self.dest_srt_file,
                    on_publish=publication_callback(
                        self.media_type,
                        self.video_path,
                        "translate",
                        self.arr_instance_id,
                        **({"source": self.source} if self.source else {}),
                    ),
                    source_paths=(self.source_srt_file,),
                    before_publish=lambda: jobs_queue.update_job_progress(
                        job_id=job_id
                    ),
                    **translation_write_kwargs(self, job_id),
                ) as temporary:
                    self.output_file = temporary
                    if self.sports_operation:
                        self.progress_file = temporary + ".progress"
                    if not self.sports_operation:
                        self._check_saved_progress()
                    if self.source is not None:
                        source_srt = (
                            subrip_cues.to_subrip(subs)
                            if subs.format == "srt"
                            else subs.to_string("srt")
                        )
                        self._translate_with_gemini(source_text=source_srt)
                    else:
                        self._translate_with_gemini()
                    if self.sports_operation and (
                        not os.path.isfile(temporary) or not os.path.getsize(temporary)
                    ):
                        raise RuntimeError("Gemini returned no translated text")
                    if self.source is not None:
                        result = pysubs2.load(temporary, encoding="utf-8")
                        require_source_translation(
                            self.source,
                            (line.plaintext for line in subs),
                            (line.plaintext for line in result),
                        )
                    # A partial file says so: the footer is the file's own claim
                    # about itself, and it must not read as a full translation
                    # while source-language cues remain.
                    translated = (
                        "partially translated" if self.partial_error else "translated"
                    )
                    add_translator_info(
                        temporary,
                        f"# Subtitles {translated} with {settings.translator.gemini_model} # ",
                    )
            except JobCancelled:
                raise
            except Exception as e:
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_message=f"Gemini translation error: {str(e)}",
                )
                raise

        except JobCancelled:
            self._clear_progress()
            raise
        except Exception as e:
            logger.error(
                f"BAZARR encountered an error translating with Gemini: {str(e)}"  # noqa: G004
            )
            raise

        else:
            message = (
                f"{language_from_alpha2(self.from_lang)} subtitles translated to "
                f"{language_from_alpha3(self.to_lang)}."
            )
            if self.partial_error:
                message += f" Some lines may remain in the source language. {self.partial_error}"
            result = create_process_result(
                message,
                self.video_path,
                self.orig_to_lang,
                self.forced,
                self.hi,
                self.dest_srt_file,
                self.media_type,
                **(
                    {"sports_context": self.sports_operation.context}
                    if self.sports_operation
                    else {}
                ),
                **({"source": self.source} if self.source else {}),
            )

            if record_source_translation(self.source, result) or finish_translation(
                self, result
            ):
                return self.dest_srt_file
            if self.media_type == "episode":
                history_log(
                    action=6,
                    sonarr_series_id=self.sonarr_series_id,
                    sonarr_episode_id=self.sonarr_episode_id,
                    result=result,
                    arr_instance_id=self.arr_instance_id,
                )
            else:
                history_log_movie(
                    action=6,
                    radarr_id=self.radarr_id,
                    result=result,
                    arr_instance_id=self.arr_instance_id,
                )

    @staticmethod
    def get_instruction(language: str, description: str) -> str:
        """
        Get the instruction for the translation model based on the target language.
        """
        instruction = f"""You are an assistant that translates subtitles to {language}.
    You will receive the following JSON type:

    class SubtitleObject(typing.TypedDict):
        index: str
        content: str

    Request: list[SubtitleObject]

    The 'index' key is the index of the subtitle dialog.
    The 'content' key is the dialog to be translated.

    The indices must remain the same in the response as in the request.
    Dialogs must be translated as they are without any changes.
    If a line has a comma or multiple sentences, try to keep one line to about 40-50 characters.
    """
        if description:
            instruction += "\nAdditional user instruction: '" + description + "'"
        return instruction

    def _check_saved_progress(self):
        """Check if there's a saved progress file and load it if exists"""
        if not self.progress_file or not os.path.exists(self.progress_file):
            return

        if self.start_line != 1:
            return

        try:
            with open(self.progress_file, "r") as f:
                data = json.load(f)
                saved_line = data.get("line", 1)
                input_file = data.get("input_file")

                # Verify the progress file matches our current input file
                if input_file != self.input_file:
                    jobs_queue.update_job_progress(
                        job_id=self.job_id,
                        progress_message=f"Found progress file for different subtitle: {input_file}. Ignoring saved "
                        f"progress.",
                    )
                    return

                if saved_line > 1 and self.start_line == 1:
                    os.remove(self.output_file)
        except JobCancelled:
            raise
        except Exception as e:
            jobs_queue.update_job_progress(
                job_id=self.job_id, progress_message=f"Error reading progress file: {e}"
            )

    def _save_progress(self, line):
        """Save current progress to temporary file"""
        if not self.progress_file:
            return

        try:
            with open(self.progress_file, "w") as f:
                json.dump({"line": line, "input_file": self.input_file}, f)
        except Exception as e:
            jobs_queue.update_job_progress(
                job_id=self.job_id, progress_message=f"Failed to save progress: {e}"
            )

    def _clear_progress(self):
        """Remove saved progress after completion, failure, or cancellation."""
        if self.progress_file and os.path.exists(self.progress_file):
            try:
                os.remove(self.progress_file)
            except Exception as e:
                jobs_queue.update_job_progress(
                    job_id=self.job_id,
                    progress_message=f"Failed to remove progress file: {e}",
                )

    def handle_interrupt(self, *args):
        """Handle interrupt signal by setting interrupt flag"""
        self.interrupt_flag = True

    def setup_signal_handlers(self):
        """Set up signal handlers if in main thread"""
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, self.handle_interrupt)
            return True
        return False

    def _get_batch_size(self) -> int:
        try:
            batch_size = int(settings.translator.gemini_batch_size)
        except (AttributeError, TypeError, ValueError):
            batch_size = DEFAULT_GEMINI_BATCH_SIZE
        return max(1, batch_size)

    def _get_configured_api_keys(self) -> List[str]:
        keys = []
        seen_keys = set()
        configured_keys = getattr(settings.translator, "gemini_keys", [])

        if not isinstance(configured_keys, list):
            configured_keys = [configured_keys]

        for raw_key in configured_keys:
            key = str(raw_key).strip()
            if key and key not in seen_keys:
                keys.append(key)
                seen_keys.add(key)

        return keys

    @staticmethod
    def _is_key_on_cooldown(api_key: str) -> bool:
        now = time.time()
        with _GEMINI_KEY_COOLDOWNS_LOCK:
            expires_at = _GEMINI_KEY_COOLDOWNS.get(api_key)
            if expires_at is None:
                return False
            if expires_at <= now:
                _GEMINI_KEY_COOLDOWNS.pop(api_key, None)
                return False
            return True

    def _select_next_api_key(self):
        if not self.api_keys:
            self.current_api_key = None
            return None

        total_keys = len(self.api_keys)
        start_index = self.current_api_index if self.current_api_index >= 0 else -1

        for offset in range(1, total_keys + 1):
            candidate_index = (start_index + offset) % total_keys
            candidate_key = self.api_keys[candidate_index]
            if not self._is_key_on_cooldown(candidate_key):
                self.current_api_index = candidate_index
                self.current_api_key = candidate_key
                return candidate_key

        self.current_api_key = None
        return None

    @staticmethod
    def _is_rate_limited_response(response) -> bool:
        if response is None:
            return False

        if response.status_code == 429:
            return True

        try:
            error_body = response.json().get("error", {})
        except Exception:
            return False

        error_status = str(error_body.get("status", "")).upper()
        error_message = str(error_body.get("message", "")).lower()
        return (
            error_status == "RESOURCE_EXHAUSTED"
            or "rate limit" in error_message
            or "quota" in error_message
        )

    @staticmethod
    def _get_retry_after_seconds(response) -> int:
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    return max(1, int(float(retry_after)))
                except (TypeError, ValueError):
                    pass

        return DEFAULT_GEMINI_KEY_COOLDOWN_SECONDS

    @staticmethod
    def _set_key_cooldown(api_key: str, cooldown_seconds: int):
        with _GEMINI_KEY_COOLDOWNS_LOCK:
            _GEMINI_KEY_COOLDOWNS[api_key] = time.time() + max(1, cooldown_seconds)

    def _handle_rate_limited_key(self, response):
        if not self.current_api_key:
            raise RuntimeError(
                "All Gemini API keys are currently rate limited. Please wait before retrying."
            )

        cooldown_seconds = self._get_retry_after_seconds(response)
        self._set_key_cooldown(self.current_api_key, cooldown_seconds)

        rotated_key = self._select_next_api_key()
        if not rotated_key:
            raise RuntimeError(
                "All Gemini API keys are currently rate limited. Please wait before retrying."
            )

        if self.job_id is not None:
            jobs_queue.update_job_progress(
                job_id=self.job_id,
                progress_message="Gemini key rate limited. Rotating to another configured key.",
            )

    def _build_generate_payload(self, batch: List[SubtitleObject]) -> dict:
        return {
            "system_instruction": {
                "parts": [
                    {
                        "text": self.get_instruction(
                            self.target_language, self.description
                        )
                    }
                ]
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": json.dumps(batch, ensure_ascii=False)}],
                }
            ],
        }

    current_progress = 0

    def _process_batch(
        self,
        batch: List[SubtitleObject],  # Changed from list[SubtitleObject]
        translated_subtitle: List[Subtitle],  # Changed from list[Subtitle]
        total: int,
        retry_num=3,
    ):
        """
        Process a batch of subtitles for translation with accurate progress tracking.

        Args:
            batch (List[SubtitleObject]): Batch of subtitles to translate
            translated_subtitle (List[Subtitle]): List to store translated subtitles
            total (int): Total number of subtitles to translate
        """

        # The key goes in a header: a failed request's error text carries the URL
        # into job messages and the log.
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model_name}:generateContent"

        payload = json.dumps(self._build_generate_payload(batch), ensure_ascii=False)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.current_api_key,
        }

        try:
            check_cancelled(self.cancel)
            jobs_queue.update_job_progress(job_id=self.job_id)
            validate_source_translation_input(self)
            response = requests.request(
                "POST",
                url,
                headers=headers,
                data=payload,
                timeout=GEMINI_REQUEST_TIMEOUT,
            )
            check_cancelled(self.cancel)
            response.raise_for_status()  # Raise an exception for bad status codes

            parts = json.loads(response.text)["candidates"][0]["content"]["parts"]
            result = _clean_json_string("".join(part["text"] for part in parts))

            translated_lines = _loads_reply(result)
            if not isinstance(translated_lines, list):
                # Nothing to realign by index: the reply is not the shape the
                # batch asks for, so the retry below re-asks for it.
                raise ValueError("Gemini did not return a list of translated cues")

            # Keep the cues this batch actually asked for. A reply can come
            # back short when the model stops at its output limit, and an entry
            # whose index this batch did not send would write into another
            # batch's cue. The first is a partial answer, the second is dropped
            # the same way a missing cue is: the rest of the batch is still
            # usable, and the cues without a usable translation keep the source
            # text.
            batch_indices = {item["index"] for item in batch}
            usable = []
            for item in translated_lines:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("index"), str)
                    or item["index"] not in batch_indices
                ):
                    continue
                if (
                    not isinstance(item.get("content"), str)
                    or not item["content"].strip()
                ):
                    continue
                usable.append(item)

            if self.sports_operation:
                expected = {item["index"] for item in batch}
                if (
                    len(usable) != len(expected)
                    or {item["index"] for item in usable} != expected
                ):
                    raise ValueError(
                        "Gemini did not return one usable translation per requested cue"
                    )

            written = self._process_translated_lines(
                translated_lines=usable,
                translated_subtitle=translated_subtitle,
            )
            if written < len(batch):
                # A short answer has two causes: the model stopped at its output
                # limit, or it left some cues without text. Neither is a
                # transport failure, and retrying the same batch tends to
                # reproduce it and burns the quota. The cues it did return are
                # valid by index, so they are kept and the rest stay in the
                # source language, the same partial contract Lingarr and
                # OpenRouter follow.
                self._mark_partial(
                    f"Gemini returned {written} of {len(batch)} cues for one batch; "
                    "the rest keep the source text."
                )
            chunk_size = written

            # Accurately calculate and display progress
            self.current_progress = self.current_progress + chunk_size

            jobs_queue.update_job_progress(
                job_id=self.job_id, progress_value=self.current_progress
            )

            # Clear the batch after successful processing
            batch.clear()

            return self.current_progress

        except JobCancelled:
            raise
        except Exception as e:
            response = getattr(e, "response", None)
            if self._is_rate_limited_response(response):
                self._handle_rate_limited_key(response)
                if retry_num > 0:
                    return self._process_batch(
                        batch, translated_subtitle, total, retry_num - 1
                    )

            if retry_num > 0:
                return self._process_batch(
                    batch, translated_subtitle, total, retry_num - 1
                )
            else:
                jobs_queue.update_job_progress(
                    job_id=self.job_id,
                    progress_message=f"Translation request failed: {e}",
                )
                raise e

    @staticmethod
    def _process_translated_lines(
        translated_lines: List[SubtitleObject],  # Changed from list[SubtitleObject]
        translated_subtitle: List[Subtitle],  # Changed from list[Subtitle]
    ):
        """
        Write the returned cues into the translated subtitle and report how many
        of the batch's cues they covered.

        The caller has already checked that every index belongs to the batch and
        that every content is a usable string, so this only writes and counts.

        Args:
            translated_lines (List[SubtitleObject]): List of translated lines
            translated_subtitle (List[Subtitle]): List to store translated subtitles

        Returns:
            int: how many distinct cues of the batch were written
        """

        def _dominant_strong_direction(s: str) -> str:
            """
            Determine the dominant text direction (RTL or LTR) of a string.

            Args:
                s (str): Input string to analyze

            Returns:
                str: 'rtl' if right-to-left is dominant, 'ltr' otherwise
            """
            count = Counter([ud.bidirectional(c) for c in list(s)])
            rtl_count = count["R"] + count["AL"] + count["RLE"] + count["RLI"]
            ltr_count = count["L"] + count["LRE"] + count["LRI"]
            return "rtl" if rtl_count > ltr_count else "ltr"

        written = set()
        for line in translated_lines:
            idx = int(line["index"])
            original = translated_subtitle[idx].content
            if _dominant_strong_direction(line["content"]) == "rtl":
                translated_text = f"\u202b{line['content']}\u202c"
            else:
                translated_text = line["content"]
            translated_subtitle[idx].content = subrip_cues.translated_cue_text(
                original, translated_text
            )
            written.add(line["index"])
        return len(written)

    def _mark_partial(self, detail):
        """Remember why a translation is partial, once, for the job's report."""
        if not self.partial_error:
            self.partial_error = " ".join(str(detail).split())[:500]
            logger.warning("Translation partially completed: %s", self.partial_error)

    def _translate_with_gemini(self, source_text=None):
        if not self.api_keys:
            jobs_queue.update_job_progress(
                job_id=self.job_id,
                progress_message="Please provide at least one valid Gemini API key.",
            )
            return

        if not self.current_api_key:
            jobs_queue.update_job_progress(
                job_id=self.job_id,
                progress_message="All Gemini API keys are currently rate limited. Please wait before retrying.",
            )
            return

        if not self.target_language:
            jobs_queue.update_job_progress(
                job_id=self.job_id, progress_message="Please provide a target language."
            )
            return

        if not self.input_file:
            jobs_queue.update_job_progress(
                job_id=self.job_id, progress_message="Please provide a subtitle file."
            )
            return

        try:
            with (
                StringIO(source_text)
                if source_text is not None
                else open(self.input_file, "r", encoding="utf-8")
            ) as original_file:
                original_text = original_file.read()
                original_subtitle = list(srt.parse(original_text))

                try:
                    translated_subtitle = original_subtitle.copy()
                except FileNotFoundError:
                    translated_subtitle = original_subtitle.copy()

                # Use with statement for the output file too
                with open(self.output_file, "w", encoding="utf-8") as translated_file:
                    if len(original_subtitle) < self.batch_size:
                        self.batch_size = len(original_subtitle)

                    delay = False
                    delay_time = 30

                    i = self.start_line - 1
                    total = len(original_subtitle)
                    batch = [
                        SubtitleObject(
                            index=str(i),
                            content=subrip_cues.split_leading_overrides(
                                original_subtitle[i].content
                            )[1],
                        )
                    ]
                    i += 1

                    # Save initial progress
                    self._save_progress(i)

                    jobs_queue.update_job_progress(
                        job_id=self.job_id,
                        progress_max=total,
                        progress_message=self.source_srt_file,
                    )

                    while (i < total or len(batch) > 0) and not self.interrupt_flag:
                        if i < total and len(batch) < self.batch_size:
                            batch.append(
                                SubtitleObject(
                                    index=str(i),
                                    content=subrip_cues.split_leading_overrides(
                                        original_subtitle[i].content
                                    )[1],
                                )
                            )
                            i += 1
                            continue

                        try:
                            start_time = time.time()
                            self._process_batch(batch, translated_subtitle, total)
                            end_time = time.time()

                            # Save progress after each batch
                            self._save_progress(i + 1)

                            if (
                                delay
                                and (end_time - start_time < delay_time)
                                and i < total
                            ):
                                time.sleep(delay_time - (end_time - start_time))

                        except Exception as e:
                            self._clear_progress()
                            # File will be automatically closed by the with statement
                            raise e

                    # Check if we exited the loop due to an interrupt
                    jobs_queue.update_job_progress(
                        job_id=self.job_id,
                        progress_value=total,
                        progress_message=self.source_srt_file,
                    )
                    if self.interrupt_flag:
                        # File will be automatically closed by the with statement
                        self._clear_progress()

                    # Write the final result - this happens inside the with block
                    translated_file.write(srt.compose(translated_subtitle))

                    # Clear progress file on successful completion
                    self._clear_progress()

        except JobCancelled:
            raise
        except Exception as e:
            logger.error(
                f"BAZARR encountered an error translating with Gemini: {str(e)}"  # noqa: G004
            )
            jobs_queue.update_job_progress(
                job_id=self.job_id,
                progress_value=total,
                progress_message=f"Gemini translation failed: {str(e)}",
            )
            raise
        finally:
            try:
                self._clear_progress()
            finally:
                if self.output_file and os.path.exists(self.output_file):
                    try:
                        if os.path.getsize(self.output_file) == 0:
                            os.remove(self.output_file)
                    except OSError:
                        pass
