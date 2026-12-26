# coding=utf-8
"""write_new_subtitle: the write the editor's create route and Extract to file share.

Never over an existing file, a pair whole or not at all, one publication for
the media servers, and the configured permissions on every file written.
"""

import errno
import os
import stat
from contextlib import contextmanager

import pytest


@pytest.fixture
def published(monkeypatch):
    events = []
    monkeypatch.setattr("media_servers.events.notify_subtitle_mutation", events.append)
    return events


def test_writes_bytes_and_copies_files_then_publishes_once(tmp_path, published):
    from subtitles.new_subtitle import write_new_subtitle

    video = tmp_path / "Film.mkv"
    source = tmp_path / "cache.sub"
    source.write_bytes(b"\x00\x00\x01\xba pack")

    written = write_new_subtitle(
        str(video),
        [
            (str(tmp_path / "Film.hu.idx"), b"# VobSub index"),
            (str(tmp_path / "Film.hu.sub"), str(source)),
        ],
        "movie",
        7,
        operation="extract",
    )

    assert written == [str(tmp_path / "Film.hu.idx"), str(tmp_path / "Film.hu.sub")]
    assert (tmp_path / "Film.hu.idx").read_bytes() == b"# VobSub index"
    assert (tmp_path / "Film.hu.sub").read_bytes() == b"\x00\x00\x01\xba pack"
    assert [
        (e.media_type, e.video_path, e.subtitle_path, e.operation, e.arr_instance_id)
        for e in published
    ] == [("movie", str(video), str(tmp_path / "Film.hu.idx"), "extract", 7)]


@pytest.mark.parametrize("taken", ["Film.hu.idx", "Film.hu.sub", "Subs/Film.hu.idx"])
def test_one_taken_name_writes_nothing(tmp_path, published, taken):
    from subtitles.new_subtitle import SubtitleFileExists, write_new_subtitle

    (tmp_path / "Subs").mkdir()
    (tmp_path / taken).write_text("mine")

    with pytest.raises(SubtitleFileExists) as refused:
        write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [
                (str(tmp_path / "Film.hu.idx"), b"i"),
                (str(tmp_path / "Film.hu.sub"), b"s"),
            ],
            "movie",
            7,
            also_check=[str(tmp_path / "Subs" / "Film.hu.idx")],
        )

    assert refused.value.path == str(tmp_path / taken)
    assert (
        str(refused.value)
        == f"A subtitle file named {os.path.basename(taken)} already exists"
    )
    assert (tmp_path / taken).read_text() == "mine"
    written = sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
    )
    assert written == [taken]
    assert published == []


def test_a_failed_second_file_takes_the_first_back(tmp_path, published, monkeypatch):
    from subtitles import new_subtitle

    def no_space(path, source, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(new_subtitle, "copy_file_atomically", no_space)
    with pytest.raises(OSError):
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [
                (str(tmp_path / "Film.hu.idx"), b"i"),
                (str(tmp_path / "Film.hu.sub"), str(tmp_path / "cache.sub")),
            ],
            "movie",
            7,
        )
    assert list(tmp_path.iterdir()) == []
    assert published == []


def test_the_sports_guard_wraps_the_write_with_the_first_path(tmp_path, published):
    from subtitles.new_subtitle import write_new_subtitle

    seen = []

    @contextmanager
    def guard(*, output_path=None):
        seen.append(("enter", output_path, os.path.exists(output_path)))
        yield
        seen.append(("exit", output_path, os.path.exists(output_path)))

    write_new_subtitle(
        str(tmp_path / "event.mkv"),
        [(str(tmp_path / "event.fr.srt"), b"1")],
        "sports",
        3,
        publication_guard=guard,
    )

    assert seen == [
        ("enter", str(tmp_path / "event.fr.srt"), False),
        ("exit", str(tmp_path / "event.fr.srt"), True),
    ]


