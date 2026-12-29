# coding=utf-8
"""Tests for the generic ``media_write`` permission, scoped sandbox, and ``host.subtitles.v1`` delete/reindex."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugin_platform_helpers import service_manifest


def _resolved_worker(tmp_path: Path, permissions: list[str] | tuple[str, ...]):
    from provider_hub.plugin_host import ResolvedWorker

    bundle = tmp_path / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    return ResolvedWorker(
        plugin_id="generic_media_plugin",
        interpreter=Path(sys.executable),
        bundle=bundle,
        entry="plugin:Plugin",
        manifest={
            "schema_version": 2,
            "id": "generic_media_plugin",
            "kind": "post_processor",
            "permissions": list(permissions),
        },
        kind="post_processor",
    )


def _setup_worker_dirs(tmp_path: Path, monkeypatch):
    from app.get_args import args

    cfg = tmp_path / "config_root"
    for sub in ("config", "db", "backup"):
        (cfg / sub).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(args, "config_dir", str(cfg))
    hub_dir = tmp_path / "hub_root"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("provider_hub.state.provider_hub_dir", lambda: hub_dir)
    data_dir = tmp_path / "plugin_data"
    temp_dir = tmp_path / "plugin_tmp"
    return cfg, data_dir, temp_dir


def _make_target(
    media_type: str,
    video_path: Path,
    *,
    raw_subtitles: list | None = None,
    item_id: int = 42,
    series_id: int | None = 7,
    arr_instance_id: int | None = 1,
    source_context=None,
):
    from provider_hub.host_ops import ResolvedTarget

    return ResolvedTarget(
        media_type=media_type,
        item_id=item_id,
        arr_instance_id=arr_instance_id,
        video_path=str(video_path),
        db_path=str(video_path),
        title="Sample Title",
        year=2025,
        profile_id=1,
        series_id=series_id if media_type == "episode" else None,
        scene_name="Sample.Title.2025",
        raw_subtitles=list(raw_subtitles or []),
        missing_subtitles=[],
        audio_language=["en"],
        source_context=source_context,
    )


# --------------------------------------------------------------------------- Manifest & Consent


def test_manifest_accepts_media_write_permission():
    from provider_hub.plugin_manifest import PERMISSIONS, parse_plugin_manifest

    assert "media_write" in PERMISSIONS
    manifest = service_manifest(
        "media_writer",
        kind="post_processor",
        kind_api="bazarr.post_processor.v1",
        permissions=["binaries", "media_read", "media_write"],
    )
    parsed = parse_plugin_manifest(manifest)
    assert parsed.permissions == ("binaries", "media_read", "media_write")


def test_consent_marks_media_write_enforced_when_filesystem_sandbox_enforced():
    from provider_hub.closure import Closure, Member
    from provider_hub.consent import (
        DECLARED,
        ENFORCED,
        install_summary,
        permission_mark,
    )
    from provider_hub.plugin_manifest import parse_plugin_manifest

    enforced_sandbox = {
        "workers_sandboxed": True,
        "filesystem": ENFORCED,
        "network": ENFORCED,
    }
    unsandboxed = {"workers_sandboxed": False, "filesystem": "none", "network": "none"}

    assert (
        permission_mark(
            "media_write", enforced_sandbox, kind="post_processor", artifact="python"
        )
        == ENFORCED
    )
    assert (
        permission_mark(
            "media_write", unsandboxed, kind="post_processor", artifact="python"
        )
        == DECLARED
    )
    assert (
        permission_mark("media_write", enforced_sandbox, kind="service", artifact="oci")
        == DECLARED
    )

    base_manifest = service_manifest(
        "media_writer",
        kind="post_processor",
        kind_api="bazarr.post_processor.v1",
        permissions=["media_read"],
    )
    write_manifest = service_manifest(
        "media_writer",
        kind="post_processor",
        kind_api="bazarr.post_processor.v1",
        permissions=["media_read", "media_write"],
    )

    def _summarize(m):
        plugin = parse_plugin_manifest(m)
        member = Member(
            plugin=plugin,
            entry={"manifest": m, "source": "official"},
            reason="requested",
        )
        return install_summary(
            Closure(members=(member,), satisfied_by=(), external=()),
            lambda src: {"id": src, "official": True},
            sandbox=enforced_sandbox,
        )

    s_read = _summarize(base_manifest)
    s_write = _summarize(write_manifest)
    assert {"name": "media_write", "mark": ENFORCED} in s_write["permissions"]
    assert s_write["digest"] != s_read["digest"]


# --------------------------------------------------------------------------- Sandbox worker_spec & call_plugin


def test_worker_spec_grants_read_write_only_to_target_parent_when_media_write_declared(
    tmp_path, monkeypatch
):
    from provider_hub import plugin_host

    _cfg, data_dir, temp_dir = _setup_worker_dirs(tmp_path, monkeypatch)
    media_root = tmp_path / "media"
    target_dir = media_root / "MovieA"
    sibling_dir = media_root / "MovieB"
    target_dir.mkdir(parents=True)
    sibling_dir.mkdir(parents=True)
    video = target_dir / "movie_a.mkv"
    video.write_bytes(b"video")

    # 1. With media_write permission AND allow_media_write=True -> read_write includes ONLY target_dir
    resolved_rw = _resolved_worker(tmp_path, ["media_read", "media_write"])
    spec_rw = plugin_host.worker_spec(
        resolved_rw,
        data_dir,
        temp_dir,
        frozenset(),
        video_path=video,
        allow_media_write=True,
    )
    rw_paths = set(spec_rw.policy.read_write)
    assert os.path.realpath(str(target_dir)) in rw_paths
    assert os.path.realpath(str(media_root)) not in rw_paths
    assert os.path.realpath(str(sibling_dir)) not in rw_paths
    assert os.path.realpath(str(video)) not in set(spec_rw.policy.read_files)

    # 2. Without media_write permission (even if allow_media_write=True) -> NO target_dir in read_write
    resolved_ro = _resolved_worker(tmp_path, ["media_read"])
    spec_ro = plugin_host.worker_spec(
        resolved_ro,
        data_dir,
        temp_dir,
        frozenset(),
        video_path=video,
        allow_media_write=True,
    )
    assert os.path.realpath(str(target_dir)) not in set(spec_ro.policy.read_write)
    assert os.path.realpath(str(video)) in set(spec_ro.policy.read_files)

    # 3. With media_write permission but allow_media_write=False -> NO target_dir in read_write
    spec_disabled = plugin_host.worker_spec(
        resolved_rw,
        data_dir,
        temp_dir,
        frozenset(),
        video_path=video,
        allow_media_write=False,
    )
    assert os.path.realpath(str(target_dir)) not in set(spec_disabled.policy.read_write)
    assert os.path.realpath(str(video)) in set(spec_disabled.policy.read_files)


def test_worker_spec_lifts_the_file_size_limit_only_for_a_granted_media_write(
    tmp_path, monkeypatch
):
    """A plugin that rewrites a video writes a file as large as the video, so 512 MiB would stop it."""
    from provider_hub import plugin_host
    from provider_hub.sandbox.policy import Limits

    _cfg, data_dir, temp_dir = _setup_worker_dirs(tmp_path, monkeypatch)
    video = tmp_path / "media" / "movie.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")

    def limits(permissions, *, allow_media_write, video_path=video):
        return plugin_host.worker_spec(
            _resolved_worker(tmp_path, permissions),
            data_dir,
            temp_dir,
            frozenset(),
            video_path=video_path,
            allow_media_write=allow_media_write,
        ).limits

    granted = limits(["media_read", "media_write"], allow_media_write=True)
    assert granted.fsize is None
    # Nothing else is relaxed for it.
    assert granted == Limits(fsize=None)

    # The permission, the host's approval of this call and a target video are all needed.
    assert limits(["media_read"], allow_media_write=True) == Limits()
    assert limits(["media_write"], allow_media_write=False) == Limits()
    assert limits(["media_write"], allow_media_write=True, video_path=None) == Limits()


def test_worker_spec_media_write_rejects_symlink_and_protected_dirs_and_exec_in_media_dir(
    tmp_path, monkeypatch
):
    from provider_hub import plugin_host

    cfg, data_dir, temp_dir = _setup_worker_dirs(tmp_path, monkeypatch)
    media_dir = tmp_path / "media" / "Show"
    media_dir.mkdir(parents=True)
    real_video = tmp_path / "other" / "real.mkv"
    real_video.parent.mkdir(parents=True)
    real_video.write_bytes(b"video")
    sym_video = media_dir / "link.mkv"
    sym_video.symlink_to(real_video)

    resolved_rw = _resolved_worker(tmp_path, ["media_write"])
    with pytest.raises(plugin_host.PluginHostError) as exc_info:
        plugin_host.worker_spec(
            resolved_rw,
            data_dir,
            temp_dir,
            frozenset(),
            video_path=sym_video,
            allow_media_write=True,
        )
    assert exc_info.value.code == "denied"

    # Protected directory (inside config_dir) is refused
    protected_video = cfg / "db" / "bad.mkv"
    protected_video.write_bytes(b"nope")
    with pytest.raises(plugin_host.PluginHostError) as exc_info2:
        plugin_host.worker_spec(
            resolved_rw,
            data_dir,
            temp_dir,
            frozenset(),
            video_path=protected_video,
            allow_media_write=True,
        )
    assert exc_info2.value.code == "denied"

    # Parent directory that contains config_dir is also refused
    root_video = tmp_path / "root_level.mkv"
    root_video.write_bytes(b"nope")
    with pytest.raises(plugin_host.PluginHostError) as exc_info3:
        plugin_host.worker_spec(
            resolved_rw,
            data_dir,
            temp_dir,
            frozenset(),
            video_path=root_video,
            allow_media_write=True,
        )
    assert exc_info3.value.code == "denied"

    # Executables placed inside the writable media_dir cannot be granted
    regular_video = media_dir / "ep.mkv"
    regular_video.write_bytes(b"video")
    fake_bin = media_dir / "ffmpeg"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    ext_sub = tmp_path / "custom_subs" / "ep.en.srt"
    ext_sub.parent.mkdir(parents=True)
    ext_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    in_dir_sub = media_dir / "ep.en.srt"
    in_dir_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    spec = plugin_host.worker_spec(
        resolved_rw,
        data_dir,
        temp_dir,
        frozenset(),
        video_path=regular_video,
        allow_media_write=True,
        extra_read_files=[in_dir_sub, ext_sub],
        extra_execute_files=[fake_bin],
    )
    assert os.path.realpath(str(fake_bin)) not in set(spec.policy.execute_files)
    assert os.path.realpath(str(ext_sub)) in set(spec.policy.read_files)
    assert os.path.realpath(str(ext_sub.parent)) not in set(spec.policy.read_write)
    assert os.path.realpath(str(in_dir_sub)) not in set(spec.policy.read_files)


def test_call_plugin_never_grants_media_write_from_params(tmp_path, monkeypatch):
    from provider_hub import plugin_host

    _cfg, data_dir, _temp_dir = _setup_worker_dirs(tmp_path, monkeypatch)
    media_dir = tmp_path / "media" / "Film"
    media_dir.mkdir(parents=True)
    video = media_dir / "film.mkv"
    video.write_bytes(b"video")

    resolved_rw = _resolved_worker(tmp_path, ["media_write"])
    monkeypatch.setattr(plugin_host, "require_worker", lambda *_a, **_kw: resolved_rw)
    monkeypatch.setattr(
        plugin_host, "plugin_dirs", lambda _pid: (tmp_path / "run", data_dir)
    )
    monkeypatch.setattr(
        "provider_hub.capabilities.host_call_handlers", lambda *_a, **_kw: {}
    )

    seen_specs: list[dict] = []

    def _capture_worker_spec(*args, **kwargs):
        seen_specs.append(dict(kwargs))
        return orig_worker_spec(*args, **kwargs)

    orig_worker_spec = plugin_host.worker_spec
    monkeypatch.setattr(plugin_host, "worker_spec", _capture_worker_spec)

    class _FakeHandle:
        def wait(self, timeout=None):
            return SimpleNamespace(result={"ok": True}, data=b"")

    class _FakeSession:
        def __init__(self, spawn, **_kw):
            self._spawn = spawn

        def start(self):
            return None

        def submit(self, _op, _params, **_kw):
            return _FakeHandle()

        def close(self):
            return None

    monkeypatch.setattr(
        "provider_hub.runtime.pool.launcher_spawn",
        lambda factory, **_kw: factory(),
    )
    monkeypatch.setattr("provider_hub.runtime.session.WorkerSession", _FakeSession)

    # Case A: allow_video_path_from_params=True -> media_write MUST NOT be granted even if allow_media_write=True
    plugin_host.call_plugin(
        "generic_media_plugin",
        "process",
        {"request": {"video_path": str(video)}},
        allow_video_path_from_params=True,
        allow_media_write=True,
        apply_grants=False,
    )
    assert seen_specs[-1]["allow_media_write"] is False

    # Case B: allow_video_path_from_params=False + host-supplied video_path -> media_write IS granted
    plugin_host.call_plugin(
        "generic_media_plugin",
        "process",
        {"request": {}},
        video_path=video,
        allow_video_path_from_params=False,
        allow_media_write=True,
        apply_grants=False,
    )
    assert seen_specs[-1]["allow_media_write"] is True
    assert seen_specs[-1]["video_path"] == video


# --------------------------------------------------------------------------- Delivery paths


def test_run_queued_plugin_job_delivers_paths_only_for_media_write(
    tmp_path, monkeypatch
):
    from provider_hub import host_ops, plugin_host

    media_dir = tmp_path / "media" / "Movie"
    media_dir.mkdir(parents=True)
    video = media_dir / "movie.mkv"
    video.write_bytes(b"video")
    sub = media_dir / "movie.en.srt"
    sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")

    rt = _make_target("movie", video, raw_subtitles=[["en", str(sub)]])
    monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a, **_kw: p,
    )

    installations = {
        "writer_plugin": {
            "provider_id": "writer_plugin",
            "kind": "post_processor",
            "active_version": "1.0.0",
            "state": "active",
            "enabled": True,
            "manifest": {"schema_version": 2, "permissions": ["media_write"]},
        },
        "reader_plugin": {
            "provider_id": "reader_plugin",
            "kind": "post_processor",
            "active_version": "1.0.0",
            "state": "active",
            "enabled": True,
            "manifest": {"schema_version": 2, "permissions": ["media_read"]},
        },
    }
    monkeypatch.setattr(plugin_host, "installation", lambda pid: installations.get(pid))
    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
    )

    calls: list[dict] = []

    def _fake_call_plugin(pid, op, params, **kwargs):
        calls.append({"pid": pid, "op": op, "params": params, "kwargs": kwargs})
        return {"changed": True}

    monkeypatch.setattr(plugin_host, "call_plugin", _fake_call_plugin)

    # 1. Plugin with media_write gets host-resolved paths (ignoring spoofed caller paths)
    host_ops.run_queued_plugin_job(
        "writer_plugin",
        "process",
        {
            "target": {"media_type": "movie", "id": 42},
            "subtitle_ref": {"language": "en", "hi": False, "forced": False},
            "video_path": "/spoofed/evil.mkv",
            "subtitle_path": "/spoofed/evil.srt",
        },
    )
    req_w = calls[-1]["params"]["request"]
    assert req_w["video_path"] == str(video)
    assert req_w["subtitle_path"] == str(sub)
    assert req_w["hi"] is False
    assert req_w["forced"] is False
    assert calls[-1]["kwargs"]["allow_media_write"] is True
    assert calls[-1]["kwargs"]["allow_video_path_from_params"] is False
    assert calls[-1]["kwargs"]["video_path"] == str(video)

    # 2. Plugin WITHOUT media_write gets NO video_path/subtitle_path and allow_media_write=False
    host_ops.run_queued_plugin_job(
        "reader_plugin",
        "process",
        {
            "target": {"media_type": "movie", "id": 42},
            "subtitle_ref": {"language": "en", "hi": False, "forced": False},
            "video_path": "/spoofed/evil.mkv",
            "subtitle_path": "/spoofed/evil.srt",
        },
    )
    req_r = calls[-1]["params"]["request"]
    assert "video_path" not in req_r
    assert "subtitle_path" not in req_r
    assert calls[-1]["kwargs"]["allow_media_write"] is False
    assert calls[-1]["kwargs"]["video_path"] is None

    # 3. During provider_no_subtitle_write(), op="run" with media_write gets NO write grant
    with host_ops.provider_no_subtitle_write():
        host_ops.run_queued_plugin_job(
            "writer_plugin",
            "run",
            {"target": {"media_type": "movie", "id": 42}},
        )
    req_blocked = calls[-1]["params"]["request"]
    assert "video_path" not in req_blocked
    assert calls[-1]["kwargs"]["allow_media_write"] is False


def test_host_plugins_call_and_host_jobs_call_enforce_media_write_boundaries(
    tmp_path, monkeypatch
):
    from provider_hub import host_ops, plugin_host
    from provider_hub.runtime.errors import HostCallError

    media_dir = tmp_path / "media" / "Ep"
    media_dir.mkdir(parents=True)
    video = media_dir / "ep.mkv"
    video.write_bytes(b"video")
    sub = media_dir / "ep.en.srt"
    sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    rt = _make_target("episode", video, raw_subtitles=[["en", str(sub)]])
    monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a, **_kw: p,
    )

    installations = {
        "writer_plugin": {
            "provider_id": "writer_plugin",
            "kind": "post_processor",
            "active_version": "1.0.0",
            "state": "active",
            "enabled": True,
            "manifest": {"schema_version": 2, "permissions": ["media_write"]},
        }
    }
    monkeypatch.setattr(plugin_host, "installation", lambda pid: installations.get(pid))
    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
    )

    calls: list[dict] = []
    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda pid, op, params, **kwargs: (
            calls.append({"pid": pid, "op": op, "params": params, "kwargs": kwargs})
            or {"ok": True}
        ),
    )

    # Caller may not pass subtitle_path across plugins or into queued jobs
    with pytest.raises(HostCallError) as exc_rpc:
        host_ops.host_plugins_call(
            {
                "op": "call",
                "plugin_id": "writer_plugin",
                "target_op": "process",
                "request": {"subtitle_path": str(sub)},
            },
            timeout=30.0,
            caller_id="caller_plugin",
        )
    assert exc_rpc.value.code == "invalid"

    with pytest.raises(HostCallError) as exc_job:
        host_ops.host_jobs_call(
            {
                "op": "enqueue",
                "target_op": "process",
                "request": {"subtitle_path": str(sub)},
            },
            timeout=30.0,
            caller_id="caller_plugin",
        )
    assert exc_job.value.code == "invalid"

    # Valid cross-plugin call on a resolved target delivers host-resolved paths
    host_ops.host_plugins_call(
        {
            "op": "call",
            "plugin_id": "writer_plugin",
            "target_op": "process",
            "request": {
                "target": {"media_type": "episode", "id": 42},
                "subtitle_ref": {"language": "en", "hi": False, "forced": False},
            },
        },
        timeout=30.0,
        caller_id="caller_plugin",
    )
    req = calls[-1]["params"]["request"]
    assert req["video_path"] == str(video)
    assert req["subtitle_path"] == str(sub)
    assert calls[-1]["kwargs"]["allow_media_write"] is True
    assert calls[-1]["kwargs"]["allow_video_path_from_params"] is False
    assert calls[-1]["kwargs"]["video_path"] == str(video)


def test_event_delivery_scopes_media_write_and_isolates_subscribers(
    tmp_path, monkeypatch
):
    from provider_hub import host_ops, plugin_host
    from provider_hub.hooks import events

    media_dir = tmp_path / "media" / "Movie"
    media_dir.mkdir(parents=True)
    video = media_dir / "movie.mkv"
    video.write_bytes(b"video")
    sub = media_dir / "movie.en.srt"
    sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    rt = _make_target("movie", video, raw_subtitles=[["en", str(sub)]])
    monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a, **_kw: p,
    )

    installations = {
        "writer_sub": {
            "provider_id": "writer_sub",
            "kind": "post_processor",
            "active_version": "1.0.0",
            "state": "active",
            "enabled": True,
            "manifest": {"schema_version": 2, "permissions": ["media_write"]},
        },
        "plain_sub": {
            "provider_id": "plain_sub",
            "kind": "post_processor",
            "active_version": "1.0.0",
            "state": "active",
            "enabled": True,
            "manifest": {"schema_version": 2, "permissions": ["media_read"]},
        },
    }
    monkeypatch.setattr(plugin_host, "installation", lambda pid: installations.get(pid))
    monkeypatch.setattr(
        plugin_host, "optional_context_config", lambda _pid: (None, {}, {})
    )

    recorded: list[dict] = []
    monkeypatch.setattr(
        plugin_host,
        "call_plugin",
        lambda pid, op, params, **kwargs: recorded.append(
            {"pid": pid, "op": op, "params": params, "kwargs": kwargs}
        ),
    )

    events._deliver_post_download_job(
        ["subtitle_downloaded"],
        {
            "target": {"media_type": "movie", "id": 42},
            "subtitle": {"language": "en", "hi": False, "forced": False},
            "video_path": "/spoofed/video.mkv",
        },
        ["writer_sub", "plain_sub"],
        subtitle_path=str(sub),
    )

    assert len(recorded) == 2
    first, second = recorded
    assert first["pid"] == "writer_sub"
    assert first["params"]["event"]["payload"]["video_path"] == str(video)
    assert first["params"]["event"]["payload"]["subtitle_path"] == str(sub)
    assert first["kwargs"]["allow_media_write"] is True
    assert first["kwargs"]["allow_video_path_from_params"] is False
    assert first["kwargs"]["video_path"] == str(video)

    assert second["pid"] == "plain_sub"
    assert "video_path" not in second["params"]["event"]["payload"]
    assert "subtitle_path" not in second["params"]["event"]["payload"]
    assert second["kwargs"]["allow_media_write"] is False
    assert second["kwargs"]["video_path"] is None


# --------------------------------------------------------------------------- host.subtitles.v1 delete & reindex


def test_host_subtitles_delete_security_checks_and_success(tmp_path, monkeypatch):
    from provider_hub import capabilities, host_ops
    from provider_hub.runtime.errors import HostCallError

    media_dir = tmp_path / "media" / "Movie"
    other_dir = tmp_path / "media" / "Other"
    media_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)

    video = media_dir / "movie.mkv"
    video.write_bytes(b"fake-mkv")
    good_sub = media_dir / "movie.en.srt"
    good_sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    outside_sub = other_dir / "other.en.srt"
    outside_sub.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nOther\n", encoding="utf-8"
    )
    non_sub = media_dir / "movie.nfo"
    non_sub.write_text("<movie/>", encoding="utf-8")
    sym_sub = media_dir / "movie.fr.srt"
    sym_sub.symlink_to(outside_sub)
    hardlink_video = media_dir / "movie.de.srt"
    os.link(video, hardlink_video)

    reindexed: list[tuple] = []
    monkeypatch.setattr(
        "subtitles.indexer.movies.store_subtitles_movie",
        lambda db_path, vpath, **kw: reindexed.append((db_path, vpath, kw)),
    )
    monkeypatch.setattr("app.event_handler.event_stream", lambda **_kw: None)
    monkeypatch.setattr(
        "utilities.path_mappings.path_mappings.path_replace_instance",
        lambda p, *_a, **_kw: p,
    )

    rt = _make_target(
        "movie",
        video,
        raw_subtitles=[
            ["en", str(good_sub)],
            ["es", str(outside_sub)],
            ["it", str(non_sub)],
            ["fr", str(sym_sub)],
            ["de", str(hardlink_video)],
            ["pt", str(video)],
        ],
    )
    monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t: rt)

    # 1. Refused without media_write permission
    with pytest.raises(HostCallError) as exc_perm:
        host_ops.host_subtitles_call(
            {
                "op": "delete",
                "target": {"media_type": "movie", "id": 42},
                "subtitle_ref": {"language": "en", "hi": False, "forced": False},
            },
            timeout=10.0,
            caller_id="reader_plugin",
            caller_permissions=frozenset({"media_read"}),
        )
    assert exc_perm.value.code == "denied"
    assert good_sub.is_file()

    # 2. Refused during provider search (subtitle_writes_blocked)
    with host_ops.provider_no_subtitle_write():
        with pytest.raises(HostCallError) as exc_search:
            host_ops.host_subtitles_call(
                {
                    "op": "delete",
                    "target": {"media_type": "movie", "id": 42},
                    "subtitle_ref": {"language": "en", "hi": False, "forced": False},
                },
                timeout=10.0,
                caller_id="writer_plugin",
                caller_permissions=frozenset({"media_write"}),
            )
    assert exc_search.value.code == "denied"
    assert good_sub.is_file()

    # 3. Refuses video file (both direct subtitle_path and corrupted index entry)
    for payload in (
        {
            "op": "delete",
            "target": {"media_type": "movie", "id": 42},
            "subtitle_path": str(video),
        },
        {
            "op": "delete",
            "target": {"media_type": "movie", "id": 42},
            "subtitle_ref": {"language": "pt", "hi": False, "forced": False},
        },
        {
            "op": "delete",
            "target": {"media_type": "movie", "id": 42},
            "subtitle_ref": {"language": "de", "hi": False, "forced": False},
        },
    ):
        with pytest.raises(HostCallError) as exc_vid:
            host_ops.host_subtitles_call(
                payload,
                timeout=10.0,
                caller_id="writer_plugin",
                caller_permissions=frozenset({"media_write"}),
            )
        assert exc_vid.value.code == "denied"
    assert video.is_file()
    assert hardlink_video.is_file()

    # 4. Refuses outside-target path, symlink, and non-subtitle extension
    for lang in ("es", "fr", "it"):
        with pytest.raises(HostCallError) as exc_bad:
            host_ops.host_subtitles_call(
                {
                    "op": "delete",
                    "target": {"media_type": "movie", "id": 42},
                    "subtitle_ref": {"language": lang, "hi": False, "forced": False},
                },
                timeout=10.0,
                caller_id="writer_plugin",
                caller_permissions=frozenset({"media_write"}),
            )
        assert exc_bad.value.code == "denied"
    assert outside_sub.is_file()
    assert non_sub.is_file()
    assert sym_sub.is_symlink()

    # 5. Refuses stale file_version
    with pytest.raises(HostCallError) as exc_ver:
        host_ops.host_subtitles_call(
            {
                "op": "delete",
                "target": {"media_type": "movie", "id": 42},
                "subtitle_ref": {
                    "language": "en",
                    "hi": False,
                    "forced": False,
                    "file_version": "0:0:0:0:0",
                },
            },
            timeout=10.0,
            caller_id="writer_plugin",
            caller_permissions=frozenset({"media_write"}),
        )
    assert exc_ver.value.code == "conflict"
    assert good_sub.is_file()

    # 6. Succeeds via capabilities.host_call_handlers when live manifest declares media_write
    monkeypatch.setattr(capabilities, "live_active", lambda _pid: True)
    monkeypatch.setattr(
        capabilities,
        "live_row",
        lambda _pid: {
            "provider_id": "writer_plugin",
            "manifest": {
                "requires": ["host.subtitles.v1"],
                "permissions": ["media_write"],
            },
        },
    )
    handlers = capabilities.host_call_handlers(
        {
            "provider_id": "writer_plugin",
            "manifest": {
                "requires": ["host.subtitles.v1"],
                "permissions": ["media_write"],
            },
        }
    )
    res = handlers["host.subtitles.v1"](
        {
            "op": "delete",
            "target": {"media_type": "movie", "id": 42},
            "subtitle_ref": {"language": "en", "hi": False, "forced": False},
        },
        10.0,
        None,
    )
    assert res == {
        "deleted": True,
        "language": "en",
        "hi": False,
        "forced": False,
        "format": "srt",
    }
    assert not good_sub.exists()
    assert video.is_file()
    assert len(reindexed) == 1
    assert reindexed[0][2]["use_cache"] is False


def test_host_subtitles_reindex_supports_all_media_types_and_bypasses_cache(
    tmp_path, monkeypatch
):
    from provider_hub import host_ops
    from provider_hub.runtime.errors import HostCallError

    video = tmp_path / "media" / "clip.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")

    recorded: list[tuple] = []
    monkeypatch.setattr(
        "subtitles.indexer.series.store_subtitles",
        lambda db_path, vpath, **kw: recorded.append(("episode", db_path, vpath, kw)),
    )
    monkeypatch.setattr(
        "subtitles.indexer.movies.store_subtitles_movie",
        lambda db_path, vpath, **kw: recorded.append(("movie", db_path, vpath, kw)),
    )
    monkeypatch.setattr(
        "subtitles.indexer.sports.store_subtitles_sports",
        lambda eid, iid, **kw: recorded.append(("sports", eid, iid, kw)),
    )
    monkeypatch.setattr(
        "media_sources.indexer.index_and_notify_item",
        lambda sctx: recorded.append(("source", sctx)),
    )
    monkeypatch.setattr("app.event_handler.event_stream", lambda **_kw: None)

    fake_source_ctx = SimpleNamespace(item_id=99, path=str(video))
    targets = {
        "episode": _make_target(
            "episode", video, item_id=10, series_id=5, arr_instance_id=2
        ),
        "movie": _make_target("movie", video, item_id=20, arr_instance_id=3),
        "sports": _make_target("sports", video, item_id=30, arr_instance_id=4),
        "source": _make_target(
            "source",
            video,
            item_id=40,
            arr_instance_id=None,
            source_context=fake_source_ctx,
        ),
    }

    for mtype, rt in targets.items():
        monkeypatch.setattr(host_ops, "resolve_media_target", lambda _t, _rt=rt: _rt)
        res = host_ops.host_subtitles_call(
            {"op": "reindex", "target": {"media_type": mtype, "id": rt.item_id}},
            timeout=10.0,
            caller_id="any_plugin",
        )
        assert res == {"ok": True, "reindexed": True}

    assert recorded[0] == (
        "episode",
        str(video),
        str(video),
        {"use_cache": False, "arr_instance_id": 2},
    )
    assert recorded[1] == (
        "movie",
        str(video),
        str(video),
        {"use_cache": False, "arr_instance_id": 3},
    )
    assert recorded[2] == ("sports", 30, 4, {"use_cache": False})
    assert recorded[3] == ("source", fake_source_ctx)

    # Blocked during provider search
    with host_ops.provider_no_subtitle_write():
        with pytest.raises(HostCallError) as exc:
            host_ops.host_subtitles_call(
                {"op": "reindex", "target": {"media_type": "movie", "id": 20}},
                timeout=10.0,
                caller_id="any_plugin",
            )
    assert exc.value.code == "denied"
