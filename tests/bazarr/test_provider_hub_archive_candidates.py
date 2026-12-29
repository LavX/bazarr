"""Archive mismatch rejects one download without disabling its provider."""

import base64
import hashlib
import io
import logging
import stat
from types import SimpleNamespace
import zipfile

import pytest
from subzero.language import Language

from provider_hub import protocol, registry, worker_runner
from provider_hub.worker import RequestNotAdmitted
from subliminal_patch import core, core_persistent
from subliminal_patch.exceptions import SubtitleCandidateRejected
from subliminal_patch.providers.utils import (
    get_archive_from_bytes,
    get_subtitle_from_archive,
)


SRT = b"1\n00:00:01,000 --> 00:00:02,000\nFixture\n"


def archive_payload(names, **extra):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        members = (
            names.items()
            if isinstance(names, dict)
            else ((name, SRT) for name in names)
        )
        for name, content in members:
            archive.writestr(name, content)
    body = buffer.getvalue()
    return {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
        "episode": 1,
        **extra,
    }


def formatted_archive_payload(kind, members, *, rar_mode=0o100644, **extra):
    if kind == "zip":
        return archive_payload(members, **extra)
    buffer = io.BytesIO()
    if kind == "rar":
        import struct
        import zlib

        def block(block_type, flags, body):
            header = struct.pack("<BHH", block_type, flags, 7 + len(body)) + body
            return struct.pack("<H", zlib.crc32(header) & 0xFFFF) + header

        # Stored RAR4 members exercise the real reader without an external writer.
        buffer.write(b"Rar!\x1a\x07\x00" + block(0x73, 0, b"\x00" * 6))
        for name, content in members.items():
            encoded = name.encode("ascii")
            header = struct.pack(
                "<LLBLLBBHL",
                len(content),
                len(content),
                3,
                zlib.crc32(content),
                0,
                20,
                0x30,
                len(encoded),
                rar_mode,
            )
            buffer.write(block(0x74, 0x8000, header + encoded) + content)
        buffer.write(block(0x7B, 0, b""))
    else:
        import py7zr

        assert kind == "7z"
        with py7zr.SevenZipFile(buffer, "w") as archive:
            for name, content in members.items():
                archive.writestr(content, name)
    body = buffer.getvalue()
    return {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
        "episode": 1,
        **extra,
    }


def symlink_archive_payload(
    kind, name="Show.S03E01.srt", target=b"private-target", **extra
):
    if kind == "rar":
        return formatted_archive_payload(
            "rar", {name: target}, rar_mode=(stat.S_IFLNK | 0o777), **extra
        )
    assert kind == "zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        member = zipfile.ZipInfo(name)
        member.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(member, target)
    body = buffer.getvalue()
    return {
        "archive_b64": base64.b64encode(body).decode("ascii"),
        "archive_sha256": hashlib.sha256(body).hexdigest(),
        "episode": 1,
        **extra,
    }


def archive_selection(mode, member):
    if mode == "pin":
        return {"member": member}, None
    if mode == "selector":
        return {"select_member": True}, lambda members: {
            "decision": "pin",
            "member": member,
        }
    if mode == "defer":
        return {"select_member": True}, lambda members: {"decision": "defer"}
    assert mode == "automatic"
    return {}, None


@pytest.mark.parametrize("kind", ["zip", "rar"])
@pytest.mark.parametrize("mode", ["automatic", "defer", "pin", "selector"])
@pytest.mark.parametrize("colon_subtitle", [False, True])
def test_streamed_archives_allow_colon_subtitles_and_metadata(
    kind, mode, colon_subtitle
):
    name = "Show: Pilot.S03E01.srt" if colon_subtitle else "Show.S03E01.srt"
    members = {"metadata: source.nfo": b"Fixture metadata", name: SRT}
    extra, selector = archive_selection(mode, name)
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(
            subtitle,
            formatted_archive_payload(kind, members, **extra),
            select_member_cb=selector,
        )
        is True
    )
    assert subtitle.content == SRT


@pytest.mark.parametrize("mode", ["automatic", "defer", "pin", "selector"])
@pytest.mark.parametrize("colon_subtitle", [False, True])
def test_disk_extracted_seven_zip_rejects_all_colon_entries_before_read(
    monkeypatch, mode, colon_subtitle
):
    name = "Show: Pilot.S03E01.srt" if colon_subtitle else "Show.S03E01.srt"
    members = (
        {name: SRT}
        if colon_subtitle
        else {"metadata: source.nfo": b"Fixture metadata", name: SRT}
    )
    extra, selector = archive_selection(mode, name)
    payload = formatted_archive_payload("7z", members, **extra)
    monkeypatch.setattr(
        protocol._SevenZipArchive,
        "read",
        lambda *a: pytest.fail("unsafe member was read"),
    )
    expected_exc = (
        protocol.WorkerProtocolError
        if mode == "pin" and colon_subtitle
        else SubtitleCandidateRejected
    )
    with pytest.raises(expected_exc, match="unsafe path"):
        protocol.worker_download_to_content(
            candidate(), payload, select_member_cb=selector
        )


@pytest.mark.parametrize("mode", ["automatic", "defer", "pin", "selector"])
def test_disk_extracted_seven_zip_without_colons_still_downloads(mode):
    name = "Show.S03E01.srt"
    extra, selector = archive_selection(mode, name)
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(
            subtitle,
            formatted_archive_payload("7z", {name: SRT}, **extra),
            select_member_cb=selector,
        )
        is True
    )
    assert subtitle.content == SRT


@pytest.mark.parametrize("kind", ["zip", "rar"])
@pytest.mark.parametrize(
    "name",
    [
        "C:/unsafe.srt",
        "C:unsafe.srt",
        "../unsafe.srt",
        "/unsafe.srt",
        "\\unsafe.srt",
        "nested/../unsafe.srt",
        "\\\\server\\unsafe.srt",
    ],
)
def test_streamed_archives_keep_drive_absolute_and_traversal_guards(kind, name):
    with pytest.raises(SubtitleCandidateRejected, match="unsafe path"):
        protocol.worker_download_to_content(
            candidate(), formatted_archive_payload(kind, {name: SRT})
        )


def candidate(identifier="result"):
    subtitle = protocol.HubWorkerSubtitle(
        "fixture", "fixture", identifier, Language("eng"), {}
    )
    subtitle.episode = 1
    subtitle.season = 3
    return subtitle


def pool_for(monkeypatch, payload, selector=None):
    downloads = []
    throttled = []

    class Provider:
        # The registered class stands for the plugin's proxy: the candidates here are the plugin's own.
        hub_proxy = True

        def initialize(self):
            pass

        def terminate(self):
            pass

        def download_subtitle(self, subtitle):
            downloads.append(subtitle)
            result = (
                payload if len(downloads) == 1 else archive_payload(["Show.S03E01.srt"])
            )
            protocol.worker_download_to_content(
                subtitle, result, select_member_cb=selector
            )

    monkeypatch.setattr(core, "provider_registry", {"fixture": Provider})
    pool = core.SZProviderPool(
        ["fixture"], {}, throttle_callback=lambda *a, **kw: throttled.append(a)
    )
    return pool, downloads, throttled


