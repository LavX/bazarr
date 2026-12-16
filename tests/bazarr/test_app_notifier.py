from app import notifier


class DummyRecord:
    def __init__(self, payload):
        self._payload = payload

    def to_dict(self):
        return self._payload


def test_build_media_variables_empty_on_missing_inputs():
    assert notifier._build_media_variables(None, "movie") == {}
    assert notifier._build_media_variables(DummyRecord({"title": "Foo"}), "") == {}


def test_build_media_variables_prefixes_keys():
    record = DummyRecord({"title": "Foo", "radarrId": 42})

    result = notifier._build_media_variables(record, "movie")

    assert result == {
        "bazarr_movie_title": "Foo",
        "bazarr_movie_radarrId": 42,
    }


def test_expand_notifier_url_replaces_multiple_placeholders():
    url = (
        "json://localhost/?:title={bazarr_movie_title}"
        "&:id={bazarr_movie_radarrId}&:path={bazarr_movie_path}"
    )
    media_variables = {
        "bazarr_movie_title": "My Movie",
        "bazarr_movie_radarrId": 42,
        "bazarr_movie_path": "/media/Movies/My Movie (2024).mkv",
    }

    result = notifier._expand_notifier_url(url, media_variables)

    assert "{bazarr_movie_title}" not in result
    assert "{bazarr_movie_radarrId}" not in result
    assert "{bazarr_movie_path}" not in result
    assert "title=My%20Movie" in result
    assert "id=42" in result
    assert "path=%2Fmedia%2FMovies%2FMy%20Movie%20%282024%29.mkv" in result


def test_expand_notifier_url_blanks_unknown_bazarr_placeholders_and_keeps_non_bazarr():
    url = "json://localhost/?:known={bazarr_movie_title}&:unknown={bazarr_missing}&:other={title}"
    media_variables = {"bazarr_movie_title": "Known"}

    result = notifier._expand_notifier_url(url, media_variables)

    assert "known=Known" in result
    assert "unknown=" in result
    assert "{bazarr_missing}" not in result
    assert "{title}" in result


def test_expand_notifier_url_none_values_become_empty_string():
    url = "json://localhost/?:path={bazarr_movie_path}"
    media_variables = {"bazarr_movie_path": None}

    result = notifier._expand_notifier_url(url, media_variables)

    assert result.endswith("?:path=")


def test_expand_notifier_url_concatenation_blanks_missing_bazarr_key():
    url = "json://localhost/?:path={bazarr_movie_path}{bazarr_episode_path}"
    media_variables = {"bazarr_movie_path": "/media/Movies/My Movie (2024).mkv"}

    result = notifier._expand_notifier_url(url, media_variables)

    assert "path=%2Fmedia%2FMovies%2FMy%20Movie%20%282024%29.mkv" in result
    assert "{bazarr_episode_path}" not in result


# ---------------------------------------------------------------------------
# _has_custom_notifier gates the expensive full-row + variable-expansion path
# ---------------------------------------------------------------------------


class _Provider:
    """Tiny stand-in for the named-tuple-ish rows that
    get_notifier_providers() returns."""

    def __init__(self, name, url):
        self.name = name
        self.url = url


def test_has_custom_notifier_true_for_form_xml_json():
    for name in ("Form", "XML", "JSON"):
        assert notifier._has_custom_notifier([_Provider(name, "x://y")]) is True


def test_has_custom_notifier_false_for_regular_providers():
    assert (
        notifier._has_custom_notifier(
            [
                _Provider("Discord", "discord://w/t"),
                _Provider("Telegram", "tgram://x"),
            ]
        )
        is False
    )


def test_has_custom_notifier_true_when_any_one_is_custom():
    """A single Form/XML/JSON entry alongside regular providers still
    triggers the full-row fetch path; that's correct because the custom
    one needs the variables."""
    assert (
        notifier._has_custom_notifier(
            [
                _Provider("Discord", "discord://w/t"),
                _Provider("JSON", "json://example/"),
            ]
        )
        is True
    )