def test_chmod_applies_to_every_file(tmp_path, published, monkeypatch):
    from app.config import settings
    from subtitles.new_subtitle import write_new_subtitle

    monkeypatch.setattr(settings.general, "chmod_enabled", True)
    monkeypatch.setattr(settings.general, "chmod", "0600")

    write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(tmp_path / "Film.hu.idx"), b"i"), (str(tmp_path / "Film.hu.sub"), b"s")],
        "movie",
        7,
    )

    assert {
        oct((tmp_path / name).stat().st_mode & 0o777)
        for name in ("Film.hu.idx", "Film.hu.sub")
    } == {"0o600"}


def test_a_file_another_program_creates_while_writing_is_never_replaced(
    tmp_path, published, monkeypatch
):
    """The locks hold Bazarr+'s own writers back, not an arr importing extras.
    A name taken between the check and the publish refuses the write."""
    from subtitles import new_subtitle

    staging = new_subtitle._new_staging_file

    def foreign_writer_meanwhile(*args, **kwargs):
        made = staging(*args, **kwargs)
        (tmp_path / "Film.hu.srt").write_text("imported by another program")
        return made

    monkeypatch.setattr(new_subtitle, "_new_staging_file", foreign_writer_meanwhile)
    with pytest.raises(new_subtitle.SubtitleFileExists) as refused:
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [(str(tmp_path / "Film.hu.srt"), b"mine")],
            "movie",
            7,
        )

    assert refused.value.path == str(tmp_path / "Film.hu.srt")
    assert (tmp_path / "Film.hu.srt").read_text() == "imported by another program"
    assert [path.name for path in tmp_path.iterdir()] == ["Film.hu.srt"]
    assert published == []


@pytest.mark.parametrize("taken", [False, True], ids=["free", "taken-meanwhile"])
def test_without_hard_links_the_name_is_still_never_replaced(
    tmp_path, published, monkeypatch, taken
):
    import errno

    from subtitles import new_subtitle

    def no_links(source, target):
        if taken:
            (tmp_path / "Film.hu.srt").write_text("imported by another program")
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(new_subtitle.os, "link", no_links)
    if taken:
        with pytest.raises(new_subtitle.SubtitleFileExists):
            new_subtitle.write_new_subtitle(
                str(tmp_path / "Film.mkv"),
                [(str(tmp_path / "Film.hu.srt"), b"mine")],
                "movie",
                7,
            )
        assert (tmp_path / "Film.hu.srt").read_text() == "imported by another program"
        assert published == []
    else:
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [(str(tmp_path / "Film.hu.srt"), b"mine")],
            "movie",
            7,
        )
        assert (tmp_path / "Film.hu.srt").read_bytes() == b"mine"
        assert len(published) == 1
    assert [path.name for path in tmp_path.iterdir()] == ["Film.hu.srt"]


def test_a_short_write_never_publishes_a_truncated_file(
    tmp_path, published, monkeypatch
):
    from subtitles import new_subtitle

    write = os.write
    monkeypatch.setattr(
        new_subtitle.os, "write", lambda fd, data: write(fd, bytes(data[:3]))
    )
    payload = b"1\n00:00:01,000 --> 00:00:02,000\nHello there\n"

    new_subtitle.write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(tmp_path / "Film.hu.srt"), payload)],
        "movie",
        7,
    )
    new_subtitle.write_bytes_atomically(str(tmp_path / "Film.de.srt"), payload)

    assert (tmp_path / "Film.hu.srt").read_bytes() == payload
    assert (tmp_path / "Film.de.srt").read_bytes() == payload