@pytest.mark.parametrize(
    "payload,selector",
    [
        (archive_payload(["Show.S03E03.srt", "Show.S03E03.cyr.srt"]), None),
        (archive_payload(["Show.S03E03.srt"]), None),
        (archive_payload(["poster.jpg"]), None),
        (archive_payload(["Show.S03E01.srt"], member="missing.srt"), None),
        (
            archive_payload(["Show.S03E01.srt"], select_member=True),
            lambda members: {"decision": "reject", "member": None},
        ),
        (
            archive_payload(["Show.S03E03.srt"], select_member=True),
            lambda members: {"decision": "defer", "member": None},
        ),
    ],
)
def test_rejected_archive_allows_next_candidate_from_same_provider(
    monkeypatch, payload, selector
):
    pool, downloads, throttled = pool_for(monkeypatch, payload, selector)
    rejected, accepted = candidate("first"), candidate("second")
    assert pool.download_subtitle(rejected) is False
    assert pool.download_subtitle(accepted) is True
    assert accepted.content == SRT
    assert rejected.content is None
    assert downloads == [rejected, accepted]
    assert throttled == []
    assert pool.discarded_providers == set()


@pytest.mark.parametrize(
    "names,extra",
    [
        (["Show.S03E01.srt"], {}),
        (["subtitle.srt"], {}),
        (["Show.S03E03.srt"], {"first_subtitle": True}),
        (["Show.S03E03.srt"], {"member": "Show.S03E03.srt"}),
        (["Show.S03E03.srt", "Show.S03E01.srt"], {}),
    ],
)
def test_legitimate_selection_and_explicit_overrides_still_download(names, extra):
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(subtitle, archive_payload(names, **extra))
        is True
    )
    assert subtitle.content == SRT


def test_authoritative_selector_pin_is_not_overridden_by_host_episode():
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(
            subtitle,
            archive_payload(["Show.S03E03.srt"], select_member=True),
            select_member_cb=lambda members: {"decision": "pin", "member": members[0]},
        )
        is True
    )


def test_legacy_archive_helper_keeps_single_member_behavior():
    payload = archive_payload(["Show.S03E03.srt"])
    archive = get_archive_from_bytes(base64.b64decode(payload["archive_b64"]))
    assert get_subtitle_from_archive(archive, episode=1) == SRT


@pytest.mark.parametrize(
    "name",
    [
        "Show.S03E01E02.srt",
        "Show.S03E01-E02.srt",
        "Show.S03E01-02.srt",
        "Show.3x01-02.srt",
    ],
)
@pytest.mark.parametrize("episode", [1, 2, 3])
def test_single_member_with_multiple_episodes_matches_any_included_episode(
    name, episode
):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    subtitle = candidate()
    payload = archive_payload([name], episode=episode)
    if episode == 3:
        with pytest.raises(SubtitleCandidateRejected):
            protocol.worker_download_to_content(subtitle, payload)
    else:
        assert protocol.worker_download_to_content(subtitle, payload) is True
        assert subtitle.content == SRT


@pytest.mark.parametrize(
    "name",
    [
        "Show.S03E01E02.srt",
        "Show.S03E01-E02.srt",
        "Show.S03E01-02.srt",
        "Show.3x01-02.srt",
    ],
)
@pytest.mark.parametrize("episode", [1, 2, 3])
@pytest.mark.parametrize("defer", [False, True])
def test_multi_member_combined_episode_selects_the_included_member(
    name, episode, defer
):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    subtitle = candidate()
    subtitle.episode = episode
    payload = archive_payload(
        {"Show.S03E09.srt": SRT.replace(b"Fixture", b"Wrong episode"), name: SRT},
        episode=episode,
        select_member=defer,
    )
    selector = (lambda members: {"decision": "defer"}) if defer else None
    if episode == 3:
        with pytest.raises(SubtitleCandidateRejected):
            protocol.worker_download_to_content(
                subtitle, payload, select_member_cb=selector
            )
        assert subtitle.content is None
    else:
        assert (
            protocol.worker_download_to_content(
                subtitle, payload, select_member_cb=selector
            )
            is True
        )
        assert subtitle.content == SRT


@pytest.mark.parametrize(
    "names", [["Show.S04E01.srt"], ["Show.S04E01.srt", "Show.S05E01.srt"]]
)
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("only_one", [False, True])
def test_wrong_season_continues_to_next_valid_candidate(
    monkeypatch, names, defer, only_one
):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    selector = (lambda members: {"decision": "defer"}) if defer else None
    rejected = selection_candidate(
        "wrong-season", archive_payload(names, select_member=defer), selector
    )
    accepted = selection_candidate("accepted")

    result, _, sink = select_best(pool, [rejected, accepted], only_one=only_one)

    assert result == downloads[-1:] == [accepted]
    assert downloads == [rejected, accepted]
    assert rejected.content is None and accepted.content == SRT
    assert [row["downloaded"] for row in sink] == [False, True]
    assert throttled == [] and pool.discarded_providers == set()


def test_multi_member_wrong_season_cannot_win_title_ranking():
    subtitle = candidate()
    payload = archive_payload(
        {
            "Show.S04E01 - Mondo Magic.srt": SRT.replace(b"Fixture", b"Wrong season"),
            "Show.S03E01.srt": SRT,
        },
        episode_title="Mondo Magic",
    )
    assert protocol.worker_download_to_content(subtitle, payload) is True
    assert subtitle.content == SRT


def test_host_matching_keeps_same_season_episode_title_priority():
    subtitle = candidate()
    subtitle.episode = 17
    payload = archive_payload(
        {
            "Show.S03E17.srt": SRT.replace(b"Fixture", b"Numeric match"),
            "Show.S03E35 - Mondo Magic.srt": SRT,
        },
        episode=17,
        episode_title="Mondo Magic",
    )
    assert protocol.worker_download_to_content(subtitle, payload) is True
    assert subtitle.content == SRT


def test_host_matching_keeps_forced_filtering():
    subtitle = candidate()
    payload = archive_payload(
        {
            "Show.S03E01.forced.srt": SRT.replace(b"Fixture", b"Forced match"),
            "Show.S03E01.srt": SRT,
        }
    )
    assert protocol.worker_download_to_content(subtitle, payload) is True
    assert subtitle.content == SRT


@pytest.mark.parametrize(
    "names", [["Show.S04E01.srt"], ["Show.S04E01.srt", "Show.S05E01.srt"]]
)
def test_unknown_season_does_not_reject_episode_match(names):
    subtitle = candidate()
    subtitle.season = None
    assert protocol.worker_download_to_content(subtitle, archive_payload(names)) is True
    assert subtitle.content == SRT


