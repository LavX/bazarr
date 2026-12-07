# -*- coding: utf-8 -*-
from __future__ import annotations

import logging
import os

from babelfish import language_converters
from subliminal_patch.core import Episode, Movie
from subliminal_patch.providers import Provider
from subliminal_patch.subtitle import Subtitle
from subzero.language import Language

logger = logging.getLogger(__name__)


class AutoTranslateSubtitle(Subtitle):
    provider_name = "autotranslate"
    hash_verifiable = False
    hearing_impaired_verifiable = True

    def __init__(self, target_language, candidate, video, *, release_info=None):
        super().__init__(
            target_language,
            hearing_impaired=bool(getattr(target_language, "hi", False)),
            page_link=getattr(video, "original_path", None),
        )
        self.candidate = candidate
        self.video = video
        self.target_language = target_language
        self.ai_translated = True
        self.uploader = "Bazarr+ Auto Translate"
        if release_info:
            self.release_info = release_info
        else:
            src_lang = getattr(candidate, "effective_lang", None) or "und"
            self.release_info = f"Auto-translated from {src_lang}: {candidate.display_name}"
        self.matches = {"hash"}

    def get_matches(self, video):
        matches = {"hash"}
        if self.language.hi:
            matches.add("hearing_impaired")
        return matches

    @property
    def id(self):
        if self.candidate.kind == "embedded":
            return f"autotranslate:embedded:{self.candidate.video_path}:{self.candidate.stream_index}:{self.language}"
        return f"autotranslate:file:{self.candidate.source_path}:{self.language}"


def _as_list(value, default=None):
    if value is None:
        return list(default) if default is not None else []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(item).strip() for item in value if str(item).strip()]


class AutoTranslateProvider(Provider):
    provider_name = "autotranslate"
    languages = {Language("por", "BR"), Language("spa", "MX"), Language("zho", "TW")} | {
        Language.fromalpha2(code) for code in language_converters["alpha2"].codes
    }
    languages.update({Language.rebuild(lang, hi=True) for lang in languages})
    languages.update({Language.rebuild(lang, forced=True) for lang in languages})

    video_types = (Episode, Movie)
    subtitle_class = AutoTranslateSubtitle

    def __init__(
        self,
        source_priority="external_first",
        preferred_source_languages=None,
        allow_any_source_language=True,
        verify_source_language=True,
        hi_fallback=True,
        included_codecs=None,
        timeout=600,
        ffprobe_path=None,
        ffmpeg_path=None,
    ):
        self.source_priority = str(source_priority or "external_first")
        self.preferred_source_languages = _as_list(preferred_source_languages, default=["en"])
        self.allow_any_source_language = bool(allow_any_source_language)
        self.verify_source_language = bool(verify_source_language)
        self.hi_fallback = bool(hi_fallback)
        self.included_codecs = _as_list(included_codecs, default=[])
        self.timeout = int(timeout or 600)
        self.ffprobe_path = ffprobe_path
        self.ffmpeg_path = ffmpeg_path

    def initialize(self):
        return True

    def terminate(self):
        return True

    def list_subtitles(self, video, languages):
        video_path = getattr(video, "original_path", None)
        if not video_path or not os.path.isfile(video_path):
            logger.debug("AutoTranslate skipping missing video path: %s", video_path)
            return []

        from subtitles.tools.translate.availability import translation_available
        from subtitles.tools.translate.provider_support import discover_translation_sources

        availability = translation_available()
        if not availability.available:
            logger.debug("AutoTranslate skipped because translation is unavailable: %s", availability.reason)
            return []

        results = []
        for lang in languages:
            if getattr(lang, "forced", False):
                continue
            candidates = discover_translation_sources(
                video_path,
                lang,
                source_priority=self.source_priority,
                preferred_source_languages=self.preferred_source_languages,
                allow_any_source_language=self.allow_any_source_language,
                verify_source_language=self.verify_source_language,
                hi_fallback=self.hi_fallback,
                included_codecs=self.included_codecs,
                ffprobe_path=self.ffprobe_path,
            )
            results.extend(AutoTranslateSubtitle(lang, candidate, video) for candidate in candidates)
        return results

    def download_subtitle(self, subtitle: AutoTranslateSubtitle):
        from subtitles.tools.translate.provider_support import translate_candidate_to_bytes

        outcome = translate_candidate_to_bytes(
            subtitle.candidate,
            subtitle.video,
            subtitle.target_language,
            preferred_source_languages=self.preferred_source_languages,
            allow_any_source_language=self.allow_any_source_language,
            verify_source_language=self.verify_source_language,
            ffmpeg_path=self.ffmpeg_path,
            timeout=self.timeout,
        )
        if outcome is None:
            subtitle.content = None
            return
        srt_bytes, engine_name = outcome
        subtitle.content = srt_bytes
        subtitle.ai_translated = True
        subtitle.encoding = "utf-8"
        if engine_name:
            subtitle.uploader = f"Bazarr+ Auto Translate ({engine_name})"
