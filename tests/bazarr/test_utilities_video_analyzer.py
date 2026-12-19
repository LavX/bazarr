import logging

import pytest

from utilities import video_analyzer

logging.getLogger("knowit").setLevel(logging.WARNING)

M_INFO = {
    "creatingLibrary": {
        "name": "MediaInfoLib",
        "version": "23.03",
        "url": "https://mediaarea.net/MediaInfo",
    },
    "media": {
        "@ref": "/mnt/media/Hocus.Pocus.1993.1080p.DSNP.WEB-DL.DDP5.1.H.264.DUAL-PD.mkv",
        "track": [
            {
                "@type": "General",
                "UniqueID": "177986280948425821736023466260510750529",
                "VideoCount": "1",
                "AudioCount": "2",
                "TextCount": "31",
                "FileExtension": "mkv",
                "Format": "Matroska",
                "Format_Version": "4",
                "FileSize": "6468058376",
                "Duration": "5766.219",
                "OverallBitRate_Mode": "VBR",
                "OverallBitRate": "8973726",
                "FrameRate": "23.976",
                "FrameCount": "138251",
                "StreamSize": "2607619",
                "IsStreamable": "Yes",
                "Encoded_Date": "2023-04-22 16:46:57 UTC",
                "File_Modified_Date": "2023-05-17 01:49:55 UTC",
                "File_Modified_Date_Local": "2023-05-16 21:49:55",
                "Encoded_Application": "mkvmerge v75.0.0 ('Goliath') 64-bit",
                "Encoded_Library": "libebml v1.4.4 + libmatroska v1.7.1",
            },
            {
                "@type": "Video",
                "StreamOrder": "0",
                "ID": "1",
                "UniqueID": "9393509843335289949",
                "Format": "AVC",
                "Format_Profile": "High",
                "Format_Level": "4",
                "Format_Settings_CABAC": "Yes",
                "Format_Settings_RefFrames": "4",
                "CodecID": "V_MPEG4/ISO/AVC",
                "Duration": "5766.219000000",
                "BitRate_Mode": "VBR",
                "BitRate": "8458733",
                "BitRate_Maximum": "12749952",
                "Width": "1920",
                "Height": "1080",
            },
            {
                "@type": "Audio",
                "@typeorder": "1",
                "StreamOrder": "1",
                "ID": "2",
                "UniqueID": "12329215851643269509",
                "Format": "E-AC-3",
                "Format_Commercial_IfAny": "Dolby Digital Plus",
                "Format_Settings_Endianness": "Big",
                "CodecID": "A_EAC3",
                "Duration": "5766.112000000",
                "BitRate_Mode": "CBR",
                "BitRate": "256000",
                "Language": "pt-BR",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Audio",
                "@typeorder": "2",
                "StreamOrder": "2",
                "ID": "3",
                "UniqueID": "1232921585164326950923",
                "Format": "E-AC-3",
                "Format_Commercial_IfAny": "Dolby Digital Plus",
                "Format_Settings_Endianness": "Big",
                "CodecID": "A_EAC3",
                "Duration": "5766.112000000",
                "BitRate_Mode": "CBR",
                "BitRate": "256000",
                "Language": "pt",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "7",
                "StreamOrder": "9",
                "ID": "10",
                "UniqueID": "2233390560797234737",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "5480.360000000",
                "BitRate": "45",
                "FrameRate": "0.206",
                "FrameCount": "1129",
                "ElementCount": "1129",
                "StreamSize": "31194",
                "Language": "es-419",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "9",
                "StreamOrder": "11",
                "ID": "12",
                "UniqueID": "1345374948683222936",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "5561.600000000",
                "BitRate": "46",
                "FrameRate": "0.164",
                "FrameCount": "914",
                "ElementCount": "914",
                "StreamSize": "32145",
                "Language": "es-ES",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "11",
                "StreamOrder": "13",
                "ID": "14",
                "UniqueID": "17039172451186467602",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "4966.120000000",
                "BitRate": "1",
                "FrameRate": "0.007",
                "FrameCount": "35",
                "ElementCount": "35",
                "StreamSize": "1011",
                "Language": "fr-CA",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "24",
                "StreamOrder": "26",
                "ID": "27",
                "UniqueID": "16221047442617815320",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "4961.520000000",
                "BitRate": "0",
                "FrameRate": "0.002",
                "FrameCount": "11",
                "ElementCount": "11",
                "StreamSize": "379",
                "Language": "pt-BR",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "30",
                "StreamOrder": "32",
                "ID": "33",
                "UniqueID": "4259582444071016270",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "5507.508000000",
                "BitRate": "50",
                "FrameRate": "0.253",
                "FrameCount": "1392",
                "ElementCount": "1392",
                "StreamSize": "34539",
                "Language": "zh-Hans",
                "Default": "No",
                "Forced": "No",
            },
            {
                "@type": "Text",
                "@typeorder": "31",
                "StreamOrder": "33",
                "ID": "34",
                "UniqueID": "4890027048965677919",
                "Format": "UTF-8",
                "CodecID": "S_TEXT/UTF8",
                "Duration": "5730.725000000",
                "BitRate": "43",
                "FrameRate": "0.207",
                "FrameCount": "1186",
                "ElementCount": "1186",
                "StreamSize": "31154",
                "Language": "zh-Hant",
                "Default": "No",
                "Forced": "No",
            },
        ],
    },
}