def test_legacy_matching_keeps_first_episode_and_ignores_season_context():
    payload = archive_payload(
        {
            "Show.S03E01E02.srt": SRT.replace(b"Fixture", b"Combined match"),
            "Show.S04E02.srt": SRT,
        },
        episode=2,
    )
    archive = get_archive_from_bytes(base64.b64decode(payload["archive_b64"]))
    assert get_subtitle_from_archive(archive, episode=2, season=3) == SRT


@pytest.mark.parametrize(
    "name", ["subtitle.srt", "Show.E01.srt", "Show.S03.srt", "Show.S03E01.srt"]
)
def test_single_member_missing_context_markers_remains_usable(name):
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(subtitle, archive_payload([name])) is True
    )
    assert subtitle.content == SRT


def test_wire_season_is_used_when_subtitle_has_no_season():
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    subtitle = candidate()
    subtitle.season = None
    with pytest.raises(SubtitleCandidateRejected):
        protocol.worker_download_to_content(
            subtitle, archive_payload(["Show.S04E01.srt"], season=3)
        )


@pytest.mark.parametrize("member_season", [3, 4])
def test_subtitle_season_takes_precedence_over_conflicting_wire_hint(member_season):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    subtitle = candidate()
    payload = archive_payload([f"Show.S0{member_season}E01.srt"], season=4)
    if member_season == 4:
        with pytest.raises(SubtitleCandidateRejected):
            protocol.worker_download_to_content(subtitle, payload)
    else:
        assert protocol.worker_download_to_content(subtitle, payload) is True
        assert subtitle.content == SRT


class ArchiveSearchWorker:
    def __init__(self, payload, display=None, selector=None):
        self.payload = payload
        self.display = display or {}
        self.selector = selector or {"decision": "defer"}
        self.selections = []
        self.searches = []

    def request(self, operation, request, timeout, *, admit=None):
        if admit is not None and not admit():
            raise RequestNotAdmitted()
        if operation == "search":
            self.searches.append(request["video"])
            payload = (
                self.payload(request["video"])
                if callable(self.payload)
                else self.payload
            )
            return SimpleNamespace(
                payload={
                    "candidates": [
                        {
                            "provider": "fixture",
                            "id": str(len(self.searches)),
                            "language": {"alpha3": "eng"},
                            "provider_payload": {
                                "result": payload,
                                "season": 99,
                                "episode": 99,
                            },
                            "display": self.display,
                            "matches": ["series", "season", "episode"],
                        }
                    ]
                }
            )
        assert operation == "download"
        assert (
            request["provider_payload"]["season"]
            == request["provider_payload"]["episode"]
            == 99
        )
        return SimpleNamespace(payload=request["provider_payload"]["result"])

    def select_archive_member(self, request, timeout):
        self.selections.append(request)
        return SimpleNamespace(payload=self.selector)


def registry_archive_search(
    payload, display=None, selector=None, season=3, episode=1, absolute_episode=None
):
    worker = ArchiveSearchWorker(payload, display, selector)
    provider = registry.HubProxyProvider(timeout=120, worker_client=worker)
    provider.provider_name = "fixture"
    video = core.Episode("/fixtures/Show.mkv", "Show", season, episode)
    video.absolute_episode = absolute_episode
    subtitles = provider.list_subtitles(video, {Language("eng")})
    assert len(subtitles) == 1
    assert (
        worker.searches[0]["season"] == season
        and worker.searches[0]["episode"] == episode
    )
    assert worker.searches[0]["absolute_episode"] == absolute_episode
    return provider, worker, subtitles[0]


@pytest.mark.parametrize("episodes", [[1, 2], (2, 1)], ids=["list", "unsorted_tuple"])
@pytest.mark.parametrize(
    "name,expected",
    [
        ("Show.S03E01.srt", True),
        ("Show.S03E01E02.srt", True),
        ("Show.S03E02.srt", False),
        ("Show.S03E02E03.srt", False),
        ("Show.S04E01.srt", False),
    ],
)
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("multiple", [False, True])
def test_multi_episode_archive_keeps_minimum_episode_policy(
    episodes, name, expected, defer, multiple
):
    from guessit import guessit
    from subliminal_patch.exceptions import SubtitleCandidateRejected
    from subliminal_patch.subtitle import guess_matches

    video = core.Episode("/fixtures/Show.mkv", "Show", 3, episodes)
    assert set(video.episodes) == {1, 2}
    assert video.episode == 1
    matches = guess_matches(video, guessit(name, options={"type": "episode"}))
    assert {"season", "episode"}.issubset(matches) is expected
    members = {name: SRT}
    if multiple:
        members["Show.S03E09.srt"] = SRT.replace(b"Fixture", b"Unrelated")
    worker = ArchiveSearchWorker(
        archive_payload(members, select_member=defer, episode=2)
    )
    provider = registry.HubProxyProvider(worker_client=worker)
    provider.provider_name = "fixture"
    subtitle = provider.list_subtitles(video, {Language("eng")})[0]
    if expected:
        assert provider.download_subtitle(subtitle) is True
        assert subtitle.content == SRT
    else:
        with pytest.raises(SubtitleCandidateRejected):
            provider.download_subtitle(subtitle)


@pytest.mark.parametrize("kind", ["movie", "season_only", "unknown_season"])
@pytest.mark.parametrize("hint", ["absent", "null", "conflicting"])
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("defer", [False, True])
def test_stored_request_context_keeps_intentionally_absent_numbers(
    kind, hint, multiple, defer
):
    video = (
        core.Movie("/fixtures/Film.mkv", "Film", year=2024)
        if kind == "movie"
        else core.Episode(
            "/fixtures/Show.mkv",
            "Show",
            3 if kind == "season_only" else None,
            None if kind == "season_only" else 1,
        )
    )
    members = {"Show.S03E01.srt": SRT}
    if multiple:
        members["Show.S04E09.srt"] = SRT.replace(b"Fixture", b"Stale hint")
    payload = archive_payload(members, select_member=defer)
    payload.pop("episode")
    if hint != "absent":
        payload.update(
            episode=9 if hint == "conflicting" else None,
            season=4 if hint == "conflicting" else None,
        )
    worker = ArchiveSearchWorker(
        payload, display={"season": 4, "episode": 9, "absolute_episode": 9}
    )
    provider = registry.HubProxyProvider(timeout=120, worker_client=worker)
    provider.provider_name = "fixture"
    subtitle = provider.list_subtitles(video, {Language("eng")})[0]
    request = worker.searches[0]
    assert request["season"] == (3 if kind == "season_only" else None)
    assert request["episode"] == (1 if kind == "unknown_season" else None)
    assert request["absolute_episode"] is None

    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT
    if defer:
        assert [(s["season"], s["episode"]) for s in worker.selections] == [
            (request["season"], request["episode"])
        ]