def test_a_new_file_gets_the_mode_a_download_gets(tmp_path, published):
    """mkstemp's 0600 would hide the file from a media server running as
    another user; a new subtitle gets 0666 less the umask, like a download.
    The kernel applies the umask: nothing here reads or sets it."""
    from subtitles.new_subtitle import write_new_subtitle

    source = tmp_path / "cache.sub"
    source.write_bytes(b"pack")
    previous = os.umask(0o027)
    try:
        write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [
                (str(tmp_path / "Film.hu.idx"), b"i"),
                (str(tmp_path / "Film.hu.sub"), str(source)),
            ],
            "movie",
            7,
        )
        (tmp_path / "plain.srt").write_bytes(b"download")
    finally:
        os.umask(previous)

    modes = {
        name: oct((tmp_path / name).stat().st_mode & 0o777)
        for name in ("Film.hu.idx", "Film.hu.sub", "plain.srt")
    }
    assert modes == {
        "Film.hu.idx": "0o640",
        "Film.hu.sub": "0o640",
        "plain.srt": "0o640",
    }


def test_the_write_never_touches_the_process_umask_or_needs_fchmod(
    tmp_path, published, monkeypatch
):
    """The umask is process-wide, so a thread setting it races every other
    file created meanwhile; os.fchmod does not exist on Windows before 3.13."""
    from subtitles import new_subtitle

    def forbidden(*args):
        raise AssertionError("the new-subtitle write must not call this")

    monkeypatch.setattr(new_subtitle.os, "umask", forbidden)
    monkeypatch.delattr(new_subtitle.os, "fchmod", raising=False)
    monkeypatch.delattr(new_subtitle.os, "chmod", raising=False)

    new_subtitle.write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(tmp_path / "Film.hu.srt"), b"mine")],
        "movie",
        7,
    )

    assert (tmp_path / "Film.hu.srt").read_bytes() == b"mine"


def test_also_refuse_is_asked_under_the_locks_and_stops_the_write(
    tmp_path, published, monkeypatch
):
    from subtitles import new_subtitle

    held = []
    real_locks = new_subtitle.subtitle_write_locks

    def tracking_locks(*args, **kwargs):
        held.append("locked")
        return real_locks(*args, **kwargs)

    monkeypatch.setattr(new_subtitle, "subtitle_write_locks", tracking_locks)
    with pytest.raises(new_subtitle.SubtitleFileExists, match="Film.ASS"):
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [(str(tmp_path / "Film.en.srt"), b"x")],
            "movie",
            7,
            also_refuse=lambda: held and str(tmp_path / "Film.ASS") or None,
        )
    assert list(tmp_path.iterdir()) == [] and published == []


def test_a_failed_pair_never_takes_back_a_half_another_program_replaced(
    tmp_path, published, monkeypatch
):
    """The .idx is published, then the .sub fails. If another program put its
    own .idx there meanwhile, that file stays: only what this write published
    is taken back."""
    from subtitles import new_subtitle

    def replaced_then_no_space(path, source, **kwargs):
        foreign = tmp_path / "foreign.tmp"
        foreign.write_text("imported by another program")
        os.replace(foreign, tmp_path / "Film.hu.idx")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(new_subtitle, "copy_file_atomically", replaced_then_no_space)
    with pytest.raises(OSError):
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [
                (str(tmp_path / "Film.hu.idx"), b"i"),
                (str(tmp_path / "Film.hu.sub"), str(tmp_path / "cache.sub")),
            ],
            "movie",
            7,
        )
    assert (tmp_path / "Film.hu.idx").read_text() == "imported by another program"
    assert published == []


def test_the_writers_return_the_identity_of_the_file_they_published(tmp_path):
    from subtitles import new_subtitle

    source = tmp_path / "cache.sub"
    source.write_bytes(b"pack")
    written = new_subtitle.write_bytes_atomically(
        str(tmp_path / "a.srt"), b"a", replace=False
    )
    copied = new_subtitle.copy_file_atomically(
        str(tmp_path / "b.sub"), str(source), replace=False
    )

    assert written == new_subtitle.file_identity(str(tmp_path / "a.srt")) is not None
    assert copied == new_subtitle.file_identity(str(tmp_path / "b.sub")) is not None