from subzero.language import Language  # noqa: E402


@pytest.fixture
def video_file():
    return "tests/subliminal_patch/data/file_1.mkv"


@pytest.fixture
def mediainfo_data():
    """Pre-parsed mediainfo data in the format that embedded_subs_reader expects.

    Mirrors the M_INFO tracks: es-419 (spa MX), es-ES, fr-CA, pt-BR, zh-Hans, zh-Hant.
    Uses real Language objects so CustomLanguage detection works correctly.
    """
    return {
        "subtitle": [
            {
                "language": Language("spa", "MX"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
            {
                "language": Language("spa", "ES"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
            {
                "language": Language("fra", "CA"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
            {
                "language": Language("por", "BR"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
            {
                "language": Language.fromietf("zh-Hans"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
            {
                "language": Language.fromietf("zh-Hant"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
            },
        ],
        "audio": [
            {"language": Language("por", "BR"), "format": "E-AC-3"},
            {"language": Language("por"), "format": "E-AC-3"},
        ],
    }


def test_embedded_subs_reader(mediainfo_data, video_file):
    from unittest.mock import patch

    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": mediainfo_data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert ["spl", False, False, "SubRip"] in result
        assert ["pob", False, False, "SubRip"] in result
        assert ["zht", False, False, "SubRip"] in result


# What knowit reports for a readable file that carries no subtitle stream.
NO_SUBTITLE_STREAMS = {
    "ffprobe": {"video": [{"codec": "h264"}], "audio": [{"codec": "aac"}]},
    "mediainfo": {},
    "file_id": None,
    "file_size": 1e6,
}


def test_embedded_subs_reader_raises_when_the_file_could_not_be_read(video_file):
    """parse_video_metadata answers None when ffprobe or mediainfo fails or is
    missing. Read as an empty track list, the indexers stored the listing
    without any embedded track and every embedded language became wanted."""
    from unittest.mock import patch

    with patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None):
        with patch("utilities.video_analyzer.parse_video_metadata", return_value=None):
            with pytest.raises(OSError):
                video_analyzer.embedded_subs_reader(video_file, 1e6)
        # A file read without any subtitle stream is still an empty list.
        with patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value=NO_SUBTITLE_STREAMS,
        ):
            assert video_analyzer.embedded_subs_reader(video_file, 1e6) == []


@pytest.mark.parametrize("parser", ["ffprobe", "mediainfo"])
def test_an_empty_parser_result_is_a_failed_read_and_is_not_cached(
    video_file, monkeypatch, parser
):
    """knowit answers {} when the selected provider cannot load. Wrapped and
    cached, that empty result read as a file without tracks, so the indexers
    erased the stored embedded entries and every later cached read did again."""
    from unittest.mock import patch
    from utilities import binaries

    monkeypatch.setattr(
        video_analyzer.settings.general, "embedded_subtitles_parser", parser
    )
    monkeypatch.setattr(binaries, "get_binary", lambda name: f"/usr/bin/{name}")
    writes = []
    monkeypatch.setattr(
        video_analyzer.database, "execute", lambda *a, **kw: writes.append(a)
    )
    with patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None):
        with patch("utilities.video_analyzer.know", return_value={}):
            assert (
                video_analyzer.parse_video_metadata(
                    video_file, 1e6, movie_file_id=7, use_cache=False
                )
                is None
            )
            with pytest.raises(OSError):
                video_analyzer.embedded_subs_reader(
                    video_file, 1e6, movie_file_id=7, use_cache=False
                )
        assert writes == []

        # A readable file without subtitle streams is a good read: cached, and
        # an empty track list.
        with patch(
            "utilities.video_analyzer.know", return_value=NO_SUBTITLE_STREAMS["ffprobe"]
        ):
            assert (
                video_analyzer.embedded_subs_reader(
                    video_file, 1e6, movie_file_id=7, use_cache=False
                )
                == []
            )
        assert len(writes) == 1


def test_embedded_audio_reader(mediainfo_data, video_file):
    from unittest.mock import patch

    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": mediainfo_data},
        ),
        patch(
            "utilities.video_analyzer.language_from_alpha3",
            side_effect=lambda alpha3: alpha3,
        ),
    ):
        result = video_analyzer.embedded_audio_reader(video_file, 1e6)
        assert {"pob", "por"} == set(result)


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Forced", True),
        ("forced", True),
        ("Forced Subtitles", True),
        ("English Forced", True),
        ("[Forced]", True),
        ("English (Forced)", True),
        ("", False),
        ("English", False),
        ("English SDH", False),
        ("enforced", False),  # must not match inside another word
        ("Reinforced track", False),
        ("Non-Forced", False),  # negated form, distinguishes the full track
        ("Not Forced", False),
        ("Unforced", False),
        ("English Non-Forced", False),
        ("English_Forced", True),  # underscore-separated title
        ("eng_forced", True),
        ("Non_Forced", False),  # negated, underscore-separated
        ("English_Non_Forced", False),
    ],
)
def test_title_is_forced(title, expected):
    assert video_analyzer._title_is_forced(title) is expected


def test_embedded_subs_reader_forced_from_title(video_file):
    """A track titled "Forced" with disposition.forced=0 must be stored as forced.

    knowit detects hearing-impaired from the title (via trakit) but has no rule
    that applies trakit's forced detection, so forced tracks that rely on the
    title tag instead of disposition.forced are otherwise lost. See
    https://github.com/LavX/bazarr/issues/162
    """
    from unittest.mock import patch

    data = {
        "subtitle": [
            {
                "language": Language("eng"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "Forced",
            },
            {
                "language": Language("eng"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "",
            },
            {
                "language": Language("eng"),
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": True,
                "name": "SDH",
            },
        ],
        "audio": [],
    }
    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert [
            "eng",
            True,
            False,
            "SubRip",
            "Forced",
        ] in result  # forced derived from title
        assert ["eng", False, False, "SubRip"] in result  # plain track stays non-forced
        assert [
            "eng",
            False,
            True,
            "SubRip",
            "SDH",
        ] in result  # hi untouched by the forced heuristic


def test_embedded_subs_reader_disposition_forced_preserved(video_file):
    """A track already flagged forced by disposition stays forced regardless of title."""
    from unittest.mock import patch

    data = {
        "subtitle": [
            {
                "language": Language("eng"),
                "format": "SubRip",
                "forced": True,
                "hearing_impaired": False,
                "name": "English",
            },
        ],
        "audio": [],
    }
    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert ["eng", True, False, "SubRip", "English"] in result


# A real-shaped languages table, patched over the DB-backed module global so the
# REAL language_from_alpha3 / alpha3_from_alpha3b / alpha3_from_alpha2 lookups
# run in these tests; a hand-written fake of their matching rules is exactly how
# a prefix-acceptance bug stays invisible.
_LANGUAGES_TABLE = [
    {"code3": "eng", "code3b": None, "code2": "en", "name": "English", "enabled": 1},
    {"code3": "por", "code3b": None, "code2": "pt", "name": "Portuguese", "enabled": 1},
    {"code3": "deu", "code3b": "ger", "code2": "de", "name": "German", "enabled": 1},
    {"code3": "spa", "code3b": None, "code2": "es", "name": "Spanish", "enabled": 1},
]


@pytest.fixture
def real_languages_table(monkeypatch):
    import languages.get_languages as get_languages

    monkeypatch.setattr(
        get_languages, "languages_dict", _LANGUAGES_TABLE, raising=False
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        (Language("eng"), "eng"),  # normal knowit value keeps working
        (Language("und"), "und"),  # knowit's fallback object
        ("eng", "eng"),  # bare valid alpha3 string is accepted
        ("ger", "deu"),  # bibliographic code normalizes to terminological
        (" GER ", "deu"),  # case and padding from a replayed cache
        ("und", "und"),  # string und resolves like the object does
        ("english", None),  # full names are not codes
        ("eng-US", None),  # IETF-ish tags are not codes
        ("banana", None),  # junk is rejected
        ("", None),
        (None, None),
    ],
)
def test_alpha3_from_language_value(real_languages_table, value, expected):
    assert video_analyzer.alpha3_from_language_value(value) == expected


def test_embedded_audio_reader_accepts_alpha3_string(real_languages_table, video_file):
    """ffprobe/knowit sometimes yield a bare string language; a valid alpha3
    code must resolve instead of dropping the track."""
    from unittest.mock import patch

    data = {"subtitle": [], "audio": [{"language": "eng", "format": "AAC"}]}
    with patch(
        "utilities.video_analyzer.parse_video_metadata",
        return_value={"mediainfo": data},
    ):
        result = video_analyzer.embedded_audio_reader(video_file, 1e6)
        assert result == ["English"]


def test_embedded_audio_reader_normalizes_bibliographic_string(
    real_languages_table, video_file
):
    """A bibliographic tag (ger) must resolve to the same language a
    Language object would have produced (deu -> German)."""
    from unittest.mock import patch

    data = {"subtitle": [], "audio": [{"language": "ger", "format": "AC-3"}]}
    with patch(
        "utilities.video_analyzer.parse_video_metadata",
        return_value={"mediainfo": data},
    ):
        result = video_analyzer.embedded_audio_reader(video_file, 1e6)
        assert result == ["German"]


@pytest.mark.parametrize("bad_value", ["banana", "english", "eng-US"])
def test_embedded_audio_reader_drops_invalid_string(
    real_languages_table, video_file, bad_value
):
    """A string that is not exactly a known three-letter code still drops
    the track; prefix matches like 'english' must not slip through."""
    from unittest.mock import patch

    data = {"subtitle": [], "audio": [{"language": bad_value, "format": "AAC"}]}
    with patch(
        "utilities.video_analyzer.parse_video_metadata",
        return_value={"mediainfo": data},
    ):
        result = video_analyzer.embedded_audio_reader(video_file, 1e6)
        assert result == []


def test_embedded_audio_reader_custom_language_string_no_crash(
    real_languages_table, video_file
):
    """A string code that maps onto a CustomLanguage (por) must not crash in
    language_found, which expects a Language object."""
    from unittest.mock import patch

    data = {"subtitle": [], "audio": [{"language": "por", "format": "AAC"}]}
    with patch(
        "utilities.video_analyzer.parse_video_metadata",
        return_value={"mediainfo": data},
    ):
        result = video_analyzer.embedded_audio_reader(video_file, 1e6)
        assert result == ["Portuguese"]


def test_embedded_subs_reader_accepts_alpha3_string(real_languages_table, video_file):
    """A subtitle track whose language arrives as a bare valid alpha3 string
    is indexed instead of raising AttributeError in _handle_alpha3."""
    from unittest.mock import patch

    data = {
        "subtitle": [
            {
                "language": "eng",
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "",
            },
        ],
        "audio": [],
    }
    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert ["eng", False, False, "SubRip"] in result


def test_embedded_subs_reader_invalid_string_ignored(real_languages_table, video_file):
    """An unusable string language with no undefined-language default set
    means the track is ignored, not a crash."""
    from unittest.mock import patch

    data = {
        "subtitle": [
            {
                "language": "banana",
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "",
            },
        ],
        "audio": [],
    }
    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value=None),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert result == []


def test_embedded_subs_reader_unusable_string_not_claimed_by_und_default(
    real_languages_table, video_file
):
    """A garbage language tag must NOT be absorbed by the undefined-language
    default: that default is for tracks with no tag at all. A track without a
    tag still takes it."""
    from unittest.mock import patch

    data = {
        "subtitle": [
            {
                "language": "banana",
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "",
            },
            {
                "format": "SubRip",
                "forced": False,
                "hearing_impaired": False,
                "name": "",
            },
        ],
        "audio": [],
    }
    with (
        patch(
            "utilities.video_analyzer.parse_video_metadata",
            return_value={"mediainfo": data},
        ),
        patch("utilities.video_analyzer.alpha3_from_alpha2", return_value="spa"),
    ):
        result = video_analyzer.embedded_subs_reader(video_file, 1e6)
        assert result == [["spa", False, False, "SubRip"]]


@pytest.mark.parametrize("parser", ["ffprobe", "mediainfo"])
def test_parse_video_metadata_reports_permission_denied_without_calling_know(
    tmp_path, monkeypatch, caplog, parser
):
    import builtins
    import errno
    import os
    from unittest.mock import Mock

    from utilities import binaries

    locked = tmp_path / "locked.mkv"
    locked.write_bytes(b"video")
    monkeypatch.setattr(
        video_analyzer.settings.general, "embedded_subtitles_parser", parser
    )
    monkeypatch.setattr(
        video_analyzer.settings.general, "enable_strm_support", False, raising=False
    )
    monkeypatch.setattr(binaries, "get_binary", lambda name: f"/usr/bin/{name}")
    know_mock = Mock(return_value={})
    monkeypatch.setattr(video_analyzer, "know", know_mock)
    writes = []
    monkeypatch.setattr(
        video_analyzer.database, "execute", lambda *a, **kw: writes.append(a)
    )

    real_open = builtins.open

    def deny_open(path, *args, **kwargs):
        if os.fspath(path) == str(locked):
            raise PermissionError(errno.EACCES, "Permission denied", str(locked))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", deny_open)

    with caplog.at_level(logging.ERROR):
        with video_analyzer.capture_permission_errors() as denied:
            assert (
                video_analyzer.parse_video_metadata(
                    str(locked), 5, movie_file_id=9, use_cache=False
                )
                is None
            )

    know_mock.assert_not_called()
    assert writes == []
    assert str(locked) in denied
    assert "cannot read video file" in caplog.text
    assert "Permission denied" in caplog.text
    assert "Could it be corrupted?" not in caplog.text

    # An untraversable parent folder causes os.path.exists to return False and
    # os.stat to raise PermissionError; report permissions rather than missing.
    caplog.clear()
    hidden = str(tmp_path / "secret" / "movie.mkv")
    real_exists = os.path.exists
    real_stat = os.stat
    monkeypatch.setattr(
        video_analyzer.os.path,
        "exists",
        lambda p: False if p == hidden else real_exists(p),
    )

    def deny_stat(p, *args, **kwargs):
        if p == hidden:
            raise PermissionError(errno.EACCES, "Permission denied", hidden)
        return real_stat(p, *args, **kwargs)

    monkeypatch.setattr(video_analyzer.os, "stat", deny_stat)

    with caplog.at_level(logging.ERROR):
        with video_analyzer.capture_permission_errors() as denied_parent:
            assert (
                video_analyzer.parse_video_metadata(hidden, 5, use_cache=False) is None
            )

    know_mock.assert_not_called()
    assert hidden in denied_parent
    assert "cannot read video file" in caplog.text
    assert "cannot be found" not in caplog.text

    # An embedded NUL byte must return None instead of raising ValueError.
    assert (
        video_analyzer.parse_video_metadata("/tmp/bad\x00name.mkv", 5, use_cache=False)
        is None
    )


def test_knowit_initializes_with_installed_pymediainfo(monkeypatch):
    """Guard against pymediainfo breaking knowit provider initialization."""
    from knowit import api as knowit_api

    monkeypatch.setattr(knowit_api, "available_providers", {})
    knowit_api.initialize({})
    assert "mediainfo" in knowit_api.available_providers