@pytest.mark.parametrize("hint", [2, [2, 3]])
def test_legacy_candidate_without_stored_context_keeps_wire_fallback(hint):
    subtitle = candidate()
    subtitle.season = subtitle.episode = None
    assert not hasattr(subtitle, "_requested_archive_context")
    payload = archive_payload(
        {
            "Show.S03E01.srt": SRT.replace(b"Fixture", b"Wrong hint"),
            "Show.S04E02.srt": SRT,
        },
        episode=hint,
        season=4,
    )
    assert protocol.worker_download_to_content(subtitle, payload) is True
    assert subtitle.content == SRT


@pytest.mark.parametrize(
    "name", ["Show.S03E01.srt", "49.srt", "Show.E49.srt", "Show.S03E48E49.srt"]
)
@pytest.mark.parametrize("multiple", [False, True])
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("episode_hint", [None, 49, 99])
def test_registry_archive_accepts_relative_or_absolute_request(
    name, multiple, defer, episode_hint
):
    names = (
        {"Show.S03E07.srt": SRT.replace(b"Fixture", b"Unrelated")} if multiple else {}
    )
    names[name] = SRT
    payload = archive_payload(names, episode=episode_hint, select_member=defer)
    provider, worker, subtitle = registry_archive_search(payload, absolute_episode=49)

    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT
    if defer:
        assert [(item["season"], item["episode"]) for item in worker.selections] == [
            (3, 1)
        ]


@pytest.mark.parametrize(
    "names", [["48.srt"], ["Show.S04E49.srt"], ["Show.S04E49.srt", "Show.S04E01.srt"]]
)
@pytest.mark.parametrize("defer", [False, True])
def test_registry_absolute_context_rejects_wrong_episode_and_season(names, defer):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    provider, _, subtitle = registry_archive_search(
        archive_payload(names, episode=49, select_member=defer), absolute_episode=49
    )
    with pytest.raises(SubtitleCandidateRejected):
        provider.download_subtitle(subtitle)
    assert subtitle.content is None


@pytest.mark.parametrize("defer", [False, True])
def test_registry_absolute_context_cannot_be_replaced_by_display_or_wire(defer):
    payload = archive_payload(
        {"50.srt": SRT.replace(b"Fixture", b"Forged absolute"), "49.srt": SRT},
        episode=50,
        select_member=defer,
    )
    display = {
        "episode": 50,
        "absolute_episode": 50,
        "_requested_archive_context": {"episode": 50, "absolute_episode": 50},
    }
    provider, _, subtitle = registry_archive_search(
        payload, display=display, absolute_episode=49
    )
    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT
    assert subtitle.episode == subtitle.absolute_episode == 50


@pytest.mark.parametrize("absolute_episode", [None, True, "49", -49])
def test_registry_unrequested_absolute_number_is_not_invented(absolute_episode):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    provider, _, subtitle = registry_archive_search(
        archive_payload(["49.srt"], episode=49),
        display={"absolute_episode": 49},
        absolute_episode=absolute_episode,
    )
    with pytest.raises(SubtitleCandidateRejected):
        provider.download_subtitle(subtitle)


@pytest.mark.parametrize(
    "episode,absolute_episode,name", [(None, 49, "49.srt"), (1, 1, "Show.S03E01.srt")]
)
def test_registry_absolute_only_or_duplicate_numbering(episode, absolute_episode, name):
    provider, _, subtitle = registry_archive_search(
        archive_payload([name], episode=None),
        episode=episode,
        absolute_episode=absolute_episode,
    )
    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT


def test_registry_absolute_context_is_kept_per_candidate_across_searches():
    def payload(video):
        return archive_payload(
            [f"{video['absolute_episode']}.srt"], episode=None, select_member=True
        )

    provider, worker, first = registry_archive_search(payload, absolute_episode=49)
    video = core.Episode("/fixtures/Other.mkv", "Show", 3, 2)
    video.absolute_episode = 50
    second = provider.list_subtitles(video, {Language("eng")})[0]
    video.absolute_episode = 51
    assert provider.download_subtitle(first) is True
    assert provider.download_subtitle(second) is True
    assert first.content == second.content == SRT
    assert [(item["season"], item["episode"]) for item in worker.selections] == [
        (3, 1),
        (3, 2),
    ]


@pytest.mark.parametrize(
    "override,selector",
    [
        ({"member": "Show.S04E99.srt"}, None),
        ({"first_subtitle": True}, None),
        ({"select_member": True}, {"decision": "pin", "member": "Show.S04E99.srt"}),
    ],
)
def test_registry_absolute_context_keeps_authoritative_pins(override, selector):
    provider, _, subtitle = registry_archive_search(
        archive_payload(["Show.S04E99.srt"], **override),
        selector=selector,
        absolute_episode=49,
    )
    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT


@pytest.mark.parametrize(
    "names", [["Show.S04E01.srt"], ["Show.S04E01.srt", "Show.S04E02.srt"]]
)
@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("episode_hint", ["absent", None, 1])
def test_registry_request_context_rejects_wrong_season(names, defer, episode_hint):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    payload = archive_payload(names, episode=episode_hint, select_member=defer)
    if episode_hint == "absent":
        payload.pop("episode")
    provider, _, subtitle = registry_archive_search(payload)
    with pytest.raises(SubtitleCandidateRejected):
        provider.download_subtitle(subtitle)
    assert subtitle.content is None


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("episode_hint", [None, 9])
def test_registry_request_overrides_display_and_wire_context(defer, episode_hint):
    display = {
        "season": 4,
        "episode": 9,
        "_requested_archive_context": {"season": 4, "episode": 9},
    }
    payload = archive_payload(
        {
            "Show.S04E09.srt": SRT.replace(b"Fixture", b"Display match"),
            "Show.S03E01.srt": SRT,
        },
        episode=episode_hint,
        season=4,
        select_member=defer,
    )
    provider, worker, subtitle = registry_archive_search(payload, display)
    assert subtitle.season == 4 and subtitle.episode == 9
    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT
    assert subtitle.season == 4 and subtitle.episode == 9
    if defer:
        assert [(r["season"], r["episode"]) for r in worker.selections] == [(3, 1)]


def test_registry_request_context_is_kept_per_candidate_across_searches():
    def payload(video):
        return archive_payload(
            [f"Show.S0{video['season']}E01.srt"], episode=None, select_member=True
        )

    provider, worker, first = registry_archive_search(payload)
    second = provider.list_subtitles(
        core.Episode("/fixtures/Other.mkv", "Show", 4, 1), {Language("eng")}
    )[0]
    assert provider.download_subtitle(first) is True
    assert provider.download_subtitle(second) is True
    assert first.content == second.content == SRT
    assert [(r["season"], r["episode"]) for r in worker.selections] == [(3, 1), (4, 1)]