def test_has_custom_notifier_false_on_empty_list():
    assert notifier._has_custom_notifier([]) is False


def test_format_year_suffix_renders_only_when_populated():
    assert notifier._format_year_suffix(2024) == " (2024)"
    assert notifier._format_year_suffix("2024") == " (2024)"
    assert notifier._format_year_suffix(None) == ""
    assert notifier._format_year_suffix("") == ""
    assert notifier._format_year_suffix("0") == ""


# ---------------------------------------------------------------------------
# Opt-in enhanced notifications (general.enhanced_notifications)
# ---------------------------------------------------------------------------


class _FakeApprise:
    sent = []

    def __init__(self, asset=None):
        self.asset = asset
        self.urls = []

    def add(self, url):
        self.urls.append(url)

    def notify(self, **kwargs):
        _FakeApprise.sent.append((list(self.urls), kwargs))


def _run_send(
    monkeypatch,
    enhanced,
    names,
    message,
    media_title="A & B (2020)",
    links=(("IMDb", "https://www.imdb.com/title/tt1"),),
    media_variables=None,
):
    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier.settings.general, "enhanced_notifications", enhanced, raising=False
    )
    providers = [_Provider(n, f"{n.lower()}://x") for n in names]
    notifier._send(providers, media_variables, media_title, message, links)
    return {url: kw for urls, kw in _FakeApprise.sent for url in urls}


_UPGRADED_RESULT = (
    "Portuguese subtitles upgraded from OpenSubtitles with a score of 92.5%."
)


def test_enhanced_notifications_defaults_to_disabled():
    from app.config import settings

    assert settings.general.enhanced_notifications is False


def test_send_unchanged_when_enhanced_disabled(monkeypatch):
    sent = _run_send(monkeypatch, False, ["Telegram", "Discord"], _UPGRADED_RESULT)

    for name in ("telegram", "discord"):
        assert sent[f"{name}://x"] == {
            "title": "Bazarr notification",
            "body": f"A & B (2020) : {_UPGRADED_RESULT}",
        }


def test_send_enhanced_applies_to_all_providers_except_webhooks(monkeypatch):
    from apprise import NotifyFormat

    sent = _run_send(
        monkeypatch,
        True,
        ["Telegram", "Discord", "Form", "XML", "JSON"],
        _UPGRADED_RESULT,
    )

    for name in ("telegram", "discord"):
        assert sent[f"{name}://x"] == {
            "title": "Bazarr - Subtitle Upgraded",
            "body": (
                "A & B (2020)\n"
                "Language: Portuguese\n"
                "Provider: OpenSubtitles\n"
                "Score: 92.5%\n"
                "IMDb: https://www.imdb.com/title/tt1"
            ),
            "body_format": NotifyFormat.TEXT,
        }
    for name in ("form", "xml", "json"):
        assert sent[f"{name}://x"] == {
            "title": "Bazarr notification",
            "body": f"A & B (2020) : {_UPGRADED_RESULT}",
        }


def test_send_enhanced_parses_download_manual_and_modifier_variants(monkeypatch):
    downloaded = "English HI AI-translated subtitles downloaded from OpenSubtitles.com with a score of 95.25%."
    sent_dl = _run_send(monkeypatch, True, ["Telegram"], downloaded, links=())
    assert sent_dl["telegram://x"]["title"] == "Bazarr - Subtitle Downloaded"
    assert sent_dl["telegram://x"]["body"] == (
        "A & B (2020)\n"
        "Language: English HI AI-translated\n"
        "Provider: OpenSubtitles.com\n"
        "Score: 95.25%"
    )

    manual = "French forced subtitles manually downloaded from Podnapisi with a score of 100%."
    sent_manual = _run_send(monkeypatch, True, ["Telegram"], manual, links=())
    assert (
        sent_manual["telegram://x"]["title"] == "Bazarr - Subtitle Manually Downloaded"
    )
    assert sent_manual["telegram://x"]["body"] == (
        "A & B (2020)\nLanguage: French forced\nProvider: Podnapisi\nScore: 100%"
    )


