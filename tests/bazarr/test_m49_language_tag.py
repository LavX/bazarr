# -*- coding: utf-8 -*-
import os
from types import SimpleNamespace

import pytest

from app.config import settings
from languages import get_languages
from languages.custom_lang import CustomLanguage
from subtitles.tools import embedded_extract
from subtitles.tools.translate.core.translator_utils import translated_destination_path

_LANGUAGES_DICT = [
    {"code2": "en", "code3": "eng", "name": "English", "code3b": "eng"},
    {
        "code2": "ea",
        "code3": "spl",
        "name": "Spanish (Latino)",
        "code3b": "spl",
    },
]


def test_use_m49_language_tag_defaults_to_disabled() -> None:
    assert settings.general.use_m49_language_tag is False


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("movie.es-419.srt", "ea"),
        ("movie.es-419.forced.srt", "ea:forced"),
        ("movie.es-419.hi.srt", "ea:HI"),
        ("movie.es-MX.srt", "ea"),
    ],
)
def test_found_external_labels_es_419_as_latino(filename: str, expected: str) -> None:
    assert CustomLanguage.found_external(filename, filename) == expected


@pytest.mark.parametrize(
    "use_m49, forced, hi, expected_name",
    [
        (False, False, False, "movie.es-MX.srt"),
        (True, False, False, "movie.es-419.srt"),
        (True, True, False, "movie.es-419.forced.srt"),
        (True, False, True, "movie.es-419.hi.srt"),
    ],
)
def test_embedded_extract_output_paths_respect_m49_setting(
    tmp_path, monkeypatch, use_m49: bool, forced: bool, hi: bool, expected_name: str
) -> None:
    video = str(tmp_path / "movie.mkv")
    monkeypatch.setattr(get_languages, "languages_dict", _LANGUAGES_DICT, raising=False)
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "use_m49_language_tag", use_m49)

    paths = embedded_extract.output_paths(video, "ea", hi, forced, (".srt",))

    assert len(paths) == 1
    assert os.path.basename(paths[0]) == expected_name


@pytest.mark.parametrize(
    "use_m49, expected_name",
    [
        (False, "movie.es-MX.srt"),
        (True, "movie.es-419.srt"),
    ],
)
def test_embedded_extract_tool_output_paths_respect_m49_setting(
    tmp_path, monkeypatch, use_m49: bool, expected_name: str
) -> None:
    video = str(tmp_path / "movie.mkv")
    monkeypatch.setattr(get_languages, "languages_dict", _LANGUAGES_DICT, raising=False)
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "single_language", False)
    monkeypatch.setattr(settings.general, "use_m49_language_tag", use_m49)
    track = SimpleNamespace(video_path=video, language="ea")

    paths = embedded_extract.tool_output_paths(track, "remove_HI")

    assert len(paths) == 1
    assert os.path.basename(paths[0]) == expected_name


@pytest.mark.parametrize("use_m49", [False, True])
def test_translated_destination_path_preserves_latam_regional_tag(
    tmp_path, monkeypatch, use_m49: bool
) -> None:
    video = str(tmp_path / "movie.mkv")
    monkeypatch.setattr(get_languages, "languages_dict", _LANGUAGES_DICT, raising=False)
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(settings.general, "use_m49_language_tag", use_m49)

    destination = translated_destination_path(video, "ea", False, False)

    assert os.path.basename(destination) == "movie.es-419.srt"