@pytest.mark.parametrize(
    "override,selector",
    [
        ({"member": "Show.S04E09.srt"}, None),
        ({"first_subtitle": True}, None),
        ({"select_member": True}, {"decision": "pin", "member": "Show.S04E09.srt"}),
    ],
)
def test_registry_request_context_keeps_authoritative_overrides(override, selector):
    provider, _, subtitle = registry_archive_search(
        archive_payload(["Show.S04E09.srt"], **override), selector=selector
    )
    assert provider.download_subtitle(subtitle) is True
    assert subtitle.content == SRT


@pytest.mark.parametrize("matched", [False, True])
def test_host_season_only_context_filters_before_movie_shortcut(matched):
    from subliminal_patch.exceptions import SubtitleCandidateRejected

    subtitle = candidate()
    subtitle.episode = None
    names = {
        "Show.S04E01.srt": SRT.replace(b"Fixture", b"Wrong season"),
        "Show.S03E02.srt" if matched else "Show.S04E02.srt": SRT,
    }
    payload = archive_payload(names, episode=None)
    if matched:
        assert protocol.worker_download_to_content(subtitle, payload) is True
        assert subtitle.content == SRT
    else:
        with pytest.raises(SubtitleCandidateRejected):
            protocol.worker_download_to_content(subtitle, payload)


@pytest.mark.parametrize("season", [True, "3", -1, [], {}])
def test_malformed_wire_season_remains_a_protocol_error(season):
    with pytest.raises(protocol.WorkerProtocolError):
        protocol.worker_download_to_content(
            candidate(), archive_payload(["Show.S03E01.srt"], season=season)
        )


@pytest.mark.parametrize(
    "override", [{"first_subtitle": True}, {"member": "Show.S04E01.srt"}]
)
def test_authoritative_download_override_keeps_wrong_season_member(override):
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(
            subtitle, archive_payload(["Show.S04E01.srt"], **override)
        )
        is True
    )
    assert subtitle.content == SRT


@pytest.mark.parametrize("member", ["Show.S04E01.srt", "Show.S04E01.txt"])
def test_authoritative_selector_pin_keeps_offered_wrong_season_member(member):
    subtitle = candidate()
    assert (
        protocol.worker_download_to_content(
            subtitle,
            archive_payload([member], select_member=True),
            select_member_cb=lambda members: {"decision": "pin", "member": member},
        )
        is True
    )
    assert subtitle.content == SRT


@pytest.mark.parametrize("member", ["poster.jpg", ".hidden.srt", "missing.srt"])
def test_out_of_offer_selector_pin_keeps_provider_error_boundary(monkeypatch, member):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    offered = []

    def selector(members):
        offered.extend(members)
        members.append(member)
        return {"decision": "pin", "member": member}

    rejected = selection_candidate(
        "invalid-pin",
        archive_payload(
            ["Show.S03E01.srt", "poster.jpg", ".hidden.srt"], select_member=True
        ),
        selector,
    )
    same_provider = selection_candidate("same-provider")
    other_provider = selection_candidate("other-provider", provider="other")

    result, _, sink = select_best(pool, [rejected, same_provider, other_provider])

    assert offered == ["Show.S03E01.srt"]
    assert result == [other_provider]
    assert downloads == [rejected, other_provider]
    assert rejected.content is same_provider.content is None
    assert len(throttled) == 1 and pool.discarded_providers == {"fixture"}
    assert [row["downloaded"] for row in sink] == [False, False, True]


@pytest.mark.parametrize(
    "response",
    [
        None,
        [],
        "reject",
        {},
        {"decision": "unknown"},
        {"decision": "pin"},
        {"decision": "pin", "member": []},
        {"decision": "reject", "member": []},
        {"decision": "defer", "member": "unexpected.srt"},
        {"decision": "pin", "member": "missing.srt"},
        {"decision": "pin", "member": "../unsafe.srt"},
    ],
)
def test_malformed_selector_keeps_provider_error_handling(monkeypatch, response):
    pool, downloads, throttled = pool_for(
        monkeypatch,
        archive_payload(["valid.srt"], select_member=True),
        lambda members: response,
    )
    assert pool.download_subtitle(candidate()) is False
    assert pool.download_subtitle(candidate("second")) is False
    assert len(downloads) == len(throttled) == 1
    assert pool.discarded_providers == {"fixture"}


@pytest.mark.parametrize("response", [None, [], {}, {"decision": "unknown"}])
def test_runner_does_not_turn_malformed_selector_into_candidate_rejection(response):
    class Provider:
        # The registered class stands for the plugin's proxy: the candidates here are the plugin's own.
        hub_proxy = True

        def select_archive_member(self, **kwargs):
            return response

    with pytest.raises(ValueError):
        worker_runner._handle(Provider(), "select_archive_member", {})


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"archive_b64": 123},
        {"archive_b64": "!invalid!"},
        archive_payload(["valid.srt"], archive_sha256="0" * 64),
        {"archive_b64": base64.b64encode(b"invalid archive").decode("ascii")},
        archive_payload(["valid.srt"], member=[]),
        archive_payload(["valid.srt"], member="../unsafe.srt"),
        archive_payload(["valid.srt"], member="/absolute.srt"),
        archive_payload(["../unsafe.srt"], member="../unsafe.srt"),
        symlink_archive_payload("zip", member="../unsafe.srt"),
        archive_payload(["valid.srt"], episode="1"),
        archive_payload(["valid.srt"], first_subtitle="yes"),
        archive_payload(["valid.srt"], select_member=True),
    ],
)
def test_protocol_integrity_and_unsafe_payloads_still_discard_provider(
    monkeypatch, payload
):
    pool, downloads, throttled = pool_for(monkeypatch, payload)
    assert pool.download_subtitle(candidate()) is False
    assert len(downloads) == len(throttled) == 1
    assert pool.discarded_providers == {"fixture"}


@pytest.mark.parametrize(
    "payload,expected_reason",
    [
        (formatted_archive_payload("zip", {"../unsafe.srt": SRT}), "unsafe path"),
        (formatted_archive_payload("zip", {"/absolute.srt": SRT}), "unsafe path"),
        (formatted_archive_payload("zip", {"C:/drive.srt": SRT}), "unsafe path"),
        (formatted_archive_payload("rar", {"../unsafe.srt": SRT}), "unsafe path"),
        (formatted_archive_payload("rar", {"\\leading.srt": SRT}), "unsafe path"),
        (symlink_archive_payload("zip"), "symbolic link"),
        (symlink_archive_payload("rar"), "symbolic link"),
        (archive_payload([]), "No usable subtitle member"),
        (
            {
                "archive_b64": base64.b64encode(b"PK\x03\x04" + b"\x00" * 30).decode(
                    "ascii"
                ),
                "episode": 1,
            },
            "Unreadable or corrupt subtitle archive",
        ),
        (
            {
                "archive_b64": base64.b64encode(b"7z\xbc\xaf\x27\x1ctruncated").decode(
                    "ascii"
                ),
                "episode": 1,
            },
            "Unreadable or corrupt subtitle archive",
        ),
    ],
)
def test_unsafe_or_defective_archive_content_rejects_candidate_without_throttling(
    monkeypatch, payload, expected_reason
):
    pool, downloads, throttled = pool_for(monkeypatch, payload)
    rejected, accepted = candidate("bad-archive"), candidate("good-archive")

    assert pool.download_subtitle(rejected) is False
    assert rejected.content is None
    assert expected_reason in getattr(rejected, "rejected_reason", "")
    assert pool.download_subtitle(accepted) is True
    assert accepted.content == SRT
    assert downloads == [rejected, accepted]
    assert throttled == []
    assert pool.discarded_providers == set()