def test_send_enhanced_handles_manual_upload_message(monkeypatch):
    sent = _run_send(
        monkeypatch,
        True,
        ["Telegram"],
        "Spanish HI Subtitles manually uploaded.",
        links=(),
    )

    assert sent["telegram://x"]["title"] == "Bazarr - Subtitle Manually Uploaded"
    assert sent["telegram://x"]["body"] == "A & B (2020)\nLanguage: Spanish HI"


def test_send_enhanced_no_missing_subtitles_title(monkeypatch):
    sent = _run_send(
        monkeypatch, True, ["Telegram"], "There are no missing subtitles in this movie."
    )

    assert sent["telegram://x"]["title"] == "Bazarr - No Missing Subtitles"
    assert sent["telegram://x"]["body"] == (
        "A & B (2020)\n"
        "There are no missing subtitles in this movie.\n"
        "IMDb: https://www.imdb.com/title/tt1"
    )


def test_send_enhanced_unrecognised_and_invalid_score_use_generic_title(monkeypatch):
    sent = _run_send(
        monkeypatch, True, ["Telegram"], "Something else happened.", links=()
    )
    assert sent["telegram://x"]["title"] == "Bazarr - Notification"
    assert sent["telegram://x"]["body"] == "A & B (2020)\nSomething else happened."

    bad_score = (
        "English subtitles downloaded from OpenSubtitles with a score of 1.2.3%."
    )
    sent_bad = _run_send(monkeypatch, True, ["Telegram"], bad_score, links=())
    assert sent_bad["telegram://x"]["title"] == "Bazarr - Notification"
    assert sent_bad["telegram://x"]["body"] == f"A & B (2020)\n{bad_score}"


def test_send_notifications_series_enhanced_includes_links(schema_session, monkeypatch):
    from app.database import TableEpisodes, TableShows

    monkeypatch.setattr(notifier, "database", schema_session)
    schema_session.add(
        TableShows(
            id=101,
            sonarrSeriesId=101,
            arr_instance_id=1,
            path="/tv/show",
            title="Test Show",
            year="2021",
            imdbId="tt1234567",
            tvdbId=98765,
            tags="[]",
        )
    )
    schema_session.flush()
    schema_session.add(
        TableEpisodes(
            id=201,
            series_id=101,
            sonarrEpisodeId=201,
            sonarrSeriesId=101,
            arr_instance_id=1,
            path="/tv/show/s01e02.mkv",
            title="Pilot Two",
            season=1,
            episode=2,
            monitored="True",
            subtitles="[]",
        )
    )
    schema_session.flush()

    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier,
        "get_notifier_providers",
        lambda: [_Provider("Telegram", "tgram://tok/chat")],
    )
    monkeypatch.setattr(notifier.settings.general, "enhanced_notifications", True)

    notifier.send_notifications(101, 201, _UPGRADED_RESULT, arr_instance_id=1)

    assert len(_FakeApprise.sent) == 1
    urls, payload = _FakeApprise.sent[0]
    assert urls == ["tgram://tok/chat"]
    assert payload["title"] == "Bazarr - Subtitle Upgraded"
    assert payload["body"] == (
        "Test Show (2021) - S01E02 - Pilot Two\n"
        "Language: Portuguese\n"
        "Provider: OpenSubtitles\n"
        "Score: 92.5%\n"
        "IMDb: https://www.imdb.com/title/tt1234567\n"
        "TVDb: https://www.thetvdb.com/?tab=series&id=98765\n"
        "Trakt: https://trakt.tv/search/tvdb/98765?id_type=show"
    )