def test_a_replacement_keeps_the_mode_of_the_file_it_replaces(
    tmp_path, published, monkeypatch
):
    """os.replace keeps the temporary file's mode. A replacement must publish
    with the mode the subtitle already had, or a media server running as
    another user can no longer read it."""
    from app.config import settings
    from subtitles.new_subtitle import write_new_subtitle

    monkeypatch.setattr(settings.general, "chmod_enabled", False)
    original = tmp_path / "Film.en.srt"
    original.write_bytes(b"old")
    os.chmod(original, 0o644)

    write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(original), b"new")],
        "movie",
        7,
        operation="edit",
        replace=True,
    )

    assert original.read_bytes() == b"new"
    assert stat.S_IMODE(original.stat().st_mode) == 0o644
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Film.en.srt"]


def test_a_rejected_replacement_puts_the_original_back(tmp_path, published):
    """The sports publication boundary validates on its way out, after the file
    was replaced. A rejection there must leave the original subtitle, not a
    failure message over the new file."""
    from subtitles.new_subtitle import write_new_subtitle

    original = tmp_path / "event.en.srt"
    original.write_bytes(b"old")

    @contextmanager
    def guard(*, output_path=None):
        yield
        raise ValueError("the recording changed")

    with pytest.raises(ValueError, match="the recording changed"):
        write_new_subtitle(
            str(tmp_path / "event.mkv"),
            [(str(original), b"new")],
            "sports",
            3,
            operation="edit",
            replace=True,
            publication_guard=guard,
        )

    assert original.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["event.en.srt"]
    assert published == []


def test_a_replacement_with_no_destination_gets_the_normal_creation_mode(
    tmp_path, published
):
    from subtitles.new_subtitle import write_new_subtitle

    control = tmp_path / "control.srt"
    control.write_bytes(b"x")
    target = tmp_path / "Film.en.srt"

    write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(target), b"new")],
        "movie",
        7,
        operation="edit",
        replace=True,
    )

    assert stat.S_IMODE(target.stat().st_mode) == stat.S_IMODE(control.stat().st_mode)


def test_a_failed_mode_change_leaves_the_original_untouched(
    tmp_path, published, monkeypatch
):
    from app.config import settings
    from subtitles import new_subtitle

    monkeypatch.setattr(settings.general, "chmod_enabled", False)
    original = tmp_path / "Film.en.srt"
    original.write_bytes(b"old")
    # Give the original a distinct mode so apply_mode_best_effort actually invokes chmod.
    original.chmod(0o600)
    real_chmod = os.chmod

    def refuse_staging(path, *args, **kwargs):
        if os.path.basename(path).startswith(".bazarr-new-"):
            raise OSError(errno.EIO, "Input/output error")
        return real_chmod(path, *args, **kwargs)

    monkeypatch.setattr(new_subtitle.os, "chmod", refuse_staging)
    with pytest.raises(OSError) as caught:
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [(str(original), b"new")],
            "movie",
            7,
            operation="edit",
            replace=True,
        )

    assert caught.value.errno == errno.EIO
    assert original.read_bytes() == b"old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Film.en.srt"]
    assert published == []


def test_a_foreign_file_put_there_during_a_failed_pair_stays(
    tmp_path, published, monkeypatch
):
    from subtitles import new_subtitle

    first = tmp_path / "Film.hu.idx"
    first.write_bytes(b"original index")

    def foreign_then_fail(path, source, **kwargs):
        foreign = tmp_path / "foreign.tmp"
        foreign.write_bytes(b"another program")
        os.replace(foreign, first)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(new_subtitle, "copy_file_atomically", foreign_then_fail)
    with pytest.raises(OSError):
        new_subtitle.write_new_subtitle(
            str(tmp_path / "Film.mkv"),
            [
                (str(first), b"new index"),
                (str(tmp_path / "Film.hu.sub"), str(tmp_path / "cache.sub")),
            ],
            "movie",
            7,
            replace=True,
        )

    assert first.read_bytes() == b"another program"
    backups = [
        path for path in tmp_path.iterdir() if path.name.startswith(".bazarr-replaced-")
    ]
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"original index"
    assert sorted(
        path.name
        for path in tmp_path.iterdir()
        if not path.name.startswith(".bazarr-replaced-")
    ) == ["Film.hu.idx"]
    assert published == []