@pytest.mark.parametrize(
    "limit_attr,limit_value,members,expected_reason",
    [
        (
            "_MAX_MEMBER_BYTES",
            1,
            ["wrong.S03E03.srt"],
            "member exceeds the size limit",
        ),
        (
            "_MAX_ARCHIVE_TOTAL_BYTES",
            len(SRT) + 1,
            ["a.srt", "b.srt"],
            "decompresses past the size limit",
        ),
        (
            "_MAX_ARCHIVE_MEMBERS",
            1,
            ["a.srt", "b.srt"],
            "too many members",
        ),
    ],
)
def test_archive_size_and_count_guards_reject_candidate_without_throttling(
    monkeypatch, limit_attr, limit_value, members, expected_reason
):
    original_limit = getattr(protocol, limit_attr)
    monkeypatch.setattr(protocol, limit_attr, limit_value)
    pool, downloads, throttled = pool_for(monkeypatch, archive_payload(members))
    rejected, accepted = candidate("oversized"), candidate("clean")

    assert pool.download_subtitle(rejected) is False
    assert rejected.content is None
    assert expected_reason in getattr(rejected, "rejected_reason", "")
    assert throttled == []
    assert pool.discarded_providers == set()
    # Restore only the size/count cap so the follow-up clean archive from the same provider succeeds.
    monkeypatch.setattr(protocol, limit_attr, original_limit)
    assert pool.download_subtitle(accepted) is True
    assert accepted.content == SRT
    assert downloads == [rejected, accepted]


def test_excessive_member_count_rejection_does_not_materialize_namelist(monkeypatch):
    class CountBombArchive:
        def infolist(self):
            return [SimpleNamespace(file_size=1) for _ in range(10)]

        def namelist(self):
            pytest.fail("namelist() must not run when member count exceeds cap")

    monkeypatch.setattr(protocol, "_MAX_ARCHIVE_MEMBERS", 3)
    with pytest.raises(SubtitleCandidateRejected, match="too many members") as exc:
        protocol._guard_archive_members(CountBombArchive(), subtitle=candidate())
    assert "members=[]" in str(exc.value)


@pytest.mark.parametrize("member_name", ["", "sub\x00.srt", "../escape.srt"])
def test_guard_archive_members_rejects_empty_and_null_byte_names(member_name):
    class FakeArchive:
        def infolist(self):
            return [SimpleNamespace(file_size=10)]

        def namelist(self):
            return [member_name]

    with pytest.raises(SubtitleCandidateRejected):
        protocol._guard_archive_members(FakeArchive(), subtitle=candidate())


def test_guard_archive_members_rejects_seven_zip_style_bool_symlink():
    class FakeSevenZipArchive:
        def infolist(self):
            return [SimpleNamespace(is_symlink=True, uncompressed=10)]

        def namelist(self):
            return ["link.srt"]

        def read(self, name):
            pytest.fail("read() must not run after symlink detection")

    with pytest.raises(SubtitleCandidateRejected, match="symbolic link"):
        protocol._guard_archive_members(FakeSevenZipArchive(), subtitle=candidate())


@pytest.mark.parametrize("kind", ["zip", "rar"])
def test_unsafe_link_is_checked_before_language_or_episode_rejection(monkeypatch, kind):
    payload = symlink_archive_payload(kind, name="Show.S03E03.srt", select_member=True)
    selector_calls = []

    def selector(names):
        selector_calls.append(names)
        return {"decision": "reject"}

    pool, downloads, throttled = pool_for(monkeypatch, payload, selector)
    rejected, accepted = candidate("symlink-first"), candidate("clean-second")

    assert pool.download_subtitle(rejected) is False
    assert selector_calls == []
    assert rejected.content is None
    assert "symbolic link" in getattr(rejected, "rejected_reason", "")
    assert throttled == []
    assert pool.discarded_providers == set()
    assert pool.download_subtitle(accepted) is True
    assert accepted.content == SRT
    assert downloads == [rejected, accepted]


def test_unsafe_path_rejection_diagnostic_redacts_directories_and_drives():
    with pytest.raises(SubtitleCandidateRejected) as exc:
        protocol.worker_download_to_content(
            candidate("secret-cand"),
            formatted_archive_payload(
                "zip",
                {
                    "../../../../etc/secret_dir/passwd": SRT,
                    "C:\\Users\\alice\\private.srt": SRT,
                },
            ),
        )
    message = str(exc.value)
    assert "unsafe path" in message
    assert "secret_dir" not in message
    assert "Users" not in message
    assert "C:" not in message
    assert ".." not in message


def test_rejection_diagnostic_is_bounded_and_excludes_paths_urls_and_contents(
    monkeypatch, caplog
):
    names = [f"private-folder/Show.S03E03.variant{index}.srt" for index in range(30)]
    pool, _, _ = pool_for(monkeypatch, archive_payload(names))
    with caplog.at_level(logging.WARNING, logger="subliminal_patch"):
        assert (
            pool.download_subtitle(
                candidate("https://user:password@example.invalid/?token=secret")
            )
            is False
        )
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "Show.S03E03.variant0.srt" in messages
    assert "private-folder" not in messages
    assert "password" not in messages
    assert "token=secret" not in messages
    assert "Fixture" not in messages
    assert len(messages) < 1600


def selection_candidate(
    identifier, payload=None, selector=None, language="eng", provider="fixture"
):
    subtitle = candidate(identifier)
    subtitle.provider_name = provider
    subtitle.language = Language(language)
    subtitle.matches = {"series", "season", "episode"}
    subtitle.release_info = identifier
    subtitle.provider_payload = {
        "result": payload
        if payload is not None
        else archive_payload(["Show.S03E01.srt"]),
        "selector": selector,
    }
    return subtitle


def selection_pool_for(monkeypatch):
    downloads, throttled = [], []

    class Provider:
        # The registered class stands for the plugin's proxy: the candidates here are the plugin's own.
        hub_proxy = True

        def initialize(self):
            pass

        def terminate(self):
            pass

        def download_subtitle(self, subtitle):
            downloads.append(subtitle)
            protocol.worker_download_to_content(
                subtitle,
                subtitle.provider_payload["result"],
                select_member_cb=subtitle.provider_payload["selector"],
            )

    monkeypatch.setattr(
        core, "provider_registry", {"fixture": Provider, "other": Provider}
    )
    pool = core.SZProviderPool(
        ["fixture", "other"], {}, throttle_callback=lambda *a, **kw: throttled.append(a)
    )
    return pool, downloads, throttled