def test_send_notifications_movie_enhanced_includes_links_and_handles_missing_ids(
    schema_session, monkeypatch
):
    from app.database import TableMovies

    monkeypatch.setattr(notifier, "database", schema_session)
    schema_session.add(
        TableMovies(
            id=301,
            radarrId=301,
            arr_instance_id=1,
            path="/movies/one.mkv",
            title="Movie One",
            year="2023",
            tmdbId="555",
            imdbId="tt7654321",
            monitored="True",
            subtitles="[]",
            tags="[]",
        )
    )
    schema_session.add(
        TableMovies(
            id=302,
            radarrId=302,
            arr_instance_id=1,
            path="/movies/two.mkv",
            title="Movie Two",
            year="",
            tmdbId="",
            imdbId=None,
            monitored="True",
            subtitles="[]",
            tags="[]",
        )
    )
    schema_session.flush()

    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier,
        "get_notifier_providers",
        lambda: [_Provider("Discord", "discord://id/tok")],
    )
    monkeypatch.setattr(notifier.settings.general, "enhanced_notifications", True)

    notifier.send_notifications_movie(301, _UPGRADED_RESULT, arr_instance_id=1)
    notifier.send_notifications_movie(302, _UPGRADED_RESULT, arr_instance_id=1)

    assert len(_FakeApprise.sent) == 2
    assert _FakeApprise.sent[0][1]["body"] == (
        "Movie One (2023)\n"
        "Language: Portuguese\n"
        "Provider: OpenSubtitles\n"
        "Score: 92.5%\n"
        "TMDb: https://www.themoviedb.org/movie/555\n"
        "IMDb: https://www.imdb.com/title/tt7654321\n"
        "Trakt: https://trakt.tv/movies/tt7654321"
    )
    assert _FakeApprise.sent[1][1]["body"] == (
        "Movie Two\nLanguage: Portuguese\nProvider: OpenSubtitles\nScore: 92.5%"
    )


def test_send_notifications_sports_and_league_enhanced(schema_session, monkeypatch):
    from app.database import TableArrInstances, TableSportsEvents, TableSportsLeagues

    monkeypatch.setattr(notifier, "database", schema_session)
    schema_session.add(
        TableArrInstances(
            id=9, kind="sportarr", name="Sportarr", stable_key="sportarr-9", port=1867
        )
    )
    schema_session.flush()
    schema_session.add(
        TableSportsLeagues(
            id=501, arr_instance_id=9, sportarrLeagueId=1, title="Formula 1"
        )
    )
    schema_session.flush()
    schema_session.add(
        TableSportsEvents(
            id=601,
            arr_instance_id=9,
            league_id=501,
            sportarrEventId=10,
            file_id=11,
            path="/sports/f1.mkv",
            title="Monaco GP",
            missing_subtitles="[]",
        )
    )
    schema_session.flush()

    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier,
        "get_notifier_providers",
        lambda: [_Provider("Telegram", "tgram://tok/chat")],
    )
    monkeypatch.setattr(notifier.settings.general, "enhanced_notifications", True)

    notifier.send_notifications_sports(
        601,
        "English subtitles downloaded from OpenSubtitles with a score of 91.0%.",
        arr_instance_id=9,
    )
    notifier.send_notifications_sports_league(
        501,
        "There are no missing subtitles in this league.",
        arr_instance_id=9,
    )

    assert len(_FakeApprise.sent) == 2
    assert _FakeApprise.sent[0][1]["title"] == "Bazarr - Subtitle Downloaded"
    assert _FakeApprise.sent[0][1]["body"] == (
        "Formula 1 - Monaco GP\n"
        "Language: English\n"
        "Provider: OpenSubtitles\n"
        "Score: 91.0%"
    )
    assert _FakeApprise.sent[1][1]["title"] == "Bazarr - No Missing Subtitles"
    assert _FakeApprise.sent[1][1]["body"] == (
        "Formula 1\nThere are no missing subtitles in this league."
    )