def test_a_restore_refuses_a_file_that_appeared_meanwhile(tmp_path):
    from subtitles import new_subtitle

    backup = tmp_path / ".bazarr-replaced-one.tmp"
    backup.write_bytes(b"original")
    target = tmp_path / "Film.en.srt"
    target.write_bytes(b"another program")

    assert new_subtitle._restore_backup(str(backup), str(target)) is False
    assert target.read_bytes() == b"another program"
    assert backup.read_bytes() == b"original"


def _no_hard_links(*args, **kwargs):
    raise OSError(errno.EPERM, "Operation not permitted")


def test_a_restore_without_hard_links_keeps_the_copy_when_the_name_is_taken(
    tmp_path, monkeypatch
):
    from subtitles import new_subtitle

    backup = tmp_path / ".bazarr-replaced-one.tmp"
    backup.write_bytes(b"original")
    target = tmp_path / "Film.en.srt"
    target.write_bytes(b"another program")
    monkeypatch.setattr(new_subtitle.os, "link", _no_hard_links)

    assert new_subtitle._restore_backup(str(backup), str(target)) is False
    assert target.read_bytes() == b"another program"
    assert backup.read_bytes() == b"original"


def test_a_restore_without_hard_links_keeps_the_copy_when_the_write_fails(
    tmp_path, monkeypatch
):
    from subtitles import new_subtitle

    backup = tmp_path / ".bazarr-replaced-one.tmp"
    backup.write_bytes(b"original")
    target = tmp_path / "Film.en.srt"
    monkeypatch.setattr(new_subtitle.os, "link", _no_hard_links)
    real_open = os.open

    def refuse_target(path, *args, **kwargs):
        if path == str(target):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(new_subtitle.os, "open", refuse_target)
    with pytest.raises(OSError):
        new_subtitle._restore_backup(str(backup), str(target))

    assert backup.read_bytes() == b"original"
    assert not target.exists()


def test_a_restore_refuses_a_dangling_symlink(tmp_path):
    from subtitles import new_subtitle

    backup = tmp_path / ".bazarr-replaced-one.tmp"
    backup.write_bytes(b"original")
    target = tmp_path / "Film.en.srt"
    os.symlink(tmp_path / "missing", target)

    assert new_subtitle._restore_backup(str(backup), str(target)) is False
    assert os.path.islink(target)
    assert backup.read_bytes() == b"original"


_UNSUPPORTED_CHMOD_ERRNOS = [
    code
    for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
]


def test_replacement_skips_chmod_when_mode_already_matches(
    tmp_path, published, monkeypatch
):
    from app.config import settings
    from subtitles import new_subtitle

    monkeypatch.setattr(settings.general, "chmod_enabled", False)
    original = tmp_path / "Film.en.srt"
    original.write_bytes(b"old")
    chmod_calls = []
    real_chmod = os.chmod

    def spy_chmod(path, mode, *args, **kwargs):
        chmod_calls.append((path, mode))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", spy_chmod)
    new_subtitle.write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(original), b"new")],
        "movie",
        7,
        operation="edit",
        replace=True,
    )

    assert original.read_bytes() == b"new"
    # Only the mkstemp backup (0o600) may differ from original's umask mode;
    # the staged replacement file already matches and must never call chmod.
    assert not any(
        os.path.basename(path).startswith(".bazarr-new-") for path, _ in chmod_calls
    )