def select_best(
    pool, subtitles, only_one=True, languages=None, existing_languages=None
):
    video = core.Episode(
        "/fixtures/Show.S03E01.mkv",
        "Show",
        3,
        1,
        subtitle_languages=existing_languages or set(),
    )
    listed_languages, sink = [], []

    def list_subtitles(video, languages, report_stop=False, **kwargs):
        listed_languages.append(languages)
        return (subtitles, None) if report_stop else subtitles

    pool.list_subtitles_prioritized = list_subtitles
    result = core_persistent.download_best_subtitles(
        {video},
        languages or {Language("eng")},
        pool,
        only_one=only_one,
        candidate_sink=sink,
    )
    return result.get(video, []), listed_languages, sink


@pytest.mark.parametrize("only_one", [False, True])
def test_selection_loop_keeps_absolute_context_after_rejected_archive(
    monkeypatch, only_one
):
    provider, worker, rejected = registry_archive_search(
        archive_payload(["48.srt"], episode=49, select_member=True), absolute_episode=49
    )
    worker.payload = archive_payload(["49.srt"], episode=None, select_member=True)
    video = core.Episode("/fixtures/Show.mkv", "Show", 3, 1)
    video.absolute_episode = 49
    accepted = provider.list_subtitles(video, {Language("eng")})[0]
    downloads, throttled = [], []

    class Provider:
        # The registered class stands for the plugin's proxy: the candidates here are the plugin's own.
        hub_proxy = True

        def initialize(self):
            pass

        def terminate(self):
            pass

        def download_subtitle(self, subtitle):
            downloads.append(subtitle)
            return provider.download_subtitle(subtitle)

    monkeypatch.setattr(core, "provider_registry", {"fixture": Provider})
    pool = core.SZProviderPool(
        ["fixture"], {}, throttle_callback=lambda *a, **kw: throttled.append(a)
    )
    result, _, sink = select_best(pool, [rejected, accepted], only_one=only_one)

    assert result == [accepted]
    assert accepted.content == SRT and rejected.content is None
    assert downloads == [rejected, accepted]
    assert [row["downloaded"] for row in sink] == [False, True]
    assert [(item["season"], item["episode"]) for item in worker.selections] == [
        (3, 1),
        (3, 1),
    ]
    assert throttled == [] and pool.discarded_providers == set()


@pytest.mark.parametrize("only_one", [False, True])
@pytest.mark.parametrize(
    "payload,selector",
    [
        (archive_payload(["Show.S03E03.srt", "Show.S03E03.alt.srt"]), None),
        (archive_payload(["Show.S03E03.srt"]), None),
        (archive_payload(["poster.jpg"]), None),
        (archive_payload(["Show.S03E01.srt"], member="missing.srt"), None),
        (
            archive_payload(["Show.S03E01.srt"], select_member=True),
            lambda members: {"decision": "reject"},
        ),
        (
            archive_payload(["Show.S03E03.srt"], select_member=True),
            lambda members: {"decision": "defer"},
        ),
        (formatted_archive_payload("zip", {"../unsafe.srt": SRT}), None),
        (formatted_archive_payload("rar", {"/absolute.srt": SRT}), None),
        (symlink_archive_payload("zip"), None),
        (symlink_archive_payload("rar"), None),
        (
            {
                "archive_b64": base64.b64encode(b"PK\x03\x04" + b"\x00" * 30).decode(
                    "ascii"
                ),
                "episode": 1,
            },
            None,
        ),
        (
            {
                "archive_b64": base64.b64encode(b"7z\xbc\xaf\x27\x1ctruncated").decode(
                    "ascii"
                ),
                "episode": 1,
            },
            None,
        ),
    ],
)
def test_selection_loop_continues_after_archive_rejection(
    monkeypatch, only_one, payload, selector
):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    rejected = selection_candidate("first", payload, selector)
    accepted = selection_candidate("second")

    result, _, sink = select_best(pool, [rejected, accepted], only_one=only_one)

    assert result == [accepted]
    assert accepted.content == SRT
    assert rejected.content is None
    assert downloads == [rejected, accepted]
    assert [row["downloaded"] for row in sink] == [False, True]
    assert throttled == []
    assert pool.discarded_providers == set()


def test_single_subtitle_selection_stops_after_first_success(monkeypatch):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    first, duplicate = selection_candidate("first"), selection_candidate("duplicate")
    other_language = selection_candidate("other-language", language="fra")

    result, _, sink = select_best(
        pool,
        [first, duplicate, other_language],
        languages={Language("eng"), Language("fra")},
    )

    assert result == downloads == [first]
    assert first.content == SRT
    assert duplicate.content is other_language.content is None
    assert [row["downloaded"] for row in sink] == [True, False, False]
    assert not throttled and not pool.discarded_providers


def test_single_subtitle_selection_exhausts_rejected_candidates(monkeypatch):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    subtitles = [
        selection_candidate(str(index), archive_payload(["Show.S03E03.srt"]))
        for index in range(3)
    ]

    result, _, sink = select_best(pool, subtitles)

    assert result == []
    assert downloads == subtitles
    assert not any(row["downloaded"] for row in sink)
    assert not throttled and not pool.discarded_providers


def test_single_subtitle_selection_continues_after_invalid_subtitle_content(
    monkeypatch,
):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    invalid = selection_candidate(
        "invalid", {"content_b64": base64.b64encode(b"not subtitles").decode("ascii")}
    )
    accepted = selection_candidate("accepted")

    result, _, _ = select_best(pool, [invalid, accepted])

    assert result == [accepted]
    assert downloads == [invalid, accepted]
    assert accepted.content == SRT
    assert not throttled and not pool.discarded_providers


@pytest.mark.parametrize(
    "payload,selector",
    [
        (
            archive_payload(["Show.S03E01.srt"], select_member=True),
            lambda members: {"decision": "unknown"},
        ),
        (archive_payload(["Show.S03E01.srt"], archive_sha256="0" * 64), None),
        (archive_payload(["Show.S03E01.srt"], member="../unsafe.srt"), None),
        (archive_payload(["../unsafe.srt"], member="../unsafe.srt"), None),
    ],
)
def test_single_subtitle_selection_preserves_provider_failure_boundary(
    monkeypatch, payload, selector
):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    rejected = selection_candidate("first", payload, selector)
    same_provider = selection_candidate("same-provider")
    other_provider = selection_candidate("other-provider", provider="other")

    result, _, sink = select_best(pool, [rejected, same_provider, other_provider])

    assert result == [other_provider]
    assert downloads == [rejected, other_provider]
    assert len(throttled) == 1
    assert pool.discarded_providers == {"fixture"}
    assert same_provider.content is None
    assert [row["downloaded"] for row in sink] == [False, False, True]


