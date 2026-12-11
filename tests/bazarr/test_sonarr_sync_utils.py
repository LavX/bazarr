# coding=utf-8
"""Phase 4 INC1 (#156): the Sonarr leaf API fetchers gain an optional
``arr_client``. With no client they run today's exact legacy path; with a
client they route through ArrClient.get(path). Both must produce an identical
URL / headers / timeout / verify for the default instance.
"""


class _Resp:
    def __init__(self, payload=None, status_code=200):
        self._payload = payload if payload is not None else [{"id": 1}]
        self.status_code = status_code

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _SpySession:
    def __init__(self):
        self.calls = []

    def get(self, url, timeout=None, verify=None, headers=None):
        self.calls.append(
            {"url": url, "timeout": timeout, "verify": verify, "headers": headers}
        )
        return _Resp()


def _mirror_client(http_get, api_key="KEY"):
    from app.config import get_ssl_verify, settings
    from arr_instances.client import ArrClient

    return ArrClient(
        kind="sonarr",
        ip=settings.sonarr.ip,
        port=settings.sonarr.port,
        base_url=settings.sonarr.base_url,
        ssl=settings.sonarr.ssl,
        verify_ssl=get_ssl_verify("sonarr"),
        api_key=api_key,
        http_timeout=settings.sonarr.http_timeout,
        http_get=http_get,
    )


def test_get_series_monitored_table_is_instance_scoped(schema_session, monkeypatch):
    # Two instances can hold the same sonarrSeriesId. The monitored lookup that
    # drives sync_only_monitored_series must return THIS instance's monitored
    # status, not whichever colliding row sorts first.
    from sqlalchemy import insert

    from app.database import TableShows
    from sonarr.sync import series

    monkeypatch.setattr(series, "database", schema_session)
    schema_session.execute(
        insert(TableShows).values(
            sonarrSeriesId=1, path="/a", title="A", arr_instance_id=5, monitored="True"
        )
    )
    schema_session.execute(
        insert(TableShows).values(
            sonarrSeriesId=1, path="/b", title="B", arr_instance_id=8, monitored="False"
        )
    )

    assert series.get_series_monitored_table(arr_instance_id=5) == {1: "True"}
    assert series.get_series_monitored_table(arr_instance_id=8) == {1: "False"}
    # Unscoped (None) stays legacy: collapses to one key, no crash.
    assert set(series.get_series_monitored_table().keys()) == {1}


def test_get_series_legacy_path_is_unchanged(monkeypatch):
    from app.config import get_ssl_verify, settings
    from sonarr.info import sonarr_headers, url_api_sonarr
    from sonarr.sync import utils

    spy = _SpySession()
    monkeypatch.setattr(utils, "sonarr_session", lambda: spy)

    utils.get_series_from_sonarr_api("KEY", 7)

    call = spy.calls[0]
    assert call["url"] == f"{url_api_sonarr()}series/7"
    assert call["timeout"] == int(settings.sonarr.http_timeout)
    assert call["verify"] == get_ssl_verify("sonarr")
    assert call["headers"] == sonarr_headers("KEY")


def test_get_series_client_path_matches_legacy_url(monkeypatch):
    from app.config import get_ssl_verify, settings
    from sonarr.info import url_api_sonarr
    from sonarr.sync import utils

    captured = {}

    def spy_get(url, headers=None, timeout=None, verify=None):
        captured.update(url=url, headers=headers, timeout=timeout, verify=verify)
        return _Resp()

    client = _mirror_client(spy_get)
    utils.get_series_from_sonarr_api("KEY", 7, arr_client=client)

    assert captured["url"] == f"{url_api_sonarr()}series/7"
    assert captured["timeout"] == int(settings.sonarr.http_timeout)
    assert captured["verify"] == get_ssl_verify("sonarr")
    assert captured["headers"]["X-Api-Key"] == "KEY"


def test_get_episodes_client_path_query_strings(monkeypatch):
    from sonarr.info import url_api_sonarr
    from sonarr.sync import utils

    urls = []

    def spy_get(url, headers=None, timeout=None, verify=None):
        urls.append(url)
        return _Resp()

    client = _mirror_client(spy_get)
    utils.get_episodes_from_sonarr_api("KEY", series_id=9, arr_client=client)
    utils.get_episodes_from_sonarr_api("KEY", episode_id=42, arr_client=client)

    assert urls[0] == f"{url_api_sonarr()}episode?seriesId=9&includeEpisodeFile=true"
    assert urls[1] == f"{url_api_sonarr()}episode/42"


def test_get_tags_handles_connection_error_on_both_paths(monkeypatch):
    import requests

    from sonarr.sync import utils

    class _BoomSession:
        def get(self, *a, **k):
            raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(utils, "sonarr_session", lambda: _BoomSession())
    assert utils.get_tags() == []

    def boom_get(*a, **k):
        raise requests.exceptions.ConnectionError("down")

    assert utils.get_tags(arr_client=_mirror_client(boom_get)) == []


def test_a_non_json_200_is_a_failed_fetch_not_an_exception(monkeypatch, caplog):
    # A proxy error page or a body cut short by an out-of-memory Sonarr comes
    # back as a 200 that is not JSON. Raising here escaped the whole sync.
    import logging

    import requests

    from sonarr.sync import utils

    class _HtmlResp:
        status_code = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        text = "<html>not json</html>"
        content = text.encode("utf-8")

        def raise_for_status(self):
            pass

        def json(self):
            raise requests.exceptions.JSONDecodeError("Expecting value", self.text, 0)

    class _HtmlSession:
        def get(self, *a, **k):
            return _HtmlResp()

    monkeypatch.setattr(utils, "sonarr_session", lambda: _HtmlSession())

    with caplog.at_level(logging.ERROR):
        assert utils.get_series_from_sonarr_api("KEY", 541) is None
        assert utils.get_series_from_sonarr_api("KEY") is None
        assert utils.get_episodes_from_sonarr_api("KEY", series_id=541) is None
        assert utils.get_episodesFiles_from_sonarr_api("KEY", series_id=541) is None

    assert caplog.text.count("non-JSON response from Sonarr") == 4
    assert "getting series 541" in caplog.text
    assert "getting the series list" in caplog.text
    assert "series_id=541" in caplog.text
    assert "status=200" in caplog.text
    assert "content_type=text/html; charset=utf-8" in caplog.text
    assert "KEY" not in caplog.text


def test_get_series_decode_shapes(monkeypatch):
    # The bulk call returns Sonarr's list as it came; the per-series call wraps
    # a single record in a list, and decodes the body only once.
    class _Session:
        def __init__(self, payload):
            self._payload = payload

        def get(self, *a, **k):
            return _Resp(self._payload)

    from sonarr.sync import utils

    monkeypatch.setattr(utils, "sonarr_session", lambda: _Session([{"id": 7}]))
    assert utils.get_series_from_sonarr_api("KEY") == [{"id": 7}]

    monkeypatch.setattr(utils, "sonarr_session", lambda: _Session({"id": 7}))
    assert utils.get_series_from_sonarr_api("KEY", 7) == [{"id": 7}]