@pytest.mark.parametrize("err_code", _UNSUPPORTED_CHMOD_ERRNOS)
def test_replacement_proceeds_when_chmod_is_unsupported(
    tmp_path, published, monkeypatch, err_code
):
    from app.config import settings
    from subtitles import new_subtitle

    monkeypatch.setattr(settings.general, "chmod_enabled", False)
    original = tmp_path / "Film.en.srt"
    original.write_bytes(b"old")
    original.chmod(0o600)

    def refuse_chmod(path, mode, *args, **kwargs):
        raise OSError(err_code, os.strerror(err_code), path)

    monkeypatch.setattr(os, "chmod", refuse_chmod)
    new_subtitle.write_new_subtitle(
        str(tmp_path / "Film.mkv"),
        [(str(original), b"new")],
        "movie",
        7,
        operation="edit",
        replace=True,
    )

    assert original.read_bytes() == b"new"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Film.en.srt"]
    assert len(published) == 1


def test_restore_backup_without_hard_links_proceeds_when_chmod_is_unsupported(
    tmp_path, monkeypatch
):
    from subtitles import new_subtitle

    backup = tmp_path / ".bazarr-replaced-one.tmp"
    backup.write_bytes(b"original")
    backup.chmod(0o600)
    target = tmp_path / "Film.en.srt"
    monkeypatch.setattr(new_subtitle.os, "link", _no_hard_links)

    def refuse_chmod(path, mode, *args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted", path)

    monkeypatch.setattr(os, "chmod", refuse_chmod)
    assert new_subtitle._restore_backup(str(backup), str(target)) is True
    assert target.read_bytes() == b"original"
    assert not backup.exists()


@pytest.mark.parametrize("err_code", _UNSUPPORTED_CHMOD_ERRNOS)
@pytest.mark.parametrize("explicit_mode", [None, 0o640])
def test_staged_subtitle_write_tolerates_unsupported_chmod(
    tmp_path, monkeypatch, err_code, explicit_mode
):
    from subtitles.tools.subsync_engines import write_subtitle_file

    video = tmp_path / "Film.mkv"
    destination = tmp_path / "Film.en.srt"
    destination.write_bytes(b"old subtitle")
    destination.chmod(0o600)

    def refuse_chmod(path, mode, *args, **kwargs):
        raise OSError(err_code, os.strerror(err_code), path)

    monkeypatch.setattr(os, "chmod", refuse_chmod)
    write_subtitle_file(
        str(video),
        str(destination),
        b"new subtitle",
        mode=explicit_mode,
    )

    assert destination.read_bytes() == b"new subtitle"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Film.en.srt"]


def test_staged_subtitle_write_reraises_eio_and_leaves_original_intact(
    tmp_path, monkeypatch
):
    from subtitles.tools.subsync_engines import write_subtitle_file

    video = tmp_path / "Film.mkv"
    destination = tmp_path / "Film.en.srt"
    destination.write_bytes(b"old subtitle")
    destination.chmod(0o600)

    def fail_io(path, mode, *args, **kwargs):
        raise OSError(errno.EIO, "Input/output error", path)

    monkeypatch.setattr(os, "chmod", fail_io)
    with pytest.raises(OSError) as caught:
        write_subtitle_file(str(video), str(destination), b"new subtitle")

    assert caught.value.errno == errno.EIO
    assert destination.read_bytes() == b"old subtitle"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["Film.en.srt"]


def test_apply_mode_best_effort_skips_matching_mode_and_tolerates_eperm(
    tmp_path, monkeypatch
):
    from subtitles.tools.subsync_engines import (
        apply_mode_best_effort,
        copy_mode_best_effort,
    )

    target = tmp_path / "Film.en.srt"
    target.write_bytes(b"hello")
    current_mode = stat.S_IMODE(target.stat().st_mode)

    called = []
    monkeypatch.setattr(os, "chmod", lambda p, m: called.append((p, m)))
    assert apply_mode_best_effort(str(target), current_mode) is True
    assert called == []

    source = tmp_path / "Other.en.srt"
    source.write_bytes(b"world")
    different_mode = 0o600 if current_mode != 0o600 else 0o644

    def refuse_eperm(path, mode):
        raise PermissionError(errno.EPERM, "Operation not permitted", path)

    monkeypatch.setattr(os, "chmod", refuse_eperm)
    assert apply_mode_best_effort(str(target), different_mode) is False

    # copy_mode_best_effort propagates EIO when modes differ.
    monkeypatch.undo()
    source.chmod(different_mode)
    monkeypatch.setattr(
        os,
        "chmod",
        lambda path, mode: (_ for _ in ()).throw(
            OSError(errno.EIO, "Input/output error", path)
        ),
    )
    with pytest.raises(OSError) as caught:
        copy_mode_best_effort(str(source), str(target))
    assert caught.value.errno == errno.EIO


def test_post_write_chmod_helpers_tolerate_eperm_and_reraise_eio(tmp_path, monkeypatch):
    from app.config import settings
    from subtitles.sync import _prepare_source_overwrite
    from utilities.post_processing import set_chmod

    target = tmp_path / "Film.en.srt"
    target.write_bytes(b"hello")
    target.chmod(0o600)
    monkeypatch.setattr(settings.general, "chmod_enabled", True)
    monkeypatch.setattr(settings.general, "chmod", "0644")

    monkeypatch.setattr(
        os,
        "chmod",
        lambda path, mode: (_ for _ in ()).throw(
            PermissionError(errno.EPERM, "Operation not permitted", path)
        ),
    )
    # Neither post-processing set_chmod nor sync overwrite prep fails on EPERM.
    set_chmod(str(target))
    _prepare_source_overwrite(str(target))

    monkeypatch.setattr(
        os,
        "chmod",
        lambda path, mode: (_ for _ in ()).throw(
            OSError(errno.EIO, "Input/output error", path)
        ),
    )
    with pytest.raises(OSError) as caught:
        set_chmod(str(target))
    assert caught.value.errno == errno.EIO

    with pytest.raises(OSError) as caught:
        _prepare_source_overwrite(str(target))
    assert caught.value.errno == errno.EIO


def test_save_subtitles_and_postprocess_subtitles_tolerate_chmod_eperm(
    tmp_path, monkeypatch
):
    from api.subtitles import subtitles as subtitles_api
    from app.config import settings
    from subliminal_patch.core import save_subtitles
    from subliminal_patch.subtitle import Subtitle
    from subzero.language import Language

    video = tmp_path / "Film.mkv"
    video.write_bytes(b"video")
    target = tmp_path / "Film.en.srt"
    target.write_bytes(b"1\n00:00:01,000 --> 00:00:02,000\nOld\n")
    target.chmod(0o600)

    monkeypatch.setattr(settings.general, "chmod_enabled", True)
    monkeypatch.setattr(settings.general, "chmod", "0644")
    monkeypatch.setattr(settings.general, "subfolder", "current")
    monkeypatch.setattr(
        os,
        "chmod",
        lambda path, mode: (_ for _ in ()).throw(
            PermissionError(errno.EPERM, "Operation not permitted", path)
        ),
    )

    sub = Subtitle(Language("eng"))
    sub.content = b"1\n00:00:01,000 --> 00:00:02,000\nNew\n"
    saved = save_subtitles(str(video), [sub], chmod=0o644)
    assert len(saved) == 1
    assert target.read_bytes() == sub.content

    reindexed = []
    monkeypatch.setattr(
        subtitles_api,
        "store_subtitles_movie",
        lambda *args, **kwargs: reindexed.append(args),
    )
    monkeypatch.setattr(subtitles_api, "event_stream", lambda **kwargs: None)
    monkeypatch.setattr(
        subtitles_api.path_mappings,
        "path_replace_reverse_instance",
        lambda path, *args, **kwargs: path,
    )
    subtitles_api.postprocess_subtitles(
        str(target), str(video), "movie", None, 1, arr_instance_id=None
    )
    assert len(reindexed) == 1
