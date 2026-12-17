# -*- coding: utf-8 -*-
import pytest
from babelfish.exceptions import LanguageError

from subliminal_patch import core
from subzero.language import Language


def _touch(directory, name: str) -> None:
    (directory / name).write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "ietf, alpha3, country",
    [
        ("es-419", "spa", "MX"),
        ("ES-419", "spa", "MX"),
        ("en-001", "eng", None),
        ("ar-001", "ara", None),
        ("es-150", "spa", None),
        ("es-MX", "spa", "MX"),
        ("pt-BR", "por", "BR"),
    ],
)
def test_fromietf_handles_m49_numeric_regions(
    ietf: str, alpha3: str, country: str | None
) -> None:
    language = Language.fromietf(ietf)

    assert language.alpha3 == alpha3
    assert (str(language.country) if language.country else None) == country


def test_fromietf_preserves_forced_modifier_with_m49_region() -> None:
    language = Language.fromietf("es-419:forced")

    assert language.alpha3 == "spa"
    assert str(language.country) == "MX"
    assert language.forced is True


@pytest.mark.parametrize(
    "stem, expected",
    [
        ("movie.es-419", "movie"),
        ("movie.en-001", "movie"),
        ("movie.ar-001", "movie"),
        ("movie.es-150", "movie"),
        ("movie.es-MX", "movie"),
        ("movie.pt-BR", "movie"),
        ("movie.es", "movie"),
        ("movie.1080p", "movie.1080p"),
        ("movie.2024", "movie.2024"),
        ("show.01-123", "show.01-123"),
        ("movie.en-123", "movie.en-123"),
        ("movie.es-999", "movie.es-999"),
    ],
)
def test_external_subtitle_base_strips_m49_and_keeps_non_language_suffixes(
    stem: str, expected: str
) -> None:
    assert core.external_subtitle_base(stem) == expected


def test_scanner_parses_m49_external_subtitles(tmp_path) -> None:
    video = tmp_path / "movie.mkv"
    video.write_text("", encoding="utf-8")
    names = (
        "movie.es-419.srt",
        "movie.es-419.forced.srt",
        "movie.es-419.hi.srt",
        "movie.en-001.srt",
        "movie.ar-001.srt",
    )
    for name in names:
        _touch(tmp_path, name)

    found = core.search_external_subtitles_in_directory(str(video))

    assert set(found) == set(names)
    for name in names[:3]:
        assert found[name] is not None
        assert found[name].alpha3 == "spa"
        assert str(found[name].country) == "MX"
    assert found["movie.es-419.forced.srt"].forced is True
    assert found["movie.es-419.hi.srt"].hi is True
    assert found["movie.en-001.srt"] is not None
    assert found["movie.en-001.srt"].alpha3 == "eng"
    assert found["movie.en-001.srt"].country is None
    assert found["movie.ar-001.srt"] is not None
    assert found["movie.ar-001.srt"].alpha3 == "ara"
    assert found["movie.ar-001.srt"].country is None


def test_scanner_still_parses_plain_and_country_codes(tmp_path) -> None:
    video = tmp_path / "movie.mkv"
    video.write_text("", encoding="utf-8")
    _touch(tmp_path, "movie.es.srt")
    _touch(tmp_path, "movie.pt-BR.srt")

    found = core.search_external_subtitles_in_directory(str(video))

    assert found["movie.es.srt"] is not None
    assert found["movie.es.srt"].alpha3 == "spa"
    assert found["movie.es.srt"].country is None
    assert found["movie.pt-BR.srt"] is not None
    assert found["movie.pt-BR.srt"].alpha3 == "por"
    assert str(found["movie.pt-BR.srt"].country) == "BR"


@pytest.mark.parametrize("ietf", ["en-123", "es-999", "fr-777"])
def test_fromietf_rejects_unregistered_numeric_regions(ietf: str) -> None:
    with pytest.raises((LanguageError, ValueError)):
        Language.fromietf(ietf)


def test_scanner_ignores_unregistered_numeric_region_tags(tmp_path) -> None:
    video = tmp_path / "movie.mkv"
    video.write_text("", encoding="utf-8")
    _touch(tmp_path, "movie.en-123.srt")

    found = core.search_external_subtitles_in_directory(str(video))

    assert "movie.en-123.srt" not in found