def test_multiple_subtitle_selection_keeps_language_deduplication(monkeypatch):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    first, duplicate = selection_candidate("first"), selection_candidate("duplicate")
    other_language = selection_candidate("other-language", language="fra")

    result, _, _ = select_best(
        pool,
        [first, duplicate, other_language],
        only_one=False,
        languages={Language("eng"), Language("fra")},
    )

    assert result == downloads == [first, other_language]
    assert duplicate.content is None
    assert not throttled and not pool.discarded_providers


@pytest.mark.parametrize("only_one", [False, True])
def test_existing_requested_language_avoids_selection(monkeypatch, only_one):
    pool, downloads, throttled = selection_pool_for(monkeypatch)

    result, listed_languages, sink = select_best(
        pool,
        [selection_candidate("unused")],
        only_one=only_one,
        existing_languages={Language("eng")},
    )

    assert result == downloads == listed_languages == sink == throttled == []


def test_existing_language_is_excluded_from_the_caller_search(monkeypatch):
    pool, downloads, throttled = selection_pool_for(monkeypatch)
    accepted = selection_candidate("missing-language", language="fra")

    result, listed_languages, _ = select_best(
        pool,
        [accepted],
        only_one=False,
        languages={Language("eng"), Language("fra")},
        existing_languages={Language("eng")},
    )

    assert result == downloads == [accepted]
    assert listed_languages == [{Language("fra")}]
    assert not throttled and not pool.discarded_providers


def test_language_from_payload_wraps_unsupported_language_as_protocol_error():
    with pytest.raises(protocol.WorkerProtocolError, match="unsupported candidate"):
        protocol.language_from_payload({"alpha3": "zzz"})
    with pytest.raises(protocol.WorkerProtocolError, match="unsupported candidate"):
        protocol.language_from_payload({"alpha3": "eng", "country_alpha2": "INVALID"})


def test_schema1_list_subtitles_skips_malformed_candidates_when_valid_exist(caplog):
    from provider_hub.worker import WorkerResult

    class StubWorker:
        def request(self, op, payload, timeout=None, **kwargs):
            assert op == "search"
            return WorkerResult(
                ok=True,
                payload={
                    "candidates": [
                        {
                            "id": "good-1",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 1},
                        },
                        {
                            "id": "",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 2},
                        },
                        {
                            "id": "bad-lang",
                            "language": {"alpha3": "zzz"},
                            "provider_payload": {"file": 3},
                        },
                        "not-a-dict",
                        {
                            "id": "good-2",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 4},
                        },
                    ]
                },
                events=[],
            )

        def stop(self):
            pass

    class Proxy(registry.HubProxyProvider):
        provider_name = "fixture"
        languages = {Language("eng")}

        def __init__(self):
            super().__init__(worker_client=StubWorker())

    video = core.Episode("/fixtures/Show.S03E01.mkv", "Show", 3, 1)
    with caplog.at_level(logging.WARNING, logger="provider_hub.registry"):
        listed = Proxy().list_subtitles(video, {Language("eng")})

    assert [sub.worker_id for sub in listed] == ["good-1", "good-2"]
    assert any(
        "skipped 3 malformed candidate(s)" in rec.getMessage() for rec in caplog.records
    )


def test_schema1_list_subtitles_raises_when_all_candidates_are_malformed():
    from provider_hub.worker import WorkerResult

    class StubWorker:
        def request(self, op, payload, timeout=None, **kwargs):
            return WorkerResult(
                ok=True,
                payload={
                    "candidates": [
                        {
                            "id": "",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 1},
                        },
                        {
                            "id": "bad-lang",
                            "language": {"alpha3": "zzz"},
                            "provider_payload": {"file": 2},
                        },
                    ]
                },
                events=[],
            )

        def stop(self):
            pass

    class Proxy(registry.HubProxyProvider):
        provider_name = "fixture"
        languages = {Language("eng")}

        def __init__(self):
            super().__init__(worker_client=StubWorker())

    video = core.Episode("/fixtures/Show.S03E01.mkv", "Show", 3, 1)
    with pytest.raises(protocol.WorkerProtocolError, match="candidate.id is required"):
        Proxy().list_subtitles(video, {Language("eng")})


def test_schema2_list_subtitles_isolates_malformed_candidates_and_fails_when_none_valid(
    monkeypatch, caplog
):
    from provider_hub import plugin_host

    class SdkProxy(registry.SdkHubProxyProvider):
        provider_name = "sdk_fixture"
        languages = {Language("eng")}

    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda pid: (None, {}, {})
    )
    video = core.Movie("/fixtures/Film.2024.mkv", "Film", year=2024)

    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda *a, **kw: {
            "candidates": [
                {"id": "", "language": "en"},
                {"id": "bad-lang", "language": "not-a-lang"},
                {"id": "ok-1", "language": "en"},
            ]
        },
    )
    with caplog.at_level(logging.WARNING, logger="provider_hub.registry"):
        listed = SdkProxy().list_subtitles(video, {Language("eng")})
    assert [sub.worker_id for sub in listed] == ["ok-1"]
    assert any(
        "skipped 2 malformed candidate(s)" in rec.getMessage() for rec in caplog.records
    )

    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda *a, **kw: {"candidates": [{"id": "", "language": "en"}]},
    )
    with pytest.raises(protocol.WorkerProtocolError, match="candidate.id is required"):
        SdkProxy().list_subtitles(video, {Language("eng")})

    monkeypatch.setattr(plugin_host, "call_plugin", lambda *a, **kw: {"candidates": []})
    assert SdkProxy().list_subtitles(video, {Language("eng")}) == []


def test_pool_list_subtitles_does_not_throttle_when_valid_candidates_survive(
    monkeypatch,
):
    from provider_hub.worker import WorkerResult

    class StubWorker:
        def request(self, op, payload, timeout=None, **kwargs):
            return WorkerResult(
                ok=True,
                payload={
                    "candidates": [
                        {
                            "id": "",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 1},
                        },
                        {
                            "id": "good-1",
                            "language": {"alpha3": "eng"},
                            "provider_payload": {"file": 2},
                        },
                    ]
                },
                events=[],
            )

        def stop(self):
            pass

    class Proxy(registry.HubProxyProvider):
        provider_name = "fixture"
        languages = {Language("eng")}

        def __init__(self):
            super().__init__(worker_client=StubWorker())

    throttled = []
    monkeypatch.setattr(core, "provider_registry", {"fixture": Proxy})
    pool = core.SZProviderPool(
        ["fixture"], {}, throttle_callback=lambda *a, **kw: throttled.append(a)
    )
    video = core.Episode("/fixtures/Show.S03E01.mkv", "Show", 3, 1)

    listed = pool.list_subtitles_provider("fixture", video, {Language("eng")})

    assert [sub.worker_id for sub in listed] == ["good-1"]
    assert throttled == []
    assert pool.discarded_providers == set()