def test_send_notifications_source_enhanced_movie_episode_and_sports(monkeypatch):
    from types import SimpleNamespace

    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier,
        "get_notifier_providers",
        lambda: [_Provider("Telegram", "tgram://tok/chat")],
    )
    monkeypatch.setattr(notifier.settings.general, "enhanced_notifications", True)

    movie_source = SimpleNamespace(
        kind="movie",
        title="Source Film",
        year=2024,
        group_title=None,
        season=None,
        episode=None,
        tmdb_id="777",
        imdb_id="tt0000777",
        tvdb_id=None,
        series_imdb_id=None,
        series_tvdb_id=None,
    )
    episode_source = SimpleNamespace(
        kind="episode",
        title="Episode Title",
        year=2024,
        group_title="Source Show",
        season=2,
        episode=5,
        tmdb_id=None,
        imdb_id=None,
        tvdb_id=None,
        series_imdb_id="tt0000888",
        series_tvdb_id=888,
    )
    sports_source = SimpleNamespace(
        kind="sports_event",
        title="Final Match",
        year=2025,
        group_title="Champions League",
        season=None,
        episode=None,
        tmdb_id=None,
        imdb_id=None,
        tvdb_id=None,
        series_imdb_id=None,
        series_tvdb_id=None,
    )

    msg = "English subtitles downloaded from OpenSubtitles with a score of 96.0%."
    notifier.send_notifications_source(movie_source, msg)
    notifier.send_notifications_source(episode_source, msg)
    notifier.send_notifications_source(sports_source, msg)

    assert len(_FakeApprise.sent) == 3
    assert _FakeApprise.sent[0][1]["body"] == (
        "Source Film (2024)\n"
        "Language: English\n"
        "Provider: OpenSubtitles\n"
        "Score: 96.0%\n"
        "TMDb: https://www.themoviedb.org/movie/777\n"
        "IMDb: https://www.imdb.com/title/tt0000777\n"
        "Trakt: https://trakt.tv/movies/tt0000777"
    )
    assert _FakeApprise.sent[1][1]["body"] == (
        "Source Show - S02E05 - Episode Title\n"
        "Language: English\n"
        "Provider: OpenSubtitles\n"
        "Score: 96.0%\n"
        "IMDb: https://www.imdb.com/title/tt0000888\n"
        "TVDb: https://www.thetvdb.com/?tab=series&id=888\n"
        "Trakt: https://trakt.tv/search/tvdb/888?id_type=show"
    )
    assert _FakeApprise.sent[2][1]["body"] == (
        "Champions League - Final Match\n"
        "Language: English\n"
        "Provider: OpenSubtitles\n"
        "Score: 96.0%"
    )


def test_send_notifications_source_episode_does_not_use_episode_ids_for_show_links(
    monkeypatch,
):
    from types import SimpleNamespace

    _FakeApprise.sent = []
    monkeypatch.setattr(notifier, "Apprise", _FakeApprise)
    monkeypatch.setattr(
        notifier,
        "get_notifier_providers",
        lambda: [_Provider("Telegram", "tgram://tok/chat")],
    )
    monkeypatch.setattr(notifier.settings.general, "enhanced_notifications", True)

    episode_only_ids = SimpleNamespace(
        kind="episode",
        title="Episode Title",
        year=2024,
        group_title="Source Show",
        season=1,
        episode=3,
        tmdb_id=None,
        imdb_id="tt9999999",
        tvdb_id=999999,
        series_imdb_id=None,
        series_tvdb_id=None,
    )

    msg = "English subtitles downloaded from OpenSubtitles with a score of 96.0%."
    notifier.send_notifications_source(episode_only_ids, msg)

    assert len(_FakeApprise.sent) == 1
    assert _FakeApprise.sent[0][1]["body"] == (
        "Source Show - S01E03 - Episode Title\n"
        "Language: English\n"
        "Provider: OpenSubtitles\n"
        "Score: 96.0%"
    )
